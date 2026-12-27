"""Select and construct one anonymous GET or HEAD request from local OpenAPI."""

import re

from openapi_reader import (
    MAX_BYTES,
    OpenAPIError,
    array_value,
    object_value,
    read_local_bytes,
)
from response_snapshot import SnapshotError, check_depth, decode_json

UNRESERVED = re.compile(r"[A-Za-z0-9._~-]+")
PLACEHOLDER = re.compile(r"\{([A-Za-z0-9._~-]+)\}")
LITERAL_SEGMENT = re.compile(r"(?:[A-Za-z0-9._~!$&'()*+,=:@-]|%[0-9A-Fa-f]{2})+")
PERCENT_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
GENERATED_METHODS = ("GET", "HEAD")


def load_generation_spec(path):
    try:
        data = read_local_bytes(path, MAX_BYTES, OpenAPIError)
    except (OSError, ValueError):
        raise OpenAPIError(
            "Could not read the OpenAPI specification as a local regular file."
        ) from None
    if len(data) > MAX_BYTES:
        raise OpenAPIError("Document exceeds the 10 MiB size limit.")
    try:
        document = decode_json(data)
        check_depth(document, subject="OpenAPI document")
    except SnapshotError as error:
        raise OpenAPIError(str(error)) from None
    except RecursionError:
        raise OpenAPIError("OpenAPI JSON is nested too deeply.") from None
    except ValueError:
        raise OpenAPIError("Specification must contain valid UTF-8 JSON.") from None
    document = object_value(document, "the document root")
    version = document.get("openapi")
    if not isinstance(version, str) or not re.fullmatch(r"3\.[01]\.[0-9]+", version):
        raise OpenAPIError("Profile generation requires OpenAPI 3.0 or 3.1 JSON.")
    return document


def reject_reference(entry, field):
    if "$ref" in entry or "$dynamicRef" in entry:
        raise OpenAPIError(f"References in {field} are unsupported for generation.")


def select_operation(paths, method, documented_path):
    if documented_path not in paths:
        raise OpenAPIError("The exact documented path was not found.")
    item = object_value(paths[documented_path], "the selected path item")
    reject_reference(item, "the selected path item")
    # OpenAPI forbids equivalent templated paths with different placeholder names.
    template = PLACEHOLDER.sub("{}", documented_path)
    if template != documented_path and any(
        path != documented_path and PLACEHOLDER.sub("{}", path) == template
        for path in paths
    ):
        raise OpenAPIError("The selected templated path is ambiguous.")
    standard_key = method.lower()
    additional = object_value(
        item.get("additionalOperations", {}), "additionalOperations"
    )
    if any(key != standard_key and key.upper() == method for key in item) or any(
        key.upper() == method for key in additional
    ):
        raise OpenAPIError(
            "The selected method has an ambiguous or nonstandard definition."
        )
    if standard_key not in item:
        raise OpenAPIError("The selected standard operation was not found.")
    operation = object_value(item[standard_key], "the selected operation")
    reject_reference(operation, "the selected operation")
    return item, operation


def check_anonymous_request(security, operation):
    requirements = array_value(security, "effective security")
    for requirement in requirements:
        for name, scopes in object_value(requirement, "security requirement").items():
            if (
                not re.fullmatch(r"[A-Za-z0-9._-]+", name)
                or not isinstance(scopes, list)
                or not all(isinstance(scope, str) for scope in scopes)
            ):
                raise OpenAPIError("Malformed effective security declaration.")
    if requirements and {} not in requirements:
        raise OpenAPIError("The selected operation requires authentication.")

    if "requestBody" in operation:
        body = object_value(operation["requestBody"], "the request body")
        reject_reference(body, "the request body")
        required = body.get("required", False)
        if not isinstance(required, bool):
            raise OpenAPIError("Request body required must be a boolean.")
        if required:
            raise OpenAPIError("The selected operation requires a request body.")


def declared_parameters(section):
    parameters = {}
    for entry in array_value(section.get("parameters", []), "parameters"):
        parameter = object_value(entry, "a parameter")
        reject_reference(parameter, "parameter declarations")
        name, location = parameter.get("name"), parameter.get("in")
        if not isinstance(name, str) or not name or "=" in name:
            raise OpenAPIError("Expected a nonempty parameter name without '='.")
        if not isinstance(location, str) or not location:
            raise OpenAPIError("Expected a nonempty parameter location.")
        if not isinstance(parameter.get("required", False), bool):
            raise OpenAPIError("Parameter required must be a boolean.")
        key = location, name
        if key in parameters:
            raise OpenAPIError("Duplicate parameter declaration in one parameter list.")
        parameters[key] = parameter
    return parameters


