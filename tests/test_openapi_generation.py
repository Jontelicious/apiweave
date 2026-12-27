import errno
import json
import os
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.parse import parse_qsl

from test_url_request import loopback_server, run_cli

import apiweave

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "openapi-catalogue.json"
PATH = "/products/{id}"


def parameter(name, location="query", kind="string", **fields):
    return {"name": name, "in": location, "schema": {"type": kind}, **fields}


class OpenAPIGenerationTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.spec = directory / "spec.json"
        self.output = directory / "request.json"
        self.document = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        self.item = self.document["paths"][PATH]
        self.operation = self.item["get"]

    def command(self, **overrides):
        options = {
            "openapi": self.spec,
            "openapi-method": "GET",
            "openapi-path": PATH,
            "base-url": "https://api.example.com/v1",
            "path-param": "id=42",
            "generate-profile": self.output,
            **overrides,
        }
        return [
            f"--{name}={value}" for name, value in options.items() if value is not None
        ]

    def offline_cli(self, *args):
        with (
            patch(
                "socket.socket", side_effect=AssertionError("Generation used a socket")
            ),
            patch(
                "socket.getaddrinfo", side_effect=AssertionError("Generation used DNS")
            ),
        ):
            return run_cli(*args)

    def generate(self, *args, **overrides):
        self.spec.write_text(json.dumps(self.document), encoding="utf-8")
        return self.offline_cli(*self.command(**overrides), *args)

    def assert_rejected(self, result, detail, *, status=1):
        code, stdout, stderr = result
        self.assertEqual(code, status, stderr)
        self.assertEqual(stdout, "")
        self.assertIn(detail, " ".join(stderr.split()))
        self.assertFalse(self.output.exists())
        self.assertNotIn("sensitive-fixture-value", stderr)

    def read_profile(self):
        document = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual(document["schema"], "apiweave-request-v1")
        return document["request"]

    def test_get_overrides_base_path_and_query_order(self):
        self.document["openapi"] = "3.0.4"
        self.document["servers"] = [{"url": "https://ignored.example/{variable}"}]
        self.item["parameters"] += [
            parameter("language", kind="boolean", required=True)
        ]
        self.operation["parameters"] += [
            parameter(
                "available", kind="boolean", required=True, style="form", explode=True
            ),
            parameter("count", kind="integer", required=True),
            parameter("id"),
            parameter("omitted", default="ignored"),
        ]
        self.operation["parameters"][0]["schema"]["enum"] = ["ignored"]
        status, stdout, stderr = self.generate(
            "--param=available=false",
            "--param=language=en",
            "--param=count=+002",
            "--param=id=a=b & café",
            **{"base-url": "https://API.example.com:8443/v1/~store/"},
        )
        self.assertEqual(status, 0, stderr)
        self.assertEqual(stdout, "")
        self.assertIn("Created a local request profile. No requests were sent.", stderr)
        self.assertEqual(
            self.read_profile(),
            {
                "method": "GET",
                "url": "https://API.example.com:8443/v1/~store/products/42",
                "params": [
                    ["available", "false"],
                    ["language", "en"],
                    ["count", "+002"],
                    ["id", "a=b & café"],
                ],
            },
        )
        self.assertNotIn("https://", stderr)

    def test_head_fixed_path_and_legacy_prefixes(self):
        self.document["paths"]["/products/%7Ecatalogue/"] = {
            "head": {"parameters": [parameter("language")]},
        }
        args = {
            "openapi-method": "head",
            "openapi-path": "/products/%7Ecatalogue/",
            "path-param": None,
            "base-url": "http://[::1]:8080/",
        }
        self.spec.write_text(json.dumps(self.document), encoding="utf-8")
        command = [
            token.replace("--openapi-method=", "--openapi-m=", 1).replace(
                "--openapi-path=", "--openapi-p=", 1
            )
            for token in self.command(**args)
        ]
        status, _, stderr = self.offline_cli(*command, "--pa", "language=")
        self.assertEqual(status, 0, stderr)
        self.assertEqual(
            self.read_profile(),
            {
                "method": "HEAD",
                "url": "http://[::1]:8080/products/%7Ecatalogue/",
                "params": [["language", ""]],
            },
        )

    def test_explicit_singletons_and_incompatible_options(self):
        for option in (
            "openapi",
            "openapi-method",
            "openapi-path",
            "base-url",
            "generate-profile",
        ):
            for args in (
                [*self.command(**{option: None}), "--path-param=id=42"],
                [
                    *self.command(),
                    next(
                        arg for arg in self.command() if arg.startswith(f"--{option}=")
                    ),
                ],
            ):
                with self.subTest(
                    option=option, count=sum(a.startswith(f"--{option}=") for a in args)
                ):
                    detail = (
                        "require --generate-profile"
                        if not any(
                            arg.startswith("--generate-profile=") for arg in args
                        )
                        else "requires exactly one"
                    )
                    self.assert_rejected(self.offline_cli(*args), detail, status=2)
        for extra in (
            "--header-env=X=SECRET",
            "--inspect",
            "--save-response=other.json",
            "--depth=1",
        ):
            with self.subTest(extra=extra):
                self.assert_rejected(
                    self.offline_cli(*self.command(), extra), "accepts only", status=2
                )
        self.assert_rejected(
            self.offline_cli(*self.command(**{"openapi-method": "POST"})),
            "GET or HEAD",
            status=2,
        )
        self.assert_rejected(
            self.offline_cli(*self.command(), "--profile=other.json"),
            "invalid use",
            status=2,
        )

    def test_supplied_parameter_validation(self):
        for extra, overrides, detail, status in (
            (("--param=language",), {}, "NAME=VALUE", 2),
            (("--param==sensitive-fixture-value",), {}, "nonempty name", 2),
            (("--param=language=en", "--param=language=fr"), {}, "repeats", 2),
            (("--path-param=id=43",), {}, "repeats", 2),
            (("--param=Language=sensitive-fixture-value",), {}, "not declared", 1),
            (("--path-param=other=43",), {}, "not declared", 1),
            (("--param=X-API-Key=sensitive-fixture-value",), {}, "credential-like", 2),
            (
                ("--path-param=access_token=sensitive-fixture-value",),
                {},
                "credential-like",
                2,
            ),
            (
                ("--param=language=sensitive-fixture-value\u202e",),
                {},
                "control or invalid",
                1,
            ),
            ((), {"path-param": "id=sensitive-fixture-value"}, "integer parameter", 1),
            ((), {"path-param": None}, "required path", 1),
        ):
            with self.subTest(detail=detail, status=status):
                self.assert_rejected(
                    self.generate(*extra, **overrides), detail, status=status
                )
        self.operation["parameters"] = [
            parameter("language", kind="boolean", required=True)
        ]
        self.operation["parameters"][0]["schema"]["default"] = True
        self.assert_rejected(self.generate(), "required query")
        self.assert_rejected(
            self.generate("--param=language=True"), "boolean parameter"
        )

    def test_parameter_declarations_and_unsupported_serialization(self):
        for override in (
            {"style": "deepObject"},
            {"explode": "true"},
            {"allowReserved": True},
            {"content": {"application/json": {}}},
            {"schema": {"type": "array"}},
            {"schema": {"type": "object"}},
            {"schema": {"type": ["string", "null"]}},
        ):
            with self.subTest(field=next(iter(override))):
                self.operation["parameters"] = [parameter("language") | override]
                detail = (
                    "Parameter schema type"
                    if "schema" in override
                    else "Unsupported parameter serialization"
                )
                self.assert_rejected(self.generate("--param=language=en"), detail)
        self.operation["parameters"] = [parameter("language", required="false")]
        self.assert_rejected(self.generate(), "required must be a boolean")
        self.operation["parameters"] = [parameter("language"), parameter("language")]
        self.assert_rejected(self.generate(), "Duplicate parameter declaration")
        self.operation["parameters"] = []
        self.item["parameters"] *= 2
        self.assert_rejected(self.generate(), "Duplicate parameter declaration")

    def test_required_unsupported_parameters_and_optional_omission(self):
        for location in ("header", "cookie", "formData"):
            with self.subTest(location=location):
                self.operation["parameters"] = [
                    parameter("test", location, required=True)
                ]
                self.assert_rejected(
                    self.generate(), "Required parameters outside path and query"
                )
        self.operation["parameters"] = [
            parameter("optional", "header", kind="array"),
            parameter("optional", "cookie", kind="object"),
            parameter("optional", kind="array"),
        ]
        status, _, stderr = self.generate()
        self.assertEqual(status, 0, stderr)
        self.assertEqual(self.read_profile()["params"], [])

    def test_references_affecting_construction_are_rejected(self):
        reference = {"$ref": "https://unreachable.example/sensitive-fixture-value"}
        self.item.update(reference)
        self.assert_rejected(self.generate(), "selected path item")
        del self.item["$ref"]
        self.operation["parameters"] = [reference]
        self.assert_rejected(self.generate(), "parameter declarations")
        for schema in (
            reference,
            {"type": "string", "allOf": [reference]},
            {"$dynamicRef": "#name"},
        ):
            with self.subTest(schema=schema.keys()):
                self.operation["parameters"] = [
                    parameter("language") | {"schema": schema}
                ]
                self.assert_rejected(
                    self.generate("--param=language=en"), "selected parameter schema"
                )
        self.operation["requestBody"] = reference
        self.assert_rejected(self.generate(), "References in the request body")

    def test_schema_extensions_are_ignored_but_property_schemas_are_checked(self):
        schema = {
            "type": "string",
            "x-display": {"$ref": "label"},
            "allOf": [{"x-editor": {"$dynamicRef": "hint"}}],
        }
        self.operation["parameters"] = [parameter("language") | {"schema": schema}]
        schema["allOf"][0]["properties"] = {"x-name": {"$ref": "#/actual-schema"}}
        self.assert_rejected(
            self.generate("--param=language=en"), "selected parameter schema"
        )
        del schema["allOf"][0]["properties"]
        status, _, stderr = self.generate("--param=language=en")
        self.assertEqual(status, 0, stderr)
        self.assertEqual(self.read_profile()["params"], [["language", "en"]])

    def test_anonymous_security_and_optional_body(self):
        self.document["security"] = [{"token": []}]
        self.operation["responses"]["200"] = {"$ref": "#/components/responses/product"}
        self.document["components"] = {
            "responses": {"product": {"$ref": "https://unused.example/product"}}
        }
        self.operation["requestBody"] = {"required": False}
        self.assert_rejected(self.generate(), "requires authentication")
        for security in ([], [{"token": []}, {}]):
            with self.subTest(security=security):
                self.operation["security"] = security
                status, _, stderr = self.generate()
                self.assertEqual(status, 0, stderr)
                self.assertEqual(set(self.read_profile()), {"method", "url", "params"})
                self.output.unlink()
        del self.operation["security"]
        self.document["security"] = [{}]
        status, _, stderr = self.generate()
        self.assertEqual(status, 0, stderr)

    def test_malformed_effective_security_and_required_body(self):
        for security in (
            None,
            {},
            [None],
            [{"token": "scope"}, {}],
            [{"token": [1]}, {}],
            [{"bad name": []}, {}],
        ):
            with self.subTest(security=security):
                self.operation["security"] = security
                self.assert_rejected(self.generate(), "security")
        self.operation["security"] = []
        self.operation["requestBody"] = {"required": True}
        self.assert_rejected(self.generate(), "requires a request body")
        self.operation["requestBody"] = {"required": 0}
        self.assert_rejected(self.generate(), "required must be a boolean")

    def test_operation_must_exist_and_be_unambiguous(self):
        self.assert_rejected(
            self.generate(**{"openapi-path": "/products/42"}), "exact documented path"
        )
        self.item["GET"] = self.operation
        self.assert_rejected(self.generate(), "ambiguous")
        del self.item["GET"]
        self.item["additionalOperations"] = {"GET": self.operation}
        self.assert_rejected(self.generate(), "ambiguous")
        del self.item["additionalOperations"]
        self.document["paths"]["/products/{other}"] = {}
        self.assert_rejected(self.generate(), "templated path is ambiguous")
        del self.document["paths"]["/products/{other}"]
        del self.item["get"]
        self.assert_rejected(self.generate(), "standard operation was not found")

    def test_substituted_path_cannot_select_a_concrete_path(self):
        self.item["parameters"] = [parameter("id", "path", required=True)]
        for path, operations in (
            ("/products/current", {"get": {}}),
            ("/products/%63urrent", {"get": {}}),
            ("/products/current", {"get": {"security": [{"token": []}]}}),
            ("/products/current", {"head": {}}),
        ):
            with self.subTest(path=path, operations=operations):
                self.document["paths"] = {PATH: self.item, path: operations}
                try:
                    self.assert_rejected(
                        self.generate(**{"path-param": "id=current"}),
                        "matches a different concrete documented path",
                    )
                finally:
                    self.output.unlink(missing_ok=True)

    def test_collision_comparison_preserves_literal_escapes_in_generated_path(self):
        path = "/products/%7ecatalogue/{id}"
        concrete = "/products/~catalogue/42"
        self.document["paths"] = {path: self.item, concrete: {"get": {}}}
        self.assert_rejected(
            self.generate(**{"openapi-path": path}),
            "matches a different concrete documented path",
        )
        status, _, stderr = self.generate(
            **{"openapi-path": path, "path-param": "id=43"}
        )
        self.assertEqual(status, 0, stderr)
        self.assertEqual(
            self.read_profile()["url"],
            "https://api.example.com/v1/products/%7ecatalogue/43",
        )

    def test_paths_reject_ambiguous_segments_and_substitutions(self):
        for value in ("", ".", "..", "a/b", r"a\b", "%2f", "café", "a\x1f", "a+b"):
            with self.subTest(value=value):
                self.item["parameters"] = [parameter("id", "path", required=True)]
                self.assert_rejected(
                    self.generate(**{"path-param": f"id={value}"}),
                    "URI-unreserved",
                )
        for path in (
            "//elsewhere/{id}",
            "/a//b/{id}",
            "/a/../{id}",
            "/a/.%2E/{id}",
            "/a/%2F/{id}",
            "/a/%5C/{id}",
            "/a/%252e/{id}",
            "/a/%ZZ/{id}",
            "/a/..;x/{id}",
            "/a?b/{id}",
            "/a#b/{id}",
            "/a/{id}/suffix-{id}",
            "/{other}",
        ):
            with self.subTest(path=path):
                self.document["paths"] = {path: self.item}
                self.assert_rejected(self.generate(**{"openapi-path": path}), "path")
        self.document["paths"] = {PATH: self.item}
        self.item["parameters"][0]["required"] = False
        self.assert_rejected(self.generate(), "must declare required: true")

    def test_invalid_base_url(self):
        for base in (
            "relative/v1",
            "ftp://api.example.com/v1",
            "https://api.example.com:0",
            "https://user:sensitive-fixture-value@api.example.com",
            "https://api.example.com?",
            "https://api.example.com#",
            "https://api.example.com/{version}",
            "https://api.example.com/v1//nested",
            "https://api.example.com/v1/..",
            "https://api.example.com/%2f",
            "https://api.example.com/%252e",
        ):
            with self.subTest(base=base):
                code, stdout, stderr = self.generate(**{"base-url": base})
                self.assertEqual(code, 2, stderr)
                self.assertEqual(stdout, "")
                self.assertFalse(self.output.exists())
                self.assertNotIn("sensitive-fixture-value", stderr)

    def test_strict_json_input_and_bounded_regular_file(self):
        for data, detail in (
            (b'{"sensitive-fixture-value":}', "valid UTF-8 JSON"),
            (b'{"paths":{},"paths":{}}', "Duplicate JSON object key"),
            (b'{"unused":NaN}', "numbers must be finite"),
            (b'{"unused":1e9999}', "numbers must be finite"),
            (b"\xff", "valid UTF-8 JSON"),
            (b"[" * 513 + b"0" + b"]" * 513, "nested too deeply"),
            (b" " * (10 * 1024 * 1024 + 1), "10 MiB"),
        ):
            with self.subTest(detail=detail):
                self.spec.write_bytes(data)
                self.assert_rejected(self.offline_cli(*self.command()), detail)
        self.document["openapi"] = "3.2.0"
        self.assert_rejected(self.generate(), "OpenAPI 3.0 or 3.1")
        self.spec.unlink()
        os.mkfifo(self.spec)
        self.assert_rejected(self.offline_cli(*self.command()), "local regular file")

    def test_request_and_profile_limits(self):
        entries = [parameter(f"opt{index}") for index in range(33)]
        self.operation["parameters"] += entries
        self.assert_rejected(
            self.generate(*(f"--param={entry['name']}=one" for entry in entries)),
            "count or request-target limit",
        )
        self.assert_rejected(
            self.generate("--param=language=" + "%" * 3000),
            "Encoded request target",
        )
        self.assert_rejected(
            self.generate("--param=language=" + "a" * (128 * 1024)),
            "128 KiB",
        )
        self.assert_rejected(
            self.generate(**{"path-param": "id=" + "1" * 8192}),
            "Constructed URL",
        )

    def test_publication_permissions_and_destination_integrity(self):
        status, _, stderr = self.generate()
        self.assertEqual(status, 0, stderr)
        original = self.output.read_bytes()
        self.assertEqual(S_IMODE(self.output.stat().st_mode) & ~0o600, 0)
        code, _, stderr = self.generate()
        self.assertEqual(code, 1, stderr)
        self.assertIn("destination already exists", stderr)
        self.assertEqual(self.output.read_bytes(), original)
        self.output.unlink()

        for target in (self.spec, self.output.with_name("missing.json")):
            with self.subTest(target=target.name):
                self.output.symlink_to(target)
                code, _, stderr = self.generate()
                self.assertEqual(code, 1, stderr)
                self.assertIn("destination already exists", stderr)
                self.assertEqual(self.output.readlink(), target)
                self.output.unlink()
        self.assert_rejected(
            self.generate(
                **{"generate-profile": self.output.parent / "missing" / "request.json"}
            ),
            "parent directory must exist",
        )
        self.assertFalse((self.output.parent / "missing").exists())

    def test_partial_write_and_publication_race(self):
        @contextmanager
        def failing_file(*args, **kwargs):
            with open(*args, **kwargs) as file:

                def partial_write(_text):
                    file.write("{")
                    raise OSError(errno.ENOSPC, "fixture full")

                yield Mock(write=partial_write)

        with patch("apiweave.open", create=True, side_effect=failing_file):
            self.assert_rejected(self.generate(), "Check directory permissions")
        self.assertEqual(list(self.output.parent.glob(".apiweave-*")), [])

        link = os.link

        def competing_writer(source, destination, **kwargs):
            (stage,) = self.output.parent.glob(".apiweave-*")
            self.assertEqual(
                json.loads((stage / source).read_bytes())["schema"],
                "apiweave-request-v1",
            )
            (self.output.parent / destination).write_text(
                "first writer", encoding="utf-8"
            )
            link(source, destination, **kwargs)

        with patch("apiweave.os.link", side_effect=competing_writer):
            code, _, stderr = self.generate()
        self.assertEqual(code, 1, stderr)
        self.assertIn("destination already exists", stderr)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "first writer")
        self.assertEqual(list(self.output.parent.glob(".apiweave-*")), [])

    def test_staging_replacement_preserves_validated_file_and_replacement(self):
        link = os.link
        displaced = self.output.with_name("displaced")
        replacement_bytes = b"other writer's file\n"

        def replace_stage(source, destination, **kwargs):
            (stage,) = self.output.parent.glob(".apiweave-*")
            self.assertEqual(S_IMODE(stage.stat().st_mode) & 0o077, 0)
            validated = (stage / source).read_bytes()
            self.assertEqual(json.loads(validated)["schema"], "apiweave-request-v1")
            stage.rename(displaced)
            stage.mkdir(mode=0o700)
            replacement = stage / source
            replacement.write_bytes(replacement_bytes)
            records.append((replacement, replacement.stat(), stage.stat(), validated))
            descriptors.extend((kwargs["src_dir_fd"], kwargs["dst_dir_fd"]))
            link(source, destination, **kwargs)

        records, descriptors = [], []
        with patch("apiweave.os.link", side_effect=replace_stage) as publish:
            status, _, stderr = self.generate()
        self.assertEqual(status, 0, stderr)
        publish.assert_called_once()
        for descriptor in descriptors:
            with self.assertRaises(OSError) as closed:
                os.fstat(descriptor)
            self.assertEqual(closed.exception.errno, errno.EBADF)
        [(replacement, file_info, directory_info, validated)] = records
        self.assertIn("[WARN] Could not clean up temporary files", stderr)
        self.assertEqual(self.output.read_bytes(), validated)
        self.assertEqual(S_IMODE(self.output.stat().st_mode), 0o600)
        self.assertEqual(replacement.read_bytes(), replacement_bytes)
        self.assertTrue(os.path.samestat(file_info, replacement.stat()))
        self.assertTrue(os.path.samestat(directory_info, replacement.parent.stat()))
        self.assertEqual(list(displaced.iterdir()), [])

    def test_publication_stays_in_original_destination_directory(self):
        link = os.link
        parent = self.output.with_name("destination")
        parent.mkdir()
        self.output = parent / self.output.name
        displaced = parent.with_name("original-destination")

        def move_destination(*args, **kwargs):
            parent.rename(displaced)
            parent.mkdir()
            link(*args, **kwargs)

        with patch("apiweave.os.link", side_effect=move_destination) as publish:
            status, _, stderr = self.generate()
        self.assertEqual(status, 0, stderr)
        publish.assert_called_once()
        self.assertEqual(list(parent.iterdir()), [])
        self.output = displaced / self.output.name
        self.assertEqual(self.read_profile()["method"], "GET")
        self.assertEqual(list(displaced.iterdir()), [self.output])

    def test_publication_requires_trusted_directory_and_descriptor_support(self):
        directory = self.output.parent
        directory.chmod(0o777)
        try:
            self.assert_rejected(self.generate(), "must be sticky")
        finally:
            directory.chmod(0o700)
        with patch("apiweave.ANCHORED_PUBLICATION_SUPPORTED", False):
            self.assert_rejected(self.generate(), "requires Linux directory-descriptor")
        self.assertEqual(list(directory.iterdir()), [self.spec])

    def test_publication_admits_supported_mount_types_only(self):
        open_path = Path.open

        def metadata(path, *args, **kwargs):
            if path.parent == Path("/proc/self/fdinfo"):
                return BytesIO(b"mnt_id:\t42\n")
            if path == Path("/proc/self/mountinfo"):
                return BytesIO(
                    b"41 1 0:9 / / rw - fuse dev rw\n"
                    b"42 1 0:9 / /bind\\040path rw shared:1 - %s dev rw\n" % filesystem
                )
            return open_path(path, *args, **kwargs)

        supported = (b"ext4", b"btrfs", b"xfs", b"tmpfs")
        for filesystem in (*supported, b"nfs4", b"overlay", b"other"):
            with (
                self.subTest(filesystem=filesystem),
                patch.object(Path, "open", autospec=True, side_effect=metadata),
            ):
                if filesystem in supported:
                    status, _, stderr = self.generate()
                    self.assertEqual(status, 0, stderr)
                    self.assertEqual(self.read_profile()["method"], "GET")
                    self.output.unlink()
                else:
                    with patch("apiweave.os.mkdir") as mkdir:
                        self.assert_rejected(self.generate(), "requires a local Linux")
                    mkdir.assert_not_called()
                self.assertEqual(list(self.output.parent.iterdir()), [self.spec])

    def test_publication_rejects_missing_malformed_or_ambiguous_mount_identity(self):
        open_path = Path.open
        mount_record = b"42 1 0:9 / / %s - xfs dev %s\n"
        valid_mount = mount_record % (b"rw", b"rw")
        valid_fdinfo = b"mnt_id:\t42\n"

        def metadata(path, *args, **kwargs):
            if path.parent == Path("/proc/self/fdinfo"):
                descriptors.append(int(path.name))
                content = fdinfo
            elif path == Path("/proc/self/mountinfo"):
                content = mounts
            else:
                return open_path(path, *args, **kwargs)
            if content is None:
                raise FileNotFoundError(errno.ENOENT, "fixture unavailable")
            return BytesIO(content)

        for fdinfo, mounts in (
            (None, valid_mount),
            (b"ino:\t42\n", valid_mount),
            (b"mnt_id:\t4x\n", valid_mount),
            (valid_fdinfo.rstrip(b"\n"), valid_mount),
            (valid_fdinfo * 2, valid_mount),
            (valid_fdinfo, None),
            (valid_fdinfo, valid_mount.replace(b"42", b"41")),
            (valid_fdinfo, b"42 1 0:9 / / rw - xfs\n"),
            (valid_fdinfo, valid_mount.rstrip(b"\n")),
            (valid_fdinfo, valid_mount * 2),
            (valid_fdinfo, mount_record % (b"rwx", b"rw")),
            (valid_fdinfo, mount_record % (b"rw", b"rofs")),
            (valid_fdinfo, mount_record % (b"nosuid,ro", b"rw")),
            (valid_fdinfo, mount_record % (b"rw", b"attr2,rw")),
        ):
            with self.subTest(fdinfo=fdinfo, mounts=mounts):
                descriptors = []
                with (
                    patch.object(Path, "open", autospec=True, side_effect=metadata),
                    patch("apiweave.os.mkdir") as mkdir,
                ):
                    self.assert_rejected(
                        self.generate(), "Could not identify the publication"
                    )
                mkdir.assert_not_called()
                (descriptor,) = descriptors
                with self.assertRaises(OSError) as closed:
                    os.fstat(descriptor)
                self.assertEqual(closed.exception.errno, errno.EBADF)
                self.assertEqual(list(self.output.parent.iterdir()), [self.spec])

        for mount_options, super_options in (
            (b"ro,nosuid", b"rw,attr2"),
            (b"rw,nosuid", b"ro,attr2"),
        ):
            mounts = mount_record % (mount_options, super_options)
            with (
                self.subTest(mounts=mounts),
                patch.object(Path, "open", autospec=True, side_effect=metadata),
            ):
                apiweave.require_publication_filesystem(b"42")

    def test_staging_mount_mismatch_preserves_replacement(self):
        mount_id = apiweave.publication_mount_id
        descriptors = []
        displaced = self.output.with_name("displaced")

        def change_staging_mount(descriptor):
            descriptors.append(descriptor)
            real_id = mount_id(descriptor)
            if len(descriptors) == 1:
                return real_id
            (stage,) = self.output.parent.glob(".apiweave-*")
            self.assertTrue(os.path.samestat(os.fstat(descriptor), stage.stat()))
            stage.rename(displaced)
            stage.mkdir(mode=0o700)
            (stage / "result.json").write_bytes(b"replacement")
            return b"999" + real_id

        with (
            patch("apiweave.publication_mount_id", side_effect=change_staging_mount),
            patch("apiweave.os.link") as publish,
        ):
            self.assert_rejected(
                self.generate(), "staging directory is on a different mount"
            )
        publish.assert_not_called()
        (replacement,) = self.output.parent.glob(".apiweave-*/result.json")
        self.assertEqual(replacement.read_bytes(), b"replacement")
        self.assertEqual(list(displaced.iterdir()), [])
        self.assertEqual(len(descriptors), 2)
        for descriptor in descriptors:
            with self.assertRaises(OSError) as closed:
                os.fstat(descriptor)
            self.assertEqual(closed.exception.errno, errno.EBADF)

    def test_broken_diagnostic_stream_remains_caller_owned(self):
        class BrokenDiagnostics(StringIO):
            def write(self, _text):
                raise BrokenPipeError

        self.spec.write_bytes(EXAMPLE.read_bytes())
        stdout, stderr = StringIO(), BrokenDiagnostics()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(apiweave.main(self.command()), 1)
        self.assertFalse(stdout.closed)
        self.assertFalse(stderr.closed)
        self.assertEqual(self.read_profile()["method"], "GET")

    def test_inspection_generation_and_existing_profile_execution(self):
        with loopback_server() as (server, origin):
            status, stdout, stderr = self.offline_cli(
                "--openapi",
                str(EXAMPLE),
                "--openapi-method",
                "GET",
                "--openapi-path",
                PATH,
            )
            self.assertEqual(status, 0, stderr)
            self.assertIn("GET /products/{id}  Read one product", stdout)
            self.assertNotIn("HEAD /products", stdout)
            status, _, stderr = self.generate(
                "--p", "language=en GB", **{"base-url": origin + "/v1"}
            )
            self.assertEqual(status, 0, stderr)
            self.assertEqual(server.requests, [])
            status, _, stderr = run_cli("--profile", str(self.output))
            self.assertEqual(status, 0, stderr)
            [(method, target, headers, body)] = server.requests
            self.assertEqual(
                (method, target.path, parse_qsl(target.query), body),
                ("GET", "/v1/products/42", [("language", "en GB")], b""),
            )
            self.assertNotIn("Authorization", headers)
