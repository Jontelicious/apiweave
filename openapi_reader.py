"""Read and describe a local OpenAPI JSON document."""

import json
import os
import re
import stat
from itertools import islice
from textwrap import fill

MAX_BYTES = 10 * 1024 * 1024
MAX_REPORT_BYTES = 256 * 1024
MAX_DETAIL_BYTES = 4 * 1024
HTTP_METHODS = {
    "get",
    "put",
    "post",
    "delete",
    "options",
    "head",
    "patch",
    "trace",
    "query",
}
HTTP_METHODS_UPPER = {method.upper() for method in HTTP_METHODS}


class OpenAPIError(ValueError):
    """The document could not be inspected."""


def object_value(value, field):
    if not isinstance(value, dict):
        raise OpenAPIError(f"Expected an object for {field}.")
    return value


def array_value(value, field):
    if not isinstance(value, list):
        raise OpenAPIError(f"Expected an array for {field}.")
    return value


def text(value, field):
    if not isinstance(value, str):
        raise OpenAPIError(f"Expected text for {field}.")
    safe = "".join(
        char if char.isprintable() else ascii(char)[1:-1] for char in value[:160]
    )
    return safe[:160] + "..." if len(value) > 160 or len(safe) > 160 else safe


def escaped_len(text, limit):
    """Return the exact quoted ASCII JSON length, or None if over budget."""
    size = len(text) + 2
    if size > limit:
        return None
    for char in text:
        code = ord(char)
        if char in '"\\\b\t\n\f\r':
            size += 1
        elif code < 0x20 or code >= 0x7F:
            # ensure_ascii uses two \uXXXX escapes above the BMP.
            size += 11 if code > 0xFFFF else 5
        if size > limit:
            return None
    return size


def bounded_join(
    values, separator, limit=MAX_DETAIL_BYTES, notice="... (details truncated)"
):
    parts = []
    remaining = limit - len(notice) - len(separator)
    for value in values:
        if value.isascii():
            size = len(value) + len(separator)
        else:
            size = len(value.encode("utf-8")) + len(separator)
        if size > remaining:
            parts.append(notice)
            break
        parts.append(value)
        remaining -= size
    return separator.join(parts)


def invalid_constant(value):
    raise OpenAPIError(f"Invalid JSON constant: {value}.")


def read_local_bytes(path, limit, error_type):
    # Nonblocking open lets us reject pipes before attempting to read them.
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise error_type("Expected a regular local file.")
        with os.fdopen(descriptor, "rb", closefd=False) as file:
            return file.read(limit + 1)
    finally:
        os.close(descriptor)


def load_openapi(path):
    data = read_local_bytes(path, MAX_BYTES, OpenAPIError)
    if len(data) > MAX_BYTES:
        raise OpenAPIError("Document exceeds the 10 MiB size limit.")
    try:
        document = json.loads(data, parse_constant=invalid_constant)
    except json.JSONDecodeError as error:
        raise OpenAPIError(
            f"Invalid JSON at line {error.lineno}, column {error.colno}."
        ) from error
    except UnicodeError as error:
        raise OpenAPIError("Invalid JSON text encoding.") from error
    except RecursionError as error:
        raise OpenAPIError("JSON is nested too deeply.") from error
    except OpenAPIError:
        raise
    except ValueError as error:
        raise OpenAPIError(
            "JSON contains a number that could not be parsed."
        ) from error

    document = object_value(document, "the document root")
    version = document.get("openapi")
    if not isinstance(version, str) or not re.fullmatch(
        r"3\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.+-]+)?", version
    ):
        raise OpenAPIError("Expected an OpenAPI 3.x document.")
    if version.startswith("3.0.") and "paths" not in document:
        raise OpenAPIError("OpenAPI 3.0 requires a paths object.")
    return document


def reference(value):
    if "$ref" in value:
        return "ref " + text(value["$ref"], "$ref")
    return ""


