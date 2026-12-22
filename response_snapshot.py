"""Inspect local JSON structures and read or compare response snapshots."""

import json
import math
import re
from itertools import chain

from openapi_reader import (
    MAX_REPORT_BYTES,
    bounded_join,
    escaped_len,
    read_local_bytes,
)

SNAPSHOT_SCHEMA = "apiweave-response-v1"
MAX_SNAPSHOT_BYTES = 512 * 1024
# Snapshots store the complete response, so they admit less than live ingestion.
MAX_SNAPSHOT_RESPONSE_BYTES = 64 * 1024
MAX_RESPONSE_DEPTH = 512
DEFAULT_MAX_ITEMS = 10
# Reserved identity for general-purpose GET snapshots. Request targets are
# deliberately not recorded, so they cannot leak into the file.
URL_SNAPSHOT_OPERATION = "url-get"
TRUNCATION_NOTICE = "Report truncated at 256 KiB; results are incomplete."
METADATA_FIELDS = (
    "source",
    "method",
    "status",
    "reason",
    "media_type",
    "duration_ms",
    "decoded_bytes",
)
JSON_TYPES = {
    dict: "object",
    list: "array",
    str: "string",
    bool: "boolean",
    int: "number",
    float: "number",
    type(None): "null",
}


class SnapshotError(ValueError):
    """Local JSON could not be read, validated or navigated."""


class JsonBudgetError(SnapshotError):
    """JSON exceeds the structural complexity budget."""


# The lexical scanner caps token complexity before JSON objects are created.
# The budget exceeds the worst-case token count of a valid 512 KiB offline file.
# Input-size limits bound the encoded bytes. Decoded Python strings and objects
# can occupy more memory than those bytes.
MAX_JSON_UNITS = 1_000_000


