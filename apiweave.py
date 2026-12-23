"""Inspect local documents, send an HTTP request, or run PokéAPI."""

import argparse
import hashlib
import json
import os
import re
import ssl
import sys
import tempfile
import time
from contextlib import closing, suppress
from dataclasses import asdict, dataclass
from functools import partial
from http import HTTPStatus
from http.client import (
    HTTPConnection,
    HTTPException,
    HTTPResponse,
    HTTPSConnection,
    IncompleteRead,
    parse_headers,
)
from io import BufferedReader, StringIO
from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from unicodedata import category
from urllib.parse import urlencode, urlsplit

import requests
from urllib3.exceptions import ReadTimeoutError

from html_reader import (
    DECODING_WARNING,
    HTMLReaderError,
    compile_selector,
    extract_html,
    format_html_export,
    inspect_html,
    load_html,
)
from metadata_reader import PARSERS as METADATA_PARSERS
from metadata_reader import MetadataError, inspect_metadata
from openapi_reader import (
    MAX_REPORT_BYTES,
    OpenAPIError,
    bounded_join,
    escaped_len,
    inspect_openapi,
    read_local_bytes,
)
from openapi_reader import text as safe_text
from request_profiles import ProfileError, parse_request_profile
from response_snapshot import (
    DEFAULT_MAX_ITEMS,
    MAX_SNAPSHOT_BYTES,
    MAX_SNAPSHOT_RESPONSE_BYTES,
    SNAPSHOT_SCHEMA,
    TRUNCATION_NOTICE,
    URL_SNAPSHOT_OPERATION,
    JsonBudgetError,
    SnapshotError,
    check_depth,
    decode_json,
    describe_structure,
    json_comparison_report,
    json_report,
    load_json,
    load_snapshot,
    parse_pointer,
    resolve_pointer,
    snapshot_report,
)

SPECIES_LIST_URL = "https://pokeapi.co/api/v2/pokemon-species/"
TIMEOUT = (3.05, 10)
CACHE_SECONDS = 24 * 60 * 60
POKEAPI_MAX_BODY_BYTES = 2 * 1024 * 1024
REQUEST_OPERATIONS = {
    "jsonplaceholder-post": ("GET", "https://jsonplaceholder.typicode.com/posts/1"),
    "postman-echo": ("GET", "https://postman-echo.com/get?demo=apiweave"),
    "postman-echo-post": ("POST", "https://postman-echo.com/post"),
}
REQUEST_TIMEOUT = 10
MAX_INFORMATIONAL_RESPONSES = 8
REQUEST_MAX_BODY_BYTES = 64 * 1024
MIB = 1024 * 1024
DEFAULT_MAX_RESPONSE_MIB = 1
MAX_RESPONSE_MIB = 16
URL_MAX_CHUNK_METADATA_BYTES = 64 * 1024
URL_MAX_RAW_DISPLAY_BYTES = 64 * 1024
REQUEST_MAX_JSON_BYTES = MAX_SNAPSHOT_BYTES
REQUEST_MAX_POST_BYTES = 4096
REQUEST_MAX_PARAMS = 8
REQUEST_MAX_QUERY_BYTES = 1024
CREDENTIAL_NAMES = {
    "accesstoken",
    "apikey",
    "auth",
    "authorization",
    "bearer",
    "clientsecret",
    "cookie",
    "credential",
    "credentials",
    "idtoken",
    "passwd",
    "password",
    "proxyauthorization",
    "refreshtoken",
    "secret",
    "session",
    "sessionid",
    "setcookie",
    "signature",
    "token",
    "xapikey",
}
MEDIA_TYPE = re.compile(
    r"[a-z0-9][a-z0-9!#$&^_.+-]{0,126}/[a-z0-9][a-z0-9!#$&^_.+-]{0,126}"
)
URL_METHODS = ("GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE")
JSON_BODY_METHODS = {"POST", "PUT", "PATCH"}
URL_ONLY_OPTIONS = {
    "method",
    "header",
    "header_env",
    "json_file",
    "timeout",
    "max_response_size",
    "ca_bundle",
    "show_body",
    "show_headers",
    "headers_only",
}
# Shared JSON display options that --url accepts alongside the offline modes.
URL_DISPLAY_OPTIONS = {"json_path", "depth", "max_items"}
# Snapshot requests may neither select a subtree nor hide the body, so the
# saved response is exactly the document that was validated and displayed.
URL_SNAPSHOT_REJECTED_OPTIONS = ("header", "header_env", "json_path", "headers_only")
# Options that --profile accepts alongside its file. The request fields
# themselves come from the profile; the request-construction options below
# would duplicate or override them and are rejected outright.
PROFILE_REQUEST_OPTIONS = {
    "timeout",
    "max_response_size",
    "ca_bundle",
    "header_env",
    "show_body",
    "show_headers",
    "headers_only",
    "json_path",
    "depth",
    "max_items",
    "save_response",
}
PROFILE_CONFLICTING_OPTIONS = (
    "url",
    "method",
    "param",
    "header",
    "json",
    "json_file",
)
MAX_DISPLAY_ITEMS = 1000
MAX_URL_BYTES = 8 * 1024
MAX_HEADER_BYTES = 16 * 1024
MAX_URL_FIELDS = 32
HTTP_TOKEN = r"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
CONTENT_TYPE = re.compile(
    rf'{MEDIA_TYPE.pattern}(?: *; *{HTTP_TOKEN}=(?:{HTTP_TOKEN}|"(?:[^"\\]|\\.)*"))*',
    re.IGNORECASE | re.ASCII,
)
# Response Content-Type values allow spaces and horizontal tabs around the ";"
# separators and may end with whitespace. Quoted parameter values may contain
# commas; the media type itself may not.
RESPONSE_CONTENT_TYPE = re.compile(
    rf'{MEDIA_TYPE.pattern}(?:[ \t]*;[ \t]*{HTTP_TOKEN}=(?:{HTTP_TOKEN}|"(?:[^"\\]|\\.)*"))*',
    re.IGNORECASE | re.ASCII,
)
RESERVED_REQUEST_HEADERS = {
    "accept-encoding",
    "connection",
    "content-encoding",
    "content-length",
    "expect",
    "forwarded",
    "host",
    "keep-alive",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
# Response-only headers whose values always hide credentials or sensitive
# destination URLs, including redirect targets. Names covered by
# credential_header_name (for example set-cookie) are recognized separately.
SENSITIVE_RESPONSE_HEADERS = {
    "content-location",
    "link",
    "location",
    "proxy-authenticate",
    "www-authenticate",
}

VERSION = "1.13.0"
LAVENDER = "b4befe"
BLUE = "89b4fa"
MAUVE = "cba6f7"
GREEN = "a6e3a1"
YELLOW = "f9e2af"
RED = "f38ba8"
SUBTEXT = "bac2de"


def _banner_segments():
    """Yield (text, colour) banner segments whose plain text equals BANNER."""
    yield "    ." + "-" * 52 + ".\n", LAVENDER
    yield "  o | ", LAVENDER
    yield f"APIWeave v{VERSION:<40} ", LAVENDER
    yield "| o\n", LAVENDER
    yield "  o | ", LAVENDER
    yield "API & Web Data Inspection Toolkit".ljust(50) + " ", SUBTEXT
    yield "| o\n", LAVENDER
    yield "  o |" + "-" * 52 + "| o\n", LAVENDER
    yield "  o | ", LAVENDER
    yield "ADDR".ljust(7), BLUE
    yield "HEX".ljust(28), MAUVE
    yield "ASCII".ljust(16), GREEN
    yield "| o\n", LAVENDER
    for address, hexdump, text in (
        ("0000", "41 50 49 57 65 61 76 65", "APIWeave"),
        ("0008", "47 45 54 3e 4a 53 4f 4e", "GET>JSON"),
        ("0010", "55 52 4c 3e 4e 45 58 54", "URL>NEXT"),
    ):
        yield "  o | ", LAVENDER
        yield address.ljust(7), BLUE
        yield hexdump.ljust(28), MAUVE
        yield text.ljust(16), GREEN
        yield "| o\n", LAVENDER
    yield "    '" + "---v" + "----v" * 9 + "---" + "'", LAVENDER


BANNER = "".join(text for text, _colour in _banner_segments())


def render_banner(stream):
    """Render the banner for stream, applying the semantic colour scheme."""
    return "".join(
        colour_text(text, colour, stream) for text, colour in _banner_segments()
    )


class ResponseError(ValueError):
    """The API response could not be used by the workflow."""


# CPython's http.client reads status lines, headers, chunk sizes, and trailers
# through this stream's readline().
class RequestResponseStream(BufferedReader):
    reading_body = False
    chunk_metadata_remaining = None

    def makefile(self, _mode):
        return self

    def readline(self, size=-1):
        if not self.reading_body:
            line = super().readline(size)
            # Leave overlong lines intact for http.client's length check.
            if len(line) == size:
                return line
            if not line.endswith(b"\n"):
                raise ResponseError("Response headers were incomplete.")
            ending = b"\r\n" if line.endswith(b"\r\n") else b"\n"
            name, colon, value = line[: -len(ending)].partition(b":")
            if colon and name.lower() == b"transfer-encoding":
                # Normalize before http.client decides how to read the body.
                return name + colon + b" " + value.strip(b" \t") + ending
            return line

        remaining = self.chunk_metadata_remaining
        if remaining is not None:
            limit = remaining + 1
            size = limit if size < 0 else min(size, limit)
        line = super().readline(size)
        if remaining is not None:
            if len(line) > remaining:
                raise ResponseError("Response chunk metadata exceeds the 64 KiB limit.")
            self.chunk_metadata_remaining -= len(line)
        # http.client can accept EOF as the final blank line in a chunked body.
        if not line.endswith(b"\r\n"):
            raise IncompleteRead(b"")
        return line


class RequestResponse(HTTPResponse):
    def __init__(self, sock, *args, chunk_metadata_limit=None, **kwargs):
        self._stream = RequestResponseStream(sock.makefile("rb", buffering=0))
        self._stream.chunk_metadata_remaining = chunk_metadata_limit
        super().__init__(self._stream, *args, **kwargs)

    def _read_status(self):
        # Intercept all 1xx here so CPython's begin() cannot skip any 100s
        # outside our limit. Its parser still handles the final response.
        for count in range(MAX_INFORMATIONAL_RESPONSES + 1):
            version, status, reason = super()._read_status()
            if status >= 200:
                return version, status, reason
            if status == HTTPStatus.SWITCHING_PROTOCOLS:
                raise ResponseError("HTTP protocol upgrades are unsupported.")
            if count == MAX_INFORMATIONAL_RESPONSES:
                raise ResponseError("Too many informational HTTP responses.")
            parse_headers(self.fp)

    def begin(self):
        super().begin()
        self._stream.reading_body = True

    def _get_chunk_left(self):
        # CPython sets chunk_left to zero after consuming exactly the data.
        # Consume and check the separator before delegating the next chunk.
        if self.chunk_left == 0:
            if self._safe_read(2) != b"\r\n":
                raise IncompleteRead(b"")
            self.chunk_left = None
        return super()._get_chunk_left()


@dataclass(frozen=True)
class ResponseMetadata:
    source: str
    method: str | None = None
    status: int | None = None
    reason: str = ""
    media_type: str | None = None
    duration_ms: float | None = None
    decoded_bytes: int | None = None


def colour_text(text, colour, stream):
    term = os.environ.get("TERM", "")
    true_colour = os.environ.get("COLORTERM", "").lower() in {"truecolor", "24bit"}
    if os.environ.get("NO_COLOR") or not stream.isatty() or term == "dumb":
        return text
    if not true_colour and not term.endswith("-direct"):
        return text
    red, green, blue = bytes.fromhex(colour)
    return f"\x1b[38;2;{red};{green};{blue}m{text}\x1b[0m"


class BannerParser(argparse.ArgumentParser):
    def format_help(self):
        banner = render_banner(sys.stdout)
        return f"{banner}\n\n{super().format_help()}"

    def parse_args(self, args=None, namespace=None):
        try:
            parsed, extras = self.parse_known_args(args, namespace)
        except argparse.ArgumentError as error:
            if error.argument_name:
                self.usage_error(f"invalid use of {error.argument_name}; see --help")
            self.usage_error("invalid or ambiguous arguments; see --help")
        if extras:
            self.usage_error("unrecognized arguments; check option names and quoting")
        return parsed

    def error(self, _message):
        # Older argparse versions can call error() directly despite exit_on_error=False.
        self.usage_error("invalid or ambiguous arguments; see --help")

    def usage_error(self, message):
        super().error(message)


class HelpFormatter(
    argparse.ArgumentDefaultsHelpFormatter, argparse.RawDescriptionHelpFormatter
):
    """Keep default annotations and preserve one example per help line."""


def report(label, message, colour=BLUE):
    label = colour_text(label, colour, sys.stderr)
    print(f"{label} {message}", file=sys.stderr)


def response_metadata(method, status, content_type, duration_ms, decoded_bytes):
    reason = ""
    with suppress(ValueError):
        reason = HTTPStatus(status).phrase
    media_type = content_type.partition(";")[0]
    media_type = media_type.strip(" \t").lower()
    return ResponseMetadata(
        source="HTTP",
        method=method,
        status=status,
        reason=reason,
        media_type=media_type if MEDIA_TYPE.fullmatch(media_type) else None,
        duration_ms=duration_ms,
        decoded_bytes=decoded_bytes,
    )


def report_inspection(metadata):
    if metadata.source == "cache":
        report("[INSPECT]", "cache | no HTTP request sent")
        return
    status = f"{metadata.status} {metadata.reason}".rstrip()
    media_type = metadata.media_type or "content type unavailable"
    size = "body size unavailable"
    if metadata.decoded_bytes is not None:
        size = f"{metadata.decoded_bytes} B decoded"
    report(
        "[INSPECT]",
        f"{metadata.source} | {metadata.method} | {status} | {media_type} | "
        f"{metadata.duration_ms:.1f} ms | {size}",
    )


def field(data, key, expected_type):
    """Read a required JSON field and check its type."""
    if not isinstance(data, dict) or not isinstance(data.get(key), expected_type):
        raise ResponseError(f"Expected {expected_type.__name__} in JSON field '{key}'.")
    return data[key]


def resource_url(data):
    url = field(data, "url", str)
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc != "pokeapi.co"
        or not parts.path.startswith("/api/v2/")
    ):
        raise ResponseError("Expected an HTTPS resource URL on pokeapi.co.")
    return url