def schema_label(schema):
    if isinstance(schema, bool):
        return "any value" if schema else "no value allowed"
    schema = object_value(schema, "schema")
    kind = schema.get("type")
    if isinstance(kind, list):
        return bounded_join((text(value, "schema type") for value in kind), " | ")
    if kind is not None:
        return text(kind, "schema type")
    return reference(schema)


def media_labels(section):
    for name, value in object_value(section.get("content", {}), "content").items():
        media = object_value(value, "media type entry")
        label = text(name, "media type")
        if isinstance(media.get("schema"), dict):
            ref = reference(media["schema"])
            if ref:
                label += f" ({ref})"
        yield label


def content_types(section):
    return bounded_join(media_labels(section), ", ")


def parameters(section):
    for value in array_value(section.get("parameters", []), "parameters"):
        parameter = object_value(value, "parameter")
        ref = reference(parameter)
        if ref:
            yield None, ref
            continue
        name, location = parameter.get("name"), parameter.get("in")
        label = text(name, "parameter name")
        details = [text(location, "parameter location")]
        kind = schema_label(parameter.get("schema", {})) or content_types(parameter)
        if kind:
            details.append(kind)
        if parameter.get("required") is True:
            details.append("required")
        yield (name, location), f"{label} ({', '.join(details)})"


def servers(section):
    for value in array_value(section.get("servers", []), "servers"):
        server = object_value(value, "server")
        url = text(server.get("url"), "server URL")
        description = text(server.get("description", ""), "server description")
        yield f"{url} ({description})" if description else url


def security_schemes(requirement):
    for name, scopes in object_value(requirement, "security requirement").items():
        scheme = text(name, "security scheme name")
        scopes = array_value(scopes, "security scopes")
        if scopes:
            scope_names = bounded_join(
                (text(scope, "security scope") for scope in scopes), ", "
            )
            scheme += f" [{scope_names}]"
        yield scheme


def security_label(security):
    alternatives = (
        bounded_join(security_schemes(value), " AND ") or "anonymous"
        for value in array_value(security, "security")
    )
    return bounded_join(alternatives, " OR ") or "none required"


def detail(label, value):
    return fill(
        f"  {label}: {value}",
        width=80,
        subsequent_indent="    ",
        break_long_words=False,
        break_on_hyphens=False,
    )


def response_labels(operation):
    entries = object_value(operation.get("responses", {}), "responses")
    for code, value in entries.items():
        response = object_value(value, "response")
        media = reference(response) or content_types(response)
        yield f"{text(code, 'response status')} {media}".rstrip()


def operation_lines(operation, shared_parameters):
    for key, value in parameters(operation):
        override = (
            " [overrides path-level parameter]" if key in shared_parameters else ""
        )
        yield f"  Parameter: {value}{override}"
    yield from (f"  Operation server: {server}" for server in servers(operation))
    if "security" in operation:
        yield detail("Operation security", security_label(operation["security"]))
    if "requestBody" in operation:
        body = object_value(operation["requestBody"], "requestBody")
        media = reference(body) or content_types(body) or "no media types declared"
        required = " (required)" if body.get("required") is True else ""
        yield detail("Request body", media + required)
    responses = bounded_join(response_labels(operation), "; ")
    if responses:
        yield detail("Responses", responses)


def path_items(paths):
    for path, value in paths.items():
        if path.startswith("x-"):
            continue
        if not path.startswith("/"):
            raise OpenAPIError("Expected paths to start with '/'.")
        yield path, object_value(value, "path item")


def operations(item):
    for method, value in item.items():
        if method in HTTP_METHODS:
            yield method.upper(), object_value(value, "operation")
    additional = object_value(
        item.get("additionalOperations", {}), "additionalOperations"
    )
    for method, value in additional.items():
        yield method, object_value(value, "operation")


