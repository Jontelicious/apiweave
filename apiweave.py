"""Inspect API documentation or run a dependent PokéAPI request chain."""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit

import requests
from urllib3.exceptions import ReadTimeoutError

from openapi_reader import OpenAPIError, inspect_openapi

SPECIES_LIST_URL = "https://pokeapi.co/api/v2/pokemon-species/"
TIMEOUT = (3.05, 10)
CACHE_SECONDS = 24 * 60 * 60
MEDIA_TYPE = re.compile(
    r"[a-z0-9][a-z0-9!#$&^_.+-]{0,126}/[a-z0-9][a-z0-9!#$&^_.+-]{0,126}"
)

BANNER = """\
    .----------------------------------------------------.
  o | APIWeave v0.3.0 / API interaction toolkit          | o
  o |----------------------------------------------------| o
  o | ADDR   HEX                        ASCII            | o
  o | 0000   41 50 49 57 65 61 76 65     APIWeave        | o
  o | 0008   47 45 54 3e 4a 53 4f 4e     GET>JSON        | o
  o | 0010   55 52 4c 3e 4e 45 58 54     URL>NEXT        | o
    '---v---v---v---v---v---v---v---v---v---v---v---v---v'"""

LAVENDER = "b4befe"
BLUE = "89b4fa"
GREEN = "a6e3a1"
YELLOW = "f9e2af"
RED = "f38ba8"


class ResponseError(ValueError):
    """The API response could not be used by the workflow."""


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
        banner = colour_text(BANNER, LAVENDER, sys.stdout)
        return f"{banner}\n\n{super().format_help()}"


def report(label, message, colour=BLUE):
    label = colour_text(label, colour, sys.stderr)
    print(f"{label} {message}", file=sys.stderr)


def response_metadata(response, duration_ms):
    reason = ""
    with suppress(ValueError):
        reason = HTTPStatus(response.status_code).phrase
    media_type = response.headers.get("Content-Type", "").partition(";")[0]
    media_type = media_type.strip(" \t").lower()
    return ResponseMetadata(
        source="HTTP",
        method=response.request.method,
        status=response.status_code,
        reason=reason,
        media_type=media_type if MEDIA_TYPE.fullmatch(media_type) else None,
        duration_ms=duration_ms,
        decoded_bytes=len(response.content),
    )


def report_inspection(metadata):
    if metadata.source == "cache":
        report("[INSPECT]", "cache | no HTTP request sent")
        return
    status = f"{metadata.status} {metadata.reason}".rstrip()
    media_type = metadata.media_type or "content type unavailable"
    report(
        "[INSPECT]",
        f"{metadata.source} | {metadata.method} | {status} | {media_type} | "
        f"{metadata.duration_ms:.1f} ms | {metadata.decoded_bytes} B decoded",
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
    request_url = requests.Request("GET", url, params=params).prepare().url
    cache_home = Path(os.environ.get("XDG_CACHE_HOME", ""))
    if not cache_home.is_absolute():
        cache_home = Path.home() / ".cache"
    cache_dir = cache_home / "apiweave"
    cache_key = hashlib.sha256(request_url.encode()).hexdigest()
    cache_file = cache_dir / f"{cache_key}.json"

    cached = None
    try:
        if time.time() - cache_file.stat().st_mtime < CACHE_SECONDS:
            cached = (parse(json.loads(cache_file.read_bytes())), True)
    except (OSError, ValueError, RecursionError):
        pass
    if cached is not None:
        if on_response is not None:
            on_response(ResponseMetadata(source="cache"))
        return cached

    with requests.Session() as session:
        settings = session.merge_environment_settings(
            request_url, proxies={}, stream=None, verify=None, cert=None
        )
        # Keep proxy and CA settings without allowing implicit .netrc lookups.
        session.trust_env = False
        start = time.perf_counter()
        try:
            response = session.get(
                request_url, timeout=TIMEOUT, allow_redirects=False, **settings
            )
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
        duration_ms = (time.perf_counter() - start) * 1000
    if on_response is not None:
        on_response(response_metadata(response, duration_ms))
    response.raise_for_status()
    if 300 <= response.status_code < 400:
        raise ResponseError(f"Unexpected HTTP status {response.status_code}.")
    data = response.json()
    result = parse(data)

    temporary = None
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        # Replace the cache entry only after the new JSON is fully written.
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=cache_dir, delete=False
        ) as file:
            temporary = Path(file.name)
            json.dump(data, file)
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


def save_result(path, species, tree):
    directory = tempfile.TemporaryDirectory(dir=path.parent, prefix=".apiweave-")
    try:
        temporary = Path(directory.name) / "result.json"
        result = {"species": species, "evolution": tree}
        temporary.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        # Publish only the complete file, without replacing an existing path.
        path.hardlink_to(temporary)
    finally:
        try:
            directory.cleanup()
        except OSError as error:
            report(
                "[WARN]",
                f"Could not clean up temporary files in {directory.name!r}: {error.strerror}",
                YELLOW,
            )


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
    except requests.exceptions.JSONDecodeError:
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


def run_openapi(path):
    try:
        overview = inspect_openapi(path)
    except (OSError, OpenAPIError) as error:
        message = error.strerror if isinstance(error, OSError) else str(error)
        report("[ERROR]", f"Could not inspect {str(path)!a}: {message}", RED)
        return 1
    encoding = sys.stdout.encoding
    if encoding and encoding.lower() != "utf-8":
        overview = overview.encode(encoding, "backslashreplace").decode(encoding)
    print(colour_text("OFFLINE OPENAPI INSPECTION", LAVENDER, sys.stdout))
    print(overview)
    return 0


def main(argv=None):
    parser = BannerParser(
        description="Inspect a local OpenAPI document or follow a live PokéAPI workflow.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    if hasattr(parser, "color"):
        parser.color = False
    parser.add_argument(
        "--openapi",
        type=file_path,
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="Inspect a local OpenAPI 3.x JSON document without network access",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=argparse.SUPPRESS,
        help="PokéAPI species page size (1-20; default: 1)",
    )
    parser.add_argument(
        "--offset",
        type=int,
        default=argparse.SUPPRESS,
        help="PokéAPI zero-based starting position (default: 0)",
    )
    parser.add_argument(
        "--export-json",
        type=file_path,
        metavar="FILE",
        default=argparse.SUPPRESS,
        help="Save the PokéAPI result to a new JSON file",
    )
    parser.add_argument(
        "--inspect",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Show metadata for each PokéAPI response or cache hit",
    )
    args = vars(parser.parse_args(argv))
    openapi = args.get("openapi")
    if (
        openapi is not None
        and {"limit", "offset", "export_json", "inspect"} & args.keys()
    ):
        parser.error(
            "--openapi cannot be combined with --limit, --offset, --export-json, or --inspect"
        )
    limit = args.get("limit", 1)
    offset = args.get("offset", 0)
    if not 1 <= limit <= 20:
        parser.error("--limit must be between 1 and 20")
    if offset < 0:
        parser.error("--offset must be 0 or greater")
    print(colour_text(BANNER, LAVENDER, sys.stderr), end="\n\n", file=sys.stderr)
    if openapi is not None:
        return run_openapi(openapi)
    return run_pokeapi(
        limit,
        offset,
        export_json=args.get("export_json"),
        inspect_responses=args.get("inspect", False),
    )


if __name__ == "__main__":
    sys.exit(main())