def species_name(data):
    name = field(data, "name", str)
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
        raise ResponseError("Invalid species name in the response.")
    return name


def select_species(data):
    results = field(data, "results", list)
    if not results:
        return None
    return species_name(results[0]), resource_url(results[0])


def species_details(data, selected_name):
    name = species_name(data)
    if name != selected_name:
        raise ResponseError(
            f"Expected species details for {selected_name}, got {name}."
        )
    return resource_url(field(data, "evolution_chain", dict))


def parse_evolution(node, members):
    """Keep the species and branch structure of the validated response."""
    name = species_name(field(node, "species", dict))
    members.add(name)
    children = [
        parse_evolution(child, members) for child in field(node, "evolves_to", list)
    ]
    return {"name": name, "evolves_to": children}


def format_evolution(node):
    lines = [node["name"]]
    children = node["evolves_to"]
    for index, child in enumerate(children, start=1):
        last_child = index == len(children)
        connector = "`-- " if last_child else "|-- "
        indent = "    " if last_child else "|   "
        first, *rest = format_evolution(child)
        lines.append(connector + first)
        lines.extend(indent + line for line in rest)
    return lines


def evolution_family(data, selected_name):
    members = set()
    tree = parse_evolution(field(data, "chain", dict), members)
    if selected_name not in members:
        raise ResponseError(f"Evolution chain does not contain {selected_name}.")
    return tree


def get_json(url, parse, *, params=None, on_response=None):
    """Read a fresh cached response or fetch and validate JSON before saving it."""
    headers = requests.utils.default_headers()
    headers["Accept-Encoding"] = "identity"
    request = requests.Request("GET", url, params=params, headers=headers).prepare()
    request_url = request.url
    cache_home = Path(os.environ.get("XDG_CACHE_HOME", ""))
    if not cache_home.is_absolute():
        cache_home = Path.home() / ".cache"
    cache_dir = cache_home / "apiweave"
    cache_key = hashlib.sha256(request_url.encode()).hexdigest()
    cache_file = cache_dir / f"{cache_key}.json"

    cached = None
    try:
        if time.time() - cache_file.stat().st_mtime < CACHE_SECONDS:
            cached_body = read_local_bytes(
                cache_file, POKEAPI_MAX_BODY_BYTES, ResponseError
            )
            if len(cached_body) <= POKEAPI_MAX_BODY_BYTES:
                cached = (parse(json.loads(cached_body)), True)
    except (OSError, ValueError, RecursionError):
        pass
    if cached is not None:
        if on_response is not None:
            on_response(ResponseMetadata(source="cache"))
        return cached

    with requests.Session() as session:
        settings = session.merge_environment_settings(
            request_url, proxies={}, stream=True, verify=None, cert=None
        )
        # The adapter does not buffer redirect bodies or prepare .netrc credentials.
        adapter = session.get_adapter(request_url)
        start = time.perf_counter()
        try:
            response = adapter.send(request, timeout=TIMEOUT, **settings)
        except requests.exceptions.RequestException:
            raise
        except OSError as error:
            if not str(error).startswith(
                "Could not find a suitable TLS CA certificate bundle"
            ):
                raise
            raise ResponseError(
                "TLS CA bundle is missing or invalid. Check the CA bundle configuration."
            ) from None

        body = bytearray()
        complete = False
        with response:
            try:
                response.raise_for_status()
                if 300 <= response.status_code < 400:
                    raise ResponseError(
                        f"Unexpected HTTP status {response.status_code}."
                    )
                encoding = response.headers.get("Content-Encoding", "identity")
                if encoding.strip().lower() != "identity":
                    raise ResponseError(
                        "PokéAPI response used unsupported content encoding."
                    )
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if len(chunk) > POKEAPI_MAX_BODY_BYTES - len(body):
                        raise ResponseError(
                            "PokéAPI response body exceeds the 2 MiB limit."
                        )
                    body.extend(chunk)
                complete = True
            finally:
                if on_response is not None:
                    on_response(
                        response_metadata(
                            request.method,
                            response.status_code,
                            response.headers.get("Content-Type", ""),
                            (time.perf_counter() - start) * 1000,
                            len(body) if complete else None,
                        )
                    )
    data = json.loads(body)
    result = parse(data)

    temporary = None
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        # Replace the cache entry only after the new JSON is fully written.
        with tempfile.NamedTemporaryFile(dir=cache_dir, delete=False) as file:
            temporary = Path(file.name)
            file.write(body)
        temporary.replace(cache_file)
    except OSError as error:
        report("[WARN]", f"Could not save the local cache: {error.strerror}", YELLOW)
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)

    return result, False


def report_success(message, cached):
    source = "cache" if cached else "HTTP"
    report("[ OK ]", f"{message} ({source})", GREEN)


def publish_new_file(path, text, *, mode=0o666):
    directory = tempfile.TemporaryDirectory(dir=path.parent, prefix=".apiweave-")
    try:
        temporary = Path(directory.name) / "result.json"
        with open(
            temporary,
            "x",
            encoding="utf-8",
            newline="\n",
            opener=lambda filename, flags: os.open(filename, flags, mode),
        ) as file:
            file.write(text)
        # Publish only the complete file, without replacing an existing path.
        path.hardlink_to(temporary)
    finally:
        try:
            directory.cleanup()
        except OSError as error:
            reason = "cleanup failed"
            if error.errno is not None:
                reason = os.strerror(error.errno)
            report(
                "[WARN]",
                f"Could not clean up temporary files in {directory.name!a}: {reason}",
                YELLOW,
            )


def save_result(path, species, tree):
    result = {"species": species, "evolution": tree}
    publish_new_file(path, json.dumps(result, indent=2) + "\n")