def method_matches(method, wanted):
    """Standard methods match in any case; custom names match exactly."""
    if wanted.upper() in HTTP_METHODS_UPPER:
        return method.upper() == wanted.upper()
    return method == wanted


def count_operations(paths, method=None, path_filter=None):
    total = matched = 0
    for documented_path, item in path_items(paths):
        for name, _ in operations(item):
            total += 1
            if (path_filter is None or documented_path == path_filter) and (
                method is None or method_matches(name, method)
            ):
                matched += 1
    return total, matched


def describe_paths(paths, method=None, path_filter=None):
    for path, item in path_items(paths):
        if path_filter is not None and path != path_filter:
            continue
        matching = [
            (name, operation)
            for name, operation in operations(item)
            if method is None or method_matches(name, method)
        ]
        # Skip path-level metadata when the filters select none of its operations.
        if (method is not None or path_filter is not None) and not matching:
            continue
        path = text(path, "path")
        yield from (f"\n{path}  Path server: {server}" for server in servers(item))
        ref = reference(item)
        if ref:
            yield f"\n{path}  {ref}"
        shared_parameters = set()
        if item.get("parameters"):
            yield f"\n{path}  Shared parameters"
        for key, label in parameters(item):
            if key is not None:
                shared_parameters.add(key)
            yield f"  Path-level parameter: {label}"
        for name, operation in matching:
            summary = text(operation.get("summary", ""), "operation summary")
            heading = f"\n{text(name, 'HTTP method')} {path}"
            yield f"{heading}  {summary}" if summary else heading
            yield from operation_lines(operation, shared_parameters)


def scheme_details(value):
    scheme = object_value(value, "security scheme")
    ref = reference(scheme)
    if ref:
        return ref
    kind = text(scheme.get("type"), "security scheme type")
    if kind == "http" and "scheme" in scheme:
        return f"{kind} {text(scheme['scheme'], 'HTTP authentication scheme')}"
    if kind == "apiKey":
        location = text(scheme.get("in"), "API key location")
        name = text(scheme.get("name"), "API key name")
        return f"{kind}, {location} {name}"
    return kind


def component_lines(components):
    for kind, entries in components.items():
        if kind.startswith("x-"):
            continue
        entries = object_value(entries, "component group")
        names = []
        for name, value in islice(entries.items(), 8):
            name = text(name, "component name")
            if kind == "securitySchemes":
                name += f" ({scheme_details(value)})"
            names.append(name)
        if len(entries) > len(names):
            names.append(f"+{len(entries) - len(names)} more")
        yield detail(text(kind, "component group"), ", ".join(names) or "(empty)")


def report_lines(document, method=None, path_filter=None):
    info = object_value(document.get("info"), "info")
    title = text(info.get("title"), "info.title")
    api_version = text(info.get("version"), "info.version")
    spec_version = text(document["openapi"], "openapi")
    paths = object_value(document.get("paths", {}), "paths")
    total, matched = count_operations(paths, method, path_filter)
    yield f"{title} | API version {api_version} | OpenAPI {spec_version}"
    if method is None and path_filter is None:
        yield f"Operations: {total}"
    else:
        yield f"Operations: {matched} of {total} match the given filters."
        if not matched:
            yield "No matching operations."
    yield from (f"Declared server: {server}" for server in servers(document))
    if not document.get("servers"):
        yield "No servers declared."
    if "security" in document:
        yield f"Default security: {security_label(document['security'])}"
    yield from describe_paths(paths, method, path_filter)
    components = object_value(document.get("components", {}), "components")
    if components:
        yield "\nComponents:"
        yield from component_lines(components)


def inspect_openapi(path, method=None, path_filter=None):
    footer = "\n\nDocumented behavior only. No requests sent."
    overview = bounded_join(
        report_lines(load_openapi(path), method, path_filter),
        "\n",
        limit=MAX_REPORT_BYTES - len(footer) - 1,
        notice="\nReport truncated at the 256 KiB overview limit.",
    )
    return overview + footer
