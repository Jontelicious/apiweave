"""Inspect local documents, send an HTTP request, or run PokéAPI."""

import argparse
import errno
import hashlib
import json
import os
import re
import ssl
import stat
import sys
import tempfile
import time
from contextlib import ExitStack, closing, suppress
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from http import HTTPStatus
from http.client import (
    BadStatusLine,
    HTTPConnection,
    HTTPException,
    HTTPResponse,
    HTTPSConnection,
    IncompleteRead,
    RemoteDisconnected,
    parse_headers,
)
from io import BufferedReader, StringIO
from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from unicodedata import category
from urllib.parse import parse_qsl, urlencode, urlsplit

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
from openapi_generation import (
    GENERATED_METHODS,
    check_literal_segment,
    construct_operation_path,
    load_generation_spec,
    path_segments,
)
from openapi_reader import (
    MAX_REPORT_BYTES,
    OpenAPIError,
    bounded_join,
    escaped_len,
    inspect_openapi,
    read_local_bytes,
)
from openapi_reader import text as safe_text
from request_profiles import (
    PROFILE_SCHEMA,
    ProfileError,
    decode_request_profile,
    parse_request_profile,
)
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
    plural,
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

VERSION = "1.18.0"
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
    """The API response could not be used by the request mode."""


# CPython's http.client reads status lines, headers, chunk sizes, and trailers
# through this stream's readline().
class RequestResponseStream(BufferedReader):
    reading_body = False
    header_bytes_seen = False
    chunk_metadata_remaining = None

    def makefile(self, _mode):
        return self

    def readline(self, size=-1):
        if not self.reading_body:
            line = super().readline(size)
            # Leave overlong lines intact for http.client's length check.
            if len(line) == size:
                return line
            if not line:
                # A clean zero-byte peer close is a transport failure. It is
                # an initial close only when no response bytes were seen:
                # after headers started, the response is incomplete, which
                # stays a validation failure.
                if self.header_bytes_seen:
                    raise ResponseError("Response headers were incomplete.")
                raise RemoteDisconnected(
                    "Remote end closed connection without response"
                )
            self.header_bytes_seen = True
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


@dataclass(frozen=True)
class HttpRequestResult:
    """Structured outcome of one HTTP request execution.

    metadata is present whenever an HTTP response and its status were
    received, and None only for failures before a response, so a known HTTP
    status survives later transport, timeout, or ingestion failures. The
    successful property derives from metadata alone: 2xx received versus
    not. has_json marks a complete, validated JSON document and data holds
    that document, so an explicit JSON null (has_json=True, data=None) stays
    distinct from absent JSON data (has_json=False). failure_kind is one of
    'tls', 'timeout', 'transport', or 'validation', and failure carries its
    safe diagnostic. Body bytes, response headers, and the parsed document
    carry response payloads and are excluded from the generated repr.
    Presentation and exit-status translation stay with the caller and never
    change this outcome.
    """

    metadata: ResponseMetadata | None = None
    body: bytes | None = field(default=None, repr=False)
    headers: list | None = field(default=None, repr=False)
    has_json: bool = False
    data: object = field(default=None, repr=False)
    failure_kind: str | None = None
    failure: str | None = None

    @property
    def successful(self):
        """True exactly when a 2xx final HTTP status was received."""
        status = self.metadata.status if self.metadata is not None else None
        return status is not None and 200 <= status < 300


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


def report_diagnostic(label, message, colour=BLUE):
    """Write one diagnostic line; return False when the stream itself fails.

    A failed diagnostic write is a presentation problem: it never changes a
    structured HTTP outcome, and callers never report the write failure back
    to the stream that already failed.
    """
    try:
        report(label, message, colour)
    except OSError:
        return False
    return True


class Diagnostics:
    """Invocation-scoped diagnostic sink that stops after a stream failure.

    Every diagnostic of one URL, profile, or workflow invocation goes
    through one instance: once a write fails, later writes are skipped
    instead of retrying the broken stream. HTTP outcomes, classifications,
    and ordering on a healthy stream stay untouched, and the instance dies
    with the invocation, so no stream-failure state survives between
    main() calls.
    """

    def __init__(self):
        self.ok = True

    def write(self, label, message, colour=BLUE):
        if self.ok:
            self.ok = report_diagnostic(label, message, colour)
        return self.ok

    def inspection(self, metadata):
        if self.ok:
            self.ok = report_inspection(metadata)
        return self.ok


def redirect_broken_stdout_to_devnull():
    """Process-owned broken-pipe containment at the executable exit boundary.

    Only the module entry boundary calls this after main() has returned, so
    programmatic main() callers never lose their own output destination.
    The temporary descriptor is closed even when fileno() is unavailable or
    dup2() fails.
    """
    with suppress(OSError, ValueError, AttributeError):
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, sys.stdout.fileno())
        finally:
            os.close(devnull)