def unique_object(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise SnapshotError("Duplicate JSON object key.")
        data[key] = value
    return data


def reject_nonfinite(_value):
    raise SnapshotError("JSON numbers must be finite.")


def finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        reject_nonfinite(text)
    return value


def check_depth(value, depth=0, *, subject="Snapshot response"):
    """Validate all nesting, independently of the displayed structural depth."""
    if depth > MAX_RESPONSE_DEPTH:
        raise SnapshotError(f"{subject} is nested too deeply.")
    if isinstance(value, dict):
        for item in value.values():
            check_depth(item, depth + 1, subject=subject)
    elif isinstance(value, list):
        for item in value:
            check_depth(item, depth + 1, subject=subject)


def validate_metadata(metadata):
    if not isinstance(metadata, dict) or not all(
        field in metadata for field in METADATA_FIELDS
    ):
        raise SnapshotError("Expected complete HTTP response metadata.")

    status = metadata["status"]
    duration = metadata["duration_ms"]
    size = metadata["decoded_bytes"]
    media_type = metadata["media_type"]
    if (
        metadata["source"] != "HTTP"
        or metadata["method"] not in ("GET", "POST")
        or type(status) is not int
        or not 200 <= status < 300
        or status == 206
        or not isinstance(metadata["reason"], str)
        or (media_type is not None and not isinstance(media_type, str))
        or type(duration) not in (int, float)
        or duration < 0
        or type(size) is not int
        or not 0 <= size <= MAX_SNAPSHOT_RESPONSE_BYTES
    ):
        raise SnapshotError("Invalid HTTP response metadata.")


def check_json_budget(data):
    remaining = MAX_JSON_UNITS
    in_string = escaped = in_scalar = False
    # Track only lexical state. Each byte is visited once, with no token copies,
    # even if a string contains many escaped quotes and never terminates.
    for byte in data:
        if in_string:
            if escaped:
                escaped = False
            elif byte == ord("\\"):
                escaped = True
            elif byte == ord('"'):
                in_string = False
            continue
        if byte in b" \t\r\n]}":
            in_scalar = False
            continue
        if byte == ord('"'):
            in_string = True
            in_scalar = False
        elif byte in b"{[:,":  # Container starts and separators count separately.
            in_scalar = False
        elif in_scalar:
            continue
        else:
            # Unquoted scalars run to a delimiter, including signs, decimal
            # points and exponents. The decoder validates the token's syntax.
            in_scalar = True
        remaining -= 1
        if remaining < 0:
            raise JsonBudgetError("JSON exceeds the structural complexity budget.")


def decode_json(data):
    """Decode strict UTF-8 JSON within the independent structural budget."""
    check_json_budget(data)
    return json.loads(
        data.decode("utf-8"),
        object_pairs_hook=unique_object,
        parse_constant=reject_nonfinite,
        parse_float=finite_float,
    )


def load_json(path):
    """Read and validate a complete local JSON value within snapshot limits."""
    try:
        data = read_local_bytes(path, MAX_SNAPSHOT_BYTES, SnapshotError)
    except SnapshotError:
        raise
    except (OSError, ValueError):
        raise SnapshotError("Could not read the JSON file.") from None
    if len(data) > MAX_SNAPSHOT_BYTES:
        raise SnapshotError("JSON document exceeds the 512 KiB size limit.")
    try:
        value = decode_json(data)
        check_depth(value, subject="JSON document")
    except SnapshotError:
        raise
    except RecursionError:
        raise SnapshotError("JSON document is nested too deeply.") from None
    except ValueError:
        raise SnapshotError("Document must contain valid UTF-8 JSON.") from None
    return value


def load_snapshot(path):
    """Retain the original snapshot validation order, limits and diagnostics."""
    try:
        # Open without blocking so special files can be rejected before reading.
        data = read_local_bytes(path, MAX_SNAPSHOT_BYTES, SnapshotError)
    except OSError:
        raise SnapshotError("Could not read the snapshot file.") from None
    if len(data) > MAX_SNAPSHOT_BYTES:
        raise SnapshotError("Snapshot exceeds the 512 KiB size limit.")

    try:
        snapshot = decode_json(data)
    except SnapshotError:
        raise
    except RecursionError:
        raise SnapshotError("Snapshot response is nested too deeply.") from None
    except ValueError:
        raise SnapshotError("Snapshot must contain valid UTF-8 JSON.") from None

    if not isinstance(snapshot, dict) or snapshot.get("schema") != SNAPSHOT_SCHEMA:
        raise SnapshotError("Expected an apiweave-response-v1 snapshot.")
    for field in ("apiweave_version", "operation"):
        if not isinstance(snapshot.get(field), str) or not snapshot[field]:
            raise SnapshotError(f"Expected non-empty text for {field}.")
    if "response" not in snapshot:
        raise SnapshotError("Snapshot is missing the response field.")
    validate_metadata(snapshot.get("metadata"))
    check_depth(snapshot["response"])
    return snapshot


def parse_pointer(text):
    """Parse RFC 6901 string notation; an explicit empty string selects root."""
    if text == "":
        return ()
    if not text.startswith("/"):
        raise SnapshotError("JSON Pointer must be empty or start with '/'.")
    if re.search(r"~(?:[^01]|$)", text):
        raise SnapshotError("JSON Pointer contains an invalid '~' escape.")
    # Decode slash first: ~01 denotes the literal key ~1, not a slash.
    return tuple(
        part.replace("~1", "/").replace("~0", "~") for part in text[1:].split("/")
    )


def resolve_pointer(value, path):
    """Resolve literal object keys or canonical array indices without queries."""
    for part in path:
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif (
            isinstance(value, list)
            and re.fullmatch(r"0|[1-9][0-9]*", part)
            # Bound conversion even for thousands of index digits.
            and len(part) <= len(str(len(value)))
            and int(part) < len(value)
        ):
            value = value[int(part)]
        else:
            raise SnapshotError("JSON Pointer does not resolve in this document.")
    return value


def bounded_pointer(path, limit):
    """Build the display pointer within limit bytes, or None when it cannot fit."""
    if limit < 2:
        return None
    fragments = []
    remaining = limit - 2
    for part in path:
        token = str(part)
        if len(token) + 1 > remaining:
            return None
        # RFC 6901 replacements each add one ASCII byte. Reserve a slash for
        # this segment; escaped_len includes two quotes we only need once.
        extra = token.count("~") + token.count("/")
        size = escaped_len(token, remaining + 1 - extra)
        if size is None:
            return None
        remaining -= size + extra - 1
        expanded = token.replace("~", "~0").replace("/", "~1")
        fragments.append("/" + json.dumps(expanded, ensure_ascii=True)[1:-1])
    return '"' + "".join(fragments) + '"'


# A report line can never exceed the whole report budget, so paths beyond this
# bound are dropped here instead of building an oversized escaped string.
_LINE_SLACK = 64


def plural(count, singular, plural_form=None):
    """Name one unit exactly; keep the established plural wording elsewhere."""
    if count == 1:
        return singular
    return plural_form or singular + "s"


def describe_structure(value, path=(), depth=2, level=0, max_items=DEFAULT_MAX_ITEMS):
    """Yield types and sizes only, with depth measured from the selected root."""
    if level == 0:
        selected = bounded_pointer(path, MAX_REPORT_BYTES - 1 - len("Selected path: "))
        if selected is None:
            yield TRUNCATION_NOTICE
            return
        yield f"Selected path: {selected}"
    kind = JSON_TYPES[type(value)]
    size = ""
    if kind in ("object", "array"):
        unit = "field" if kind == "object" else "item"
        size = f" ({len(value)} {plural(len(value), unit)})"
    label = (
        "Root" if level == 0 else bounded_pointer(path, MAX_REPORT_BYTES - _LINE_SLACK)
    )
    if label is None:
        yield TRUNCATION_NOTICE
        return
    yield f"{'  ' * level}{label}: {kind}{size}"
    if kind not in ("object", "array") or not value:
        return
    if level == depth:
        children = len(value)
        yield (
            f"{'  ' * (level + 1)}... (depth limit; "
            f"{children} {plural(children, 'child', 'children')} not shown)"
        )
        return
    if kind == "array" and len(value) > max_items:
        # Only arrays are capped, so object keys stay complete for navigation.
        for index in range(max_items):
            yield from describe_structure(
                value[index], (*path, index), depth, level + 1, max_items
            )
        omitted = len(value) - max_items
        yield (
            f"{'  ' * (level + 1)}"
            f"... (item limit; {omitted} {plural(omitted, 'item')} not shown)"
        )
        return
    children = (
        ((key, value[key]) for key in sorted(value))
        if kind == "object"
        else enumerate(value)
    )
    for key, child in children:
        yield from describe_structure(child, (*path, key), depth, level + 1, max_items)


def json_report(value, path=(), depth=2, max_items=DEFAULT_MAX_ITEMS):
    """Build a bounded structural report without exposing scalar contents."""
    selected = resolve_pointer(value, path)
    return bounded_join(
        chain(
            ("OFFLINE JSON INSPECTION",),
            describe_structure(selected, path, depth, max_items=max_items),
        ),
        "\n",
        limit=MAX_REPORT_BYTES - 1,
        notice=TRUNCATION_NOTICE,
    )


def describe_response(value):
    kind = JSON_TYPES[type(value)]
    if kind == "object":
        fields = len(value)
        yield f"Root: object ({fields} {plural(fields, 'field')})"
        for key in sorted(value):
            child = bounded_pointer((key,), MAX_REPORT_BYTES - _LINE_SLACK)
            if child is None:
                yield TRUNCATION_NOTICE
                return
            yield f"  {child}: {JSON_TYPES[type(value[key])]}"
    elif kind == "array":
        items = len(value)
        yield f"Root: array ({items} {plural(items, 'item')})"
    else:
        yield f"Root: {kind}"


def changes(before, after, path=()):
    old_kind = JSON_TYPES[type(before)]
    new_kind = JSON_TYPES[type(after)]
    if old_kind != new_kind:
        line = bounded_pointer(path, MAX_REPORT_BYTES - _LINE_SLACK)
        if line is None:
            yield TRUNCATION_NOTICE
            return
        yield f"Changed {line}: {old_kind} to {new_kind}"
    elif old_kind == "object":
        for key in sorted(before.keys() | after.keys()):
            child = (*path, key)
            if key in before and key in after:
                yield from changes(before[key], after[key], child)
                continue
            label = bounded_pointer(child, MAX_REPORT_BYTES - _LINE_SLACK)
            if label is None:
                yield TRUNCATION_NOTICE
                return
            if key not in before:
                yield f"Added {label} ({JSON_TYPES[type(after[key])]})"
            else:
                yield f"Removed {label} ({JSON_TYPES[type(before[key])]})"
    elif old_kind == "array":
        for index, (old, new) in enumerate(zip(before, after)):
            yield from changes(old, new, (*path, index))
        for index in range(len(after), len(before)):
            label = bounded_pointer((*path, index), MAX_REPORT_BYTES - _LINE_SLACK)
            if label is None:
                yield TRUNCATION_NOTICE
                return
            yield f"Removed {label} ({JSON_TYPES[type(before[index])]})"
        for index in range(len(before), len(after)):
            label = bounded_pointer((*path, index), MAX_REPORT_BYTES - _LINE_SLACK)
            if label is None:
                yield TRUNCATION_NOTICE
                return
            yield f"Added {label} ({JSON_TYPES[type(after[index])]})"
    elif before != after:
        line = bounded_pointer(path, MAX_REPORT_BYTES - _LINE_SLACK)
        if line is None:
            yield TRUNCATION_NOTICE
            return
        yield f"Changed {line} ({old_kind})"


def json_comparison_report(before, after, path=()):
    """Resolve both selections before rendering a byte-limited comparison report."""
    selected_before = resolve_pointer(before, path)
    selected_after = resolve_pointer(after, path)
    heading = "OFFLINE JSON COMPARISON"
    selected = bounded_pointer(path, MAX_REPORT_BYTES - 1 - len("Selected path: "))
    if selected is None:
        return f"{heading}\n{TRUNCATION_NOTICE}"
    differences = changes(selected_before, selected_after, path)
    first = next(differences, "No differences.")
    return bounded_join(
        chain(
            (
                heading,
                f"Selected path: {selected}",
                "JSON changes:",
                first,
            ),
            differences,
        ),
        "\n",
        limit=MAX_REPORT_BYTES - 1,
        notice=TRUNCATION_NOTICE,
    )


def snapshot_metadata(snapshot):
    return {
        "operation": snapshot["operation"],
        "apiweave_version": snapshot["apiweave_version"],
        **{field: snapshot["metadata"][field] for field in METADATA_FIELDS},
    }


def report_lines(before, after, *, structure=None):
    old_metadata = snapshot_metadata(before)
    if after is None:
        yield "OFFLINE RESPONSE SNAPSHOT"
        for field, value in old_metadata.items():
            yield f"{field}: {json.dumps(value, ensure_ascii=True)}"
        yield "Response structure:"
        if structure is None:
            yield from describe_response(before["response"])
        else:
            yield from structure
        return

    yield "OFFLINE RESPONSE COMPARISON"
    if before["operation"] != after["operation"]:
        yield "Warning: snapshots describe different operations."
    if URL_SNAPSHOT_OPERATION in (before["operation"], after["operation"]):
        yield (
            "Warning: url-get snapshots do not record request targets. "
            "Confirm that both responses came from the intended target."
        )
    new_metadata = snapshot_metadata(after)
    yield "Metadata changes:"
    changed = False
    for field, old in old_metadata.items():
        new = new_metadata[field]
        if old != new:
            changed = True
            yield f"  {field}: {json.dumps(old, ensure_ascii=True)} to {json.dumps(new, ensure_ascii=True)}"
    if not changed:
        yield "  None."
    yield "Response changes:"
    differences = changes(before["response"], after["response"])
    first = next(differences, None)
    if first is None:
        yield "  None."
    else:
        yield first
        yield from differences


def snapshot_report(before, after=None, *, path=None, depth=None, max_items=None):
    """Resolve the selection before rendering a byte-limited snapshot report."""
    structure = None
    if after is None and (
        path is not None or depth is not None or max_items is not None
    ):
        selected_path = () if path is None else path
        # Metadata can exhaust the report budget before any structure is shown.
        selected = resolve_pointer(before["response"], selected_path)
        structure = describe_structure(
            selected,
            selected_path,
            2 if depth is None else depth,
            max_items=DEFAULT_MAX_ITEMS if max_items is None else max_items,
        )
    return bounded_join(
        report_lines(before, after, structure=structure),
        "\n",
        limit=MAX_REPORT_BYTES - 1,
        notice=TRUNCATION_NOTICE,
    )
