"""Parse and validate local JSON request profiles for APIWeave.

A request profile is a strict UTF-8 JSON document that describes exactly one
HTTP request. Execution reuses APIWeave's general-purpose URL request
infrastructure, so this module only validates the document and hands the
validated fields to the caller; no HTTP behaviour lives here.

Native profile `json` bodies keep their original JSON source bytes: numeric
spellings and internal whitespace are transmitted exactly as written, and
those bytes stay subject to the established request-body validation and its
64 KiB limit.

Profile files are executable request definitions: running one initiates
network activity, so inspect and trust a profile before executing it. Literal
profile values may contain sensitive information, and APIWeave does not claim
comprehensive secret detection; credentials belong in explicit runtime
--header-env arguments, never in profile contents.
"""

import json
from dataclasses import dataclass

from openapi_reader import read_local_bytes
from response_snapshot import SnapshotError, check_depth, decode_json

PROFILE_SCHEMA = "apiweave-request-v1"
# The complete profile document is bounded separately from the request body.
# A transmitted JSON body keeps the established 64 KiB request-body limit,
# which the caller enforces on the body bytes.
PROFILE_MAX_BYTES = 128 * 1024
REQUEST_FIELDS = {"url", "method", "params", "headers", "json"}

_JSON_WHITESPACE = " \t\n\r"
_JSON_DECODER = json.JSONDecoder()


def _skip_space(text, index):
    while index < len(text) and text[index] in _JSON_WHITESPACE:
        index += 1
    return index


def _member_span(text, index, name):
    """Return the (start, end) span of member `name` in the object at index.

    Runs only on the already validated document: JSONDecoder.raw_decode
    follows the same scanner rules the strict decoder used, so key matching
    is structural (never a text search) and the slice boundaries are exact.
    """
    index = _skip_space(text, index + 1)  # Past the opening brace.
    while text[index] != "}":
        key, index = _JSON_DECODER.raw_decode(text, index)
        index = _skip_space(text, index) + 1  # Past the colon.
        start = _skip_space(text, index)
        _value, index = _JSON_DECODER.raw_decode(text, start)
        if key == name:
            return start, index
        index = _skip_space(text, index)
        if text[index] == ",":
            index = _skip_space(text, index + 1)  # Past the comma.
    return None


def raw_json_body(data):
    """Return the request.json member's original source bytes, or None.

    The slice keeps the value's numeric spellings and internal whitespace,
    so transmission preserves what the profile file contains.
    """
    text = data.decode("utf-8")
    request = _member_span(text, _skip_space(text, 0), "request")
    if request is None:
        return None
    body = _member_span(text, request[0], "json")
    if body is None:
        return None
    return text[body[0] : body[1]].encode("utf-8")


class ProfileError(ValueError):
    """The request profile could not be read or validated."""


@dataclass(frozen=True)
class RequestProfile:
    """Validated profile fields ready for the established request inputs.

    params and headers keep the file's order and repeated names. json_bytes
    carries the request.json member's original source bytes, so it is None
    exactly when the profile has no json field.
    """

    url: str
    method: str
    params: tuple
    headers: tuple
    json_bytes: bytes | None = None


def parse_request_profile(path, *, url_methods, json_body_methods):
    """Read and validate one request profile document.

    Reuses the bounded regular-file reader, the strict JSON decoder and the
    nesting safeguards of the offline modes. Returns a RequestProfile; the
    caller translates the fields into the existing request inputs.
    """
    try:
        data = read_local_bytes(path, PROFILE_MAX_BYTES, ProfileError)
    except ProfileError:
        raise
    except (OSError, ValueError):
        # A NUL byte in the path makes os.open raise ValueError; report it
        # through the same usage-error path as an unreadable file.
        raise ProfileError("Could not read the profile file.") from None
    return decode_request_profile(
        data, url_methods=url_methods, json_body_methods=json_body_methods
    )


def decode_request_profile(data, *, url_methods, json_body_methods):
    """Validate the exact bytes read from disk or prepared for publication."""
    if len(data) > PROFILE_MAX_BYTES:
        raise ProfileError("Profile exceeds the 128 KiB size limit.")
    try:
        document = decode_json(data)
    except SnapshotError as error:
        raise ProfileError(f"Profile JSON: {error}") from None
    except RecursionError:
        raise ProfileError("Profile JSON is nested too deeply.") from None
    except ValueError:
        raise ProfileError("Profile must contain valid UTF-8 JSON.") from None
    try:
        check_depth(document, subject="Profile document")
    except (SnapshotError, RecursionError):
        raise ProfileError("Profile JSON is nested too deeply.") from None

    if not isinstance(document, dict):
        raise ProfileError("Profile must contain a JSON object.")
    if set(document) != {"schema", "request"}:
        raise ProfileError(
            "Profile must contain exactly the fields schema and request."
        )
    if document["schema"] != PROFILE_SCHEMA:
        raise ProfileError("Expected an apiweave-request-v1 profile schema.")
    request = document["request"]
    if not isinstance(request, dict):
        raise ProfileError("Profile request must contain a JSON object.")
    if request.keys() - REQUEST_FIELDS:
        # Unknown fields are rejected without echoing the untrusted key.
        raise ProfileError("Profile request contains an unknown field.")

    url = request.get("url")
    if not isinstance(url, str):
        raise ProfileError("Profile request requires a url string.")
    method = request.get("method", "GET")
    if method not in url_methods:
        raise ProfileError(
            "Profile request method must be one of: " + ", ".join(url_methods)
        )

    params = request.get("params", [])
    if not isinstance(params, list):
        raise ProfileError("Profile request params must be a JSON array.")
    pairs = []
    for index, param in enumerate(params, start=1):
        if (
            not isinstance(param, list)
            or len(param) != 2
            or not isinstance(param[0], str)
            or not isinstance(param[1], str)
        ):
            raise ProfileError(f"Profile parameter #{index} must be a pair of strings.")
        name, value = param
        # The established KEY=VALUE path splits on the first '='; a name that
        # contains '=' would change meaning there, and an empty name has no
        # faithful KEY=VALUE spelling.
        if not name or "=" in name:
            raise ProfileError(
                f"Profile parameter #{index} name must be nonempty without '='."
            )
        pairs.append((name, value))

    headers = request.get("headers", {})
    if not isinstance(headers, dict) or not all(
        isinstance(name, str) and isinstance(value, str)
        for name, value in headers.items()
    ):
        raise ProfileError("Profile request headers must map names to strings.")
    header_pairs = []
    for name, value in headers.items():
        # Literal header input is parsed as 'NAME: VALUE'; a ':' in the name
        # would be read as part of the value and change the header's meaning.
        if ":" in name:
            raise ProfileError("Profile header name must not contain ':'.")
        header_pairs.append((name, value))

    json_bytes = None
    if "json" in request:
        if method not in json_body_methods:
            raise ProfileError("Profile JSON bodies require method POST, PUT, or PATCH")
        json_bytes = raw_json_body(data)

    return RequestProfile(
        url=url,
        method=method,
        params=tuple(pairs),
        headers=tuple(header_pairs),
        json_bytes=json_bytes,
    )