def run_pokeapi(limit, offset, *, export_json=None, inspect_responses=False):
    on_response = report_inspection if inspect_responses else None
    report("[INFO]", f"PokéAPI species evolution | limit={limit} offset={offset}")
    stage = "1/3"
    try:
        report(f"[{stage}]", "Loading species list...")
        selected, cached = get_json(
            SPECIES_LIST_URL,
            select_species,
            params={"limit": limit, "offset": offset},
            on_response=on_response,
        )
        if selected is None:
            raise ResponseError("No species found. Try a smaller --offset.")
        name, species_url = selected
        report_success(f"Selected {name}", cached)

        stage = "2/3"
        report(f"[{stage}]", "Loading species details...")
        chain_url, cached = get_json(
            species_url,
            lambda data: species_details(data, name),
            on_response=on_response,
        )
        report_success(f"Found evolution-chain URL for {name}", cached)

        stage = "3/3"
        report(f"[{stage}]", "Loading evolution chain...")
        tree, cached = get_json(
            chain_url,
            lambda data: evolution_family(data, name),
            on_response=on_response,
        )
        report_success("Parsed evolution tree", cached)
    except requests.exceptions.Timeout:
        message = "PokéAPI request timed out. Try again later."
    except requests.exceptions.SSLError:
        message = "PokéAPI TLS connection failed."
    except requests.exceptions.ConnectionError as error:
        if isinstance(error.__context__, ReadTimeoutError):
            message = "PokéAPI response body timed out."
        else:
            message = "Could not connect to PokéAPI or finish reading the response."
    except requests.exceptions.HTTPError as error:
        status = error.response.status_code
        message = f"PokéAPI returned HTTP {status}."
        if stage == "1/3" and status == 404:
            message += " Check the service status or try a smaller --offset."
    except (json.JSONDecodeError, UnicodeDecodeError):
        message = "PokéAPI returned invalid JSON."
    except requests.exceptions.ChunkedEncodingError:
        message = "PokéAPI response body was incomplete or malformed."
    except requests.exceptions.ContentDecodingError:
        message = "Could not decode the PokéAPI response body."
    except requests.exceptions.RequestException:
        message = "PokéAPI request failed."
    except ValueError as error:
        message = str(error)
    except RecursionError:
        message = "PokéAPI returned JSON nested too deeply."
    else:
        heading = colour_text("RESULT", LAVENDER, sys.stdout)
        print(f"\n{heading} | Evolution family for {name}")
        print("\n".join(format_evolution(tree)))
        if export_json is not None:
            destination = repr(str(export_json))
            try:
                save_result(export_json, name, tree)
            except OSError as error:
                report(
                    "[ERROR]",
                    f"Could not export JSON to {destination}: {error.strerror}",
                    RED,
                )
                return 1
            report("[ OK ]", f"Saved JSON to {destination}", GREEN)
        return 0

    report(f"[ERROR {stage}]", message, RED)
    return 1


def file_path(value):
    if os.path.basename(value) in {"", ".", ".."}:
        raise argparse.ArgumentTypeError("expected a file path ending in a filename")
    return Path(value)


def print_offline_overview(heading, overview):
    encoding = sys.stdout.encoding
    if encoding and encoding.lower() != "utf-8":
        overview = overview.encode(encoding, "backslashreplace").decode(encoding)
    print(colour_text(heading, LAVENDER, sys.stdout))
    print(overview)


def run_openapi(path, method=None, path_filter=None):
    try:
        overview = inspect_openapi(path, method, path_filter)
    except (OSError, OpenAPIError) as error:
        message = error.strerror if isinstance(error, OSError) else str(error)
        report("[ERROR]", f"Could not inspect {str(path)!a}: {message}", RED)
        return 1
    print_offline_overview("OFFLINE OPENAPI INSPECTION", overview)
    return 0


def run_metadata(kind, path):
    """Print a local metadata report or a sanitized inspection error."""
    try:
        overview = inspect_metadata(kind, path)
    except (OSError, MetadataError) as error:
        message = error.strerror if isinstance(error, OSError) else str(error)
        report("[ERROR]", f"Could not inspect {str(path)!a}: {message}", RED)
        return 1
    print_offline_overview("OFFLINE WEBSITE METADATA INSPECTION", overview)
    return 0


def run_html_export(path, destination, output_format, selector, attribute):
    try:
        message = new_file_destination_error(destination)
        if message is not None:
            raise HTMLReaderError(message)
        soup = load_html(path)
        if soup.contains_replacement_characters:
            report("[WARN]", DECODING_WARNING, YELLOW)
        contents = format_html_export(
            soup, output_format, selector=selector, attribute=attribute
        )
        publish_new_file(destination, contents, mode=0o600)
    except HTMLReaderError as error:
        message = str(error)
    except FileExistsError:
        message = "The destination already exists."
    except OSError as error:
        message = error.strerror or "Could not read the HTML or publish the export."
    except RecursionError:
        message = "HTML or selector matching is nested too deeply."
    except UnicodeError:
        message = "Could not encode the export as UTF-8."
    else:
        report(
            "[ OK ]",
            f"Saved HTML {output_format.upper()} to {str(destination)!a}",
            GREEN,
        )
        return 0

    report(
        "[ERROR]",
        f"Could not export {str(path)!a} to {str(destination)!a}: {message}",
        RED,
    )
    return 1


def run_html(
    path,
    *,
    selector=None,
    attribute=None,
    tables=False,
    output=None,
    output_format=None,
):
    if output is not None:
        return run_html_export(path, output, output_format, selector, attribute)
    heading = "OFFLINE HTML INSPECTION"
    try:
        if selector is not None or tables:
            heading = "OFFLINE HTML EXTRACTION"
            overview = extract_html(path, selector=selector, attribute=attribute)
        else:
            overview = inspect_html(path)
    except (OSError, HTMLReaderError) as error:
        message = error.strerror if isinstance(error, OSError) else str(error)
        report("[ERROR]", f"Could not inspect {str(path)!a}: {message}", RED)
        return 1
    print_offline_overview(heading, overview)
    return 0


def run_json(path, json_path, depth, max_items=None):
    """Inspect one local JSON document without entering a network workflow."""
    try:
        overview = json_report(
            load_json(path),
            json_path,
            depth,
            DEFAULT_MAX_ITEMS if max_items is None else max_items,
        )
    except SnapshotError as error:
        report("[ERROR]", f"FILE: {error}", RED)
        return 1
    print(overview)
    return 0


def run_snapshot_analysis(paths, *, json_path=None, depth=None, max_items=None):
    """Keep legacy reports unless navigation or display limits were requested."""
    snapshots = []
    labels = ("BEFORE", "AFTER") if len(paths) == 2 else ("FILE",)
    for label, path in zip(labels, paths):
        try:
            snapshots.append(load_snapshot(path))
        except SnapshotError as error:
            report("[ERROR]", f"{label}: {error}", RED)
            return 1
    try:
        overview = snapshot_report(
            *snapshots, path=json_path, depth=depth, max_items=max_items
        )
    except SnapshotError as error:
        report("[ERROR]", f"FILE: {error}", RED)
        return 1
    print(overview)
    return 0


def run_json_comparison(paths, *, json_path=None):
    """Compare two local JSON documents without entering a network workflow."""
    values = []
    for label, path in zip(("BEFORE", "AFTER"), paths):
        try:
            values.append(load_json(path))
        except SnapshotError as error:
            report("[ERROR]", f"{label}: {error}", RED)
            return 1
    try:
        overview = json_comparison_report(
            *values, path=() if json_path is None else json_path
        )
    except SnapshotError as error:
        report("[ERROR]", f"FILE: {error}", RED)
        return 1
    print(overview)
    return 0