def check_schema_references(value):
    if isinstance(value, dict):
        reject_reference(value, "a selected parameter schema")
        # Literal data and unused schema definitions cannot affect construction.
        for key, child in value.items():
            if key.startswith("x-") or key in {
                "default",
                "example",
                "examples",
                "enum",
                "const",
                "$defs",
                "definitions",
            }:
                continue
            # These keys contain names mapped to schemas, not schema keywords.
            if key in {
                "properties",
                "patternProperties",
                "dependentSchemas",
                "dependencies",
            } and isinstance(child, dict):
                for schema in child.values():
                    check_schema_references(schema)
            else:
                check_schema_references(child)
    elif isinstance(value, list):
        for child in value:
            check_schema_references(child)


def check_parameter_value(parameter, value, location):
    style = "simple" if location == "path" else "form"
    if (
        parameter.get("style", style) != style
        or not isinstance(parameter.get("explode", False), bool)
        or parameter.get("allowReserved", False) is not False
        or "content" in parameter
    ):
        raise OpenAPIError("Unsupported parameter serialization for generation.")
    schema = object_value(parameter.get("schema"), "an inline parameter schema")
    check_schema_references(schema)
    kind = schema.get("type")
    if kind not in ("string", "integer", "boolean"):
        raise OpenAPIError("Parameter schema type must be string, integer, or boolean.")
    if kind == "integer" and not re.fullmatch(r"[+-]?[0-9]+", value):
        raise OpenAPIError(
            "An integer parameter requires signed or unsigned ASCII digits."
        )
    if kind == "boolean" and value not in ("true", "false"):
        raise OpenAPIError("A boolean parameter requires true or false.")


def path_segments(path):
    if not path.startswith("/") or "//" in path:
        raise OpenAPIError("Expected an absolute path without repeated slashes.")
    return path[1:].split("/")


def check_literal_segment(segment):
    if not segment:  # The root or an explicit trailing slash.
        return
    if not LITERAL_SEGMENT.fullmatch(segment):
        raise OpenAPIError("Malformed or unsupported literal path segment.")
    # Only unreserved escapes are safe to preserve across path decoders.
    escapes = PERCENT_ESCAPE.findall(segment)
    if any(not UNRESERVED.fullmatch(chr(int(escape, 16))) for escape in escapes):
        raise OpenAPIError(
            "Only URI-unreserved percent escapes are supported in literal paths."
        )
    if re.sub(r"%2e", ".", segment, flags=re.IGNORECASE) in (".", ".."):
        raise OpenAPIError("Dot segments are not allowed in paths.")


def path_for_comparison(path):
    def unescape(match):
        character = chr(int(match[1], 16))
        return character if UNRESERVED.fullmatch(character) else match[0]

    return PERCENT_ESCAPE.sub(unescape, path)


def construct_operation_path(
    document, method, documented_path, path_values, query_values, *, limit
):
    """Validate the selected operation and substitute only whole path segments."""
    paths = object_value(document.get("paths"), "paths")
    item, operation = select_operation(paths, method, documented_path)
    check_anonymous_request(
        operation.get("security", document.get("security", [])), operation
    )
    effective = declared_parameters(item) | declared_parameters(operation)
    segments = path_segments(documented_path)
    placeholders = {
        match[1] for segment in segments if (match := PLACEHOLDER.fullmatch(segment))
    }
    if placeholders != {name for location, name in effective if location == "path"}:
        raise OpenAPIError("Path placeholders and declared path parameters must match.")

    for location, supplied in (("path", path_values), ("query", query_values)):
        for name, value in supplied.items():
            parameter = effective.get((location, name))
            if parameter is None:
                raise OpenAPIError(f"Supplied {location} parameter is not declared.")
            check_parameter_value(parameter, value, location)
    for (location, name), parameter in effective.items():
        required = parameter.get("required", False)
        if location == "path" and not required:
            raise OpenAPIError("Path parameters must declare required: true.")
        if required:
            if location not in ("path", "query"):
                raise OpenAPIError(
                    "Required parameters outside path and query are unsupported."
                )
            if name not in (path_values if location == "path" else query_values):
                raise OpenAPIError(f"Missing a required {location} parameter.")

    for index, segment in enumerate(segments):
        match = PLACEHOLDER.fullmatch(segment)
        if match:
            value = path_values[match[1]]
            if not UNRESERVED.fullmatch(value) or value in (".", ".."):
                raise OpenAPIError(
                    "Path parameter values must be nonempty URI-unreserved ASCII and not dot segments."
                )
            segments[index] = value
        else:
            check_literal_segment(segment)
    # Bound repeated substitutions before allocating the completed path.
    if sum(len(segment) + 1 for segment in segments) > limit:
        raise OpenAPIError("Constructed URL exceeds the 8 KiB limit.")
    path = "/" + "/".join(segments)
    if placeholders:
        comparable = path_for_comparison(path)
        # A concrete path takes precedence regardless of which methods it declares.
        if any(
            other != documented_path and path_for_comparison(other) == comparable
            for other in paths
        ):
            raise OpenAPIError(
                "The substituted path matches a different concrete documented path."
            )
    return path