def output_failure_message(error):
    """Diagnostic for a failed stdout write; never a structured HTTP outcome.

    Broken-pipe exit-flush containment lives only in the executable entry
    boundary (run_console), never in reusable functions: a programmatic
    main() caller keeps its own output destination.
    """
    return f"Could not write the response output: {error.strerror or 'write failed'}"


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
        return report_diagnostic("[INSPECT]", "cache | no HTTP request sent")
    status = f"{metadata.status} {metadata.reason}".rstrip()
    media_type = metadata.media_type or "content type unavailable"
    size = "body size unavailable"
    if metadata.decoded_bytes is not None:
        size = f"{metadata.decoded_bytes} B decoded"
    return report_diagnostic(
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


def select_species(data, limit):
    results = field(data, "results", list)
    selected = []
    for index, result in enumerate(results[:limit], 1):
        try:
            selected.append((species_name(result), resource_url(result)))
        except ValueError as error:
            if limit == 1:
                raise
            raise ResponseError(f"Species entry {index}: {error}") from None
    return selected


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


ANCHORED_PUBLICATION_SUPPORTED = (
    sys.platform == "linux"
    and all(hasattr(os, name) for name in ("O_DIRECTORY", "O_NOFOLLOW", "geteuid"))
    and {os.open, os.mkdir, os.link, os.unlink, os.stat, os.rmdir} <= os.supports_dir_fd
    and {os.link, os.stat} <= os.supports_follow_symlinks
)
# These Linux filesystems enforce VFS sticky-bit rules and POSIX mode/ACL masks.
PUBLICATION_FILESYSTEMS = {b"ext4", b"btrfs", b"xfs", b"tmpfs"}


class PublicationError(OSError):
    """A publication admission failure safe to display to the user."""


def publication_mount_id(directory_fd):
    try:
        with Path(f"/proc/self/fdinfo/{directory_fd}").open("rb") as info:
            ids = [line for line in info if line.startswith(b"mnt_id:")]
    except OSError:
        ids = []
    if len(ids) == 1 and (
        match := re.fullmatch(rb"mnt_id:[ \t]*([1-9][0-9]*)\n", ids[0])
    ):
        return match[1]
    raise PublicationError(errno.ENOTSUP, "Could not identify the publication mount.")


def require_publication_filesystem(mount_id):
    filesystem = None
    try:
        with Path("/proc/self/mountinfo").open("rb") as mounts:
            for line in mounts:
                entry, _, details = line.removesuffix(b"\n").partition(b" - ")
                fields = entry.split(b" ")
                if fields[0] != mount_id:
                    continue
                mount = details.split(b" ")
                if (
                    filesystem is not None
                    or not line.endswith(b"\n")
                    or len(fields) < 6
                    or not all(fields)
                    or not fields[1].isdigit()
                    or not re.fullmatch(rb"[0-9]+:[0-9]+", fields[2])
                    or not (fields[3].startswith(b"/") and fields[4].startswith(b"/"))
                    or len(mount) != 3
                    or not all(mount)
                    or fields[5].partition(b",")[0] not in (b"ro", b"rw")
                    or mount[2].partition(b",")[0] not in (b"ro", b"rw")
                ):
                    filesystem = None
                    break
                filesystem = mount[0]
    except OSError:
        filesystem = None
    if filesystem is None:
        raise PublicationError(
            errno.ENOTSUP, "Could not identify the publication filesystem."
        )
    if filesystem not in PUBLICATION_FILESYSTEMS:
        raise PublicationError(
            errno.ENOTSUP,
            "Publication requires a local Linux ext4, Btrfs, XFS or tmpfs filesystem.",
        )


def publish_new_file(path, text, *, mode=0o666, reporter=None):
    if not ANCHORED_PUBLICATION_SUPPORTED:
        raise PublicationError(
            errno.ENOTSUP, "Publication requires Linux directory-descriptor operations."
        )

    with ExitStack() as descriptors:
        parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        descriptors.callback(os.close, parent_fd)
        mount_id = publication_mount_id(parent_fd)
        require_publication_filesystem(mount_id)
        parent = os.fstat(parent_fd)
        owner = os.geteuid()
        # Cleanup by name requires other users to be unable to replace our directory.
        if parent.st_uid not in (owner, 0) or (
            parent.st_mode & 0o022 and not parent.st_mode & stat.S_ISVTX
        ):
            raise PublicationError(
                errno.EACCES,
                "The publication directory must be owned by this user or root "
                "and must be sticky if group- or world-writable.",
            )

        staging = ".apiweave-" + os.urandom(16).hex()
        temporary = "result.json"
        stage_info = None
        created = False
        try:
            os.mkdir(staging, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            raise OSError(
                errno.EAGAIN, "Could not reserve a staging directory."
            ) from None
        try:
            stage_fd = os.open(
                staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
            )
            descriptors.callback(os.close, stage_fd)
            # The held destination mount's admission also applies to staging.
            if publication_mount_id(stage_fd) != mount_id:
                raise PublicationError(
                    errno.ENOTSUP, "The staging directory is on a different mount."
                )
            info = os.fstat(stage_fd)
            if info.st_uid != owner or info.st_mode & 0o077:
                raise PublicationError(
                    errno.EACCES, "The staging directory is not private."
                )
            stage_info = info

            def open_staged(filename, flags):
                nonlocal created
                fd = os.open(filename, flags, mode, dir_fd=stage_fd)
                created = True
                return fd

            with open(
                temporary, "x", encoding="utf-8", newline="\n", opener=open_staged
            ) as file:
                file.write(text)
            # Linking through the held descriptors publishes the complete file or fails.
            os.link(
                temporary,
                path.name,
                src_dir_fd=stage_fd,
                dst_dir_fd=parent_fd,
                follow_symlinks=False,
            )
        finally:
            try:
                if created:
                    os.unlink(temporary, dir_fd=stage_fd)
                if stage_info is None or not os.path.samestat(
                    stage_info,
                    os.stat(staging, dir_fd=parent_fd, follow_symlinks=False),
                ):
                    raise OSError("Staging directory could not be verified.")
                os.rmdir(staging, dir_fd=parent_fd)
            except OSError as error:
                reason = "cleanup failed"
                if error.errno is not None:
                    reason = os.strerror(error.errno)
                (reporter or report)(
                    "[WARN]",
                    f"Could not clean up temporary files in {str(path.parent / staging)!a}: {reason}",
                    YELLOW,
                )


def save_result(path, species, tree):
    result = {"species": species, "evolution": tree}
    publish_new_file(path, json.dumps(result, indent=2) + "\n")


def run_pokeapi(limit, offset, *, export_json=None, inspect_responses=False):
    on_response = report_inspection if inspect_responses else None
    report("[INFO]", f"PokéAPI species evolution | limit={limit} offset={offset}")
    stage = "1/3"
    species_context = ""
    try:
        report(f"[{stage}]", "Loading species list...")
        selected, cached = get_json(
            SPECIES_LIST_URL,
            lambda data: select_species(data, limit),
            params={"limit": limit, "offset": offset},
            on_response=on_response,
        )
        if not selected:
            raise ResponseError("No species found. Try a smaller --offset.")
        count = len(selected)
        selection = selected[0][0] if count == 1 else f"{count} species"
        report_success(f"Selected {selection}", cached)

        for index, (name, species_url) in enumerate(selected, 1):
            if count > 1:
                report(f"[SPECIES {index}/{count}]", name)
                species_context = f"{name}: "

            stage = "2/3"
            report(f"[{stage}]", "Loading species details...")
            chain_url, cached = get_json(
                species_url,
                lambda data, selected_name=name: species_details(data, selected_name),
                on_response=on_response,
            )
            report_success(f"Found evolution-chain URL for {name}", cached)

            stage = "3/3"
            report(f"[{stage}]", "Loading evolution chain...")
            tree, cached = get_json(
                chain_url,
                lambda data, selected_name=name: evolution_family(data, selected_name),
                on_response=on_response,
            )
            report_success("Parsed evolution tree", cached)
            heading = colour_text("RESULT", LAVENDER, sys.stdout)
            try:
                print(f"\n{heading} | Evolution family for {name}")
                print("\n".join(format_evolution(tree)))
            except OSError as error:
                report_diagnostic("[ERROR]", output_failure_message(error), RED)
                return 1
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

    report(f"[ERROR {stage}]", f"{species_context}{message}", RED)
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


def generation_parameters(inputs, option):
    values = {}
    for index, entry in enumerate(inputs, start=1):
        name, equals, value = entry.partition("=")
        if not name or not equals:
            raise ValueError(
                f"{option} #{index} must be NAME=VALUE with a nonempty name."
            )
        if name in values:
            raise ValueError(f"{option} #{index} repeats a parameter name.")
        if credential_header_name(name):
            raise ValueError(f"{option} #{index} uses a credential-like name.")
        values[name] = value
    return values


def run_openapi_generation(parser, args):
    singletons = (
        "openapi",
        "openapi_method",
        "openapi_path",
        "base_url",
        "generate_profile",
    )
    if any(len(args.get(option, ())) != 1 for option in singletons):
        parser.usage_error(
            "Profile generation requires exactly one --openapi, --openapi-method, "
            "--openapi-path, --base-url, and --generate-profile"
        )
    if args.keys() - set(singletons) - {"path_param", "param"}:
        parser.usage_error(
            "Profile generation accepts only OpenAPI selection and parameter options"
        )

    spec, method, documented_path, base_url, destination = (
        args[option][0] for option in singletons
    )
    if not method.isascii() or method.upper() not in GENERATED_METHODS:
        parser.usage_error("Profile generation requires --openapi-method GET or HEAD")
    method = method.upper()
    try:
        if "?" in base_url:
            raise ValueError("--base-url must not contain a query string.")
        target, _ = url_request_target(base_url, (), url_option="--base-url")
        for segment in path_segments(target.path or "/"):
            check_literal_segment(segment)
        path_values = generation_parameters(args.get("path_param", ()), "--path-param")
        query_values = generation_parameters(args.get("param", ()), "--param")
    except ValueError as error:
        parser.usage_error(str(error))

    diagnostics = Diagnostics()
    try:
        document = load_generation_spec(spec)
        base = base_url.rstrip("/")
        path = construct_operation_path(
            document,
            method,
            documented_path,
            path_values,
            query_values,
            limit=MAX_URL_BYTES - len(base),
        )
        request = {
            "method": method,
            "url": base + path,
            "params": list(query_values.items()),
        }
        output = (
            json.dumps({"schema": PROFILE_SCHEMA, "request": request}, indent=2) + "\n"
        )
        profile = decode_request_profile(
            output.encode("ascii"),
            url_methods=URL_METHODS,
            json_body_methods=JSON_BODY_METHODS,
        )
        url_request_target(
            profile.url,
            [f"{name}={value}" for name, value in profile.params],
            url_option="Profile request url",
            param_option="Profile parameter",
        )
        message = new_file_destination_error(destination)
        if message is not None:
            raise ValueError(message)
        publish_new_file(destination, output, mode=0o600, reporter=diagnostics.write)
    except ValueError as error:
        message = str(error)
    except FileExistsError:
        message = "The destination already exists."
    except PublicationError as error:
        message = error.strerror
    except OSError:
        message = "Check directory permissions and filesystem hard-link support."
    else:
        return (
            0
            if diagnostics.write(
                "[ OK ]",
                "Created a local request profile. No requests were sent.",
                GREEN,
            )
            else 1
        )
    diagnostics.write(
        "[ERROR]", f"Could not generate the request profile: {message}", RED
    )
    return 1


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
    except (HTTPException, ConnectionError) as error:
        # The cause stays chained so callers can tell an actual connection
        # failure (a reset) from malformed or incomplete framing
        # (IncompleteRead) when classifying the outcome.
        raise ResponseError("Response body was incomplete or malformed.") from error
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


def save_response_snapshot(path, operation, metadata, data, reporter=None):
    """Save a response snapshot, or report why not.

    reporter defaults to a standalone diagnostic write for the manual
    demonstration path; the invocation-scoped URL request path passes its
    own Diagnostics sink so a failed diagnostic stream is never retried.
    """
    reporter = reporter or report_diagnostic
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
        publish_new_file(path, output + "\n", mode=0o600, reporter=reporter)
    except ResponseError as error:
        message = str(error)
    except FileExistsError:
        message = "The destination already exists."
    except PublicationError as error:
        message = error.strerror
    except OSError:
        message = "Check directory permissions and filesystem hard-link support."
    except (ValueError, RecursionError):
        message = "Could not serialize the snapshot."
    else:
        if not reporter("[ OK ]", f"Saved response snapshot to {str(path)!a}", GREEN):
            # The snapshot exists, but its diagnostic could not be shown:
            # surface the failed output with a controlled nonzero status.
            return 1
        return 0

    reporter(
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
    request_target = f"{path}?{query}" if "?" in url else path
    return target, append_request_query(request_target, pairs)


def append_request_query(request_target, pairs):
    """Append validated pairs to a request target, preserving its path and query."""
    if pairs:
        path, _, query = request_target.partition("?")
        encoded = urlencode(pairs)
        request_target = f"{path}?{query}&{encoded}" if query else f"{path}?{encoded}"
    if len(request_target) > MAX_URL_BYTES:
        raise ValueError("Encoded request target exceeds the 8 KiB limit")
    return request_target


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


# Sentinel for display_url_body: no validated document was supplied, so a
# JSON body cannot be rendered. Ingestion always supplies the document,
# which may legitimately be None for an explicit JSON null.
NOT_INGESTED = object()


def display_url_body(
    body,
    media_type,
    show_body,
    json_path=None,
    depth=None,
    max_items=None,
    headers_only=False,
    *,
    document=NOT_INGESTED,
):
    """Render an ingested response body, optionally a selected JSON subtree.

    Pure presentation: the complete JSON document must already be validated
    by response ingestion and is passed as document, which is None for an
    explicit JSON null. A JSON Pointer selects only the subtree that renders
    and never changes what was ingested. With headers_only, JSON media types
    were still validated but nothing renders. Non-JSON bodies render raw,
    bounded, only when the whole body was requested.
    """
    # Raw rendering below needs text; a missing Content-Type is not an error.
    media_type = media_type or ""
    json_document = json_media_type(media_type)
    if json_path is not None and (not body or not json_document):
        raise ResponseError("JSON navigation requires a JSON response.")
    if not body:
        return
    if json_document:
        if document is NOT_INGESTED:
            raise ResponseError("The response JSON was not ingested.")
        if headers_only:
            return
        selected = document
        if json_path is not None:
            try:
                selected = resolve_pointer(document, json_path)
            except SnapshotError:
                raise ResponseError(
                    "JSON Pointer does not resolve in this document."
                ) from None
        if show_body:
            try:
                output = format_bounded_json(selected)
            except RecursionError:
                raise ResponseError(
                    "Response JSON is too deeply nested to render."
                ) from None
            if output is None:
                raise ResponseError("Formatted JSON exceeds the 512 KiB limit.")
        else:
            output = bounded_join(
                describe_structure(
                    selected,
                    () if json_path is None else json_path,
                    2 if depth is None else depth,
                    max_items=DEFAULT_MAX_ITEMS if max_items is None else max_items,
                ),
                "\n",
                limit=MAX_REPORT_BYTES - 1,
                notice=TRUNCATION_NOTICE,
            )
        print(output)
        return
    elif show_body:
        if len(body) > URL_MAX_RAW_DISPLAY_BYTES:
            raise ResponseError("Raw body display exceeds the 64 KiB limit.")
        if media_type.startswith("text/"):
            print(json.dumps(body.decode("utf-8", errors="replace"), ensure_ascii=True))
        else:
            print(ascii(body))
    return


def ingest_response_body(result):
    """Decode and structurally validate a received response body once.

    The single strict-JSON parse happens here, through the established
    decoder and structural budgets. Ingestion ends with the complete
    validated document retained on the result: an explicit JSON null keeps
    has_json=True with data=None, and a nonempty body outside a JSON media
    type stays absent JSON. Pointer selection, rendering, and stdout writes
    are presentation and stay with the caller, so a failed consumer
    operation can never erase an already validated document.
    """
    if result.failure is not None or result.metadata is None:
        return result
    if not result.body or not json_media_type(result.metadata.media_type):
        return result
    try:
        document = decode_json(result.body)
        check_depth(document)
    except JsonBudgetError:
        return replace(
            result,
            has_json=False,
            failure_kind="validation",
            failure="Response JSON exceeds the structural complexity budget.",
        )
    except (ValueError, RecursionError):
        return replace(
            result,
            has_json=False,
            failure_kind="validation",
            failure="Response contained invalid or unsupported JSON.",
        )
    return replace(result, has_json=True, data=document)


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


def save_url_response_snapshot(
    path, metadata, header_fields, body, data, reporter=None
):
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
        return save_response_snapshot(
            path, URL_SNAPSHOT_OPERATION, metadata, data, reporter
        )
    (reporter or report_diagnostic)("[ERROR]", message, RED)
    return 1


def http_status_note(status):
    """One diagnostic for non-2xx final statuses, shared by the request modes."""
    note = (
        " Redirects are not followed." if 300 <= status < 400 and status != 304 else ""
    )
    return f"Request returned HTTP {status}.{note}"


def execute_http_request(
    target,
    path,
    *,
    method,
    headers,
    body,
    timeout,
    ca_bundle,
    max_response_bytes,
    collect_headers=False,
):
    """Run one HTTP request and return its structured HttpRequestResult.

    Shared execution core of direct URL requests, request profiles, and
    workflow steps: one connection and one bounded body read, independent
    of terminal streams. The response is decoded and validated exactly
    once afterwards by ingest_response_body in the caller, and
    display_url_body in the caller owns all presentation, selection, and
    snapshots. Response bytes stay bounded by max_response_bytes, and
    final header fields are retained only when collect_headers is set.
    """
    if target.scheme == "https":
        try:
            if ca_bundle is not None and not (
                os.path.isfile(ca_bundle) or os.path.isdir(ca_bundle)
            ):
                raise ValueError
            context = request_tls_context(ca_bundle)
        except (OSError, ValueError):
            return HttpRequestResult(
                failure_kind="tls", failure="TLS CA bundle is missing or invalid."
            )
        connect = partial(HTTPSConnection, context=context)
    else:
        connect = HTTPConnection

    start = time.perf_counter()
    metadata = None
    final_headers = None
    response_body = None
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
                # getheaders() returns (name, value) pairs with repeats kept,
                # unlike a plain dict collapse. --headers-only only changes
                # presentation: the body is still read and validated in full.
                # A snapshot request also needs the real header fields.
                if collect_headers:
                    final_headers = response.getheaders()
                try:
                    if method == "HEAD" or status in (204, 205, 304):
                        response_body = b""
                    else:
                        response_body = read_bounded_body(
                            response, max_response_bytes, check_declared_size=True
                        )
                finally:
                    # Metadata is kept even when reading the body fails,
                    # because the response and its status were received.
                    metadata = response_metadata(
                        method,
                        status,
                        response.getheader("Content-Type", ""),
                        (time.perf_counter() - start) * 1000,
                        len(response_body) if response_body is not None else None,
                    )
    except ResponseError as error:
        # A connection failure while reading the body is a transport
        # failure, even though read_bounded_body reports the incomplete
        # body; malformed or incomplete framing stays a validation failure.
        cause = error.__cause__ or error.__context__
        if isinstance(cause, ConnectionError):
            failure_kind = "transport"
            failure = "HTTP transport failed while connecting or reading the response."
        else:
            failure_kind, failure = "validation", str(error)
    except TimeoutError:
        failure_kind, failure = "timeout", "HTTP request timed out."
    except ssl.SSLCertVerificationError:
        failure_kind = "tls"
        failure = "TLS certificate or hostname verification failed."
    except ssl.SSLError:
        failure_kind, failure = "tls", "TLS connection failed."
    except ConnectionError:
        # An actual peer disconnect or connection reset stays a transport
        # failure, including http.client's RemoteDisconnected.
        failure_kind = "transport"
        failure = "HTTP transport failed while connecting or reading the response."
    except HTTPException as error:
        # Parser-rejected response syntax or framing (LineTooLong,
        # BadStatusLine, UnknownProtocol, InvalidHeader) is a validation
        # failure. An empty status line means the peer closed the
        # connection before a response, which stays a transport failure.
        # The safe diagnostic never echoes raw header content.
        if isinstance(error, BadStatusLine) and not error.line:
            failure_kind = "transport"
            failure = "HTTP transport failed while connecting or reading the response."
        else:
            failure_kind, failure = "validation", "Response headers were unparsable."
    except (OSError, ValueError):
        failure_kind = "transport"
        failure = "HTTP transport failed while connecting or reading the response."
    else:
        return HttpRequestResult(
            metadata=metadata,
            body=response_body,
            headers=final_headers,
        )
    return HttpRequestResult(
        metadata=metadata, failure_kind=failure_kind, failure=failure
    )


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
    diag = Diagnostics()
    try:
        print(render_banner(sys.stderr), end="\n\n", file=sys.stderr)
    except OSError:
        # The output stream failed before any network activity: abort
        # cleanly and never write diagnostics back to the failed stream.
        return 1
    if save_response is not None:
        # The destination is checked before any network activity.
        message = new_file_destination_error(save_response)
        if message is not None:
            diag.write(
                "[ERROR]",
                f"Could not save response snapshot to {str(save_response)!a}: {message}",
                RED,
            )
            return 1
        if not diag.write(
            "[WARN]",
            "Snapshot mode: the complete response JSON, including values, "
            "will be saved and may contain sensitive information.",
            YELLOW,
        ):
            return 1
    if not diag.write(
        "[REQUEST]", f"{method} {target.scheme}://{target.netloc}", LAVENDER
    ):
        # The request announcement failed: abort before sending anything.
        return 1
    result = execute_http_request(
        target,
        path,
        method=method,
        headers=headers,
        body=body,
        timeout=timeout,
        ca_bundle=ca_bundle,
        max_response_bytes=max_response_bytes,
        # Header fields are retained only when a caller actually uses them.
        collect_headers=bool(show_headers or headers_only or save_response is not None),
    )
    # Diagnostics stay presentation-only: a failed write after execution
    # keeps the structured result but fails the CLI status at the end.
    if result.metadata is not None:
        diag.inspection(result.metadata)
        if not result.successful:
            # A non-2xx status is reported even when reading the body later
            # failed, matching the established baseline ordering.
            diag.write("[ERROR]", http_status_note(result.metadata.status), RED)
    diagnostics_ok = diag.ok
    if result.failure is not None:
        diag.write("[ERROR]", result.failure, RED)
        return 1
    # Ingestion is separate from presentation: the result now carries the
    # complete validated document (or a validation failure), independently
    # of any JSON Pointer selection below.
    result = ingest_response_body(result)
    try:
        if show_headers or headers_only:
            show_url_headers(result.headers, result.metadata)
        if result.failure is not None:
            # Established bounded raw-body fallback: a failed JSON ingestion
            # is shown raw only when the whole body was requested and no
            # JSON Pointer was selected.
            if (
                show_body
                and json_path is None
                and result.body
                and len(result.body) <= URL_MAX_RAW_DISPLAY_BYTES
            ):
                print(
                    json.dumps(
                        result.body.decode("utf-8", errors="replace"),
                        ensure_ascii=True,
                    )
                )
            diag.write("[ERROR]", result.failure, RED)
            return 1
        display_url_body(
            result.body,
            result.metadata.media_type,
            show_body,
            json_path=json_path,
            depth=depth,
            max_items=max_items,
            headers_only=headers_only,
            document=result.data if result.has_json else NOT_INGESTED,
        )
    except ResponseError as error:
        diag.write("[ERROR]", str(error), RED)
        return 1
    except OSError as error:
        # Output-write failures are presentation failures; they are never
        # classified as HTTP transport or response-validation outcomes, and
        # a stderr failure is never reported as a stdout failure.
        diag.write("[ERROR]", output_failure_message(error), RED)
        return 1
    if save_response is not None and result.successful:
        # Ordinary output is already shown; a snapshot failure adds its
        # diagnostic and a failing exit status without withdrawing it.
        saved = save_url_response_snapshot(
            save_response,
            result.metadata,
            result.headers,
            result.body,
            result.data,
            reporter=diag.write,
        )
        return saved if saved else (0 if diagnostics_ok else 1)
    return 0 if result.successful and diagnostics_ok else 1


def request_limits(parser, args):
    """Validate the socket timeout and response body limit."""
    timeout = args.get("timeout", (REQUEST_TIMEOUT,))[0]
    if not 0.1 <= timeout <= 60:
        parser.usage_error("--timeout must be between 0.1 and 60 seconds")
    max_response_mib = args.get("max_response_size", (DEFAULT_MAX_RESPONSE_MIB,))[0]
    if not 1 <= max_response_mib <= MAX_RESPONSE_MIB:
        parser.usage_error(
            f"--max-response-size must be between 1 and {MAX_RESPONSE_MIB} MiB"
        )
    return timeout, max_response_mib


def request_display_limits(parser, args):
    """Validate depth and item limits after checking for repeated options."""
    depth = args.get("depth", (None,))[0]
    if depth is not None and not 0 <= depth <= 10:
        parser.usage_error("--depth must be between 0 and 10")
    max_items = args.get("max_items", (None,))[0]
    if max_items is not None and not 1 <= max_items <= MAX_DISPLAY_ITEMS:
        parser.usage_error(f"--max-items must be between 1 and {MAX_DISPLAY_ITEMS}")
    return depth, max_items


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
    timeout, max_response_mib = request_limits(parser, args)
    json_path = None
    if args.get("json_path"):
        try:
            json_path = parse_pointer(args["json_path"][0])
        except SnapshotError as error:
            parser.usage_error(str(error))
    depth, max_items = request_display_limits(parser, args)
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


WORKFLOW_SCHEMA = "apiweave-workflow-v1"
WORKFLOW_SCHEMA_V2 = "apiweave-workflow-v2"
# The whole workflow document is bounded separately from each profile.
WORKFLOW_MAX_BYTES = 128 * 1024
WORKFLOW_MAX_STEPS = 8
WORKFLOW_MAX_BINDINGS = 8
MAX_BOUND_VALUE_BYTES = 1024
WORKFLOW_FIELDS = {"schema", "steps"}
WORKFLOW_STEP_FIELDS = {"id", "profile"}
# Terminal-safe step identifiers, printed verbatim in reports: ASCII letters,
# digits, dots, hyphens, and underscores, starting with a letter or digit.
WORKFLOW_STEP_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class WorkflowError(ValueError):
    """A workflow definition or response binding is invalid."""


@dataclass(frozen=True)
class WorkflowQueryBinding:
    """A static query name and pointer into one earlier step's JSON."""

    name: str
    step: str
    pointer: tuple[str, ...]


@dataclass(frozen=True)
class WorkflowStep:
    """A validated static request and any query bindings to resolve at runtime."""

    id: str
    method: str
    target: object
    request_path: str
    headers: dict
    query_from: tuple[WorkflowQueryBinding, ...] = ()


def workflow_origin(target):
    """Return the canonical origin: scheme, host, and effective port.

    IPv6 literals compare by address value, so equivalent textual spellings
    such as '2001:db8::1' and '2001:db8:0:0:0:0:0:1' share one origin. No
    DNS resolution happens: differently spelled names stay different origins.
    """
    host = target.hostname
    if ":" in host:
        host = str(IPv6Address(host))
    return (
        target.scheme,
        host,
        target.port or (443 if target.scheme == "https" else 80),
    )


def valid_bound_query_name(name):
    return (
        isinstance(name, str)
        and bool(name)
        and "=" not in name
        and not any(category(char) in {"Cc", "Cf", "Cs"} for char in name)
    )


def parse_workflow_bindings(query_from, earlier_steps):
    """Check all binding definitions without using any response data."""
    if not isinstance(query_from, list) or len(query_from) > WORKFLOW_MAX_BINDINGS:
        raise WorkflowError(
            f"query_from must be an array of up to {WORKFLOW_MAX_BINDINGS} bindings."
        )

    bindings = []
    seen = set()
    for index, binding in enumerate(query_from, start=1):
        label = f"query_from binding #{index}"
        if not isinstance(binding, dict) or set(binding) != {"name", "step", "pointer"}:
            raise WorkflowError(
                f"{label} must contain exactly name, step, and pointer."
            )
        name, source, pointer = binding["name"], binding["step"], binding["pointer"]
        if not valid_bound_query_name(name):
            raise WorkflowError(
                f"{label} requires a valid nonempty query parameter name."
            )
        if credential_header_name(name):
            raise WorkflowError(f"{label} uses a credential-like query parameter name.")
        if name in seen:
            raise WorkflowError(f"{label} repeats a binding name.")
        if not isinstance(source, str) or source not in earlier_steps:
            raise WorkflowError(f"{label} must reference an earlier step.")
        if earlier_steps[source].method == "HEAD":
            raise WorkflowError(f"{label} cannot use a HEAD step as its source.")
        if not isinstance(pointer, str) or any(
            category(char) == "Cs" for char in pointer
        ):
            raise WorkflowError(
                f"{label} requires a valid Unicode JSON Pointer string."
            )
        try:
            path = parse_pointer(pointer)
        except SnapshotError as error:
            raise WorkflowError(f"{label}: {error}") from None
        bindings.append(WorkflowQueryBinding(name, source, path))
        seen.add(name)
    return tuple(bindings)


def prepare_workflow_step(step, index, directory, earlier_steps):
    """Prepare one already id-validated step for the request core.

    Reuses the existing request-profile parser restricted to GET and HEAD,
    and the shared URL and header validators, so every protection of the
    established request modes applies unchanged.
    """
    identifier = step["id"]
    reference = step["profile"]
    if not isinstance(reference, str) or not reference or "\0" in reference:
        raise WorkflowError(f"Workflow step #{index} requires a profile file path.")
    # Explicit relative paths resolve against the workflow file's directory,
    # never against the current working directory.
    profile_path = directory / reference
    try:
        profile = parse_request_profile(
            profile_path,
            url_methods=("GET", "HEAD"),
            json_body_methods=(),
        )
    except ProfileError as error:
        raise WorkflowError(f"Workflow step '{identifier}': {error}") from None
    try:
        target, request_path = url_request_target(
            profile.url,
            [f"{name}={value}" for name, value in profile.params],
            url_option=f"Workflow step '{identifier}' url",
            param_option=f"Workflow step '{identifier}' parameter",
        )
        headers = url_request_headers(
            target.scheme,
            [f"{name}:{value}" for name, value in profile.headers],
            (),
            literal_option=f"Workflow step '{identifier}' header",
        )
        bindings = parse_workflow_bindings(step.get("query_from", []), earlier_steps)
        if len(profile.params) + len(bindings) > MAX_URL_FIELDS:
            raise WorkflowError(
                f"Static parameters and query bindings exceed {MAX_URL_FIELDS} entries."
            )
        if bindings:
            # Even empty values must fit before the workflow is allowed to start.
            append_request_query(
                request_path, [(binding.name, "") for binding in bindings]
            )
    except ValueError as error:
        raise WorkflowError(f"Workflow step '{identifier}': {error}") from None
    return WorkflowStep(
        id=identifier,
        method=profile.method,
        target=target,
        request_path=request_path,
        headers=headers,
        query_from=bindings,
    )


def parse_workflow(path):
    """Read and validate one workflow document with all of its profiles.

    Reuses the bounded regular-file reader, the strict JSON decoder and
    nesting safeguards of the offline modes, and the existing request-profile
    parsing. Returns the ordered static steps and the extractions required
    after each source response. Execution never rereads the files.
    """
    try:
        data = read_local_bytes(path, WORKFLOW_MAX_BYTES, WorkflowError)
    except WorkflowError:
        raise
    except (OSError, ValueError):
        # A NUL byte in the path makes os.open raise ValueError; report it
        # through the same usage-error path as an unreadable file.
        raise WorkflowError("Could not read the workflow file.") from None
    if len(data) > WORKFLOW_MAX_BYTES:
        raise WorkflowError("Workflow exceeds the 128 KiB size limit.")
    try:
        document = decode_json(data)
    except SnapshotError as error:
        raise WorkflowError(f"Workflow JSON: {error}") from None
    except RecursionError:
        raise WorkflowError("Workflow JSON is nested too deeply.") from None
    except ValueError:
        raise WorkflowError("Workflow must contain valid UTF-8 JSON.") from None
    try:
        check_depth(document, subject="Workflow document")
    except (SnapshotError, RecursionError):
        raise WorkflowError("Workflow JSON is nested too deeply.") from None

    if not isinstance(document, dict):
        raise WorkflowError("Workflow must contain a JSON object.")
    if set(document) != WORKFLOW_FIELDS:
        raise WorkflowError(
            "Workflow must contain exactly the fields schema and steps."
        )
    schema = document["schema"]
    if schema not in (WORKFLOW_SCHEMA, WORKFLOW_SCHEMA_V2):
        raise WorkflowError(
            "Expected an apiweave-workflow-v1 workflow schema or apiweave-workflow-v2."
        )
    steps = document["steps"]
    if not isinstance(steps, list) or not 1 <= len(steps) <= WORKFLOW_MAX_STEPS:
        raise WorkflowError(
            f"Workflow requires between 1 and {WORKFLOW_MAX_STEPS} steps."
        )

    # Every identifier is syntax-checked and uniqueness-checked, by step
    # number only, before any profile is read, so an invalid or duplicated
    # value can never reach a diagnostic as unvalidated terminal text.
    seen = set()
    for index, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            raise WorkflowError(f"Workflow step #{index} must be a JSON object.")
        if schema == WORKFLOW_SCHEMA and set(step) != WORKFLOW_STEP_FIELDS:
            raise WorkflowError(
                f"Workflow step #{index} must contain exactly the fields id and profile."
            )
        if schema == WORKFLOW_SCHEMA_V2 and (
            not WORKFLOW_STEP_FIELDS <= step.keys()
            or step.keys() - WORKFLOW_STEP_FIELDS - {"query_from"}
        ):
            raise WorkflowError(
                f"Workflow step #{index} requires id and profile and allows only query_from."
            )
        identifier = step["id"]
        if not isinstance(identifier, str) or not WORKFLOW_STEP_ID.fullmatch(
            identifier
        ):
            raise WorkflowError(
                f"Workflow step #{index} id must be 1-64 ASCII letters, digits, "
                "dots, hyphens, or underscores, starting with a letter or digit."
            )
        if identifier in seen:
            raise WorkflowError(
                f"Workflow step #{index} repeats a step id used by an earlier step."
            )
        seen.add(identifier)

    directory = Path(path).parent
    prepared = {}
    extractions = {}
    for index, step in enumerate(steps, start=1):
        request = prepare_workflow_step(step, index, directory, prepared)
        prepared[request.id] = request
        for binding in request.query_from:
            extractions.setdefault(binding.step, []).append(
                (binding.pointer, request.id, binding.name)
            )
    if len({workflow_origin(step.target) for step in prepared.values()}) > 1:
        raise WorkflowError(
            "Workflow steps must share one origin: scheme, host, and port."
        )
    return list(prepared.values()), extractions


def workflow_query_value(result, pointer):
    """Select one bounded scalar without exposing response content in errors."""
    if not result.has_json:
        raise WorkflowError("Source response has no validated JSON.")
    return bound_query_value(resolve_pointer(result.data, pointer))


def bound_query_value(value):
    """Convert a supported JSON scalar to a bounded query string."""
    if type(value) is int:
        if not -(2**63) <= value < 2**63:
            raise ResponseError("Selected integer is outside the signed 64-bit range.")
        return str(value)
    if not isinstance(value, str):
        raise ResponseError(
            "Selected value must be a string or a signed 64-bit integer."
        )
    try:
        if (
            len(value) > MAX_BOUND_VALUE_BYTES
            or len(value.encode("utf-8")) > MAX_BOUND_VALUE_BYTES
        ):
            raise ResponseError(
                f"Selected string exceeds {MAX_BOUND_VALUE_BYTES} UTF-8 bytes."
            )
    except UnicodeEncodeError:
        raise ResponseError("Selected string contains invalid Unicode.") from None
    if any(category(char) in {"Cc", "Cf"} for char in value):
        raise ResponseError("Selected string contains a prohibited control character.")
    return value


def run_workflow_step(
    step,
    *,
    step_label,
    diag,
    timeout,
    max_response_bytes,
    depth,
    max_items,
    extractions,
    pending,
):
    """Execute one prepared step; return its outcome message and reporter.

    The message is None exactly when the step succeeded. reason_reported is
    True when the failure diagnostic was actually printed, and diag carries
    the invocation-scoped diagnostic state: once stderr fails, later
    diagnostics are skipped while the structured outcomes stay intact. A
    step succeeds on a 2xx status with complete bounded ingestion and
    applicable response validation: valid HTML, plain text, empty
    responses, and JSON null are successful outcomes, while malformed
    declared JSON, oversized bodies, transport failures, and non-2xx
    statuses fail. Required bindings are part of source-step completion,
    separate from the HTTP outcome. Only extracted scalars outlive the step.
    """
    request_path = step.request_path
    if step.query_from:
        values = pending.pop(step.id)
        try:
            # Bound data reaches only the encoder, never the static destination.
            request_path = append_request_query(
                request_path,
                [(binding.name, values[binding.name]) for binding in step.query_from],
            )
        except ValueError as error:
            return f"Workflow binding failed: {error}", False, diag.ok
    if not diag.write(step_label, step.id, LAVENDER) or not diag.write(
        "[REQUEST]",
        f"{step.method} {step.target.scheme}://{step.target.netloc}",
        LAVENDER,
    ):
        # The announcement write failed before any network activity: abort
        # the step cleanly and never write back to the failed stream. The
        # runner already skips later steps entirely once the stream failed.
        return "Could not write the step request announcement.", False, False
    result = execute_http_request(
        step.target,
        request_path,
        method=step.method,
        headers=step.headers,
        body=None,
        timeout=timeout,
        ca_bundle=None,
        max_response_bytes=max_response_bytes,
    )
    if result.metadata is not None:
        diag.inspection(result.metadata)
    if result.failure is not None:
        return result.failure, False, diag.ok
    if not result.successful:
        note = http_status_note(result.metadata.status)
        reason_reported = diag.write("[ERROR]", note, RED)
        return note, reason_reported, diag.ok
    if step.method == "HEAD":
        # A HEAD response has no body to ingest or display; the 2xx status
        # alone completes the step.
        return None, False, diag.ok
    result = ingest_response_body(result)
    if result.failure is not None:
        return result.failure, False, diag.ok
    try:
        # Structural JSON output appears when validated JSON is available;
        # other successful responses need no body rendering.
        display_url_body(
            result.body,
            result.metadata.media_type,
            False,
            depth=depth,
            max_items=max_items,
            document=result.data if result.has_json else NOT_INGESTED,
        )
    except ResponseError as error:
        return str(error), False, diag.ok
    except OSError as error:
        # A failed stdout write is a presentation failure; it is never
        # classified as an HTTP transport or validation outcome.
        return output_failure_message(error), False, diag.ok
    resolved = {}
    try:
        for pointer, destination, name in extractions:
            pending.setdefault(destination, {})[name] = workflow_query_value(
                result, pointer
            )
            resolved[destination] = resolved.get(destination, 0) + 1
    except (WorkflowError, SnapshotError, ResponseError) as error:
        return f"Workflow binding failed: {error}", False, diag.ok
    # Report only after all bindings required from this source have succeeded.
    for destination, count in resolved.items():
        if not diag.write(
            "[BIND]",
            f"{step.id} -> {destination} | {count} {plural(count, 'value')} resolved",
            BLUE,
        ):
            break
    return None, False, diag.ok


def run_workflow_mode(parser, args):
    """Execute a validated workflow: at most one request per step, in order.

    Static step configuration is validated before the first request.
    Execution resolves bindings and stops at the first failure. The banner
    appears once, and the summary counts completed, failed, and unexecuted steps.
    """
    if len(args["workflow"]) != 1:
        parser.usage_error("--workflow may be specified only once")
    if args.keys() - {"workflow", "timeout", "max_response_size", "depth", "max_items"}:
        parser.usage_error(
            "--workflow accepts only --timeout, --max-response-size, --depth, and --max-items"
        )
    if len(args.get("timeout", ())) > 1 or len(args.get("max_response_size", ())) > 1:
        parser.usage_error("Specify --timeout and --max-response-size only once")
    if len(args.get("depth", ())) > 1 or len(args.get("max_items", ())) > 1:
        parser.usage_error("Specify --depth and --max-items only once")
    timeout, max_response_mib = request_limits(parser, args)
    depth, max_items = request_display_limits(parser, args)
    try:
        steps, extractions = parse_workflow(args["workflow"][0])
    except WorkflowError as error:
        parser.usage_error(str(error))

    try:
        print(render_banner(sys.stderr), end="\n\n", file=sys.stderr)
    except OSError:
        # The output stream failed before any network activity: abort
        # cleanly and never write diagnostics back to the failed stream.
        return 1
    total = len(steps)
    completed = failed = 0
    diag = Diagnostics()
    # Each destination consumes its own scalars; no HttpRequestResult survives a step.
    pending = {}
    for index, step in enumerate(steps, start=1):
        if not diag.ok:
            # The diagnostic stream failed: stop before sending further
            # requests. Completed steps stay completed and the remaining
            # steps are counted as unexecuted, not as failed HTTP requests.
            break
        message, reason_reported, _step_diagnostics = run_workflow_step(
            step,
            step_label=f"[STEP {index}/{total}]",
            diag=diag,
            timeout=timeout,
            max_response_bytes=max_response_mib * MIB,
            depth=depth,
            max_items=max_items,
            extractions=extractions.get(step.id, ()),
            pending=pending,
        )
        if message is None:
            completed += 1
            diag.write("[ OK ]", f"Step {index}/{total} '{step.id}' completed", GREEN)
            continue
        failed += 1
        # Skip the reason only when the request core has already printed it.
        detail = "" if reason_reported else f": {message}"
        diag.write(
            "[ERROR]",
            f"Step {index}/{total} '{step.id}' failed{detail}",
            RED,
        )
        break
    unexecuted = total - completed - failed
    heading = colour_text("WORKFLOW SUMMARY", LAVENDER, sys.stdout)
    try:
        print(
            f"{heading} | {total} steps | {completed} completed | {failed} failed | "
            f"{unexecuted} unexecuted"
        )
    except OSError as error:
        # A failed summary write still exits in a controlled way.
        diag.write("[ERROR]", output_failure_message(error), RED)
        return 1
    return 0 if failed == 0 and diag.ok else 1


PAGINATION_FIELDS = {"schema", "profile", "cursor_param", "cursor_pointer", "max_pages"}
OFFSET_PAGINATION_FIELDS = {
    "schema",
    "profile",
    "offset_param",
    "limit_param",
    "start_offset",
    "page_size",
    "items_pointer",
    "total_pointer",
    "max_pages",
}
PAGINATION_MAX_BYTES = 128 * 1024
PAGINATION_MAX_PAGES = 8
PAGINATION_MAX_OFFSET = 2**63 - 1
PAGINATION_MAX_PAGE_SIZE = 1000


class PaginationError(ValueError):
    """A pagination definition or page is invalid."""


@dataclass(frozen=True, repr=False)
class PaginationRequest:
    """The validated fixed request shared by both pagination schemas."""

    max_pages: int
    target: object
    request_path: str
    headers: dict


@dataclass(frozen=True, repr=False)
class Pagination(PaginationRequest):
    """Cursor pagination using the original definition schema."""

    cursor_param: str
    cursor_pointer: tuple[str, ...]


@dataclass(frozen=True, repr=False)
class OffsetPagination(PaginationRequest):
    offset_param: str
    limit_param: str
    start_offset: int
    page_size: int
    items_pointer: tuple[str, ...]
    total_pointer: tuple[str, ...]

    def offset_at(self, page_index):
        return self.start_offset + page_index * self.page_size

    def request_at(self, offset):
        return append_request_query(
            self.request_path,
            [(self.offset_param, offset), (self.limit_param, self.page_size)],
        )


def pagination_query_name(document, field):
    name = document[field]
    if not valid_bound_query_name(name):
        raise PaginationError(f"{field} must be a valid nonempty query parameter name.")
    if credential_header_name(name):
        raise PaginationError(f"{field} uses a credential-like name.")
    return name


def pagination_pointer(document, field):
    pointer = document[field]
    if not isinstance(pointer, str) or any(category(char) == "Cs" for char in pointer):
        raise PaginationError(f"{field} must be a valid Unicode JSON Pointer string.")
    return parse_pointer(pointer)


def pagination_profile(path, query_names):
    profile = parse_request_profile(path, url_methods=("GET",), json_body_methods=())
    target, request_path = url_request_target(
        profile.url,
        [f"{name}={value}" for name, value in profile.params],
        url_option="Pagination profile URL",
        param_option="Pagination profile parameter",
    )
    headers = url_request_headers(
        target.scheme,
        [f"{name}:{value}" for name, value in profile.headers],
        (),
        literal_option="Pagination profile header",
    )
    cursor = len(query_names) == 1
    if len(profile.params) + len(query_names) > MAX_URL_FIELDS:
        reservation = "one" if cursor else "two"
        purpose = "the cursor" if cursor else "offset and limit"
        raise PaginationError(
            f"Reserve {reservation} of the {MAX_URL_FIELDS} explicit query entries for {purpose}."
        )
    # Some servers also treat a literal semicolon as a separator. Check both
    # readings without changing how the static query goes on the wire.
    inline = parse_qsl(target.query, keep_blank_values=True)
    if ";" in target.query:
        inline.extend(parse_qsl(target.query.replace(";", "&"), keep_blank_values=True))
    if any(name in query_names for name, _ in (*profile.params, *inline)):
        parameter = "cursor" if cursor else "offset or limit"
        raise PaginationError(
            f"The {parameter} parameter already exists in the profile query."
        )
    return target, request_path, headers


def parse_offset_pagination(document, profile_path, max_pages):
    offset_param = pagination_query_name(document, "offset_param")
    limit_param = pagination_query_name(document, "limit_param")
    if offset_param == limit_param:
        raise PaginationError("offset_param and limit_param must be distinct.")
    start_offset = document["start_offset"]
    if type(start_offset) is not int or not 0 <= start_offset <= PAGINATION_MAX_OFFSET:
        raise PaginationError(
            "start_offset must be a nonnegative signed 64-bit integer."
        )
    page_size = document["page_size"]
    if type(page_size) is not int or not 1 <= page_size <= PAGINATION_MAX_PAGE_SIZE:
        raise PaginationError(
            f"page_size must be an integer between 1 and {PAGINATION_MAX_PAGE_SIZE}."
        )
    items_pointer = pagination_pointer(document, "items_pointer")
    total_pointer = pagination_pointer(document, "total_pointer")
    target, request_path, headers = pagination_profile(
        profile_path, (offset_param, limit_param)
    )
    pagination = OffsetPagination(
        max_pages,
        target,
        request_path,
        headers,
        offset_param,
        limit_param,
        start_offset,
        page_size,
        items_pointer,
        total_pointer,
    )
    last_offset = pagination.offset_at(max_pages - 1)
    if last_offset > PAGINATION_MAX_OFFSET:
        raise PaginationError(
            "The highest scheduled offset exceeds the signed 64-bit range."
        )
    # The largest offset has the longest decimal encoding.
    pagination.request_at(last_offset)
    return pagination


def parse_pagination(path):
    """Validate the entire definition and profile before allowing any request."""
    try:
        data = read_local_bytes(path, PAGINATION_MAX_BYTES, PaginationError)
    except PaginationError:
        raise
    except (OSError, ValueError):
        raise PaginationError("Could not read the pagination file.") from None
    if len(data) > PAGINATION_MAX_BYTES:
        raise PaginationError("Pagination file exceeds the 128 KiB size limit.")
    try:
        document = decode_json(data)
        check_depth(document)
    except (ValueError, RecursionError):
        raise PaginationError(
            "Pagination file must contain valid, bounded UTF-8 JSON."
        ) from None

    is_offset = (
        isinstance(document, dict)
        and document.get("schema") == "apiweave-offset-pagination-v1"
    )
    if is_offset:
        if set(document) != OFFSET_PAGINATION_FIELDS:
            raise PaginationError(
                "Offset pagination requires exactly schema, profile, offset_param, limit_param, "
                "start_offset, page_size, items_pointer, total_pointer, and max_pages."
            )
    elif not isinstance(document, dict) or set(document) != PAGINATION_FIELDS:
        raise PaginationError(
            "Pagination requires exactly schema, profile, cursor_param, cursor_pointer, and max_pages."
        )
    elif document["schema"] != "apiweave-pagination-v1":
        raise PaginationError("Expected an apiweave-pagination-v1 schema.")
    max_pages = document["max_pages"]
    if type(max_pages) is not int or not 1 <= max_pages <= PAGINATION_MAX_PAGES:
        raise PaginationError(
            f"max_pages must be an integer between 1 and {PAGINATION_MAX_PAGES}."
        )
    reference = document["profile"]
    if not isinstance(reference, str) or not reference or "\0" in reference:
        raise PaginationError("Pagination requires a profile file path.")
    try:
        profile_path = Path(path).parent / reference
        if is_offset:
            return parse_offset_pagination(document, profile_path, max_pages)
        cursor_param = pagination_query_name(document, "cursor_param")
        cursor_pointer = pagination_pointer(document, "cursor_pointer")
        target, request_path, headers = pagination_profile(
            profile_path, (cursor_param,)
        )
        append_request_query(request_path, [(cursor_param, "")])
    except ValueError as error:
        raise PaginationError(str(error)) from None
    return Pagination(
        max_pages, target, request_path, headers, cursor_param, cursor_pointer
    )


def next_pagination_target(pagination, document, seen):
    """Return a checked continuation target, or None for end of collection."""
    cursor = resolve_pointer(document, pagination.cursor_pointer)
    if cursor is None or cursor == "":
        return None
    path = append_request_query(
        pagination.request_path, [(pagination.cursor_param, bound_query_value(cursor))]
    )
    # The cursor pair is last and the encoder escapes any '=' in its value.
    encoded_cursor = path.rpartition("=")[2]
    if encoded_cursor in seen:
        raise PaginationError("Repeated continuation cursor.")
    seen.add(encoded_cursor)
    return path


def validate_offset_page(pagination, document, offset, reported_total):
    """Check page length and total consistency; return the total and end status."""
    items = resolve_pointer(document, pagination.items_pointer)
    if not isinstance(items, list):
        raise PaginationError("items_pointer must resolve to an array.")
    total = resolve_pointer(document, pagination.total_pointer)
    if type(total) is not int or not 0 <= total <= PAGINATION_MAX_OFFSET:
        raise PaginationError(
            "total_pointer must resolve to a nonnegative signed 64-bit integer."
        )
    if reported_total is not None and total != reported_total:
        raise PaginationError("Reported total changed between pages.")
    count = len(items)
    if count != min(pagination.page_size, max(total - offset, 0)):
        raise PaginationError(
            "Page item count does not match the reported total and requested range."
        )
    return total, offset + count >= total


def run_pagination(pagination, *, timeout, max_response_bytes, depth, max_items):
    """Render one page at a time and keep only bounded continuation state."""
    try:
        print(render_banner(sys.stderr), end="\n\n", file=sys.stderr)
    except OSError:
        return 1
    diag = Diagnostics()
    completed = failed = 0
    stop = "diagnostic failure"
    is_offset = isinstance(pagination, OffsetPagination)
    reported_total = None
    seen = set()
    request_path = pagination.request_path
    for page in range(1, pagination.max_pages + 1):
        if not diag.write(
            "[PAGE]", f"{page}/{pagination.max_pages}", LAVENDER
        ) or not diag.write(
            "[REQUEST]",
            f"GET {pagination.target.scheme}://{pagination.target.netloc}",
            LAVENDER,
        ):
            failed = 1
            break
        if is_offset:
            offset = pagination.offset_at(page - 1)
            request_path = pagination.request_at(offset)
        result = execute_http_request(
            pagination.target,
            request_path,
            method="GET",
            headers=pagination.headers,
            body=None,
            timeout=timeout,
            ca_bundle=None,
            max_response_bytes=max_response_bytes,
        )
        if result.metadata is not None:
            diag.inspection(result.metadata)
        if result.successful:
            result = ingest_response_body(result)
        if result.failure is not None or not result.successful:
            stop = (
                "validation failure"
                if result.failure_kind == "validation"
                else "HTTP failure"
            )
            message = result.failure or http_status_note(result.metadata.status)
        else:
            try:
                if not result.has_json:
                    raise PaginationError("Page response has no validated JSON.")
                display_url_body(
                    result.body,
                    result.metadata.media_type,
                    False,
                    depth=depth,
                    max_items=max_items,
                    document=result.data,
                )
                sys.stdout.flush()
                if is_offset:
                    reported_total, at_end = validate_offset_page(
                        pagination, result.data, offset, reported_total
                    )
                else:
                    request_path = next_pagination_target(pagination, result.data, seen)
                    at_end = request_path is None
            except OSError as error:
                stop, message = "presentation failure", output_failure_message(error)
            except ValueError as error:
                stop, message = "validation failure", str(error)
            else:
                message = None
        del result
        if message is not None:
            failed = 1
            diag.write("[ERROR]", f"Page {page} failed: {message}", RED)
            break
        completed += 1
        if not diag.write("[ OK ]", f"Page {page} completed", GREEN):
            break
        if at_end:
            stop = "end of collection"
            break
        if page == pagination.max_pages:
            stop = "page limit reached"
            break
        if not diag.write("[NEXT]", "Continuation available"):
            break

    heading = colour_text("PAGINATION SUMMARY", LAVENDER, sys.stdout)
    try:
        print(
            f"{heading} | {completed} {plural(completed, 'page')} completed | "
            f"{failed} failed | stop: {stop}"
        )
    except OSError as error:
        diag.write("[ERROR]", output_failure_message(error), RED)
        return 1
    return 0 if failed == 0 and diag.ok else 1


def run_pagination_mode(parser, args):
    options = {"timeout", "max_response_size", "depth", "max_items"}
    if args.keys() - options - {"paginate"}:
        parser.usage_error(
            "--paginate accepts only --timeout, --max-response-size, --depth, and --max-items"
        )
    if any(len(args.get(name, ())) > 1 for name in options | {"paginate"}):
        parser.usage_error("Specify --paginate and each pagination option only once")
    timeout, max_response_mib = request_limits(parser, args)
    depth, max_items = request_display_limits(parser, args)
    try:
        pagination = parse_pagination(args["paginate"][0])
    except PaginationError as error:
        parser.usage_error(str(error))
    return run_pagination(
        pagination,
        timeout=timeout,
        max_response_bytes=max_response_mib * MIB,
        depth=depth,
        max_items=max_items,
    )


def main(argv=None):
    metadata_types = ", ".join(METADATA_PARSERS)
    parser = BannerParser(
        description="Inspect local JSON, HTML, website metadata, OpenAPI, or response "
        "snapshots, send HTTP requests, or follow the PokéAPI chain.",
        epilog=(
            "Examples:\n"
            "  apiweave --read-json examples/document.json --json-path /data/0\n"
            "  apiweave --metadata headers examples/headers.txt\n"
            "  apiweave --html examples/page.html --tables\n"
            "  apiweave --openapi examples/openapi.json --openapi-method GET\n"
            "  apiweave --url http://127.0.0.1:8080/items --param page=1\n"
            "  apiweave --profile examples/request-pikachu.json\n"
            "  apiweave --workflow examples/workflow-pokemon.json\n"
            "  apiweave --workflow examples/workflow-user-posts.json --depth 1 --max-items 3\n"
            "  apiweave --paginate examples/pagination-items.json  # local fixture\n"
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
        "--workflow",
        type=file_path,
        action="append",
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="Run up to eight same-origin GET or HEAD request profiles "
        "(apiweave-workflow-v1 or apiweave-workflow-v2). Static configuration "
        "is checked before networking. V2 query_from entries (name, step, "
        "pointer) select JSON values by JSON Pointer from earlier GET steps: strings up to "
        "1024 UTF-8 bytes or signed 64-bit integers. Values stay in memory "
        "and append as encoded query parameters without replacing existing "
        "entries. Bind only data intended for the destination. Dynamic "
        "destinations and credentials are unsupported. Reports step IDs and "
        "value-free binding progress. Stops on failure. Accepts --timeout, "
        "--max-response-size, --depth, and --max-items; display limits apply "
        "to each JSON response without affecting bindings",
    )
    modes.add_argument(
        "--paginate",
        type=file_path,
        action="append",
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="Inspect up to eight JSON pages from a fixed GET profile using "
        "an apiweave-pagination-v1 cursor definition or an "
        "apiweave-offset-pagination-v1 offset-and-limit definition. Accepts --timeout, "
        "--max-response-size, --depth, and --max-items",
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
        "requires --read-json, --read-response, --url, --profile, --workflow, or --paginate)",
    )
    json_group.add_argument(
        "--max-items",
        type=int,
        action="append",
        metavar="N",
        default=argparse.SUPPRESS,
        help=f"Array entries shown per array, 1-{MAX_DISPLAY_ITEMS} "
        f"(default: {DEFAULT_MAX_ITEMS}; requires --url, --profile, "
        "--read-json, --read-response, --workflow, or --paginate)",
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
    generation_group = parser.add_argument_group(
        "Offline OpenAPI profile generation",
        "Generation accepts local OpenAPI 3.0 or 3.1 JSON. Use --openapi-method "
        "GET or HEAD, --openapi-path with the exact documented path, and --base-url. "
        "Supply all required path/query parameters. Supports simple path and form "
        "query serialization for strings, integers, and booleans. No authentication, "
        "request bodies, reference resolution, or full JSON Schema validation. "
        "Generation sends no requests. Inspect the new profile before running it "
        "separately with --profile.",
    )
    generation_group.add_argument(
        "--generate-profile",
        action="append",
        type=file_path,
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="Create a new request profile offline (requires --openapi; never overwrites)",
    )
    generation_group.add_argument(
        "--base-url",
        action="append",
        metavar="URL",
        default=argparse.SUPPRESS,
        help="Explicit HTTP(S) base URL, optionally with a fixed base path (generation only)",
    )
    generation_group.add_argument(
        "--path-param",
        action="append",
        metavar="NAME=VALUE",
        default=argparse.SUPPRESS,
        help="Fill a whole path segment with URI-unreserved ASCII (generation only; repeatable)",
    )
    request_group = parser.add_argument_group("Demo request options")
    request_group.add_argument(
        "--param",
        "--p",
        action="append",
        metavar="KEY=VALUE",
        default=argparse.SUPPRESS,
        help="Add a query parameter with --url, --request postman-echo, "
        "or --generate-profile (repeatable)",
    )
    # Keep the established --param prefix that --paginate would make ambiguous.
    request_group.add_argument(
        "--pa",
        dest="param",
        action="append",
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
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
        "Requires --url, --profile, --workflow, or --paginate. With --workflow or --paginate, only "
        "--timeout and --max-response-size are shared; every other option in "
        "this group remains unsupported there. --method, --header, and "
        "--json-file apply only to --url. With --url, also accepts the shared "
        "--param and --json options. --save-response saves a snapshot of a "
        "--url or headerless --profile GET whose response is 2xx except 206 "
        "with exactly one valid JSON Content-Type field and a nonempty JSON "
        "body of at most 64 KiB; --show-body, --show-headers, --depth, and "
        "--max-items remain usable. --timeout and --max-response-size also "
        "apply per workflow step or page.",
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
        help="Socket-operation timeout, 0.1-60 seconds (default: 10; not a total deadline; "
        "once, with --url, --profile, --workflow, or --paginate)",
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
        help=f"Response body limit in MiB, 1-{MAX_RESPONSE_MIB} (default: {DEFAULT_MAX_RESPONSE_MIB}; "
        "once, with --url, --profile, --workflow, or --paginate)",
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
    pokeapi_group = parser.add_argument_group(
        "PokéAPI options",
        "Demonstrate pagination and dependent requests using one species page. "
        "Each selected species needs up to two more requests; fresh cached "
        "responses, including shared evolution chains, replace requests.",
    )
    pokeapi_group.add_argument(
        "--limit",
        type=int,
        default=argparse.SUPPRESS,
        help="Maximum number of species to retrieve and process (1-20; default: 1)",
    )
    pokeapi_group.add_argument(
        "--offset",
        type=int,
        default=argparse.SUPPRESS,
        help="Zero-based starting position in the species list (default: 0)",
    )
    pokeapi_group.add_argument(
        "--export-json",
        type=file_path,
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="Save the PokéAPI result to a new JSON file (requires --limit 1)",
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
    if "generate_profile" in args:
        return run_openapi_generation(parser, args)
    if {"base_url", "path_param"} & args.keys():
        parser.usage_error("--base-url and --path-param require --generate-profile")
    if "url" in args:
        return run_url_mode(parser, args)
    if "profile" in args:
        return run_profile_mode(parser, args)
    if "workflow" in args:
        return run_workflow_mode(parser, args)
    if "paginate" in args:
        return run_pagination_mode(parser, args)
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
            "--depth requires --read-json, --read-response, --url, --profile, --workflow, or --paginate"
        )
    if json_paths and not (read_json or read_response or compare_json):
        parser.usage_error(
            "--json-path requires --read-json, --read-response, --compare-json, --url, or --profile"
        )
    if max_items_values and not (read_json or read_response):
        parser.usage_error(
            "--max-items requires --url, --profile, --read-json, --read-response, --workflow, or --paginate"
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
    if limit > 1 and "export_json" in args:
        parser.usage_error("--export-json requires --limit 1 (the default)")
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


def run_console():
    """Executable entry boundary shared by script and console-script runs.

    Programmatic main() callers keep their own streams; only this
    process-owned boundary contains a broken-pipe exit flush. A flush that
    reports a broken pipe confirms truncated output, so the controlled
    status becomes nonzero exactly like an in-run output failure.
    """
    status = main()
    try:
        sys.stdout.flush()
    except BrokenPipeError:
        redirect_broken_stdout_to_devnull()
        status = status or 1
    return status


if __name__ == "__main__":
    sys.exit(run_console())