def request_tls_context(ca_bundle=None):
    ca_bundle = (
        ca_bundle
        or os.environ.get("REQUESTS_CA_BUNDLE")
        or os.environ.get("CURL_CA_BUNDLE")
        or requests.certs.where()
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if os.path.isdir(ca_bundle):
        context.load_verify_locations(capath=ca_bundle)
    else:
        context.load_verify_locations(cafile=ca_bundle)
    return context


def read_request_body(response):
    status = response.status
    if not 200 <= status < 300:
        note = " Redirects are not followed." if 300 <= status < 400 else ""
        raise ResponseError(f"Request returned HTTP {status}.{note}")
    if status == HTTPStatus.PARTIAL_CONTENT:
        raise ResponseError("Response body was incomplete (HTTP 206).")

    return read_bounded_body(response, REQUEST_MAX_BODY_BYTES)


def read_bounded_body(response, max_body_bytes, *, check_declared_size=False):
    encoding = response.getheader("Content-Encoding", "identity").strip().lower()
    if encoding != "identity":
        raise ResponseError("Response used unsupported content encoding.")

    transfer_encoding = response.getheader("Transfer-Encoding")
    content_length = response.getheader("Content-Length")
    expected_size = response.length
    if transfer_encoding is not None:
        if (
            transfer_encoding.strip(" \t").lower() != "chunked"
            or content_length is not None
            or not response.chunked
        ):
            raise ResponseError(
                "Response used unsupported or conflicting transfer framing."
            )
    elif content_length is not None and (
        expected_size is None or not re.fullmatch(r"[0-9]+", content_length.strip())
    ):
        raise ResponseError("Response body had an invalid Content-Length.")

    limit = (
        f"{max_body_bytes // MIB} MiB"
        if max_body_bytes >= MIB
        else f"{max_body_bytes // 1024} KiB"
    )
    if (
        check_declared_size
        and expected_size is not None
        and expected_size > max_body_bytes
    ):
        raise ResponseError(f"Response body exceeds the {limit} limit.")

    # A fixed buffer also bounds reads when transfer framing is malformed.
    buffer = bytearray(max_body_bytes + 1)
    try:
        size = response.readinto(buffer)
    except (HTTPException, ConnectionError):
        raise ResponseError("Response body was incomplete or malformed.") from None
    if size > max_body_bytes:
        raise ResponseError(f"Response body exceeds the {limit} limit.")
    if expected_size is not None and size != expected_size:
        raise ResponseError("Response body was incomplete.")
    return buffer[:size]


def reject_json_constant(value):
    raise ValueError(f"Non-standard JSON numeric constant: {value}.")


def formatted_size(value, limit):
    """Count indented ASCII JSON bytes without rendering, or None if over budget."""
    remaining = limit
    # Keep one iterator per open container, rather than queueing its children.
    stack = [iter(((None, value),))]
    while stack:
        entry = next(stack[-1], None)
        if entry is None:
            stack.pop()
            continue
        key, value = entry
        if isinstance(key, str):
            size = escaped_len(key, remaining)
            if size is None:
                return None
            remaining -= size
        if isinstance(value, (dict, list)):
            depth = len(stack) - 1
            remaining -= 2  # Braces or brackets.
            if value:
                is_object = isinstance(value, dict)
                # Each child has indentation and two separator bytes
                # (comma/newline, or the opening and closing newlines).
                # Object members also have a colon and space.
                remaining -= len(value) * (2 * (depth + 1) + (4 if is_object else 2))
                remaining -= 2 * depth  # Closing indentation.
                stack.append(iter(value.items()) if is_object else enumerate(value))
        elif isinstance(value, str):
            size = escaped_len(value, remaining)
            if size is None:
                return None
            remaining -= size
        elif value is False:
            remaining -= 5
        elif value is True or value is None:
            remaining -= 4
        else:
            remaining -= len(repr(value))  # JSON's finite integer/float spelling.
        if remaining < 0:
            return None
    return limit - remaining


def format_bounded_json(data):
    # Reject before rendering so a single oversized string is never escaped.
    if formatted_size(data, REQUEST_MAX_JSON_BYTES - 1) is None:
        return None
    encoder = json.JSONEncoder(indent=2, ensure_ascii=True, allow_nan=False)
    with StringIO() as output:
        for part in encoder.iterencode(data):
            # ASCII output makes the character count equal the UTF-8 byte count.
            if output.tell() + len(part) + 1 > REQUEST_MAX_JSON_BYTES:
                return None
            output.write(part)
        return output.getvalue()


def format_request_json(body, operation):
    try:
        data = json.loads(body.decode("utf-8"), parse_constant=reject_json_constant)
        if operation in {"postman-echo", "postman-echo-post"} and isinstance(
            data, dict
        ):
            data.pop("headers", None)
        output = format_bounded_json(data)
    except (ValueError, RecursionError):
        raise ResponseError("Response contained invalid or unsupported JSON.") from None
    if output is None:
        raise ResponseError("Formatted JSON exceeds the 512 KiB limit.")
    return data, output


def new_file_destination_error(path):
    try:
        if not path.parent.is_dir():
            return "The parent directory must exist."
        path.lstat()
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return "Could not check the destination."
    return "The destination already exists."


def save_response_snapshot(path, operation, metadata, data):
    snapshot = {
        "schema": SNAPSHOT_SCHEMA,
        "apiweave_version": VERSION,
        "operation": operation,
        "metadata": asdict(metadata),
        "response": data,
    }
    try:
        output = format_bounded_json(snapshot)
        if output is None:
            raise ResponseError("Snapshot exceeds the 512 KiB limit.")
        publish_new_file(path, output + "\n", mode=0o600)
    except ResponseError as error:
        message = str(error)
    except FileExistsError:
        message = "The destination already exists."
    except OSError:
        message = "Check directory permissions and filesystem hard-link support."
    except (ValueError, RecursionError):
        message = "Could not serialize the snapshot."
    else:
        report("[ OK ]", f"Saved response snapshot to {str(path)!a}", GREEN)
        return 0

    report(
        "[ERROR]", f"Could not save response snapshot to {str(path)!a}: {message}", RED
    )
    return 1


def credential_like_name(name):
    return name.lower().replace("-", "").replace("_", "") in CREDENTIAL_NAMES


# Literal credential-bearing request header names outside CREDENTIAL_NAMES.
X_CREDENTIAL_NAMES = {"x-access-token", "x-auth-token", "x-csrf-token"}


def credential_header_name(name):
    """One credential-name policy for both request and response headers."""
    return credential_like_name(name) or name.lower() in X_CREDENTIAL_NAMES


def request_json_object(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise argparse.ArgumentTypeError("--json contains duplicate object keys")
        if credential_like_name(key):
            raise argparse.ArgumentTypeError(
                "--json contains a credential-like object key"
            )
        data[key] = value
    return data


def encode_post_json(text):
    try:
        if len(text.encode("utf-8")) > REQUEST_MAX_POST_BYTES:
            raise argparse.ArgumentTypeError(
                f"--json input exceeds the {REQUEST_MAX_POST_BYTES}-byte limit"
            )
        data = json.loads(
            text,
            object_pairs_hook=request_json_object,
            parse_constant=reject_json_constant,
        )
        if not isinstance(data, dict):
            raise argparse.ArgumentTypeError("--json must contain a JSON object")
        body = json.dumps(
            data, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    except UnicodeError:
        raise argparse.ArgumentTypeError("--json contains invalid Unicode") from None
    except RecursionError:
        raise argparse.ArgumentTypeError("--json is nested too deeply") from None
    except ValueError:
        raise argparse.ArgumentTypeError(
            "--json contains invalid or unsupported JSON"
        ) from None
    if len(body) > REQUEST_MAX_POST_BYTES:
        raise argparse.ArgumentTypeError(
            f"serialized JSON body exceeds the {REQUEST_MAX_POST_BYTES}-byte limit"
        )
    return body


def encode_echo_params(params):
    if len(params) > REQUEST_MAX_PARAMS:
        raise ValueError(f"at most {REQUEST_MAX_PARAMS} --param arguments are allowed")

    pairs = []
    seen = set()
    for index, param in enumerate(params, start=1):
        key, equals, value = param.partition("=")
        if not equals:
            raise ValueError(f"--param #{index} must be KEY=VALUE")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", key):
            raise ValueError(
                f"--param #{index} key must start with an ASCII letter and contain "
                "at most 32 ASCII letters, digits, underscores, or hyphens"
            )
        name = key.lower()
        if name == "demo":
            raise ValueError(f"--param #{index} cannot replace the built-in demo key")
        if name in seen:
            raise ValueError(f"--param #{index} repeats a parameter name")
        if credential_like_name(key):
            raise ValueError(f"--param #{index} uses a credential-like name")
        if any(category(char) in {"Cc", "Cf", "Cs"} for char in value):
            raise ValueError(
                f"--param #{index} value contains a control character "
                "or invalid Unicode"
            )
        seen.add(name)
        pairs.append((key, value))

    _, url = REQUEST_OPERATIONS["postman-echo"]
    default_query = urlsplit(url).query
    query = f"{default_query}&{urlencode(pairs)}"
    if len(query) > REQUEST_MAX_QUERY_BYTES:
        raise ValueError(
            f"encoded query exceeds the {REQUEST_MAX_QUERY_BYTES}-byte limit"
        )
    return query, [key for key, _ in pairs]


def run_request(
    operation, *, query=None, param_names=(), request_body=None, save_response=None
):
    if save_response is not None:
        message = new_file_destination_error(save_response)
        if message is not None:
            report(
                "[ERROR]",
                f"Could not save response snapshot to {str(save_response)!a}: {message}",
                RED,
            )
            return 1

    method, url = REQUEST_OPERATIONS[operation]
    target = urlsplit(url)
    if query is None:
        query = target.query
    path = f"{target.path}?{query}" if query else target.path
    identity = f"{operation} | {method} {url}"
    if param_names:
        identity += f" | params: {', '.join(param_names)}"
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "User-Agent": f"APIWeave/{VERSION}",
    }
    if request_body is not None:
        identity += f" | body: {len(request_body)} B"
        headers["Content-Type"] = "application/json"
    report("[REQUEST]", identity, LAVENDER)
    try:
        context = request_tls_context()
    except (OSError, ValueError):
        report("[ERROR]", "TLS CA bundle is missing or invalid.", RED)
        return 1

    start = time.perf_counter()
    try:
        with closing(
            HTTPSConnection(target.hostname, timeout=REQUEST_TIMEOUT, context=context)
        ) as connection:
            connection.response_class = RequestResponse
            connection.request(method, path, body=request_body, headers=headers)
            with connection.getresponse() as response:
                body = None
                try:
                    body = read_request_body(response)
                finally:
                    metadata = response_metadata(
                        method,
                        response.status,
                        response.getheader("Content-Type", ""),
                        (time.perf_counter() - start) * 1000,
                        len(body) if body is not None else None,
                    )
                    report_inspection(metadata)
        data, output = format_request_json(body, operation)
    except ResponseError as error:
        message = str(error)
    except TimeoutError:
        message = "HTTPS request timed out."
    except ssl.SSLError:
        message = "TLS connection failed."
    except (OSError, HTTPException):
        message = "HTTPS transport failed while connecting or reading the response."
    else:
        print(output)
        if save_response is not None:
            return save_response_snapshot(save_response, operation, metadata, data)
        return 0

    report("[ERROR]", message, RED)
    return 1


def url_request_target(url, params, *, url_option="--url", param_option="--param"):
    if len(url) > MAX_URL_BYTES or not re.fullmatch(r"[!-~]+", url):
        raise ValueError(f"{url_option} must be an ASCII URL of at most 8 KiB")
    try:
        target = urlsplit(url)
        if target.scheme not in {"http", "https"} or "#" in url:
            raise ValueError
        if target.netloc.startswith("["):
            authority = re.fullmatch(
                r"\[([0-9A-Fa-f:.]+)\](?::[0-9]{1,5})?", target.netloc
            )
            if not authority:
                raise ValueError
            IPv6Address(authority[1])
        else:
            authority = re.fullmatch(r"([A-Za-z0-9.-]+)(?::[0-9]{1,5})?", target.netloc)
            if not authority:
                raise ValueError
            name = authority[1].removesuffix(".")
            if re.fullmatch(r"[0-9.]+", name):
                IPv4Address(authority[1])
            elif len(name) > 253 or not all(
                re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                for label in name.split(".")
            ):
                raise ValueError
        if target.port == 0:
            raise ValueError
    except ValueError:
        raise ValueError(
            f"{url_option} requires HTTP or HTTPS, a valid host and port, "
            "and no credentials or fragment"
        ) from None

    path = target.path or "/"
    query = target.query
    if (
        not re.fullmatch(r"[A-Za-z0-9._~!$&'()*+,;=:@%/-]+", path)
        or not re.fullmatch(r"[A-Za-z0-9._~!$&'()*+,;=:@%/?-]*", query)
        or re.search(
            r"%(?![0-9a-f]{2})|%(?:[01][0-9a-f]|7f)", path + "?" + query, re.IGNORECASE
        )
    ):
        raise ValueError(
            f"{url_option} path or query contains invalid characters or escapes"
        )

    if len(params) > MAX_URL_FIELDS or sum(map(len, params)) > MAX_URL_BYTES:
        raise ValueError(f"{param_option} exceeds the count or request-target limit")
    pairs = []
    for index, param in enumerate(params, start=1):
        key, equals, value = param.partition("=")
        if not key or not equals:
            raise ValueError(
                f"{param_option} #{index} must be KEY=VALUE with a nonempty key"
            )
        if any(category(char) in {"Cc", "Cf", "Cs"} for char in key + value):
            raise ValueError(
                f"{param_option} #{index} contains a control or invalid character"
            )
        pairs.append((key, value))
    if pairs:
        query = f"{query}&{urlencode(pairs)}" if query else urlencode(pairs)
    request_target = f"{path}?{query}" if query or "?" in url else path
    if len(request_target) > MAX_URL_BYTES:
        raise ValueError("Encoded request target exceeds the 8 KiB limit")
    return target, request_target


def url_request_headers(scheme, literal, environment, *, literal_option="--header"):
    if len(literal) + len(environment) > MAX_URL_FIELDS:
        raise ValueError("Specify at most 32 custom headers")
    custom = {}
    size = 0
    for inputs, option, separator in (
        (literal, literal_option, ":"),
        (environment, "--header-env", "="),
    ):
        for index, item in enumerate(inputs, start=1):
            label = f"{option} #{index}"
            name, marker, value = item.partition(separator)
            if not marker or not re.fullmatch(HTTP_TOKEN, name):
                raise ValueError(f"{label} requires a valid HTTP header name")
            name = name.lower()
            if name in RESERVED_REQUEST_HEADERS or name.startswith("x-forwarded-"):
                raise ValueError(f"{label} uses a reserved transport header")
            if name in custom:
                raise ValueError(f"{label} repeats a header name")
            if option == "--header-env":
                if scheme != "https":
                    raise ValueError("--header-env requires HTTPS")
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
                    raise ValueError(
                        f"{label} requires a valid environment variable name"
                    )
                value = os.environ.get(value)
                if value is None or not value.strip(" "):
                    raise ValueError(
                        f"{label} environment variable is missing or empty"
                    )
                if value.startswith(" "):
                    raise ValueError(f"{label} value starts with whitespace")
            elif credential_header_name(name):
                raise ValueError(
                    f"{label} uses a credential-like name; use --header-env"
                )

            size += len(name) + len(value) + 4
            if size > MAX_HEADER_BYTES:
                raise ValueError("Custom headers exceed the 16 KiB limit")
            if not re.fullmatch(r"[ -~]*", value):
                raise ValueError(f"{label} value must contain only printable ASCII")
            value = value.strip(" ")
            if name == "content-type" and not CONTENT_TYPE.fullmatch(value):
                raise ValueError(f"{label} requires a valid Content-Type")
            custom[name] = value
    return {
        "accept": "application/json",
        "accept-encoding": "identity",
        "user-agent": f"APIWeave/{VERSION}",
        **custom,
    }


def validate_request_json_body(body, option):
    """Validate serialized request-body bytes with the established limits."""
    if len(body) > REQUEST_MAX_BODY_BYTES:
        raise ValueError(f"{option} body exceeds the 64 KiB limit")
    try:
        check_depth(decode_json(body), subject="Request JSON")
    except SnapshotError as error:
        raise ValueError(f"{option}: {error}") from None
    except RecursionError:
        raise ValueError(f"{option} JSON is nested too deeply") from None
    except ValueError:
        raise ValueError(f"{option} must contain valid UTF-8 JSON") from None
    return body


def url_request_json(inline, filename):
    option = "--json-file" if filename is not None else "--json"
    try:
        if filename is not None:
            body = read_local_bytes(filename, REQUEST_MAX_BODY_BYTES, ResponseError)
        else:
            body = inline.encode("utf-8")
    except (OSError, ValueError):
        raise ValueError(f"{option} must supply readable UTF-8 JSON") from None
    return validate_request_json_body(body, option)


def redacted_header_value(name, value):
    """Redact whole sensitive header values instead of parsing their parts."""
    if credential_header_name(name) or name.lower() in SENSITIVE_RESPONSE_HEADERS:
        return "[REDACTED]"
    return value


def show_url_headers(headers, metadata):
    """Print final-response headers with redaction and terminal-safe escaping.

    Redirects are not followed and informational (1xx) header sections are
    discarded while reading, so these pairs are always the final response's.
    Values pass through safe_text, which escapes control characters such as
    ANSI escapes and line breaks and caps each value's displayed length.
    """
    status = f"{metadata.status} {metadata.reason}".rstrip()
    heading = colour_text("RESPONSE HEADERS", LAVENDER, sys.stdout)
    lines = [f"{heading} | {status} | informational, not conclusive security evidence"]
    # Sorted by name for a stable readable order; repeated fields keep their
    # arrival order because the sort is stable.
    for name, value in sorted(headers, key=lambda pair: pair[0].lower()):
        value = redacted_header_value(name, value)
        lines.append(
            f"  {safe_text(name, 'header name')}: {safe_text(value, 'header value')}"
        )
    # Restricted streams get backslash escapes instead of encode failures,
    # matching the offline report behaviour. A UnicodeEncodeError here would
    # otherwise surface as a misleading HTTP transport diagnostic.
    encoding = sys.stdout.encoding
    if encoding and encoding.lower() != "utf-8":
        lines = [
            line.encode(encoding, "backslashreplace").decode(encoding) for line in lines
        ]
    print("\n".join(lines))


def json_media_type(media_type):
    """Accept the JSON media types that live responses validate as JSON."""
    media_type = media_type or ""
    return media_type == "application/json" or media_type.endswith("+json")


def display_url_body(
    body,
    media_type,
    show_body,
    json_path=None,
    depth=None,
    max_items=None,
    headers_only=False,
):
    """Render the ingested body, optionally a selected JSON subtree.

    Return the validated JSON value of the complete document, or None when
    the body is not a JSON document. A JSON null therefore comes back as None
    only for a nonempty JSON body; callers tell it apart by the body itself.
    Selection happens only after the body passed ingestion and the existing
    parsing safeguards, and never changes how the body was read. With
    headers_only, JSON media types are still validated but nothing renders.
    """
    # Raw rendering below needs text; a missing Content-Type is not an error.
    media_type = media_type or ""
    json_document = json_media_type(media_type)
    if json_path is not None and (not body or not json_document):
        raise ResponseError("JSON navigation requires a JSON response.")
    if not body:
        return None
    if json_document:
        try:
            data = decode_json(body)
            check_depth(data)
        except JsonBudgetError:
            raise ResponseError(
                "Response JSON exceeds the structural complexity budget."
            ) from None
        except (ValueError, RecursionError):
            # A selected pointer must never widen into the whole raw body.
            if (
                json_path is None
                and show_body
                and len(body) <= URL_MAX_RAW_DISPLAY_BYTES
            ):
                print(
                    json.dumps(
                        body.decode("utf-8", errors="replace"), ensure_ascii=True
                    )
                )
            raise ResponseError(
                "Response contained invalid or unsupported JSON."
            ) from None
        if headers_only:
            return data
        if json_path is not None:
            try:
                data = resolve_pointer(data, json_path)
            except SnapshotError:
                raise ResponseError(
                    "JSON Pointer does not resolve in this document."
                ) from None
        if show_body:
            try:
                output = format_bounded_json(data)
            except RecursionError:
                raise ResponseError(
                    "Response JSON is too deeply nested to render."
                ) from None
            if output is None:
                raise ResponseError("Formatted JSON exceeds the 512 KiB limit.")
        else:
            output = bounded_join(
                describe_structure(
                    data,
                    () if json_path is None else json_path,
                    2 if depth is None else depth,
                    max_items=DEFAULT_MAX_ITEMS if max_items is None else max_items,
                ),
                "\n",
                limit=MAX_REPORT_BYTES - 1,
                notice=TRUNCATION_NOTICE,
            )
        print(output)
        return data
    elif show_body:
        if len(body) > URL_MAX_RAW_DISPLAY_BYTES:
            raise ResponseError("Raw body display exceeds the 64 KiB limit.")
        if media_type.startswith("text/"):
            print(json.dumps(body.decode("utf-8", errors="replace"), ensure_ascii=True))
        else:
            print(ascii(body))
    return None


def snapshot_media_type(header_fields):
    """Return the media type of exactly one valid JSON Content-Type field.

    Only snapshot creation uses this; ordinary rendering keeps its established
    first-field behaviour. Repeated fields and values outside the request
    Content-Type grammar leave the media type ambiguous, so they never qualify.
    Quoted parameter values may contain commas; the media type itself may not.
    """
    values = [value for name, value in header_fields if name.lower() == "content-type"]
    if len(values) != 1:
        return None
    value = values[0].strip(" \t")
    if not RESPONSE_CONTENT_TYPE.fullmatch(value):
        return None
    media_type = value.partition(";")[0].strip(" \t").lower()
    if MEDIA_TYPE.fullmatch(media_type) and json_media_type(media_type):
        return media_type
    return None


def save_url_response_snapshot(path, metadata, header_fields, body, data):
    """Save a validated general-purpose GET response, or report why not.

    The body already passed transport, framing and JSON validation. Snapshot
    eligibility is narrower than ordinary ingestion, so it is checked here
    without reading or parsing anything a second time.
    """
    if metadata.status == 206:
        message = "Partial responses (HTTP 206) cannot be saved as snapshots."
    elif not body:
        message = "Only nonempty JSON responses can be saved as snapshots."
    elif snapshot_media_type(header_fields) is None:
        message = (
            "Snapshot creation requires exactly one valid JSON Content-Type field."
        )
    elif len(body) > MAX_SNAPSHOT_RESPONSE_BYTES:
        message = "Decoded response body exceeds the 64 KiB snapshot limit."
    else:
        return save_response_snapshot(path, URL_SNAPSHOT_OPERATION, metadata, data)
    report("[ERROR]", message, RED)
    return 1


def run_url_request(
    target,
    path,
    *,
    method,
    headers,
    body,
    timeout,
    ca_bundle,
    show_body,
    show_headers,
    max_response_bytes,
    json_path=None,
    depth=None,
    max_items=None,
    headers_only=False,
    save_response=None,
):
    if save_response is not None:
        # The destination is checked before any network activity.
        message = new_file_destination_error(save_response)
        if message is not None:
            report(
                "[ERROR]",
                f"Could not save response snapshot to {str(save_response)!a}: {message}",
                RED,
            )
            return 1
        report(
            "[WARN]",
            "Snapshot mode: the complete response JSON, including values, "
            "will be saved and may contain sensitive information.",
            YELLOW,
        )
    if target.scheme == "https":
        try:
            if ca_bundle is not None and not (
                os.path.isfile(ca_bundle) or os.path.isdir(ca_bundle)
            ):
                raise ValueError
            context = request_tls_context(ca_bundle)
        except (OSError, ValueError):
            report("[ERROR]", "TLS CA bundle is missing or invalid.", RED)
            return 1
        connect = partial(HTTPSConnection, context=context)
    else:
        connect = HTTPConnection

    report("[REQUEST]", f"{method} {target.scheme}://{target.netloc}", LAVENDER)
    start = time.perf_counter()
    try:
        with closing(
            connect(target.hostname, target.port, timeout=timeout)
        ) as connection:
            connection.response_class = partial(
                RequestResponse, chunk_metadata_limit=URL_MAX_CHUNK_METADATA_BYTES
            )
            connection.request(method, path, body=body, headers=headers)
            with connection.getresponse() as response:
                status = response.status
                successful = 200 <= status < 300
                # getheaders() returns (name, value) pairs with repeats kept,
                # unlike a plain dict collapse. --headers-only only changes
                # presentation: the body is still read and validated in full.
                # A snapshot request also needs the real header fields.
                final_headers = (
                    response.getheaders()
                    if (show_headers or headers_only or save_response is not None)
                    else None
                )
                response_body = None
                try:
                    if method == "HEAD" or status in (204, 205, 304):
                        response_body = b""
                    else:
                        response_body = read_bounded_body(
                            response, max_response_bytes, check_declared_size=True
                        )
                finally:
                    metadata = response_metadata(
                        method,
                        status,
                        response.getheader("Content-Type", ""),
                        (time.perf_counter() - start) * 1000,
                        len(response_body) if response_body is not None else None,
                    )
                    report_inspection(metadata)
                    if not successful:
                        note = (
                            " Redirects are not followed."
                            if 300 <= status < 400 and status != 304
                            else ""
                        )
                        report("[ERROR]", f"Request returned HTTP {status}.{note}", RED)
        if show_headers or headers_only:
            show_url_headers(final_headers, metadata)
        # display_url_body keeps validating JSON media types even when
        # headers_only suppresses every form of body output.
        data = display_url_body(
            response_body,
            metadata.media_type,
            show_body,
            json_path=json_path,
            depth=depth,
            max_items=max_items,
            headers_only=headers_only,
        )
        if save_response is not None and successful:
            # Ordinary output is already shown; a snapshot failure adds its
            # diagnostic and a failing exit status without withdrawing it.
            return save_url_response_snapshot(
                save_response, metadata, final_headers, response_body, data
            )
    except ResponseError as error:
        message = str(error)
    except TimeoutError:
        message = "HTTP request timed out."
    except ssl.SSLCertVerificationError:
        message = "TLS certificate or hostname verification failed."
    except ssl.SSLError:
        message = "TLS connection failed."
    except (OSError, HTTPException, ValueError):
        message = "HTTP transport failed while connecting or reading the response."
    else:
        return 0 if successful else 1

    report("[ERROR]", message, RED)
    return 1


def validate_shared_request_options(parser, args, mode_option, extra_singles, method):
    """Validate the request options shared by --url and --profile.

    Diagnostics and their order match the established --url behaviour;
    mode_option only names the mode in messages. Returns the display options
    and the selected snapshot destination, all validated before any network
    activity.
    """
    snapshots = args.get("save_response", ())
    if len(snapshots) > 1:
        parser.usage_error("--save-response may be specified only once")
    if (
        args.get("show_body", 0) > 1
        or args.get("show_headers", 0) > 1
        or args.get("headers_only", 0) > 1
        or any(
            len(args.get(name, ())) > 1
            for name in (
                "timeout",
                "max_response_size",
                "ca_bundle",
                "json_path",
                "depth",
                "max_items",
                *extra_singles,
            )
        )
    ):
        parser.usage_error(
            f"Specify {mode_option} and each single-value request option only once"
        )
    headers_only = bool(args.get("headers_only"))
    if headers_only:
        for name in URL_DISPLAY_OPTIONS | {"show_body", "show_headers"}:
            if name in args:
                parser.usage_error(
                    f"--headers-only cannot be combined with --{name.replace('_', '-')}"
                )
    if args.get("show_body"):
        for name in ("depth", "max_items"):
            if name in args:
                parser.usage_error(
                    f"--{name.replace('_', '-')} affects structural rendering only "
                    "and cannot be combined with --show-body"
                )
    if snapshots and method != "GET":
        parser.usage_error(f"--save-response with {mode_option} requires a GET request")
    if snapshots:
        for name in URL_SNAPSHOT_REJECTED_OPTIONS:
            if name in args:
                parser.usage_error(
                    f"--save-response cannot be combined with --{name.replace('_', '-')}"
                )
    timeout = args.get("timeout", (REQUEST_TIMEOUT,))[0]
    if not 0.1 <= timeout <= 60:
        parser.usage_error("--timeout must be between 0.1 and 60 seconds")
    max_response_mib = args.get("max_response_size", (DEFAULT_MAX_RESPONSE_MIB,))[0]
    if not 1 <= max_response_mib <= MAX_RESPONSE_MIB:
        parser.usage_error(
            f"--max-response-size must be between 1 and {MAX_RESPONSE_MIB} MiB"
        )
    json_path, depth, max_items = None, None, None
    if args.get("json_path"):
        try:
            json_path = parse_pointer(args["json_path"][0])
        except SnapshotError as error:
            parser.usage_error(str(error))
    if args.get("depth"):
        depth = args["depth"][0]
        if not 0 <= depth <= 10:
            parser.usage_error("--depth must be between 0 and 10")
    if args.get("max_items"):
        max_items = args["max_items"][0]
        if not 1 <= max_items <= MAX_DISPLAY_ITEMS:
            parser.usage_error(f"--max-items must be between 1 and {MAX_DISPLAY_ITEMS}")
    return (
        headers_only,
        timeout,
        max_response_mib,
        json_path,
        depth,
        max_items,
        snapshots[0] if snapshots else None,
    )


def run_url_mode(parser, args):
    if (
        args.keys()
        - URL_ONLY_OPTIONS
        - URL_DISPLAY_OPTIONS
        - {
            "url",
            "param",
            "json",
            "save_response",
        }
    ):
        parser.usage_error("--url accepts only general-purpose request options")
    method = args.get("method", ("GET",))[0]
    (
        headers_only,
        timeout,
        max_response_mib,
        json_path,
        depth,
        max_items,
        save_response,
    ) = validate_shared_request_options(
        parser, args, "--url", ("url", "method", "json", "json_file"), method
    )
    inline = args.get("json", (None,))[0]
    filename = args.get("json_file", (None,))[0]
    if inline is not None and filename is not None:
        parser.usage_error("--json and --json-file cannot be combined")
    has_body = inline is not None or filename is not None
    if has_body and method not in JSON_BODY_METHODS:
        parser.usage_error("JSON bodies require --method POST, PUT, or PATCH")
    ca_bundle = args.get("ca_bundle", (None,))[0]
    try:
        target, path = url_request_target(args["url"][0], args.get("param", ()))
        if ca_bundle is not None and (
            target.scheme != "https" or not ca_bundle or "\0" in ca_bundle
        ):
            raise ValueError("--ca-bundle requires an HTTPS URL and a valid path")
        headers = url_request_headers(
            target.scheme, args.get("header", ()), args.get("header_env", ())
        )
        body = url_request_json(inline, filename) if has_body else None
    except ValueError as error:
        parser.usage_error(str(error))
    if body is not None:
        headers.setdefault("content-type", "application/json")
    print(render_banner(sys.stderr), end="\n\n", file=sys.stderr)
    return run_url_request(
        target,
        path,
        method=method,
        headers=headers,
        body=body,
        timeout=timeout,
        ca_bundle=ca_bundle,
        show_body=bool(args.get("show_body")),
        show_headers=bool(args.get("show_headers")),
        max_response_bytes=max_response_mib * MIB,
        json_path=json_path,
        depth=depth,
        max_items=max_items,
        headers_only=headers_only,
        save_response=save_response,
    )


def run_profile_mode(parser, args):
    """Execute exactly one request from a local JSON request profile.

    The profile supplies the request fields; execution, reporting and every
    protection come from the existing URL request path.
    """
    if len(args["profile"]) != 1:
        parser.usage_error("--profile may be specified only once")
    conflicts = [
        f"--{name.replace('_', '-')}"
        for name in PROFILE_CONFLICTING_OPTIONS
        if name in args
    ]
    if conflicts:
        parser.usage_error("--profile cannot be combined with " + ", ".join(conflicts))
    if args.keys() - PROFILE_REQUEST_OPTIONS - {"profile"}:
        parser.usage_error("--profile accepts only general-purpose request options")
    try:
        profile = parse_request_profile(
            args["profile"][0],
            url_methods=URL_METHODS,
            json_body_methods=JSON_BODY_METHODS,
        )
    except ProfileError as error:
        parser.usage_error(str(error))
    (
        headers_only,
        timeout,
        max_response_mib,
        json_path,
        depth,
        max_items,
        save_response,
    ) = validate_shared_request_options(parser, args, "--profile", (), profile.method)
    if save_response is not None and profile.headers:
        # Profile-defined headers are custom headers; snapshot eligibility
        # treats them exactly like literal --header input.
        parser.usage_error("--save-response cannot be combined with profile headers")
    ca_bundle = args.get("ca_bundle", (None,))[0]
    body = None
    if profile.json_bytes is not None:
        # The original JSON source bytes of request.json are transmitted:
        # numeric spellings and internal whitespace are preserved, and the
        # established request-body validator bounds and re-validates them.
        try:
            body = validate_request_json_body(profile.json_bytes, "Profile JSON")
        except ValueError as error:
            parser.usage_error(str(error))
    try:
        target, path = url_request_target(
            profile.url,
            [f"{name}={value}" for name, value in profile.params],
            url_option="Profile request url",
            param_option="Profile parameter",
        )
        if ca_bundle is not None and (
            target.scheme != "https" or not ca_bundle or "\0" in ca_bundle
        ):
            raise ValueError("--ca-bundle requires an HTTPS URL and a valid path")
        headers = url_request_headers(
            target.scheme,
            # NAME:VALUE keeps the shared validator's accounting exact; the
            # "NAME: VALUE" spelling would charge the profile an extra space
            # byte that --url input spends on its own separator.
            [f"{name}:{value}" for name, value in profile.headers],
            args.get("header_env", ()),
            literal_option="Profile header",
        )
    except ValueError as error:
        parser.usage_error(str(error))
    if body is not None:
        headers.setdefault("content-type", "application/json")
    print(render_banner(sys.stderr), end="\n\n", file=sys.stderr)
    return run_url_request(
        target,
        path,
        method=profile.method,
        headers=headers,
        body=body,
        timeout=timeout,
        ca_bundle=ca_bundle,
        show_body=bool(args.get("show_body")),
        show_headers=bool(args.get("show_headers")),
        max_response_bytes=max_response_mib * MIB,
        json_path=json_path,
        depth=depth,
        max_items=max_items,
        headers_only=headers_only,
        save_response=save_response,
    )


def main(argv=None):
    metadata_types = ", ".join(METADATA_PARSERS)
    parser = BannerParser(
        description="Inspect local JSON, HTML, website metadata, OpenAPI, or response "
        "snapshots, send an HTTP request, or follow the PokéAPI chain.",
        epilog=(
            "Examples:\n"
            "  apiweave --read-json examples/document.json --json-path /data/0\n"
            "  apiweave --metadata headers examples/headers.txt\n"
            "  apiweave --html examples/page.html --tables\n"
            "  apiweave --openapi examples/openapi.json --openapi-method GET\n"
            "  apiweave --url http://127.0.0.1:8080/items --param page=1\n"
            "  apiweave --profile examples/request-pikachu.json\n"
            "  apiweave --limit 2  # Network-active PokéAPI workflow\n"
            "From the checkout, use python apiweave.py in place of apiweave."
        ),
        formatter_class=HelpFormatter,
        exit_on_error=False,
    )
    if hasattr(parser, "color"):
        parser.color = False
    # Keep the existing --help abbreviations alongside --html and --header.
    parser.add_argument("--h", "--he", action="help", help=argparse.SUPPRESS)
    parser.add_argument(
        "--version",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Show the application version and exit without network access",
    )
    modes = parser.add_argument_group(
        "Modes (choose one)",
        "With no mode selected, run the network-active PokéAPI workflow.",
    ).add_mutually_exclusive_group()
    modes.add_argument(
        "--metadata",
        nargs=2,
        action="append",
        metavar=("TYPE", "FILE"),
        default=argparse.SUPPRESS,
        help=f"Inspect local website metadata: {metadata_types}",
    )
    # --method must not steal existing --metadata prefixes.
    modes.add_argument(
        "--m",
        "--me",
        "--met",
        dest="metadata",
        nargs=2,
        action="append",
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )
    modes.add_argument(
        "--html",
        type=file_path,
        action="append",
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="Inspect a local HTML document without network access",
    )
    modes.add_argument(
        "--openapi",
        type=file_path,
        action="append",
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="Inspect a local OpenAPI 3.x JSON document without network access",
    )
    modes.add_argument(
        "--request",
        choices=REQUEST_OPERATIONS,
        action="append",
        default=argparse.SUPPRESS,
        help="Send one fixed public demo GET or POST and show response metadata",
    )
    modes.add_argument(
        "--url",
        action="append",
        metavar="URL",
        default=argparse.SUPPRESS,
        help="Send one request to an explicitly authorized HTTP or HTTPS endpoint",
    )
    modes.add_argument(
        "--profile",
        type=file_path,
        action="append",
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="Execute exactly one request from a local JSON request profile "
        "(schema apiweave-request-v1); inspect and trust a profile before "
        "running it, because execution initiates network activity",
    )
    modes.add_argument(
        "--read-json",
        action="append",
        type=file_path,
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="Inspect a local JSON value without network access",
    )
    modes.add_argument(
        "--read-response",
        action="append",
        type=file_path,
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="Inspect a saved response snapshot without network access",
    )
    # --read-json must not steal previously unique --read-response prefixes.
    modes.add_argument(
        "--rea",
        "--read",
        "--read-",
        dest="read_response",
        action="append",
        type=file_path,
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )
    modes.add_argument(
        "--compare-responses",
        action="append",
        nargs=2,
        type=file_path,
        metavar=("BEFORE", "AFTER"),
        default=argparse.SUPPRESS,
        help="Compare two saved response snapshots without network access",
    )
    # --compare-json must not steal the existing --compare-responses abbreviations.
    modes.add_argument(
        "--c",
        "--co",
        "--com",
        "--comp",
        "--compa",
        "--compar",
        "--compare",
        "--compare-",
        dest="compare_responses",
        action="append",
        nargs=2,
        type=file_path,
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )
    modes.add_argument(
        "--compare-json",
        action="append",
        nargs=2,
        type=file_path,
        metavar=("BEFORE", "AFTER"),
        default=argparse.SUPPRESS,
        help="Compare two local JSON documents without network access",
    )
    json_group = parser.add_argument_group("JSON navigation and display")
    json_group.add_argument(
        "--json-path",
        action="append",
        metavar="POINTER",
        default=argparse.SUPPRESS,
        help="Select a JSON Pointer, including '' for root (requires --read-json, "
        "--read-response, --compare-json, --url, or --profile)",
    )
    json_group.add_argument(
        "--json-",
        dest="json_path",
        action="append",
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )
    json_group.add_argument(
        "--depth",
        type=int,
        action="append",
        metavar="N",
        default=argparse.SUPPRESS,
        help="Structural display depth, 0-10; selected root is 0 (default: 2; "
        "requires --read-json, --read-response, --url, or --profile)",
    )
    json_group.add_argument(
        "--max-items",
        type=int,
        action="append",
        metavar="N",
        default=argparse.SUPPRESS,
        help=f"Array entries shown per array, 1-{MAX_DISPLAY_ITEMS} "
        f"(default: {DEFAULT_MAX_ITEMS}; requires --url, --profile, "
        "--read-json, or --read-response)",
    )
    html_group = parser.add_argument_group("HTML extraction and export")
    html_group.add_argument(
        "--select",
        action="append",
        metavar="SELECTOR",
        default=argparse.SUPPRESS,
        help="Extract text from CSS matches (requires --html)",
    )
    html_group.add_argument(
        "--attr",
        action="append",
        metavar="ATTRIBUTE",
        default=argparse.SUPPRESS,
        help="Extract one attribute instead of text (requires --select)",
    )
    html_group.add_argument(
        "--tables",
        action="count",
        default=argparse.SUPPRESS,
        help="Extract table rows and cells (requires --html; excludes --select)",
    )
    html_group.add_argument(
        "--t",
        dest="tables",
        action="count",
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )
    html_group.add_argument(
        "--output",
        action="append",
        type=file_path,
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="Save HTML extraction to a new file (requires --format)",
    )
    html_group.add_argument(
        "--format",
        action="append",
        choices=("json", "csv"),
        default=argparse.SUPPRESS,
        help="HTML export format (table CSV contains cell text only)",
    )
    openapi_group = parser.add_argument_group("OpenAPI filters")
    openapi_group.add_argument(
        "--openapi-method",
        action="append",
        metavar="METHOD",
        default=argparse.SUPPRESS,
        help="Show only operations with this method (requires --openapi)",
    )
    openapi_group.add_argument(
        "--openapi-path",
        action="append",
        metavar="PATH",
        default=argparse.SUPPRESS,
        help="Show only operations on this exact path (requires --openapi)",
    )
    request_group = parser.add_argument_group("Demo request options")
    request_group.add_argument(
        "--param",
        "--p",
        action="append",
        metavar="KEY=VALUE",
        default=argparse.SUPPRESS,
        help="Add a query parameter with --url or --request postman-echo (repeatable)",
    )
    request_group.add_argument(
        "--json",
        action="append",
        metavar="VALUE",
        default=argparse.SUPPRESS,
        help="Send JSON with --url; --request postman-echo-post requires one object",
    )
    # --json-path must not steal the existing POST --json abbreviations.
    request_group.add_argument(
        "--j",
        "--js",
        "--jso",
        dest="json",
        action="append",
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )
    request_group.add_argument(
        "--save-response",
        action="append",
        type=file_path,
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="Save a response snapshot to a new JSON file: the JSON response of "
        "a demo --request, or of a --url or --profile GET. With --url or "
        "--profile the response must be 2xx except 206 with exactly one valid "
        "JSON Content-Type field and a nonempty JSON body of at most 64 KiB; "
        "the complete snapshot must fit in 512 KiB and keeps full response "
        "values. It cannot be combined with other methods, --header, "
        "--header-env, --json-path, or --headers-only, nor with a profile "
        "that defines custom headers",
    )
    # Keep the existing --save-response abbreviation now that --select exists.
    request_group.add_argument(
        "--s",
        dest="save_response",
        action="append",
        type=file_path,
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )
    url_group = parser.add_argument_group(
        "General-purpose request options",
        "Requires --url or --profile; --method, --header, and --json-file apply "
        "only to --url. With --url, also accepts the shared --param and --json "
        "options. --save-response saves a snapshot of a --url or headerless "
        "--profile GET whose response is 2xx except 206 with exactly one valid "
        "JSON Content-Type field and a nonempty JSON body of at most 64 KiB; "
        "--show-body, --show-headers, --depth, and --max-items remain usable.",
    )
    url_group.add_argument(
        "--method",
        action="append",
        choices=URL_METHODS,
        default=argparse.SUPPRESS,
        help="HTTP method (default: GET)",
    )
    url_group.add_argument(
        "--header",
        action="append",
        metavar="'NAME: VALUE'",
        default=argparse.SUPPRESS,
        help="Add a nonsecret HTTP header (repeatable)",
    )
    url_group.add_argument(
        "--header-env",
        action="append",
        metavar="NAME=ENV_VAR",
        default=argparse.SUPPRESS,
        help="Read a header value from a named environment variable (HTTPS only; repeatable)",
    )
    url_group.add_argument(
        "--json-file",
        action="append",
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="Send JSON from a regular local file (excludes --json)",
    )
    url_group.add_argument(
        "--timeout",
        action="append",
        type=float,
        metavar="SECONDS",
        default=argparse.SUPPRESS,
        help="Socket-operation timeout, 0.1-60 seconds (default: 10; not a total deadline)",
    )
    url_group.add_argument(
        "--ca-bundle",
        action="append",
        metavar="PATH",
        default=argparse.SUPPRESS,
        help="Use a CA bundle or certificate directory for verified HTTPS",
    )
    url_group.add_argument(
        "--max-response-size",
        action="append",
        type=int,
        metavar="N",
        default=argparse.SUPPRESS,
        help=f"Response body limit in MiB, 1-{MAX_RESPONSE_MIB} (default: {DEFAULT_MAX_RESPONSE_MIB}; once, with --url or --profile)",
    )
    # Keep the established --max-response-size prefixes that --max-items
    # would otherwise make ambiguous.
    url_group.add_argument(
        "--ma",
        "--max",
        "--max-",
        dest="max_response_size",
        action="append",
        type=int,
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )
    url_group.add_argument(
        "--show-body",
        action="count",
        default=argparse.SUPPRESS,
        help="Display the escaped response body, which may contain sensitive data",
    )
    url_group.add_argument(
        "--show-headers",
        action="count",
        default=argparse.SUPPRESS,
        help="Display final-response headers with recognized sensitive "
        "and URI values redacted",
    )
    # Keep the established --show-body abbreviations now that --show-headers
    # would otherwise make them ambiguous prefixes.
    url_group.add_argument(
        "--sh",
        "--sho",
        "--show",
        "--show-",
        dest="show_body",
        action="count",
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )
    url_group.add_argument(
        "--headers-only",
        action="count",
        default=argparse.SUPPRESS,
        help="Display only response metadata and final-response headers, "
        "suppressing body and JSON display (cannot be combined with "
        "--show-body, --show-headers, --json-path, --depth, or --max-items)",
    )
    pokeapi_group = parser.add_argument_group("PokéAPI options")
    pokeapi_group.add_argument(
        "--limit",
        type=int,
        default=argparse.SUPPRESS,
        help="PokéAPI species page size (1-20; default: 1)",
    )
    pokeapi_group.add_argument(
        "--offset",
        type=int,
        default=argparse.SUPPRESS,
        help="PokéAPI zero-based starting position (default: 0)",
    )
    pokeapi_group.add_argument(
        "--export-json",
        type=file_path,
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="Save the PokéAPI result to a new JSON file",
    )
    pokeapi_group.add_argument(
        "--inspect",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Show metadata for each PokéAPI response or cache hit",
    )
    args = vars(parser.parse_args(argv))
    if args.get("version"):
        others = [name for name in args if name != "version"]
        if others:
            parser.usage_error("--version cannot be combined with other options")
        print(f"APIWeave {VERSION}")
        return 0
    if "url" in args:
        return run_url_mode(parser, args)
    if "profile" in args:
        return run_profile_mode(parser, args)
    if URL_ONLY_OPTIONS & args.keys():
        parser.usage_error("General-purpose request options require --url or --profile")
    metadata = args.get("metadata")
    if metadata:
        if len(metadata) != 1 or args.keys() != {"metadata"}:
            parser.usage_error(
                "--metadata must be specified once, without other options"
            )
        kind, filename = metadata[0]
        if kind not in METADATA_PARSERS:
            parser.usage_error(f"--metadata TYPE must be one of: {metadata_types}")
        try:
            if "\0" in filename:
                raise argparse.ArgumentTypeError("expected a file path without NUL")
            metadata_path = file_path(filename)
        except argparse.ArgumentTypeError as error:
            parser.usage_error(str(error))
    html = args.get("html")
    html_options = {"select", "attr", "tables", "output", "format"}
    selector = attribute = None
    output = output_format = None
    tables = args.get("tables", 0)
    if html:
        if len(html) != 1:
            parser.usage_error("--html may be specified only once")
        if args.keys() - html_options - {"html"}:
            parser.usage_error("--html accepts only HTML extraction and export options")
        selectors = args.get("select", ())
        attributes = args.get("attr", ())
        if len(selectors) > 1 or len(attributes) > 1 or tables > 1:
            parser.usage_error("Specify each HTML extraction option only once")
        if attributes and not selectors:
            parser.usage_error("--attr requires --select")
        if selectors and tables:
            parser.usage_error("--select and --tables cannot be combined")
        outputs, formats = args.get("output", ()), args.get("format", ())
        if outputs or formats:
            if len(outputs) != 1 or len(formats) != 1:
                parser.usage_error("Specify --output and --format together, once each")
            if not selectors and not tables:
                parser.usage_error("--output and --format require --select or --tables")
            output, output_format = outputs[0], formats[0]
        if attributes:
            name = attributes[0]
            if (
                not 1 <= len(name) <= 128
                or not name.isprintable()
                or not re.fullmatch(r"""[^\s"'<>/=]+""", name)
            ):
                parser.usage_error(
                    "--attr must be an HTML attribute name (1–128 characters)"
                )
            attribute = name.lower()
        if selectors:
            try:
                selector = compile_selector(selectors[0])
            except HTMLReaderError as error:
                parser.usage_error(str(error))
    elif html_options & args.keys():
        parser.usage_error("HTML extraction and export options require --html")
    openapi = args.get("openapi")
    if openapi is not None and len(openapi) > 1:
        parser.usage_error("--openapi may be specified only once")
    openapi = openapi[0] if openapi else None
    openapi_methods = args.get("openapi_method", ())
    openapi_paths = args.get("openapi_path", ())
    if (openapi_methods or openapi_paths) and openapi is None:
        parser.usage_error("--openapi-method and --openapi-path require --openapi")
    if len(openapi_methods) > 1 or len(openapi_paths) > 1:
        parser.usage_error("Specify each OpenAPI filter only once")
    openapi_method, openapi_path = None, None
    if openapi_methods:
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9!#$&^_.+-]{0,31}", openapi_methods[0]):
            parser.usage_error(
                "--openapi-method must be an ASCII letter followed by at most 31 "
                "ASCII letters, digits, or !#$&^_.+- characters"
            )
        openapi_method = openapi_methods[0]
    if openapi_paths:
        if not openapi_paths[0].startswith("/"):
            parser.usage_error(
                "--openapi-path must be a documented path starting with '/'"
            )
        openapi_path = openapi_paths[0]
    request = args.get("request")
    if request is not None and len(request) != 1:
        parser.usage_error("--request may be specified only once")
    operation = request[0] if request is not None else None
    read_json = args.get("read_json", ())
    read_response = args.get("read_response", ())
    compare_responses = args.get("compare_responses", ())
    compare_json = args.get("compare_json", ())
    if read_json:
        if len(read_json) != 1:
            parser.usage_error("--read-json may be specified only once")
        if args.keys() - {"read_json", "json_path", "depth", "max_items"}:
            parser.usage_error(
                "--read-json accepts only --json-path, --depth, and --max-items"
            )
        if "\0" in str(read_json[0]):
            parser.usage_error("expected a file path without NUL")
    json_paths, depths = args.get("json_path", ()), args.get("depth", ())
    max_items_values = args.get("max_items", ())
    # Pointer selection and display limits have different eligibility contracts.
    if depths and not (read_json or read_response):
        parser.usage_error(
            "--depth requires --read-json, --read-response, --url, or --profile"
        )
    if json_paths and not (read_json or read_response or compare_json):
        parser.usage_error(
            "--json-path requires --read-json, --read-response, --compare-json, --url, or --profile"
        )
    if max_items_values and not (read_json or read_response):
        parser.usage_error(
            "--max-items requires --url, --profile, --read-json, or --read-response"
        )
    if len(json_paths) > 1 or len(depths) > 1 or len(max_items_values) > 1:
        parser.usage_error("Specify each JSON navigation option only once")
    json_path, depth, max_items = None, None, None
    if json_paths:
        try:
            json_path = parse_pointer(json_paths[0])
        except SnapshotError as error:
            parser.usage_error(str(error))
    if depths:
        depth = depths[0]
        if not 0 <= depth <= 10:
            parser.usage_error("--depth must be between 0 and 10")
    if max_items_values:
        max_items = max_items_values[0]
        if not 1 <= max_items <= MAX_DISPLAY_ITEMS:
            parser.usage_error(f"--max-items must be between 1 and {MAX_DISPLAY_ITEMS}")
    if len(read_response) > 1 or len(compare_responses) > 1:
        parser.usage_error("Specify the snapshot analysis option only once")
    if compare_json:
        if len(compare_json) != 1:
            parser.usage_error("--compare-json may be specified only once")
        if args.keys() - {"compare_json", "json_path"}:
            parser.usage_error("--compare-json accepts only --json-path")
        for comparison_path in compare_json[0]:
            if "\0" in str(comparison_path):
                parser.usage_error("expected a file path without NUL")
    if (read_response or compare_responses or compare_json) and {
        "param",
        "json",
        "save_response",
        "limit",
        "offset",
        "export_json",
        "inspect",
    } & args.keys():
        parser.usage_error(
            "Comparison and inspection modes cannot be combined with "
            "request or PokéAPI options"
        )
    snapshots = args.get("save_response", ())
    if len(snapshots) > 1:
        parser.usage_error("--save-response may be specified only once")
    if snapshots and operation is None:
        parser.usage_error("--save-response requires --request, --url, or --profile")
    pokeapi_options = {"limit", "offset", "export_json", "inspect"}
    if (openapi is not None or request is not None) and pokeapi_options & args.keys():
        mode = "--request" if request is not None else "--openapi"
        parser.usage_error(
            f"{mode} cannot be combined with --limit, --offset, --export-json, or --inspect"
        )
    limit = args.get("limit", 1)
    offset = args.get("offset", 0)
    if not 1 <= limit <= 20:
        parser.usage_error("--limit must be between 1 and 20")
    if offset < 0:
        parser.usage_error("--offset must be 0 or greater")
    request_body = None
    if operation == "postman-echo-post":
        if "param" in args:
            parser.usage_error(
                "--request postman-echo-post cannot be combined with --param"
            )
        if len(args.get("json", ())) != 1:
            parser.usage_error(
                "--request postman-echo-post requires exactly one --json argument"
            )
        try:
            request_body = encode_post_json(args["json"][0])
        except argparse.ArgumentTypeError as error:
            parser.usage_error(str(error))
    elif "json" in args:
        parser.usage_error("--json requires --request postman-echo-post")
    query, param_names = None, ()
    if "param" in args:
        if operation != "postman-echo":
            parser.usage_error("--param requires --request postman-echo")
        try:
            query, param_names = encode_echo_params(args["param"])
        except ValueError as error:
            parser.usage_error(str(error))
    print(render_banner(sys.stderr), end="\n\n", file=sys.stderr)
    if metadata:
        return run_metadata(kind, metadata_path)
    if html:
        return run_html(
            html[0],
            selector=selector,
            attribute=attribute,
            tables=bool(tables),
            output=output,
            output_format=output_format,
        )
    if openapi is not None:
        return run_openapi(openapi, openapi_method, openapi_path)
    if read_json:
        return run_json(
            read_json[0],
            () if json_path is None else json_path,
            2 if depth is None else depth,
            max_items,
        )
    if compare_json:
        return run_json_comparison(compare_json[0], json_path=json_path)
    if read_response or compare_responses:
        paths = read_response or compare_responses[0]
        return run_snapshot_analysis(
            paths, json_path=json_path, depth=depth, max_items=max_items
        )
    if operation is not None:
        return run_request(
            operation,
            query=query,
            param_names=param_names,
            request_body=request_body,
            save_response=snapshots[0] if snapshots else None,
        )
    return run_pokeapi(
        limit,
        offset,
        export_json=args.get("export_json"),
        inspect_responses=args.get("inspect", False),
    )


if __name__ == "__main__":
    sys.exit(main())
