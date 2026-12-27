import csv
import itertools
import json
import os
import re
import ssl
import subprocess
import sys
import unittest
from codecs import BOM_UTF8, BOM_UTF16_BE, BOM_UTF16_LE, BOM_UTF32_BE, BOM_UTF32_LE
from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPSConnection
from io import BytesIO, StringIO
from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import requests
from bs4 import ParserRejectedMarkup

import apiweave
import html_reader
import response_snapshot
from openapi_reader import bounded_join, escaped_len


class Terminal(StringIO):
    def isatty(self):
        return True


def run_cli(*args, stream=StringIO):
    stdout, stderr = stream(), stream()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            status = apiweave.main(args)
        except SystemExit as error:
            status = error.code
    return status, stdout.getvalue(), stderr.getvalue()


def http_response(body, *, status="200 Fixture", headers=()):
    wire = f"HTTP/1.1 {status}\r\n" + "".join(f"{line}\r\n" for line in headers)
    socket = Mock()
    socket.makefile.return_value = BytesIO(wire.encode("ascii") + b"\r\n" + body)
    response = apiweave.RequestResponse(socket, method="GET")
    response.begin()
    response.readinto = Mock(wraps=response.readinto)
    return response


class RequestModeTests(unittest.TestCase):
    def setUp(self):
        for patcher in (
            patch.dict(os.environ, {}, clear=True),
            patch(
                "apiweave.requests.Session",
                side_effect=AssertionError("Unexpected network"),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        transport = patch("apiweave.HTTPSConnection", autospec=True)
        self.https = transport.start()
        self.addCleanup(transport.stop)
        self.connection = self.https.return_value

    def request(self, response, operation="jsonplaceholder-post", *, stream=StringIO):
        self.connection.getresponse.return_value = response
        return run_cli("--request", operation, stream=stream)

    def assert_failure(self, result, message):
        status, stdout, stderr = result
        self.assertEqual(status, 1)
        self.assertEqual(stdout, "")
        self.assertIn(f"[ERROR] {message}", stderr)
        return stderr

    def test_fixed_gets_and_automatic_metadata(self):
        for operation, host, path, body, expected in (
            (
                "jsonplaceholder-post",
                "jsonplaceholder.typicode.com",
                "/posts/1",
                b'{"id":1}',
                {"id": 1},
            ),
            (
                "postman-echo",
                "postman-echo.com",
                "/get?demo=apiweave",
                b'{"args":{"demo":"apiweave"},"headers":{"authorization":"fixture-token"}}',
                {"args": {"demo": "apiweave"}},
            ),
        ):
            with self.subTest(operation=operation):
                self.https.reset_mock()
                headers = ["Content-Type: application/json; charset=utf-8"]
                wire_body = body
                if operation == "postman-echo":
                    headers.append("Transfer-Encoding: chunked")
                    wire_body = (
                        f"{len(body):x}\r\n".encode("ascii") + body + b"\r\n0\r\n\r\n"
                    )
                response = http_response(wire_body, headers=headers)
                status, stdout, stderr = self.request(response, operation)
                self.assertEqual(status, 0)
                self.assertEqual(stdout, json.dumps(expected, indent=2) + "\n")
                self.assertIn(
                    f"[REQUEST] {operation} | GET https://{host}{path}",
                    stderr.splitlines(),
                )
                self.assertRegex(
                    stderr,
                    rf"\[INSPECT\] HTTP \| GET \| 200 OK \| application/json \| "
                    rf"\d+\.\d ms \| {len(body)} B decoded",
                )
                self.assertNotIn("fixture-token", stderr)
                self.https.assert_called_once()
                self.assertEqual(self.https.call_args.args, (host,))
                self.assertIs(self.connection.response_class, apiweave.RequestResponse)
                settings = self.https.call_args.kwargs
                self.assertEqual(settings["timeout"], 10)
                self.assertTrue(settings["context"].check_hostname)
                self.assertEqual(settings["context"].verify_mode, ssl.CERT_REQUIRED)
                self.connection.request.assert_called_once()
                self.assertEqual(self.connection.request.call_args.args, ("GET", path))
                self.assertIsNone(self.connection.request.call_args.kwargs["body"])
                headers = self.connection.request.call_args.kwargs["headers"]
                self.assertEqual(headers["Accept-Encoding"], "identity")
                self.assertNotIn("Content-Type", headers)
                credential_headers = {"Authorization", "Cookie", "Proxy-Authorization"}
                self.assertTrue(credential_headers.isdisjoint(headers))
                self.connection.close.assert_called_once()
                self.assertTrue(response.closed)

    def test_help_and_incompatible_arguments_are_offline(self):
        status, stdout, stderr = run_cli("--help")
        self.assertEqual((status, stderr), (0, ""))
        self.assertEqual(run_cli("--h"), (status, stdout, stderr))
        for text in (
            f"v{apiweave.VERSION}",
            "API & Web Data Inspection Toolkit",
            "--version",
            "jsonplaceholder-post",
            "postman-echo",
            "postman-echo-post",
            "--openapi",
            "--html FILE",
            "--param KEY=VALUE",
            "--json VALUE",
            "--save-response FILE",
            "--read-response FILE",
            "--compare-responses BEFORE AFTER",
            "Modes (choose one):",
            "HTML extraction and export:",
            "OpenAPI filters:",
            "Demo request options:",
            "PokéAPI options:",
            "apiweave --metadata headers examples/headers.txt",
            "apiweave --limit 2  # Network-active PokéAPI workflow",
            "From the checkout, use python apiweave.py in place of apiweave.",
            "network-active PokéAPI workflow",
        ):
            self.assertIn(text, stdout)

        base = ("--request", "postman-echo")
        for args in (
            ("--request",),
            ("--request", "https://example.invalid"),
            base + ("--request", "jsonplaceholder-post"),
            base + ("--openapi", "spec.json"),
            base + ("--inspect",),
            base + ("--limit", "1"),
            base + ("--offset", "0"),
            base + ("--export-json", "result.json"),
            ("--openapi", "spec.json", "--inspect"),
            ("--metadata", "headers", "missing.txt", *base),
            ("--metadata", "headers", "missing.txt", "--limit", "1"),
        ):
            with self.subTest(args=args):
                status, stdout, stderr = run_cli(*args)
                self.assertEqual((status, stdout), (2, ""))
                self.assertIn("error:", stderr)
        self.https.assert_not_called()

    def test_version_is_offline_and_standalone(self):
        status, stdout, stderr = run_cli("--version")
        self.assertEqual(
            (status, stdout, stderr), (0, f"APIWeave {apiweave.VERSION}\n", "")
        )
        self.https.assert_not_called()
        for args in (
            ("--version", "--openapi", "spec.json"),
            ("--version", "--html", "page.html"),
            ("--version", "--request", "postman-echo"),
            ("--version", "--read-response", "snapshot.json"),
            ("--version", "--compare-responses", "a.json", "b.json"),
            ("--version", "--limit", "1"),
            ("--version", "--offset", "0"),
            ("--version", "--export-json", "result.json"),
            ("--version", "--inspect"),
            ("--version", "--openapi-method", "GET"),
            ("--version", "--openapi-path", "/pets"),
            ("--version", "--param", "topic=one"),
            ("--version", "--json", "{}"),
            ("--version", "--save-response", "snapshot.json"),
        ):
            with self.subTest(args=args):
                status, stdout, stderr = run_cli(*args)
                self.assertEqual((status, stdout), (2, ""))
                self.assertIn("error:", stderr)
                self.assertIn("--version cannot be combined", stderr)
        self.https.assert_not_called()

    def test_banner_borders_and_pins_align(self):
        lines = apiweave.BANNER.splitlines()
        left, right = lines[0].index("."), lines[0].rindex(".")
        self.assertEqual(len(lines), 9)
        self.assertEqual((left, right), (4, 57))
        for line in lines[1:-1]:
            self.assertEqual((line[left], line[right]), ("|", "|"))
            self.assertEqual(
                (line[0:2], line[2], line[3], line[58], line[59]),
                ("  ", "o", " ", " ", "o"),
            )
        self.assertEqual((lines[-1][left], lines[-1][right]), ("'", "'"))
        pins = [i for i, ch in enumerate(lines[-1]) if ch == "v"]
        spacing = {b - a for a, b in itertools.pairwise(pins)}
        self.assertEqual(len(spacing), 1)
        self.assertEqual(pins[0] - left - 1, right - pins[-1] - 1)

    def test_argparse_errors_do_not_echo_raw_arguments(self):
        base = ("--request", "postman-echo", "--param", "topic=one")
        with patch("apiweave.request_tls_context") as tls:
            for args, message in (
                (base + ("fixture-tail",), "unrecognized arguments"),
                (("--fixture-tail",), "unrecognized arguments"),
                (("--request", "fixture-tail"), "--request"),
                (("--limit", "fixture-tail"), "--limit"),
                (("--offset", "fixture-tail"), "--offset"),
                (("--inspect=fixture-tail",), "--inspect"),
                (("--help=fixture-tail",), "--help"),
                (("--o=fixture-tail",), "ambiguous arguments"),
            ):
                with self.subTest(args=args):
                    status, stdout, stderr = run_cli(*args)
                    self.assertEqual((status, stdout), (2, ""))
                    diagnostic = stderr.splitlines()[-1]
                    self.assertIn("error:", diagnostic)
                    self.assertIn(message, diagnostic)
                    self.assertNotIn("fixture-tail", stderr)
            tls.assert_not_called()
        self.https.assert_not_called()

    def test_echo_params_encode_values_and_log_only_names(self):
        args = {"demo": "apiweave", "Topic": "café &=+/?#%", "level": ""}
        body = json.dumps({"args": args, "headers": {"fixture": "hidden"}})
        self.connection.getresponse.return_value = http_response(body.encode("ascii"))

        status, stdout, stderr = run_cli(
            "--request",
            "postman-echo",
            "--param",
            "Topic=café &=+/?#%",
            "--param",
            "level=",
        )

        self.assertEqual(
            (status, stdout), (0, json.dumps({"args": args}, indent=2) + "\n")
        )
        self.assertEqual(self.https.call_args.args, ("postman-echo.com",))
        self.assertEqual(
            self.connection.request.call_args.args,
            ("GET", "/get?demo=apiweave&Topic=caf%C3%A9+%26%3D%2B%2F%3F%23%25&level="),
        )
        self.assertIn(
            "[REQUEST] postman-echo | GET https://postman-echo.com/get?demo=apiweave"
            " | params: Topic, level",
            stderr.splitlines(),
        )
        self.assertIn("[INSPECT] HTTP | GET | 200 OK", stderr)
        self.assertNotIn("café", stderr)
        self.assertNotIn("caf%C3%A9", stderr)

    def test_echo_params_accept_both_limits(self):
        keys = [f"p{i}" for i in range(8)]
        query = "demo=apiweave&" + "&".join(f"{key}=" for key in keys)
        value = "x" * (1024 - len(query) - len("%C3%A9"))
        params = [f"--param={key}=" for key in keys]
        params[-1] += f"{value}é"
        self.connection.getresponse.return_value = http_response(b"{}")

        status, stdout, _ = run_cli("--request", "postman-echo", *params)

        self.assertEqual((status, stdout), (0, "{}\n"))
        self.assertEqual(
            self.connection.request.call_args.args,
            ("GET", f"/get?{query}{value}%C3%A9"),
        )

    def test_invalid_echo_params_are_rejected_before_tls(self):
        base = ("--request", "postman-echo")
        with patch("apiweave.request_tls_context") as tls:
            for mode in (
                (),
                ("--openapi", "spec.json"),
                ("--request", "jsonplaceholder-post"),
            ):
                with self.subTest(mode=mode):
                    status, stdout, stderr = run_cli(
                        *mode, "--param", "topic=fixture-value"
                    )
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertIn("--param requires --request postman-echo", stderr)
                    self.assertNotIn("fixture-value", stderr)

            for params, message in (
                (("fixture-value",), "must be KEY=VALUE"),
                (("=fixture-value",), "key must start with an ASCII letter"),
                (("tópico=fixture-value",), "key must start with an ASCII letter"),
                ((f"{'x' * 33}=fixture-value",), "at most 32 ASCII"),
                (("DeMo=fixture-value",), "built-in demo key"),
                (("Topic=fixture-value", "topic="), "repeats a parameter name"),
                (("X-Api_Key=fixture-value",), "credential-like name"),
                (("topic=fixture-value\r\n",), "control character"),
                (("topic=fixture-value\u202e",), "control character"),
                (("topic=fixture-value\udcff",), "invalid Unicode"),
                (tuple(f"p{i}=" for i in range(9)), "at most 8"),
                (("topic=" + "é" * 171,), "1024-byte limit"),
            ):
                with self.subTest(message=message):
                    status, stdout, stderr = run_cli(
                        *base, *(f"--param={p}" for p in params)
                    )
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertIn(message, stderr)
                    self.assertNotIn("fixture-value", stderr)
            tls.assert_not_called()
        self.https.assert_not_called()

    def test_echo_post_sends_utf8_with_content_length(self):
        data = {"topic": "café", "details": [{"label": "🧪"}, True]}
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        expected_body = '{"topic":"café","details":[{"label":"🧪"},true]}'.encode()
        response = json.dumps({"json": data, "headers": {"fixture": "hidden"}})
        wire = BytesIO(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(response)}\r\n\r\n".encode("ascii")
            + response.encode("ascii")
        )
        socket = Mock()
        socket.makefile.return_value = wire

        def connect(connection):
            connection.sock = socket

        with (
            patch("apiweave.HTTPSConnection", HTTPSConnection),
            patch.object(HTTPSConnection, "connect", connect),
        ):
            status, stdout, stderr = run_cli(
                "--request", "postman-echo-post", "--json", payload
            )

        request = b"".join(call.args[0] for call in socket.sendall.call_args_list)
        headers, _, body = request.partition(b"\r\n\r\n")
        lines = headers.lower().splitlines()
        self.assertEqual(headers.splitlines()[0], b"POST /post HTTP/1.1")
        self.assertIn(b"host: postman-echo.com", lines)
        self.assertIn(b"content-type: application/json", lines)
        self.assertIn(f"content-length: {len(expected_body)}".encode("ascii"), lines)
        self.assertNotIn(b"transfer-encoding:", headers.lower())
        self.assertEqual(body, expected_body)
        self.assertEqual(
            (status, stdout), (0, json.dumps({"json": data}, indent=2) + "\n")
        )
        self.assertIn(
            "[REQUEST] postman-echo-post | POST https://postman-echo.com/post"
            f" | body: {len(expected_body)} B",
            stderr.splitlines(),
        )
        self.assertIn("[INSPECT] HTTP | POST | 200 OK | application/json", stderr)
        for text in ("topic", "café", "details", "label", "🧪"):
            self.assertNotIn(text, stderr)
        self.assertTrue(wire.closed)
        socket.close.assert_called_once()

    def test_echo_post_argument_errors_are_offline_and_sanitized(self):
        post = ("--request", "postman-echo-post")
        body = ("--json", '{"topic":"fixture-value"}')
        with patch("apiweave.request_tls_context") as tls:
            for args, message in (
                (post, "requires exactly one --json"),
                (post + ("--json",), "invalid use of --json"),
                (post + body + body, "requires exactly one --json"),
                (
                    post + body + ("--param", "topic=fixture-value"),
                    "cannot be combined",
                ),
                (post + body + ("--export-json", "result.json"), "cannot be combined"),
                (post + body + ("fixture-value",), "unrecognized arguments"),
                (("--request", "jsonplaceholder-post") + body, "--json requires"),
                (("--request", "postman-echo") + body, "--json requires"),
                (("--openapi", "spec.json") + body, "--json requires"),
                (body, "--json requires"),
            ):
                with self.subTest(args=args):
                    status, stdout, stderr = run_cli(*args)
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertIn(message, stderr.splitlines()[-1])
                    self.assertNotIn("fixture-value", stderr)
            tls.assert_not_called()
        self.https.assert_not_called()

    def test_echo_post_rejects_invalid_json_before_tls(self):
        with patch("apiweave.request_tls_context") as tls:
            for payload, message in (
                ('{"fixture-key":"fixture-value"', "invalid or unsupported JSON"),
                ('["fixture-value"]', "must contain a JSON object"),
                (r'{"nested":[{"fixture-key":1,"fixture\u002dkey":2}]}', "duplicate"),
                (r'{"nested":[{"X-Api_\u004bey":"fixture-value"}]}', "credential-like"),
                ('{"fixture-key":NaN}', "invalid or unsupported JSON"),
                ('{"fixture-key":-Infinity}', "invalid or unsupported JSON"),
                ('{"fixture-key":1e9999}', "invalid or unsupported JSON"),
                ('{"fixture-key":"\udcff"}', "invalid Unicode"),
                (r'{"fixture-key":"\udcff"}', "invalid Unicode"),
            ):
                with self.subTest(message=message):
                    status, stdout, stderr = run_cli(
                        "--request", "postman-echo-post", "--json", payload
                    )
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertIn(message, stderr.splitlines()[-1])
                    for text in (
                        "fixture-key",
                        "fixture-value",
                        "X-Api_",
                        "Infinity",
                        "NaN",
                    ):
                        self.assertNotIn(text, stderr)
            for function in ("loads", "dumps"):
                with (
                    self.subTest(function=function),
                    patch(
                        f"apiweave.json.{function}",
                        side_effect=RecursionError("fixture-value"),
                    ),
                ):
                    status, stdout, stderr = run_cli(
                        "--request", "postman-echo-post", "--json", "{}"
                    )
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertIn("--json is nested too deeply", stderr)
                    self.assertNotIn("fixture-value", stderr)
            tls.assert_not_called()
        self.https.assert_not_called()

    def test_echo_post_checks_both_utf8_byte_limits(self):
        base = ("--request", "postman-echo-post", "--json")
        at_limit = '{"x":"' + "é" * 2044 + '"}'
        self.connection.getresponse.return_value = http_response(b"{}")
        status, stdout, _ = run_cli(*base, at_limit)
        self.assertEqual((status, stdout), (0, "{}\n"))
        body = self.connection.request.call_args.kwargs["body"]
        self.assertEqual((len(body), body), (4096, at_limit.encode("utf-8")))
        self.https.reset_mock()

        expands = '{"numbers":[' + ",".join(["1e4"] * 600) + "]}"
        with patch("apiweave.request_tls_context") as tls:
            for payload, message in (
                (at_limit + " ", "--json input exceeds"),
                (expands, "serialized JSON body exceeds"),
            ):
                with self.subTest(message=message):
                    status, stdout, stderr = run_cli(*base, payload)
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertIn(f"{message} the 4096-byte limit", stderr)
            tls.assert_not_called()
        self.https.assert_not_called()

    def test_snapshot_matches_stdout_and_metadata_for_each_operation(self):
        for operation, method, options, response in (
            ("jsonplaceholder-post", "GET", (), {"id": 1}),
            (
                "postman-echo",
                "GET",
                ("--param", "topic=fixture"),
                {"args": {"topic": "fixture"}, "url": "https://postman-echo.com/get"},
            ),
            (
                "postman-echo-post",
                "POST",
                ("--json", '{"topic":"café"}'),
                {"json": {"topic": "café"}},
            ),
        ):
            with self.subTest(operation=operation), TemporaryDirectory() as directory:
                self.https.reset_mock()
                path = Path(directory) / "snapshot-\n\x1b.json"
                echoed = dict(response)
                if operation != "jsonplaceholder-post":
                    echoed["headers"] = {"authorization": "fixture-token"}
                body = json.dumps(echoed).encode("ascii")
                self.connection.getresponse.return_value = http_response(
                    body, headers=("Content-Type: Application/JSON; charset=utf-8",)
                )
                with patch("apiweave.time.perf_counter", side_effect=(1.0, 1.25)):
                    status, stdout, stderr = run_cli(
                        "--request", operation, *options, "--save-response", str(path)
                    )

                self.assertEqual(
                    (status, stdout), (0, json.dumps(response, indent=2) + "\n")
                )
                snapshot = path.read_bytes()
                self.assertEqual(
                    json.loads(snapshot),
                    {
                        "schema": "apiweave-response-v1",
                        "apiweave_version": apiweave.VERSION,
                        "operation": operation,
                        "metadata": {
                            "source": "HTTP",
                            "method": method,
                            "status": 200,
                            "reason": "OK",
                            "media_type": "application/json",
                            "duration_ms": 250.0,
                            "decoded_bytes": len(body),
                        },
                        "response": json.loads(stdout),
                    },
                )
                self.assertTrue(snapshot.endswith(b"\n"))
                self.assertEqual(S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual(list(path.parent.iterdir()), [path])
                self.https.assert_called_once()
                self.assertIn(f"| 250.0 ms | {len(body)} B decoded", stderr)
                self.assertIn(f"Saved response snapshot to {str(path)!a}", stderr)
                self.assertNotIn("\x1b", stderr)

    def test_snapshot_cli_errors_precede_tls(self):
        save = ("--save-response", "snapshot.json")
        request = ("--request", "postman-echo")
        with patch("apiweave.request_tls_context") as tls:
            for args in (
                save,
                ("--openapi", "spec.json") + save,
                ("--export-json", "evolution.json") + save,
                request + save + save,
                request + save + ("--export-json", "evolution.json"),
                request + ("--save-response", "directory/"),
            ):
                with self.subTest(args=args):
                    status, stdout, stderr = run_cli(*args)
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertIn("error:", stderr)
            tls.assert_not_called()
        self.https.assert_not_called()

    def test_snapshot_preflight_rejects_existing_paths_and_bad_parents(self):
        with (
            TemporaryDirectory() as directory,
            patch("apiweave.request_tls_context") as tls,
        ):
            parent = Path(directory)
            existing = parent / "existing\n\x1b.json"
            existing.write_text("untouched", encoding="utf-8")
            symlink = parent / "link.json"
            symlink.symlink_to(existing)
            missing = parent / "missing"
            dangling = parent / "dangling.json"
            dangling.symlink_to(missing)
            for path, message in (
                (existing, "The destination already exists."),
                (parent, "The destination already exists."),
                (symlink, "The destination already exists."),
                (dangling, "The destination already exists."),
                (missing / "snapshot.json", "The parent directory must exist."),
                (existing / "snapshot.json", "The parent directory must exist."),
            ):
                with self.subTest(path=path):
                    status, stdout, stderr = run_cli(
                        "--request",
                        "postman-echo-post",
                        "--json",
                        "{}",
                        "--save-response",
                        str(path),
                    )
                    self.assertEqual((status, stdout), (1, ""))
                    self.assertIn(f"to {str(path)!a}: {message}", stderr)
                    self.assertNotIn("\x1b", stderr)
            self.assertEqual(existing.read_text(encoding="utf-8"), "untouched")
            self.assertEqual(symlink.readlink(), existing)
            self.assertEqual(dangling.readlink(), missing)
            self.assertFalse(missing.exists())
            tls.assert_not_called()
        self.https.assert_not_called()

    def test_snapshot_link_failure_preserves_stdout_and_cleans_up(self):
        hardlink_to = Path.hardlink_to

        def link_after_collision(destination, temporary):
            destination.symlink_to("missing.json")
            hardlink_to(destination, temporary)

        for link, message in (
            (link_after_collision, "The destination already exists."),
            (OSError("fixture-private-detail"), "filesystem hard-link support"),
        ):
            with self.subTest(message=message), TemporaryDirectory() as directory:
                path = Path(directory) / "snapshot.json"
                self.connection.getresponse.return_value = http_response(b'{"id":1}')
                with patch.object(Path, "hardlink_to", autospec=True, side_effect=link):
                    status, stdout, stderr = run_cli(
                        "--request",
                        "jsonplaceholder-post",
                        "--save-response",
                        str(path),
                    )

                self.assertEqual((status, stdout), (1, '{\n  "id": 1\n}\n'))
                self.assertIn(message, stderr)
                self.assertNotIn("fixture-private-detail", stderr)
                if link is link_after_collision:
                    self.assertEqual(path.readlink(), Path("missing.json"))
                    self.assertEqual(list(path.parent.iterdir()), [path])
                else:
                    self.assertEqual(list(path.parent.iterdir()), [])

    def test_snapshot_limit_includes_metadata_and_formatting(self):
        body = b"[" * 120 + b"0," * 2030 + b"0" + b"]" * 120
        self.connection.getresponse.return_value = http_response(body)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            status, stdout, stderr = run_cli(
                "--request", "postman-echo", "--save-response", str(path)
            )
            self.assertEqual(list(path.parent.iterdir()), [])

        self.assertEqual(status, 1)
        self.assertIn("Snapshot exceeds the 512 KiB limit.", stderr)
        self.assertEqual(json.loads(stdout), json.loads(body))
        self.assertLessEqual(len(stdout.encode()), 512 * 1024)

    def test_snapshot_is_not_written_automatically_or_after_invalid_response(self):
        with (
            TemporaryDirectory() as directory,
            patch("apiweave.publish_new_file") as publish,
        ):
            path = Path(directory) / "snapshot.json"
            response = self.request(http_response(b"{}"), "postman-echo")
            self.assertEqual(response[:2], (0, "{}\n"))
            self.connection.getresponse.return_value = http_response(b"invalid JSON")
            result = run_cli("--request", "postman-echo", "--save-response", str(path))
            self.assert_failure(
                result, "Response contained invalid or unsupported JSON."
            )
            publish.assert_not_called()
            self.assertEqual(list(path.parent.iterdir()), [])

    def test_snapshot_cleanup_warning_preserves_success(self):
        cleanup = TemporaryDirectory.cleanup

        def cleanup_with_error(temporary):
            cleanup(temporary)
            raise OSError("fixture-private-detail")

        with TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            self.connection.getresponse.return_value = http_response(b"{}")
            with patch.object(TemporaryDirectory, "cleanup", cleanup_with_error):
                status, stdout, stderr = run_cli(
                    "--request", "postman-echo", "--save-response", str(path)
                )
            self.assertEqual((status, stdout), (0, "{}\n"))
            self.assertIn("[WARN] Could not clean up temporary files", stderr)
            self.assertNotIn("fixture-private-detail", stderr)
            self.assertEqual(json.loads(path.read_bytes())["response"], {})

    def test_status_errors_skip_bodies(self):
        for code, error in (
            (302, "Request returned HTTP 302. Redirects are not followed."),
            (404, "Request returned HTTP 404."),
            (206, "Response body was incomplete (HTTP 206)."),
        ):
            with self.subTest(code=code):
                response = http_response(
                    b"error body",
                    status=f"{code} \x1b[31m",
                    headers=(
                        "Location: https://example.invalid/fixture",
                        "Set-Cookie: fixture-token",
                    ),
                )
                stderr = self.assert_failure(self.request(response), error)
                self.assertIn("body size unavailable", stderr)
                self.assertNotIn("\x1b", stderr)
                self.assertNotIn("fixture", stderr)
                response.readinto.assert_not_called()
        self.assertEqual(self.connection.request.call_count, 3)

    def test_transport_errors_and_body_timeout(self):
        for error, message in (
            (OSError("fixture detail"), "HTTPS transport failed"),
            (ssl.SSLCertVerificationError("fixture detail"), "TLS connection failed."),
        ):
            self.connection.getresponse.side_effect = error
            stderr = self.assert_failure(run_cli("--request", "postman-echo"), message)
            self.assertNotIn("[INSPECT]", stderr)
            self.assertNotIn("fixture detail", stderr)

        self.connection.getresponse.side_effect = None
        response = http_response(b"{}")
        response.readinto.side_effect = TimeoutError("fixture detail")
        stderr = self.assert_failure(self.request(response), "HTTPS request timed out.")
        self.assertIn("200 OK", stderr)
        self.assertIn("body size unavailable", stderr)

    def test_chunked_termination(self):
        for trailer, complete in (
            (b"\r\n", True),
            (b"X-Fixture: ok\r\n\r\n", True),
            (b"", False),
            (b"X-Fixture: ok\r\n", False),
            (b"\n", False),
        ):
            with self.subTest(trailer=trailer):
                response = http_response(
                    b"2\r\n{}\r\n0\r\n" + trailer,
                    headers=("Transfer-Encoding: chunked",),
                )
                result = self.request(response)
                if complete:
                    status, stdout, stderr = result
                    self.assertEqual((status, stdout), (0, "{}\n"))
                    self.assertIn("2 B decoded", stderr)
                else:
                    stderr = self.assert_failure(
                        result, "Response body was incomplete or malformed."
                    )
                    self.assertIn("body size unavailable", stderr)
                self.assertTrue(response.closed)

    def test_demo_chunk_separator_and_transfer_encoding_whitespace(self):
        response = http_response(
            b"2\r\n{}XX0\r\n\r\n", headers=("Transfer-Encoding: chunked",)
        )
        self.assert_failure(
            self.request(response), "Response body was incomplete or malformed."
        )
        response = http_response(
            b"2\r\n{}\r\n0\r\n\r\n", headers=("Transfer-Encoding: \tchunked \t",)
        )
        status, stdout, stderr = self.request(response)
        self.assertEqual((status, stdout), (0, "{}\n"), stderr)

    def test_incomplete_and_encoded_bodies(self):
        for body, headers, error in (
            (b"{}", ("Content-Length: 4",), "Response body was incomplete."),
            (
                b"4\r\n{}",
                ("Transfer-Encoding: chunked",),
                "Response body was incomplete or malformed.",
            ),
            (
                b"{}",
                ("Content-Encoding: gzip",),
                "Response used unsupported content encoding.",
            ),
        ):
            with self.subTest(headers=headers):
                response = http_response(body, headers=headers)
                stderr = self.assert_failure(self.request(response), error)
                self.assertIn("body size unavailable", stderr)
                if "Content-Encoding: gzip" in headers:
                    response.readinto.assert_not_called()

    def test_body_and_output_limits(self):
        limit = apiweave.REQUEST_MAX_BODY_BYTES
        body = b"{}" + b" " * (limit - 2)
        response = http_response(body, headers=(f"Content-Length: {len(body)}",))
        status, stdout, stderr = self.request(response)
        self.assertEqual((status, stdout), (0, "{}\n"))
        self.assertIn("65536 B decoded", stderr)

        body += b" "
        response = http_response(
            f"{len(body):x}\r\n".encode("ascii") + body + b"\r\n0\r\n\r\n",
            headers=("Transfer-Encoding: chunked",),
        )
        stderr = self.assert_failure(
            self.request(response), "Response body exceeds the 64 KiB limit."
        )
        response.readinto.assert_called_once()
        self.assertEqual(len(response.readinto.call_args.args[0]), limit + 1)
        self.assertIn("body size unavailable", stderr)

        nested = b"[" * 151 + b"0," * 2000 + b"0" + b"]" * 151
        stderr = self.assert_failure(
            self.request(http_response(nested)),
            "Formatted JSON exceeds the 512 KiB limit.",
        )
        self.assertIn(f"{len(nested)} B decoded", stderr)

    def test_invalid_json_keeps_completed_metadata(self):
        for body in (
            b"",
            b"{",
            b'"\xff"',
            b'{"headers":{"bad":NaN}}',
            b"[Infinity,-Infinity]",
            b"1e9999",
        ):
            with self.subTest(body=body):
                stderr = self.assert_failure(
                    self.request(http_response(body), "postman-echo"),
                    "Response contained invalid or unsupported JSON.",
                )
                self.assertIn(f"{len(body)} B decoded", stderr)

    def test_terminal_safety_and_no_color(self):
        value = "\x1b[31m\n\x7f\x9b\u202e"
        body = json.dumps({"value": value}).encode("ascii")
        with patch.dict(os.environ, {"COLORTERM": "truecolor"}):
            coloured = self.request(http_response(body), stream=Terminal)
            with patch.dict(os.environ, {"NO_COLOR": "1"}):
                plain = self.request(
                    http_response(
                        body, headers=("Content-Type: application/json\x1b[31m",)
                    ),
                    stream=Terminal,
                )
        self.assertIn("\x1b[38;2;180;190;254m", coloured[2])
        self.assertEqual(plain[0], 0)
        self.assertEqual(json.loads(plain[1]), {"value": value})
        self.assertEqual(coloured[1], plain[1])
        self.assertIn("content type unavailable", plain[2])
        for char in ("\x1b", "\x7f", "\x9b", "\u202e"):
            self.assertNotIn(char, plain[1] + plain[2])


class BannerPresentationTests(unittest.TestCase):
    """Verify banner geometry, semantic colours and rendering contracts."""

    def setUp(self):
        for target in (
            "apiweave.HTTPSConnection",
            "apiweave.request_tls_context",
            "apiweave.requests.Session",
            "socket.socket",
            "socket.getaddrinfo",
        ):
            patcher = patch(target, side_effect=AssertionError("Unexpected network"))
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def strip_ansi(text):
        return re.sub(r"\x1b\[[0-9;]*m", "", text)

    @staticmethod
    def render(stream=Terminal):
        with patch.dict(os.environ, {"COLORTERM": "truecolor"}, clear=True):
            return apiweave.render_banner(stream())

    def test_banner_column_alignment_is_exact(self):
        lines = apiweave.BANNER.splitlines()
        self.assertEqual([len(line) for line in lines], [58] + [60] * 7 + [58])
        heading = lines[4]
        self.assertEqual(
            (heading.find("ADDR"), heading.find("HEX"), heading.find("ASCII")),
            (6, 13, 41),
        )
        for line in lines[5:8]:
            self.assertRegex(line[6:10], r"[0-9]{4}")
            self.assertEqual(line[10:13], "   ")
            self.assertRegex(line[13:36], r"(?:[0-9A-Fa-f]{2} ){7}[0-9A-Fa-f]{2}")
            self.assertEqual(line[36:41], "     ")
            self.assertTrue(line[41].isalpha())
            self.assertEqual(line[49:57], "        ")

    def test_semantic_colour_associations_are_exact(self):
        fields = (
            (apiweave.BLUE, 7, ("ADDR", "0000", "0008", "0010")),
            (
                apiweave.MAUVE,
                28,
                (
                    "HEX",
                    "41 50 49 57 65 61 76 65",
                    "47 45 54 3e 4a 53 4f 4e",
                    "55 52 4c 3e 4e 45 58 54",
                ),
            ),
            (apiweave.GREEN, 16, ("ASCII", "APIWeave", "GET>JSON", "URL>NEXT")),
        )
        segments = list(apiweave._banner_segments())
        for colour, width, words in fields:
            for word in words:
                matches = [c for text, c in segments if text == word.ljust(width)]
                self.assertEqual(matches, [colour])
        subtitle = "API & Web Data Inspection Toolkit".ljust(50) + " "
        self.assertEqual(
            [c for text, c in segments if text == subtitle], [apiweave.SUBTEXT]
        )
        self.assertEqual(
            {c for text, c in segments if text.startswith("  o |")},
            {apiweave.LAVENDER},
        )
        coloured = self.render()
        for word, colour in (
            ("ADDR", apiweave.BLUE),
            ("0000", apiweave.BLUE),
            ("HEX", apiweave.MAUVE),
            ("41 50", apiweave.MAUVE),
            ("ASCII", apiweave.GREEN),
            ("APIWeave", apiweave.GREEN),
        ):
            red, green, blue = bytes.fromhex(colour)
            self.assertIn(f"\x1b[38;2;{red};{green};{blue}m{word}", coloured)

    def test_coloured_banner_stripped_equals_plain_banner(self):
        coloured = self.render()
        self.assertIn("\x1b[38;2;", coloured)
        self.assertNotEqual(coloured, apiweave.BANNER)
        self.assertEqual(self.strip_ansi(coloured), apiweave.BANNER)

    def test_plain_text_fallback_conditions_render_verbatim(self):
        for environment in (
            {"NO_COLOR": "1", "COLORTERM": "truecolor"},
            {"TERM": "dumb", "COLORTERM": "truecolor"},
            {"TERM": "xterm-256color"},
        ):
            with patch.dict(os.environ, environment, clear=True):
                self.assertEqual(apiweave.render_banner(Terminal()), apiweave.BANNER)
        with patch.dict(os.environ, {"COLORTERM": "truecolor"}, clear=True):
            self.assertEqual(apiweave.render_banner(StringIO()), apiweave.BANNER)

    def test_render_banner_colour_depends_on_stream(self):
        with patch.dict(os.environ, {"COLORTERM": "truecolor"}, clear=True):
            tty = apiweave.render_banner(Terminal())
            redirected = apiweave.render_banner(StringIO())
        self.assertIn("\x1b[38;2;", tty)
        self.assertNotEqual(tty, apiweave.BANNER)
        self.assertEqual(redirected, apiweave.BANNER)

    def test_help_banner_goes_to_stdout_and_run_banner_to_stderr(self):
        with patch.dict(os.environ, {"COLORTERM": "truecolor"}, clear=True):
            status, stdout, stderr = run_cli("--help", stream=Terminal)
        self.assertEqual((status, stderr), (0, ""))
        self.assertTrue(stdout.startswith("\x1b[38;2;180;190;254m"))
        self.assertEqual(
            self.strip_ansi(stdout)[: len(apiweave.BANNER) + 2],
            apiweave.BANNER + "\n\n",
        )
        example = Path(__file__).resolve().parents[1] / "examples" / "document.json"
        with patch.dict(os.environ, {"COLORTERM": "truecolor"}, clear=True):
            status, stdout, stderr = run_cli(
                "--read-json", str(example), stream=Terminal
            )
        self.assertEqual(status, 0)
        self.assertNotIn("\x1b", stdout)
        self.assertIn("\x1b[38;2;", stderr)
        self.assertEqual(self.strip_ansi(stderr), apiweave.BANNER + "\n\n")

    def test_banner_version_is_dynamic_and_matches_release(self):
        with patch.object(apiweave, "VERSION", "9.9.9"):
            rebuilt = "".join(text for text, _colour in apiweave._banner_segments())
        self.assertIn("APIWeave v9.9.9", rebuilt)
        self.assertEqual(apiweave.VERSION, "1.16.0")
        self.assertIn("APIWeave v1.16.0", apiweave.BANNER)
        self.assertNotIn("1.8.1", apiweave.BANNER)
        self.assertEqual(run_cli("--version"), (0, "APIWeave 1.16.0\n", ""))

    def test_readme_banner_example_matches_banner(self):
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(
            encoding="utf-8"
        )
        blocks = re.findall(r"```text\n(.*?)```", readme, re.DOTALL)
        example = next(block for block in blocks if "APIWeave v" in block)
        self.assertEqual("\n".join(example.splitlines()[:9]), apiweave.BANNER)


class JsonResourceBudgetTests(unittest.TestCase):
    """Independent decoding budget and bounded rendering."""

    def test_decode_budget_rejects_before_materialization(self):
        wide = b"[" + b"0," * 40 + b"0]"  # 41 elements, one unit each plus framing
        budget = 82  # One array, 41 values and 40 commas.
        with (
            patch.object(response_snapshot, "MAX_JSON_UNITS", budget - 1),
            patch.object(
                response_snapshot.json, "loads", side_effect=AssertionError
            ) as loads,
            self.assertRaises(response_snapshot.JsonBudgetError) as raised,
        ):
            response_snapshot.decode_json(wide)
        self.assertIn("structural complexity budget", str(raised.exception))
        loads.assert_not_called()
        with patch.object(response_snapshot, "MAX_JSON_UNITS", budget):
            self.assertEqual(response_snapshot.decode_json(wide), json.loads(wide))

    def test_scanner_stops_at_the_first_over_budget_token(self):
        class NoSuffixScan(bytes):
            def __iter__(self):
                yield from b"[0,"
                raise AssertionError("Scanner continued after the budget was exceeded")

        with (
            patch.object(response_snapshot, "MAX_JSON_UNITS", 2),
            self.assertRaises(response_snapshot.JsonBudgetError),
        ):
            response_snapshot.check_json_budget(NoSuffixScan())

    def test_decode_budget_counts_string_interiors_once(self):
        with patch.object(response_snapshot, "MAX_JSON_UNITS", 1):
            self.assertIsNone(response_snapshot.decode_json(b"null"))
            self.assertEqual(response_snapshot.decode_json(b'"a\\"b{}[]:"'), 'a"b{}[]:')
        escaped = b'{"a\\"{}[]:": "brace\\"{}[]:"}'
        budget = 4  # One object, two strings and a colon.
        with patch.object(response_snapshot, "MAX_JSON_UNITS", budget):
            self.assertEqual(
                response_snapshot.decode_json(escaped), {'a"{}[]:': 'brace"{}[]:'}
            )
        with (
            patch.object(response_snapshot, "MAX_JSON_UNITS", budget - 1),
            self.assertRaises(response_snapshot.JsonBudgetError),
        ):
            response_snapshot.decode_json(escaped)
        with self.assertRaises(response_snapshot.SnapshotError):
            response_snapshot.decode_json(b'{"a":NaN}')

    def test_long_strings_and_unterminated_escaped_quotes(self):
        valid = b'"' + rb"\"\\\u0061{[]},:" * 16384 + b'"'
        unterminated = b'"' + rb"\"" * (128 * 1024)
        with patch.object(response_snapshot, "MAX_JSON_UNITS", 1):
            self.assertEqual(response_snapshot.decode_json(valid), json.loads(valid))
            with self.assertRaises(json.JSONDecodeError):
                response_snapshot.decode_json(unterminated)

    def test_numbers_count_once_at_the_budget_boundary(self):
        numbers = b"[0, -12, 1.25, -0.5, 1e9, -2.5e+4, 3E-2]"
        with patch.object(response_snapshot, "MAX_JSON_UNITS", 14):
            self.assertEqual(
                response_snapshot.decode_json(numbers), json.loads(numbers)
            )
        with (
            patch.object(response_snapshot, "MAX_JSON_UNITS", 13),
            self.assertRaises(response_snapshot.JsonBudgetError),
        ):
            response_snapshot.decode_json(numbers)
        with patch.object(response_snapshot, "MAX_JSON_UNITS", 2):
            for malformed in (b"[1e+]", b"[--1]", b"[0.]", b"[01]"):
                with (
                    self.subTest(malformed=malformed),
                    self.assertRaises(json.JSONDecodeError),
                ):
                    response_snapshot.decode_json(malformed)

    def test_offline_wide_documents_stay_supported(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "wide.json"
            count = 262143  # Even this dense shape stays below 1,000,000 units.
            path.write_bytes(b"[" + b"1," * (count - 1) + b"1]")
            self.assertLessEqual(
                path.stat().st_size, response_snapshot.MAX_SNAPSHOT_BYTES
            )
            status, stdout, stderr = run_cli("--read-json", str(path))
            self.assertEqual(status, 0, stderr)
            self.assertIn(f"Root: array ({count} items)", stdout)
            # Arrays render compactly: the report stays well under its own limit.
            self.assertIn(f"... (item limit; {count - 10} items not shown)", stdout)
            self.assertNotIn("Report truncated at 256 KiB", stdout)
            self.assertNotIn('"/10":', stdout)
            self.assertLessEqual(len(stdout.encode("utf-8")), 256 * 1024)

    def test_formatted_size_matches_actual_bytes(self):
        fixtures = (
            {},
            [],
            {"a": [1, 2.5, True, False, None, "s"]},
            {'k"\\': {"deep": [[[]]]}},
            ["x" * 300, "å" * 300],
            {"tab": "\t\n\f\b\r\x7f\x00", "quote": '"\\'},
            [12345678901234567890, 1.5e-7, -0.0],
        )
        for value in fixtures:
            actual = len(json.dumps(value, indent=2, ensure_ascii=True))
            self.assertEqual(apiweave.formatted_size(value, actual), actual, value)
            self.assertIsNone(apiweave.formatted_size(value, actual - 1), value)

    def test_format_bounded_json_rejects_before_rendering(self):
        mixed = "ASCII" * 8 + "å"
        expected = json.dumps(mixed)
        with patch.object(apiweave, "REQUEST_MAX_JSON_BYTES", len(expected) + 1):
            self.assertEqual(apiweave.format_bounded_json(mixed), expected)
            with patch.object(
                apiweave.json.JSONEncoder,
                "iterencode",
                side_effect=AssertionError("rendering attempted"),
            ):
                self.assertIsNone(apiweave.format_bounded_json(mixed + "x"))
                self.assertIsNone(apiweave.format_bounded_json(["\U0001f600" * 4]))

    def test_escape_length_matches_ascii_json_at_the_boundary(self):
        for value in ("", 'x"\\\b\t\n\f\r\0\x1f\x7f', "aå中\ud800\U0001f600"):
            with self.subTest(value=value):
                expected = len(json.dumps(value, ensure_ascii=True))
                self.assertEqual(escaped_len(value, expected), expected)
                self.assertIsNone(escaped_len(value, expected - 1))

    def test_bounded_pointer_and_line_limits(self):
        self.assertEqual(response_snapshot.bounded_pointer((), 2), '""')
        self.assertEqual(response_snapshot.bounded_pointer(("a",), 4), '"/a"')
        self.assertIsNone(response_snapshot.bounded_pointer(("a",), 3))
        self.assertIsNone(response_snapshot.bounded_pointer(("x" * 100,), 50))
        huge = "k" * (300 * 1024)
        report = response_snapshot.json_report({huge: 1, "ok": 2})
        self.assertIn(response_snapshot.TRUNCATION_NOTICE, report)
        self.assertIn('"/ok"', report)
        self.assertLessEqual(len(report.encode("utf-8")), 256 * 1024)
        comparison = response_snapshot.json_comparison_report({huge: 1}, {huge: 2})
        self.assertIn(response_snapshot.TRUNCATION_NOTICE, comparison)
        self.assertLessEqual(len(comparison.encode("utf-8")), 256 * 1024)

    def test_pointer_expansion_and_comparison_heading_are_bounded(self):
        path = ("a~/\U0001f600", '"\x1b')
        expected = json.dumps('/a~0~1\U0001f600/"\x1b')
        self.assertEqual(
            response_snapshot.bounded_pointer(path, len(expected)), expected
        )
        self.assertIsNone(response_snapshot.bounded_pointer(path, len(expected) - 1))
        huge = "~/" * 75
        before, after = {huge: 1}, {huge: 2}
        with (
            patch.object(response_snapshot, "MAX_REPORT_BYTES", 256),
            patch.object(
                response_snapshot.json, "dumps", side_effect=AssertionError("escaped")
            ),
        ):
            self.assertIsNone(response_snapshot.bounded_pointer((huge,), 256))
            report = response_snapshot.json_comparison_report(before, after, (huge,))
        self.assertEqual(
            report.splitlines(),
            ["OFFLINE JSON COMPARISON", response_snapshot.TRUNCATION_NOTICE],
        )

    def test_comparison_reports_change_after_unchanged_oversized_key(self):
        huge = "~/" * 75
        before = {huge: {"nested": [1]}, "~z": 1}
        after = {huge: {"nested": [1]}, "~z": 2}
        with patch.object(response_snapshot, "MAX_REPORT_BYTES", 256):
            report = response_snapshot.json_comparison_report(before, after)
        self.assertIn('Changed "/~0z" (number)', report)
        self.assertNotIn(response_snapshot.TRUNCATION_NOTICE, report)

    def test_bounded_join_counts_utf8_bytes_exactly(self):
        self.assertEqual(bounded_join(("å", "b"), "", limit=4, notice="!"), "åb")
        self.assertEqual(bounded_join(("å", "b"), "", limit=3, notice="!"), "å!")
        self.assertEqual(bounded_join(("abc", "de"), "", limit=5, notice="!"), "abc!")
        self.assertEqual(bounded_join((), "", limit=5, notice="!"), "")

    def test_snapshot_reader_applies_the_same_budget(self):
        snapshot = json.dumps(
            {
                "schema": "apiweave-response-v1",
                "apiweave_version": "1.9.1",
                "operation": "postman-echo",
                "metadata": {
                    "source": "HTTP",
                    "method": "GET",
                    "status": 200,
                    "reason": "OK",
                    "media_type": "application/json",
                    "duration_ms": 1.0,
                    "decoded_bytes": 2,
                },
                "response": [0, 0],
            }
        ).encode("utf-8")
        budget = 50
        with TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            path.write_bytes(snapshot)
            with patch.object(response_snapshot, "MAX_JSON_UNITS", budget - 1):
                status, stdout, stderr = run_cli("--read-response", str(path))
                self.assertEqual(status, 1)
                self.assertIn("structural complexity budget", stderr)
            with patch.object(response_snapshot, "MAX_JSON_UNITS", budget):
                status, stdout, stderr = run_cli("--read-response", str(path))
                self.assertEqual(status, 0, stderr)
                self.assertIn("Root: array (2 items)", stdout)


class JsonInspectionTests(unittest.TestCase):
    """Exercise JSON contracts with synthetic files and fail-on-network guards."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / "document.json"
        self.examples = Path(__file__).resolve().parents[1] / "examples"
        for target in (
            "apiweave.HTTPSConnection",
            "apiweave.request_tls_context",
            "apiweave.requests.Session",
            "apiweave.run_pokeapi",
            "apiweave.run_request",
            "socket.socket",
            "socket.getaddrinfo",
        ):
            patcher = patch(target, side_effect=AssertionError("Unexpected network"))
            patcher.start()
            self.addCleanup(patcher.stop)

    def inspect(self, value, *options):
        self.path.write_text(json.dumps(value), encoding="utf-8")
        original = self.path.read_bytes()
        result = run_cli("--read-json", str(self.path), *options)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.directory.iterdir()), [self.path])
        return result

    def test_all_root_types_and_empty_containers(self):
        for value, expected in (
            ({}, "object (0 fields)"),
            ([], "array (0 items)"),
            ({"key": None}, "object (1 field)"),
            ([False], "array (1 item)"),
            ("fixture-secret", "string"),
            ("", "string"),
            (17, "number"),
            (1.25, "number"),
            (True, "boolean"),
            (False, "boolean"),
            (None, "null"),
        ):
            with self.subTest(value=value):
                status, stdout, stderr = self.inspect(value)
                self.assertEqual(status, 0)
                self.assertIn(f"Root: {expected}\n", stdout)
                self.assertIn('Selected path: ""\n', stdout)
                self.assertNotIn("fixture-secret", stdout + stderr)
                self.assertNotIn("[ERROR]", stderr)

    def test_tree_types_sizes_order_and_default_depth(self):
        status, stdout, _ = self.inspect(
            {"z": None, "data": [{"name": "fixture-secret"}, []]}
        )
        self.assertEqual(status, 0)
        self.assertEqual(
            stdout,
            'OFFLINE JSON INSPECTION\nSelected path: ""\n'
            "Root: object (2 fields)\n"
            '  "/data": array (2 items)\n'
            '    "/data/0": object (1 field)\n'
            "      ... (depth limit; 1 child not shown)\n"
            '    "/data/1": array (0 items)\n'
            '  "/z": null\n',
        )

    def test_pointer_resolution_escapes_empty_and_numeric_keys(self):
        value = {
            "data": [{"name": "fixture-secret"}],
            "a/b": {"~": {"": True}},
            "": {"": None},
            "0": "fixture-secret",
            "01": [],
            "~1": 42,
            "%2F": False,
        }
        for text, expected in (
            ("", "object (7 fields)"),
            ("/data", "array (1 item)"),
            ("/data/0/name", "string"),
            ("/a~1b/~0/", "boolean"),
            ("/", "object (1 field)"),
            ("//", "null"),
            ("/0", "string"),
            ("/01", "array (0 items)"),
            ("/~01", "number"),
            ("/%2F", "boolean"),
        ):
            with self.subTest(pointer=text):
                status, stdout, stderr = self.inspect(
                    value, "--json-path", text, "--depth", "0"
                )
                self.assertEqual(status, 0)
                self.assertIn(f"Root: {expected}\n", stdout)
                self.assertIn(
                    f"Selected path: {json.dumps(text, ensure_ascii=True)}\n", stdout
                )
                self.assertNotIn("fixture-secret", stdout + stderr)

    def test_invalid_pointer_syntax_fails_before_reading(self):
        with patch("apiweave.load_json") as load:
            for text in ("data", "#/data", "~0", "/~", "/~2", "/~~0", "/~\n"):
                with self.subTest(pointer=text):
                    status, stdout, stderr = run_cli(
                        "--read-json", str(self.path), "--json-path", text
                    )
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertIn("JSON Pointer", stderr)
                    self.assertNotIn("\n/~", stderr)
            load.assert_not_called()

    def test_unresolved_pointers_are_document_errors(self):
        for text in (
            "/missing",
            "/data/1",
            "/data/-1",
            "/data/01",
            "/data/+0",
            "/data/-",
            "/data/",
            "/data/١",
            "/data/" + "9" * 5000,
            "/data/0/child",
            "/empty/0",
        ):
            with self.subTest(pointer=text[:40]):
                status, stdout, stderr = self.inspect(
                    {"data": [None], "empty": []}, "--json-path", text
                )
                self.assertEqual((status, stdout), (1, ""))
                self.assertIn("JSON Pointer does not resolve", stderr)

    def test_array_compaction_and_max_items(self):
        value = {"tags": list(range(25)), "meta": {"ids": list(range(3))}}
        status, stdout, stderr = self.inspect(value)
        self.assertEqual(status, 0, stderr)
        self.assertIn('"/tags": array (25 items)', stdout)
        self.assertIn('"/tags/9": number', stdout)
        self.assertNotIn('"/tags/10":', stdout)
        self.assertIn("... (item limit; 15 items not shown)", stdout)
        # Object keys are never capped, so key navigation stays complete.
        self.assertIn('"/meta": object (1 field)', stdout)
        status, stdout, stderr = self.inspect(value, "--max-items", "3")
        self.assertEqual(status, 0, stderr)
        self.assertIn('"/tags/2": number', stdout)
        self.assertNotIn('"/tags/3":', stdout)
        self.assertIn("... (item limit; 22 items not shown)", stdout)
        # Exact boundary: the limit is inclusive and adds no omission line.
        status, stdout, _ = self.inspect(list(range(10)))
        self.assertEqual(status, 0)
        self.assertIn('"/9": number', stdout)
        self.assertNotIn("item limit", stdout)
        status, stdout, _ = self.inspect(list(range(11)))
        self.assertEqual(status, 0)
        self.assertIn("... (item limit; 1 item not shown)", stdout)
        self.assertNotIn('"/10":', stdout)

    def test_display_depth_boundaries_and_relative_selection(self):
        value = {"data": [{"child": {"leaf": "fixture-secret"}}], "empty": []}
        for depth in (0, 1, 2, 3, 10):
            with self.subTest(depth=depth):
                status, stdout, _ = self.inspect(value, "--depth", str(depth))
                self.assertEqual(status, 0)
                self.assertEqual('"/data":' in stdout, depth >= 1)
                self.assertEqual('"/data/0":' in stdout, depth >= 2)
                self.assertEqual('"/data/0/child":' in stdout, depth >= 3)
                self.assertEqual('"/data/0/child/leaf":' in stdout, depth >= 4)
                self.assertEqual("depth limit" in stdout, depth < 4)
        status, stdout, _ = self.inspect(
            value, "--json-path", "/data/0", "--depth", "1"
        )
        self.assertEqual(status, 0)
        self.assertIn('  "/data/0/child": object (1 field)\n', stdout)
        self.assertNotIn('"/data/0/child/leaf"', stdout)
        self.assertNotIn("fixture-secret", stdout)

    def test_invalid_and_repeated_options_precede_file_access(self):
        base = ("--read-json", str(self.path))
        cases = [
            ("--read-json",),
            base + base,
            base + ("--json-path",),
            base + ("--json-path", "", "--json-path", ""),
            base + ("--depth",),
            base + ("--depth", "1", "--depth", "2"),
            base + ("--depth", "-1"),
            base + ("--depth", "11"),
            base + ("--depth", "fixture-secret"),
            ("--read-json", "fixture\0secret"),
            ("--json-path", ""),
            ("--depth", "0"),
        ]
        for extra in (
            ("--read-response", "snapshot.json"),
            ("--rea", "snapshot.json"),
            ("--compare-responses", "a", "b"),
            ("--request", "postman-echo"),
            ("--openapi", "spec.json"),
            ("--html", "page.html"),
            ("--metadata", "robots", "robots.txt"),
            ("--limit", "1"),
            ("--offset", "0"),
            ("--inspect",),
            ("--export-json", "out.json"),
            ("--json", "{}"),
            ("--param", "topic=test"),
            ("--save-response", "out.json"),
            ("--select", "p"),
            ("--openapi-method", "GET"),
            ("--version",),
        ):
            cases.append(base + extra)
        for mode in (
            ("--compare-responses", "a", "b"),
            ("--request", "postman-echo"),
            ("--openapi", "spec.json"),
            ("--html", "page.html"),
            ("--metadata", "robots", "robots.txt"),
            ("--version",),
        ):
            cases.extend(
                mode + option for option in (("--json-path", ""), ("--depth", "1"))
            )
        with (
            patch("apiweave.load_json") as load_json,
            patch("apiweave.load_snapshot") as load_snapshot,
        ):
            for args in cases:
                with self.subTest(args=args):
                    status, stdout, stderr = run_cli(*args)
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertIn("error:", stderr)
                    self.assertNotIn("fixture-secret", stderr)
                    self.assertNotIn("\0", stderr)
            load_json.assert_not_called()
            load_snapshot.assert_not_called()

    def test_strict_json_errors_are_sanitized(self):
        for data, message in (
            (b'{"fixture-secret":', "valid UTF-8 JSON"),
            (b"\xff", "valid UTF-8 JSON"),
            (BOM_UTF8 + b"{}", "valid UTF-8 JSON"),
            ("{}".encode("utf-16"), "valid UTF-8 JSON"),
            (b'{"a":1,"\\u0061":2}', "Duplicate JSON object key."),
            (b'{"ok":0,"nested":{"a":1,"a":2}}', "Duplicate JSON object key."),
            (b"NaN", "JSON numbers must be finite."),
            (b"Infinity", "JSON numbers must be finite."),
            (b"-Infinity", "JSON numbers must be finite."),
            (b"1e9999", "JSON numbers must be finite."),
            (b"-1e9999", "JSON numbers must be finite."),
            (b"01", "valid UTF-8 JSON"),
        ):
            with self.subTest(data=data):
                self.path.write_bytes(data)
                status, stdout, stderr = run_cli(
                    "--read-json", str(self.path), "--depth", "0"
                )
                self.assertEqual((status, stdout), (1, ""))
                self.assertIn(message, stderr)
                self.assertNotIn("fixture-secret", stderr)
                self.assertEqual(self.path.read_bytes(), data)

    def test_input_size_exact_boundary(self):
        limit = response_snapshot.MAX_SNAPSHOT_BYTES
        data = b'"' + b"x" * (limit - 2) + b'"'
        for contents, expected in ((data, 0), (data + b" ", 1)):
            self.path.write_bytes(contents)
            status, stdout, stderr = run_cli("--read-json", str(self.path))
            self.assertEqual(status, expected)
            if expected:
                self.assertEqual(stdout, "")
                self.assertIn("512 KiB size limit", stderr)
            else:
                self.assertIn("Root: string\n", stdout)
                self.assertLess(len(stdout), 200)

    def test_input_depth_is_independent_of_display_and_navigation(self):
        for depth in (512, 513, 1500):
            data = (
                b'{"ok":null,"deep":'
                + b"[" * (depth - 1)
                + b"0"
                + b"]" * (depth - 1)
                + b"}"
            )
            self.path.write_bytes(data)
            status, stdout, stderr = run_cli(
                "--read-json", str(self.path), "--json-path", "/ok", "--depth", "0"
            )
            self.assertEqual(status, 0 if depth == 512 else 1)
            if depth == 512:
                self.assertIn("Root: null\n", stdout)
            else:
                self.assertEqual(stdout, "")
                self.assertIn("JSON document is nested too deeply.", stderr)

    def test_special_missing_and_unreadable_files(self):
        os.mkfifo(self.path)
        for path, message in (
            (self.path, "Expected a regular local file."),
            (self.directory, "Expected a regular local file."),
            (self.directory / "missing.json", "Could not read the JSON file."),
        ):
            status, stdout, stderr = run_cli("--read-json", str(path))
            self.assertEqual((status, stdout), (1, ""))
            self.assertIn(message, stderr)
        with patch("response_snapshot.read_local_bytes", side_effect=PermissionError()):
            status, stdout, stderr = run_cli("--read-json", str(self.path))
        self.assertEqual((status, stdout), (1, ""))
        self.assertIn("Could not read the JSON file.", stderr)

    def test_terminal_safety_in_field_paths_values_and_errors(self):
        key = "line\n\x1b[31m\u202eé/\ud800"
        status, stdout, stderr = self.inspect(
            {key: "fixture-secret"}, "--json-path", "/" + key.replace("/", "~1")
        )
        self.assertEqual(status, 0)
        self.assertTrue(stdout.isascii())
        self.assertNotIn("\x1b", stdout + stderr)
        self.assertNotIn("\u202e", stdout + stderr)
        self.assertIn("\\u001b", stdout)
        self.assertIn("\\ud800", stdout)
        self.assertNotIn("fixture-secret", stdout + stderr)
        status, stdout, stderr = run_cli("--read-json", "missing\n\x1bfixture-secret")
        self.assertEqual((status, stdout), (1, ""))
        self.assertNotIn("\x1b", stderr)
        self.assertNotIn("fixture-secret", stderr)

    def test_report_limit_marks_truncation_and_stops_rendering(self):
        value = {f"field{i:05}": None for i in range(12000)}
        status, stdout, _ = self.inspect(value)
        self.assertEqual(status, 0)
        self.assertTrue(stdout.endswith(response_snapshot.TRUNCATION_NOTICE + "\n"))
        self.assertLessEqual(len(stdout.encode("utf-8")), 256 * 1024)
        self.assertNotIn('"/field11999"', stdout)
        original = response_snapshot.bounded_pointer
        with (
            patch("response_snapshot.MAX_REPORT_BYTES", 400),
            patch("response_snapshot.bounded_pointer", wraps=original) as render,
        ):
            status, stdout, _ = self.inspect(value)
        self.assertEqual(status, 0)
        self.assertGreater(render.call_count, 0)
        self.assertLess(render.call_count, 30)
        self.assertLessEqual(len(stdout.encode("utf-8")), 400)
        status, stdout, _ = self.inspect({"é" * 80000: 0})
        self.assertEqual(status, 0)
        self.assertIn(response_snapshot.TRUNCATION_NOTICE, stdout)
        self.assertLessEqual(len(stdout.encode("utf-8")), 256 * 1024)

    def test_snapshot_navigation_is_relative_to_response(self):
        source = self.examples / "response-before.json"
        original = source.read_bytes()
        status, stdout, _ = run_cli(
            "--read-response", str(source), "--json-path", "/items/0", "--depth", "1"
        )
        self.assertEqual(status, 0)
        self.assertIn('operation: "postman-echo"\n', stdout)
        self.assertIn('Selected path: "/items/0"\nRoot: object (2 fields)\n', stdout)
        self.assertIn('  "/items/0/name": string\n', stdout)
        self.assertNotIn("alpha", stdout)
        status, stdout, stderr = run_cli(
            "--read-response", str(source), "--json-path", "/response"
        )
        self.assertEqual((status, stdout), (1, ""))
        self.assertIn("does not resolve", stderr)
        self.assertEqual(source.read_bytes(), original)

    def test_snapshot_empty_pointer_is_not_absent(self):
        source = str(self.examples / "response-before.json")
        status, legacy, _ = run_cli("--read-response", source)
        self.assertEqual(status, 0)
        status, selected, _ = run_cli("--read-response", source, "--json-path", "")
        self.assertEqual(status, 0)
        self.assertNotIn("Selected path:", legacy)
        self.assertIn('Selected path: ""\n', selected)
        self.assertNotIn('"/items/0"', legacy)
        self.assertIn('"/items/0"', selected)
        status, shallow, _ = run_cli("--read-response", source, "--depth", "0")
        self.assertEqual(status, 0)
        self.assertIn("depth limit; 4 children not shown", shallow)
        self.assertNotIn('"/items"', shallow)

    def test_snapshot_validation_messages_and_response_depth_remain_unchanged(self):
        snapshot = json.loads((self.examples / "response-before.json").read_bytes())
        for depth in (512, 513):
            response = "[" * depth + "0" + "]" * depth
            data = (
                json.dumps({**snapshot, "response": None})
                .replace("null}", response + "}")
                .encode()
            )
            self.path.write_bytes(data)
            status, stdout, stderr = run_cli(
                "--read-response", str(self.path), "--depth", "0"
            )
            self.assertEqual(status, 0 if depth == 512 else 1)
            if depth == 513:
                self.assertEqual(stdout, "")
                self.assertIn("FILE: Snapshot response is nested too deeply.\n", stderr)
        self.path.write_bytes(b'{"fixture-secret":')
        status, stdout, stderr = run_cli("--read-response", str(self.path))
        self.assertEqual((status, stdout), (1, ""))
        self.assertIn("FILE: Snapshot must contain valid UTF-8 JSON.\n", stderr)

    def test_snapshot_legacy_example_reports_are_exact(self):
        before = str(self.examples / "response-before.json")
        after = str(self.examples / "response-after.json")
        status, stdout, _ = run_cli("--read-response", before)
        self.assertEqual(status, 0)
        self.assertEqual(
            stdout,
            'OFFLINE RESPONSE SNAPSHOT\noperation: "postman-echo"\n'
            'apiweave_version: "1.0.0"\nsource: "HTTP"\nmethod: "GET"\n'
            'status: 200\nreason: "OK"\nmedia_type: "application/json"\n'
            "duration_ms: 180\ndecoded_bytes: 118\nResponse structure:\n"
            'Root: object (4 fields)\n  "/items": array\n  "/page": number\n'
            '  "/service": string\n  "/total": number\n',
        )
        status, stdout, _ = run_cli("--compare-responses", before, after)
        self.assertEqual(status, 0)
        self.assertEqual(
            stdout,
            "OFFLINE RESPONSE COMPARISON\nMetadata changes:\n"
            "  duration_ms: 180 to 150\n  decoded_bytes: 118 to 129\n"
            'Response changes:\nChanged "/items/0/name" (string)\n'
            'Changed "/items/1/id" (number)\nChanged "/items/1/name" (string)\n'
            'Added "/next" (string)\nChanged "/page" (number)\nRemoved "/total" (number)\n',
        )

    def test_snapshot_navigation_errors_precede_loading(self):
        base = ("--read-response", str(self.path))
        with patch("apiweave.load_snapshot") as load:
            for extra in (
                ("--json-path", "/~2"),
                ("--json-path", "", "--json-path", ""),
                ("--depth", "0", "--depth", "1"),
                ("--depth", "-1"),
                ("--depth", "11"),
                ("--json", "{}"),
                ("--limit", "1"),
            ):
                status, stdout, _ = run_cli(*(base + extra))
                self.assertEqual((status, stdout), (2, ""))
            load.assert_not_called()

    def test_all_six_compatibility_aliases(self):
        source = str(self.examples / "response-before.json")
        expected = run_cli("--read-response", source)
        for flag in ("--rea", "--read", "--read-"):
            self.assertEqual(run_cli(flag, source), expected)
        for flag in ("--j", "--js", "--jso", "--json"):
            with patch("apiweave.run_request", return_value=0) as run:
                status, _, _ = run_cli("--request", "postman-echo-post", flag, "{}")
                self.assertEqual(status, 0)
                self.assertEqual(run.call_args.kwargs["request_body"], b"{}")
        for args in (
            ("--request", "postman-echo-post", "--j", "{}", "--json", "{}"),
            ("--rea", source, "--read-response", source),
            ("--read", source, "--read", source),
            ("--rea", source, "--read-json", str(self.path)),
        ):
            status, stdout, _ = run_cli(*args)
            self.assertEqual((status, stdout), (2, ""))

    def test_help_shows_contract_and_hides_compatibility_aliases(self):
        status, stdout, stderr = run_cli("--help")
        self.assertEqual((status, stderr), (0, ""))
        for text in (
            "--read-json FILE",
            "--json-path POINTER",
            "--depth N",
            "default: 2",
        ):
            self.assertIn(text, stdout)
        for text in ("--rea ", "--read ", "--read- ", "--j ", "--js ", "--jso "):
            self.assertNotIn(text, stdout)

    def test_direct_script_from_another_directory(self):
        """Run the real script with small inputs, a deadline and no cache writes."""
        script = self.examples.parent / "apiweave.py"
        self.path = self.directory / "-fictional café.json"
        self.path.write_text('{"data":[{"name":"fixture-secret"}]}', encoding="utf-8")
        original = self.path.read_bytes()
        environment = dict(
            os.environ,
            NO_COLOR="1",
            PYTHONIOENCODING="utf-8",
            XDG_CACHE_HOME=str(self.directory / "cache"),
        )
        for args, expected, message in (
            (("--version",), 0, "APIWeave 1.16.0"),
            (("--help",), 0, "--read-json FILE"),
            (
                ("--read-json=./" + self.path.name, "--json-path", "/data/0"),
                0,
                "Root: object",
            ),
            (("--read-json", "missing.json"), 1, "Could not read the JSON file."),
            (("--read-json", str(self.path), "--depth", "11"), 2, "between 0 and 10"),
        ):
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, str(script), *args],
                    cwd=self.directory,
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(result.returncode, expected)
                self.assertIn(
                    message, result.stdout if expected == 0 else result.stderr
                )
                self.assertNotIn("fixture-secret", result.stdout + result.stderr)
                if expected:
                    self.assertEqual(result.stdout, "")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.directory.iterdir()), [self.path])


class SnapshotAnalysisTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.before = Path(directory.name) / "before.json"
        self.after = Path(directory.name) / "after.json"
        for name in ("HTTPSConnection", "request_tls_context", "requests.Session"):
            patcher = patch(
                f"apiweave.{name}", side_effect=AssertionError("Unexpected network")
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def snapshot(self, response, *, operation="postman-echo", **metadata):
        return {
            "schema": "apiweave-response-v1",
            "apiweave_version": "0.7.0",
            "operation": operation,
            "metadata": {
                "source": "HTTP",
                "method": "GET",
                "status": 200,
                "reason": "OK",
                "media_type": "application/json",
                "duration_ms": 1.0,
                "decoded_bytes": 100,
                **metadata,
            },
            "response": response,
        }

    def write(self, path, snapshot):
        path.write_text(json.dumps(snapshot), encoding="utf-8")

    def test_reads_structure_and_metadata_without_response_values(self):
        data = self.snapshot(
            {"key/\x1b~\né": ["fixture-value"], "": None},
            status=299,
            reason="",
            media_type=None,
        )
        self.write(self.before, data)
        original = self.before.read_bytes()
        status, stdout, stderr = run_cli("--read-response", str(self.before))
        self.assertEqual(status, 0)
        self.assertNotIn("[ERROR]", stderr)
        for line in (
            'apiweave_version: "0.7.0"',
            "status: 299",
            "media_type: null",
            "Root: object (2 fields)",
            r'  "/key~1\u001b~0\n\u00e9": array',
            '  "/": null',
        ):
            self.assertIn(line, stdout.splitlines())
        self.assertNotIn("\x1b", stdout)
        self.assertNotIn("fixture-value", stdout + stderr)
        self.assertEqual(self.before.read_bytes(), original)

    def test_compares_metadata_and_response_separately(self):
        self.write(
            self.before,
            self.snapshot(
                {"same": {"a": 1, "b": 2}, "list": ["old-value", False, 7], "gone": [1]}
            ),
        )
        self.write(
            self.after,
            self.snapshot(
                {
                    "new/key~": {"child": 1},
                    "list": ["new-value", 0],
                    "same": {"b": 2, "a": 1.0},
                },
                operation="postman-echo-post",
                method="POST",
            ),
        )
        originals = (self.before.read_bytes(), self.after.read_bytes())
        status, stdout, stderr = run_cli(
            "--compare-responses", str(self.before), str(self.after)
        )
        self.assertEqual(status, 0)
        metadata, response = stdout.split("Response changes:\n")
        self.assertIn("Warning: snapshots describe different operations.", metadata)
        self.assertIn('method: "GET" to "POST"', metadata)
        self.assertEqual(
            response.splitlines(),
            [
                'Removed "/gone" (array)',
                'Changed "/list/0" (string)',
                'Changed "/list/1": boolean to number',
                'Removed "/list/2" (number)',
                'Added "/new~1key~0" (object)',
            ],
        )
        for value in ("old-value", "new-value"):
            self.assertNotIn(value, stdout + stderr)
        self.assertEqual((self.before.read_bytes(), self.after.read_bytes()), originals)

    def test_compares_array_order_and_root_values(self):
        for before, after, expected in (
            (
                ["a", "b"],
                ["b", "a", None],
                'Changed "/0" (string)\nChanged "/1" (string)\nAdded "/2" (null)',
            ),
            (None, {}, 'Changed "": null to object'),
            ({"b": 1.0, "a": 2}, {"a": 2, "b": 1}, "  None."),
        ):
            with self.subTest(expected=expected):
                self.write(self.before, self.snapshot(before))
                self.write(self.after, self.snapshot(after))
                status, stdout, _ = run_cli(
                    "--compare-responses", str(self.before), str(self.after)
                )
                self.assertEqual(status, 0)
                self.assertEqual(
                    stdout.split("Response changes:\n")[1], expected + "\n"
                )

    def test_snapshot_analysis_rejects_mixed_and_repeated_options(self):
        read = ("--read-response", str(self.before))
        compare = ("--compare-responses", str(self.before), str(self.after))
        with patch("apiweave.load_snapshot") as load:
            for args in (
                read + read,
                compare + compare,
                read + compare,
                read + ("--openapi", "spec.json"),
                compare + ("--request", "postman-echo"),
                read + ("--limit", "1"),
                read + ("--offset", "0"),
                compare + ("--inspect",),
                compare + ("--export-json", "result.json"),
                read + ("--param", "demo=x"),
                read + ("--json", "{}"),
                compare + ("--save-response", "result.json"),
                ("--compare-responses", str(self.before)),
            ):
                with self.subTest(args=args):
                    status, stdout, stderr = run_cli(*args)
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertIn("error:", stderr)
            load.assert_not_called()

    def test_invalid_snapshots_fail_without_partial_output(self):
        valid = self.snapshot(None)
        self.write(self.before, valid)
        prefix = json.dumps(valid)[: -len("null}")]
        missing = dict(valid)
        del missing["response"]
        missing_metadata = self.snapshot({})
        del missing_metadata["metadata"]["reason"]
        for data, error in (
            (b'{"fixture-secret":', "valid UTF-8 JSON"),
            (b"\xff", "valid UTF-8 JSON"),
            (b" " * (512 * 1024 + 1), "512 KiB"),
            (json.dumps({**valid, "schema": "v2"}).encode(), "apiweave-response-v1"),
            (json.dumps(missing).encode(), "missing the response"),
            (json.dumps(missing_metadata).encode(), "complete HTTP"),
            (json.dumps(self.snapshot(None, status=True)).encode(), "Invalid HTTP"),
            (json.dumps(self.snapshot(None, duration_ms=-1)).encode(), "Invalid HTTP"),
            (
                json.dumps(self.snapshot(None, decoded_bytes=-1)).encode(),
                "Invalid HTTP",
            ),
            ((prefix + r'{"a":1,"\u0061":2}}').encode(), "Duplicate JSON"),
            ((prefix + "NaN}").encode(), "must be finite"),
            ((prefix + "1e9999}").encode(), "must be finite"),
            (
                (prefix + "[" * 513 + "0" + "]" * 513 + "}").encode(),
                "nested too deeply",
            ),
        ):
            with self.subTest(error=error):
                self.after.write_bytes(data)
                status, stdout, stderr = run_cli(
                    "--compare-responses", str(self.before), str(self.after)
                )
                self.assertEqual((status, stdout), (1, ""))
                self.assertIn("AFTER: ", stderr)
                self.assertIn(error, stderr)
                self.assertNotIn("fixture-secret", stderr)

    def test_snapshot_reader_rejects_special_files(self):
        os.mkfifo(self.before)
        status, stdout, stderr = run_cli("--read-response", str(self.before))
        self.assertEqual((status, stdout), (1, ""))
        self.assertIn("regular local file", stderr)

    def test_pointer_resolution_precedes_snapshot_report_truncation(self):
        self.write(self.before, self.snapshot({}, operation="a" * 270_000))
        args = ("--read-response", str(self.before), "--json-path")

        with self.subTest(pointer="/missing"):
            status, stdout, stderr = run_cli(*args, "/missing")
            self.assertEqual(status, 1)
            self.assertEqual(stdout, "")
            self.assertIn("JSON Pointer does not resolve in this document.", stderr)

        with self.subTest(pointer=""):
            status, stdout, stderr = run_cli(*args, "")
            self.assertEqual(status, 0)
            self.assertNotIn("[ERROR]", stderr)
            self.assertTrue(stdout.startswith("OFFLINE RESPONSE SNAPSHOT\n"))
            self.assertTrue(
                stdout.endswith(
                    "Report truncated at 256 KiB; results are incomplete.\n"
                )
            )
            self.assertLessEqual(len(stdout.encode("utf-8")), 256 * 1024)

    def test_large_comparison_marks_incomplete_output(self):
        self.write(self.before, self.snapshot({}))
        self.write(self.after, self.snapshot({f"field{i}": 0 for i in range(12000)}))
        status, stdout, _ = run_cli(
            "--compare-responses", str(self.before), str(self.after)
        )
        self.assertEqual(status, 0)
        self.assertIn('Added "/field0" (number)\n', stdout)
        self.assertTrue(
            stdout.endswith("Report truncated at 256 KiB; results are incomplete.\n")
        )
        self.assertLessEqual(len(stdout.encode()), 256 * 1024)


class JsonComparisonTests(unittest.TestCase):
    """Exercise general offline JSON comparison and its CLI contract."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.before = self.directory / "before.json"
        self.after = self.directory / "after.json"
        self.examples = Path(__file__).resolve().parents[1] / "examples"
        for target in (
            "apiweave.HTTPSConnection",
            "apiweave.request_tls_context",
            "apiweave.requests.Session",
            "apiweave.run_pokeapi",
            "apiweave.run_request",
            "socket.socket",
            "socket.getaddrinfo",
        ):
            patcher = patch(target, side_effect=AssertionError("Unexpected network"))
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, path, data):
        path.write_text(json.dumps(data), encoding="utf-8")

    def compare(self, *extra):
        return run_cli("--compare-json", str(self.before), str(self.after), *extra)

    def assert_inputs_preserved(self, originals):
        self.assertEqual((self.before.read_bytes(), self.after.read_bytes()), originals)
        self.assertEqual(
            sorted(path.name for path in self.directory.iterdir()),
            ["after.json", "before.json"],
        )

    def test_identical_root_types_and_boolean_distinction(self):
        for value in ({}, [], "", 0, True, None, {"a": [1, {"b": None}]}):
            with self.subTest(value=value):
                self.write(self.before, value)
                self.write(self.after, value)
                originals = (self.before.read_bytes(), self.after.read_bytes())
                status, stdout, stderr = self.compare()
                self.assertEqual(status, 0)
                self.assertNotIn("[ERROR]", stderr)
                self.assertEqual(
                    stdout,
                    'OFFLINE JSON COMPARISON\nSelected path: ""\n'
                    "JSON changes:\nNo differences.\n",
                )
                self.assert_inputs_preserved(originals)
        for before, after, expected in (
            (1, 1.0, "No differences."),
            (0, False, 'Changed "": number to boolean'),
            (True, 1, 'Changed "": boolean to number'),
        ):
            with self.subTest(expected=expected):
                self.write(self.before, before)
                self.write(self.after, after)
                status, stdout, _ = self.compare()
                self.assertEqual(status, 0)
                self.assertEqual(stdout.split("JSON changes:\n")[1], expected + "\n")

    def test_added_removed_changed_fields_and_type_changes(self):
        self.write(
            self.before,
            {"gone": [1], "list": ["old-value", False, 7], "same": {"a": 1, "b": 2}},
        )
        self.write(
            self.after,
            {
                "new/key~": {"child": 1},
                "list": ["new-value", 0],
                "same": {"b": 2, "a": 1.0},
            },
        )
        originals = (self.before.read_bytes(), self.after.read_bytes())
        status, stdout, stderr = self.compare()
        self.assertEqual(status, 0)
        self.assertNotIn("[ERROR]", stderr)
        self.assertEqual(
            stdout,
            "OFFLINE JSON COMPARISON\n"
            'Selected path: ""\n'
            "JSON changes:\n"
            'Removed "/gone" (array)\n'
            'Changed "/list/0" (string)\n'
            'Changed "/list/1": boolean to number\n'
            'Removed "/list/2" (number)\n'
            'Added "/new~1key~0" (object)\n',
        )
        for value in ("old-value", "new-value", "child"):
            self.assertNotIn(value, stdout + stderr)
        self.assert_inputs_preserved(originals)

    def test_positional_arrays_and_root_type_changes(self):
        for before, after, expected in (
            (
                ["a", "b"],
                ["b", "a", None],
                'Changed "/0" (string)\nChanged "/1" (string)\nAdded "/2" (null)',
            ),
            (None, {}, 'Changed "": null to object'),
            ({"b": 1.0, "a": 2}, {"a": 2, "b": 1}, "No differences."),
        ):
            with self.subTest(expected=expected):
                self.write(self.before, before)
                self.write(self.after, after)
                status, stdout, _ = self.compare()
                self.assertEqual(status, 0)
                self.assertEqual(stdout.split("JSON changes:\n")[1], expected + "\n")

    def test_pointer_selection_keeps_document_root_prefix(self):
        self.write(self.before, {"data": [1, 2], "meta": {"a": 1}})
        self.write(self.after, {"data": [1, 3], "meta": {"a": 1}})
        for pointer, expected in (
            (
                "",
                (
                    'OFFLINE JSON COMPARISON\nSelected path: ""\nJSON changes:\n'
                    'Changed "/data/1" (number)\n'
                ),
            ),
            (
                "/data",
                (
                    'OFFLINE JSON COMPARISON\nSelected path: "/data"\nJSON changes:\n'
                    'Changed "/data/1" (number)\n'
                ),
            ),
            (
                "/meta",
                (
                    'OFFLINE JSON COMPARISON\nSelected path: "/meta"\nJSON changes:\n'
                    "No differences.\n"
                ),
            ),
        ):
            with self.subTest(pointer=pointer):
                status, stdout, stderr = self.compare("--json-path", pointer)
                self.assertEqual(status, 0)
                self.assertNotIn("[ERROR]", stderr)
                self.assertEqual(stdout, expected)

    def test_pointer_escapes_slash_tilde_and_empty_keys(self):
        self.write(self.before, {"a/b": 1, "c~d": {"x": 1}, "": 2})
        self.write(self.after, {"a/b": 3, "c~d": {"x": 2}, "": 3})
        status, stdout, _ = self.compare("--json-path", "")
        self.assertEqual(status, 0)
        self.assertEqual(
            stdout.split("JSON changes:\n")[1],
            'Changed "/" (number)\n'
            'Changed "/a~1b" (number)\n'
            'Changed "/c~0d/x" (number)\n',
        )

    def test_pointer_must_resolve_in_both_documents(self):
        self.write(self.before, {"data": [1]})
        self.write(self.after, {"other": 1})
        status, stdout, stderr = self.compare("--json-path", "/data")
        self.assertEqual((status, stdout), (1, ""))
        self.assertIn("FILE: JSON Pointer does not resolve in this document.", stderr)
        self.assertNotIn("/data", stderr)
        status, stdout, stderr = self.compare("--json-path", "/other")
        self.assertEqual((status, stdout), (1, ""))
        self.assertIn("FILE: JSON Pointer does not resolve in this document.", stderr)
        self.assertNotIn("/other", stderr)

    def test_documents_are_fully_validated_before_comparison(self):
        for data, label, message in (
            (b'{"data":[1],"x":1,"x":2}', "AFTER: ", "Duplicate JSON object key."),
            (b"NaN", "AFTER: ", "JSON numbers must be finite."),
            (b"\xff", "AFTER: ", "Document must contain valid UTF-8 JSON."),
            (BOM_UTF8 + b"{}", "AFTER: ", "Document must contain valid UTF-8 JSON."),
            (b'{"broken":', "AFTER: ", "Document must contain valid UTF-8 JSON."),
        ):
            with self.subTest(data=data):
                self.write(self.before, {"data": [1]})
                self.after.write_bytes(data)
                status, stdout, stderr = self.compare("--json-path", "/data")
                self.assertEqual((status, stdout), (1, ""))
                self.assertIn(label + message, stderr)

    def test_validation_depth_boundary_and_rejection(self):
        deepest = 'Changed "/' + "0/" * 511 + '0" (number)\n'
        self.before.write_text("[" * 512 + "1" + "]" * 512, encoding="utf-8")
        self.after.write_text("[" * 512 + "2" + "]" * 512, encoding="utf-8")
        status, stdout, stderr = self.compare()
        self.assertEqual(status, 0)
        self.assertNotIn("[ERROR]", stderr)
        self.assertEqual(stdout.split("JSON changes:\n")[1], deepest)
        self.after.write_text("[" * 512 + "1" + "]" * 512, encoding="utf-8")
        status, stdout, _ = self.compare()
        self.assertEqual(stdout.split("JSON changes:\n")[1], "No differences.\n")
        self.after.write_text("[" * 513 + "1" + "]" * 513, encoding="utf-8")
        status, stdout, stderr = self.compare()
        self.assertEqual((status, stdout), (1, ""))
        self.assertIn("AFTER: JSON document is nested too deeply.", stderr)

    def test_oversized_special_and_missing_inputs(self):
        self.write(self.before, {"ok": 1})
        self.after.write_bytes(b" " * (512 * 1024 + 1))
        status, stdout, stderr = self.compare()
        self.assertEqual((status, stdout), (1, ""))
        self.assertIn("AFTER: JSON document exceeds the 512 KiB size limit.", stderr)
        self.before.unlink()
        os.mkfifo(self.before)
        self.write(self.after, {"ok": 1})
        status, stdout, stderr = self.compare()
        self.assertEqual((status, stdout), (1, ""))
        self.assertIn("BEFORE: Expected a regular local file.", stderr)
        self.before.unlink()
        status, stdout, stderr = self.compare()
        self.assertEqual((status, stdout), (1, ""))
        self.assertIn("BEFORE: Could not read the JSON file.", stderr)

    def test_terminal_safety_and_value_withholding(self):
        self.write(self.before, {"key/\x1b~\né": "before-secret", "ctrl\x07": [None]})
        self.write(self.after, {"key/\x1b~\né": "after-secret", "ctrl\x07": [None]})
        status, stdout, stderr = self.compare()
        self.assertEqual(status, 0)
        self.assertNotIn("[ERROR]", stderr)
        self.assertEqual(
            stdout.split("JSON changes:\n")[1],
            'Changed "/key~1\\u001b~0\\n\\u00e9" (string)\n',
        )
        for value in ("secret", "\x1b", "\x07"):
            self.assertNotIn(value, stdout)

    def test_report_truncation_marks_incomplete_output(self):
        self.write(self.before, {})
        self.write(self.after, {f"field{i}": 0 for i in range(12000)})
        status, stdout, _ = self.compare()
        self.assertEqual(status, 0)
        self.assertIn('Added "/field0" (number)\n', stdout)
        self.assertTrue(
            stdout.endswith("Report truncated at 256 KiB; results are incomplete.\n")
        )
        self.assertLessEqual(len(stdout.encode()), 256 * 1024)
        original = response_snapshot.bounded_pointer
        with (
            patch("response_snapshot.MAX_REPORT_BYTES", 400),
            patch("response_snapshot.bounded_pointer", wraps=original) as render,
        ):
            status, stdout, _ = self.compare()
        self.assertEqual(status, 0)
        self.assertIn(response_snapshot.TRUNCATION_NOTICE, stdout)
        self.assertLessEqual(len(stdout.encode()), 400)
        self.assertGreater(render.call_count, 0)
        self.assertLess(render.call_count, 30)

    def test_invalid_and_repeated_combinations_precede_loading(self):
        self.write(self.before, {"data": 1})
        self.write(self.after, {"data": 1})
        compare = ("--compare-json", str(self.before), str(self.after))
        cases = [
            compare + compare,
            compare + ("--json-path", "/data", "--depth", "1"),
            compare + ("--depth", "1"),
            compare + ("--json-path",),
            compare + ("--json-path", "no-slash"),
            compare + ("--json-path", "", "--json-path", ""),
            ("--compare-json", str(self.before)),
            ("--compare-json",),
        ]
        for extra in (
            ("--depth", "1"),
            ("--json-path",),
            ("--json-path", "no-slash"),
            ("--json-path", "", "--json-path", ""),
            ("--read-json", "other.json"),
            ("--read-response", "snapshot.json"),
            ("--compare-responses", "a.json", "b.json"),
            ("--request", "postman-echo"),
            ("--openapi", "spec.json"),
            ("--html", "page.html"),
            ("--metadata", "robots", "robots.txt"),
            ("--limit", "1"),
            ("--offset", "0"),
            ("--inspect",),
            ("--export-json", "out.json"),
            ("--json", "{}"),
            ("--param", "topic=test"),
            ("--save-response", "out.json"),
            ("--version",),
        ):
            cases.append(compare + extra)
        with (
            patch("apiweave.load_json") as load_json,
            patch("apiweave.load_snapshot") as load_snapshot,
        ):
            for args in cases:
                with self.subTest(args=args):
                    status, stdout, stderr = run_cli(*args)
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertIn("error:", stderr)
                    self.assertNotIn("\0", stderr)
            for args in (
                ("--compare-json", "fixture\0secret", str(self.after)),
                ("--compare-json", str(self.before), "fixture\0secret"),
            ):
                with self.subTest(args=args):
                    status, stdout, stderr = run_cli(*args)
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertIn("without NUL", stderr)
                    self.assertNotIn("\0", stderr)
                    self.assertNotIn("fixture", stderr)
            load_json.assert_not_called()
            load_snapshot.assert_not_called()

    def test_legacy_comparison_aliases_remain_snapshot_comparisons(self):
        snapshot = {
            "schema": "apiweave-response-v1",
            "apiweave_version": "0.7.0",
            "operation": "postman-echo",
            "metadata": {
                "source": "HTTP",
                "method": "GET",
                "status": 200,
                "reason": "OK",
                "media_type": "application/json",
                "duration_ms": 1.0,
                "decoded_bytes": 100,
            },
            "response": {"a": 1},
        }
        self.write(self.before, snapshot)
        self.write(self.after, {**snapshot, "response": {"a": 2, "b": [1]}})
        expected = run_cli("--compare-responses", str(self.before), str(self.after))
        self.assertEqual(expected[0], 0)
        for flag in (
            "--c",
            "--co",
            "--com",
            "--comp",
            "--compa",
            "--compar",
            "--compare",
            "--compare-",
        ):
            self.assertEqual(run_cli(flag, str(self.before), str(self.after)), expected)
        for args in (
            ("--c", str(self.before), str(self.after), "--json-path", ""),
            ("--compare-", str(self.before), str(self.after), "--depth", "1"),
            (
                "--compare-responses",
                str(self.before),
                str(self.after),
                "--c",
                str(self.before),
                str(self.after),
            ),
            (
                "--compare-json",
                str(self.before),
                str(self.after),
                "--compa",
                str(self.before),
                str(self.after),
            ),
        ):
            status, stdout, _ = run_cli(*args)
            self.assertEqual((status, stdout), (2, ""))

    def test_bundled_examples_match_documentation(self):
        document = str(self.examples / "document.json")
        document_after = str(self.examples / "document-after.json")
        status, stdout, stderr = run_cli("--compare-json", document, document_after)
        self.assertEqual(status, 0)
        self.assertNotIn("[ERROR]", stderr)
        self.assertEqual(
            stdout,
            "OFFLINE JSON COMPARISON\n"
            'Selected path: ""\n'
            "JSON changes:\n"
            'Changed "/data/0/details/pages" (number)\n'
            'Removed "/data/1/available" (boolean)\n'
            'Added "/data/1/details/translator" (string)\n'
            'Added "/meta/license" (string)\n'
            'Changed "/meta/total" (number)\n'
            'Added "/notes" (null)\n',
        )
        status, stdout, _ = run_cli(
            "--compare-json", document, document_after, "--json-path", "/data"
        )
        self.assertEqual(
            stdout,
            'OFFLINE JSON COMPARISON\nSelected path: "/data"\nJSON changes:\n'
            'Changed "/data/0/details/pages" (number)\n'
            'Removed "/data/1/available" (boolean)\n'
            'Added "/data/1/details/translator" (string)\n',
        )
        status, stdout, _ = run_cli("--compare-json", document, document)
        self.assertEqual(
            stdout,
            'OFFLINE JSON COMPARISON\nSelected path: ""\n'
            "JSON changes:\nNo differences.\n",
        )

    def test_help_documents_navigation_and_hides_aliases(self):
        status, stdout, stderr = run_cli("--help")
        self.assertEqual((status, stderr), (0, ""))
        for text in (
            "--compare-json BEFORE AFTER",
            "requires --read-json, --read-response, --compare-json, --url, or --profile",
            "requires --read-json, --read-response, --url, --profile, --workflow, or --paginate",
            "--max-items N",
        ):
            # Help wrapping can split a phrase across lines; compare on one line.
            self.assertIn(text, " ".join(stdout.split()))
        for flag in (
            "--c ",
            "--co ",
            "--com ",
            "--comp ",
            "--compa ",
            "--compar ",
            "--compare ",
            "--compare- ",
        ):
            self.assertNotIn(flag, stdout)


class OpenApiFilterTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.spec = Path(directory.name) / "spec.json"
        for name in ("HTTPSConnection", "request_tls_context", "requests.Session"):
            patcher = patch(
                f"apiweave.{name}", side_effect=AssertionError("Unexpected network")
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, paths):
        document = {
            "openapi": "3.1.0",
            "info": {"title": "Filter fixture", "version": "1"},
            "servers": [{"url": "https://example.invalid/"}],
            "paths": paths,
        }
        self.spec.write_text(json.dumps(document), encoding="utf-8")

    def fixture(self, extra=()):
        paths = {
            "/pets": {
                "get": {"summary": "List pets"},
                "post": {"summary": "Create pet"},
            },
            "/pets/{id}": {
                "parameters": [
                    {
                        "name": "id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                ],
                "get": {
                    "summary": "Show pet",
                    "parameters": [
                        {"name": "id", "in": "path", "schema": {"type": "string"}}
                    ],
                },
                "delete": {"summary": "Delete pet"},
            },
            "/statuses": {
                "query": {"summary": "Query statuses"},
                "additionalOperations": {
                    "PROPFIND": {"summary": "Find properties"},
                    "QUERY": {"summary": "Custom query"},
                },
            },
            "/esc\x1b": {"get": {"summary": "Escaped"}},
        }
        for path, item in extra:
            paths[path] = item
        return paths

    def test_help_lists_openapi_filters(self):
        status, stdout, _ = run_cli("--help")
        self.assertEqual(status, 0)
        self.assertIn("--openapi-method METHOD", stdout)
        self.assertIn("--openapi-path PATH", stdout)
        self.assertIn(f"v{apiweave.VERSION}", stdout)

    def test_unfiltered_report_is_unchanged(self):
        self.write(self.fixture())
        status, stdout, stderr = run_cli("--openapi", str(self.spec))
        self.assertEqual(status, 0)
        self.assertNotIn("[ERROR]", stderr)
        self.assertIn("Operations: 8\n", stdout)
        for line in (
            "GET /pets  List pets",
            "POST /pets  Create pet",
            "GET /pets/{id}  Show pet",
            "DELETE /pets/{id}  Delete pet",
            "QUERY /statuses  Query statuses",
            "PROPFIND /statuses  Find properties",
            "QUERY /statuses  Custom query",
            "GET /esc\\x1b  Escaped",
        ):
            self.assertIn(line, stdout.splitlines())
        self.assertNotIn("match the given filters", stdout)
        self.assertNotIn("No matching operations.", stdout)
        self.assertIn("Documented behavior only. No requests sent.", stdout)

    def test_reference_only_path_item_unfiltered_and_skipped_when_filtered(self):
        self.write(
            self.fixture(extra=[("/only-ref", {"$ref": "#/components/pathItems/P"})])
        )
        status, stdout, _ = run_cli("--openapi", str(self.spec))
        self.assertEqual(status, 0)
        self.assertIn("Operations: 8\n", stdout)
        self.assertIn("/only-ref  ref #/components/pathItems/P", stdout.splitlines())

        status, stdout, _ = run_cli(
            "--openapi", str(self.spec), "--openapi-method", "GET"
        )
        self.assertEqual(status, 0)
        self.assertNotIn("/only-ref", stdout)

    def test_path_only_filter_skips_zero_operation_path_items(self):
        self.write(
            self.fixture(
                extra=[
                    (
                        "/meta-only",
                        {
                            "parameters": [
                                {
                                    "name": "limit",
                                    "in": "query",
                                    "schema": {"type": "integer"},
                                }
                            ]
                        },
                    ),
                    ("/only-ref", {"$ref": "#/components/pathItems/P"}),
                ]
            )
        )
        for path_filter in ("/meta-only", "/only-ref"):
            with self.subTest(path_filter=path_filter):
                status, stdout, _ = run_cli(
                    "--openapi", str(self.spec), "--openapi-path", path_filter
                )
                self.assertEqual(status, 0)
                self.assertIn(
                    "Operations: 0 of 8 match the given filters.",
                    stdout.splitlines(),
                )
                self.assertIn("No matching operations.", stdout.splitlines())
                for absent in (
                    "/meta-only",
                    "/only-ref",
                    "Path-level parameter",
                    "ref #",
                ):
                    self.assertNotIn(absent, stdout)

        status, stdout, _ = run_cli(
            "--openapi", str(self.spec), "--openapi-path", "/meta-only/extra"
        )
        self.assertEqual(status, 0)
        self.assertIn("No matching operations.", stdout.splitlines())
        self.assertNotIn("Path-level parameter", stdout)

    def test_method_filter_matches_standard_methods_in_any_case(self):
        self.write(self.fixture())
        for method in ("GET", "get", "Get"):
            with self.subTest(method=method):
                status, stdout, _ = run_cli(
                    "--openapi", str(self.spec), "--openapi-method", method
                )
                self.assertEqual(status, 0)
                self.assertIn(
                    "Operations: 3 of 8 match the given filters.", stdout.splitlines()
                )
                lines = stdout.splitlines()
                self.assertIn("GET /pets  List pets", lines)
                self.assertIn("GET /pets/{id}  Show pet", lines)
                self.assertIn("GET /esc\\x1b  Escaped", lines)
                for absent in ("Create pet", "Delete pet", "Query statuses"):
                    self.assertNotIn(absent, stdout)

    def test_custom_method_names_match_case_sensitively(self):
        self.write(self.fixture())
        status, stdout, _ = run_cli(
            "--openapi", str(self.spec), "--openapi-method", "PROPFIND"
        )
        self.assertEqual(status, 0)
        self.assertIn(
            "Operations: 1 of 8 match the given filters.", stdout.splitlines()
        )
        self.assertIn("PROPFIND /statuses  Find properties", stdout.splitlines())
        self.assertNotIn("Query statuses", stdout)

        status, stdout, _ = run_cli(
            "--openapi", str(self.spec), "--openapi-method", "propfind"
        )
        self.assertEqual(status, 0)
        self.assertIn(
            "Operations: 0 of 8 match the given filters.", stdout.splitlines()
        )
        self.assertIn("No matching operations.", stdout.splitlines())
        self.assertNotIn("Find properties", stdout)

    def test_query_collision_matches_standard_and_custom(self):
        self.write(self.fixture())
        for method in ("query", "QUERY"):
            with self.subTest(method=method):
                status, stdout, _ = run_cli(
                    "--openapi", str(self.spec), "--openapi-method", method
                )
                self.assertEqual(status, 0)
                self.assertIn(
                    "Operations: 2 of 8 match the given filters.", stdout.splitlines()
                )
                self.assertIn("QUERY /statuses  Query statuses", stdout.splitlines())
                self.assertIn("QUERY /statuses  Custom query", stdout.splitlines())

    def test_path_filter_matches_exactly(self):
        self.write(self.fixture())
        status, stdout, _ = run_cli(
            "--openapi", str(self.spec), "--openapi-path", "/pets"
        )
        self.assertEqual(status, 0)
        self.assertIn(
            "Operations: 2 of 8 match the given filters.", stdout.splitlines()
        )
        self.assertIn("GET /pets  List pets", stdout.splitlines())
        self.assertNotIn("/pets/{id}", stdout)
        self.assertNotIn("/statuses", stdout)

        status, stdout, _ = run_cli(
            "--openapi", str(self.spec), "--openapi-path", "/pet"
        )
        self.assertEqual(status, 0)
        self.assertIn(
            "Operations: 0 of 8 match the given filters.", stdout.splitlines()
        )
        self.assertIn("No matching operations.", stdout.splitlines())
        self.assertNotIn("List pets", stdout)

    def test_combined_filters_and_path_metadata_selection(self):
        self.write(self.fixture())
        status, stdout, _ = run_cli(
            "--openapi",
            str(self.spec),
            "--openapi-method",
            "GET",
            "--openapi-path",
            "/pets/{id}",
        )
        self.assertEqual(status, 0)
        self.assertIn(
            "Operations: 1 of 8 match the given filters.", stdout.splitlines()
        )
        lines = stdout.splitlines()
        self.assertIn("GET /pets/{id}  Show pet", lines)
        self.assertIn("  Path-level parameter: id (path, string, required)", lines)
        self.assertIn(" [overrides path-level parameter]", stdout)
        for absent in (
            "List pets",
            "Create pet",
            "Delete pet",
            "Query statuses",
            "Find properties",
        ):
            self.assertNotIn(absent, stdout)

        status, stdout, _ = run_cli(
            "--openapi",
            str(self.spec),
            "--openapi-method",
            "POST",
            "--openapi-path",
            "/pets/{id}",
        )
        self.assertEqual(status, 0)
        self.assertIn(
            "Operations: 0 of 8 match the given filters.", stdout.splitlines()
        )
        self.assertIn("No matching operations.", stdout.splitlines())
        for absent in ("Show pet", "Shared parameters", "Create pet"):
            self.assertNotIn(absent, stdout)

    def test_filter_value_with_control_character_stays_escaped(self):
        self.write(self.fixture())
        status, stdout, _ = run_cli(
            "--openapi", str(self.spec), "--openapi-path", "/esc\x1b"
        )
        self.assertEqual(status, 0)
        self.assertIn(
            "Operations: 1 of 8 match the given filters.", stdout.splitlines()
        )
        self.assertIn("GET /esc\\x1b  Escaped", stdout.splitlines())
        self.assertNotIn("\x1b", stdout)

    def test_invalid_filter_arguments_are_rejected_before_file_access(self):
        spec = str(self.spec)  # never written; a read attempt would fail visibly
        for args, message in (
            (("--openapi-method", "GET"), "require --openapi"),
            (("--openapi-path", "/pets"), "require --openapi"),
            (
                ("--request", "postman-echo", "--openapi-path", "/pets"),
                "require --openapi",
            ),
            (
                ("--read-response", "snapshot.json", "--openapi-method", "GET"),
                "require --openapi",
            ),
            (
                (
                    "--openapi",
                    spec,
                    "--openapi-method",
                    "GET",
                    "--openapi-method",
                    "POST",
                ),
                "only once",
            ),
            (
                (
                    "--openapi",
                    spec,
                    "--openapi-path",
                    "/pets",
                    "--openapi-path",
                    "/pets/{id}",
                ),
                "only once",
            ),
            (("--openapi", spec, "--openapi-method", ""), "--openapi-method must be"),
            (
                ("--openapi", spec, "--openapi-method", "G ET"),
                "--openapi-method must be",
            ),
            (
                ("--openapi", spec, "--openapi-method", "1GET"),
                "--openapi-method must be",
            ),
            (
                ("--openapi", spec, "--openapi-method", "méthode"),
                "--openapi-method must be",
            ),
            (("--openapi", spec, "--openapi-path", "pets"), "--openapi-path must be"),
            (("--openapi", spec, "--openapi-path", ""), "--openapi-path must be"),
            (
                ("--openapi", spec, "--openapi", spec),
                "--openapi may be specified only once",
            ),
            (
                ("--openapi", spec, "--openapi-method", "GET", "--limit", "1"),
                "--limit",
            ),
        ):
            with self.subTest(args=args):
                status, stdout, stderr = run_cli(*args)
                self.assertEqual((status, stdout), (2, ""))
                self.assertIn("error:", stderr)
                self.assertIn(message, stderr)
                self.assertNotIn("Could not inspect", stderr)
        self.assertFalse(self.spec.exists())

    def test_truncated_report_keeps_counts_notice_footer_and_bounds(self):
        self.write(self.fixture())
        with patch("openapi_reader.MAX_REPORT_BYTES", 400):
            status, stdout, _ = run_cli(
                "--openapi", str(self.spec), "--openapi-method", "GET"
            )
        self.assertEqual(status, 0)
        self.assertIn(
            "Operations: 3 of 8 match the given filters.", stdout.splitlines()
        )
        self.assertIn(
            "Report truncated at the 256 KiB overview limit.", stdout.splitlines()
        )
        self.assertTrue(
            stdout.endswith("Documented behavior only. No requests sent.\n")
        )
        self.assertLessEqual(len(stdout.encode("utf-8")), 400)


class HtmlInspectionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "page.html"

    def inspect(self, data):
        self.path.write_bytes(data)
        return run_cli("--html", str(self.path))

    def test_example_reports_structure_without_network_or_writes(self):
        example = Path(__file__).resolve().parents[1] / "examples" / "page.html"
        self.path.write_bytes(example.read_bytes())
        before = self.path.read_bytes(), self.path.stat().st_mtime_ns
        cache = self.path.parent / "cache"
        with (
            patch.dict(os.environ, XDG_CACHE_HOME=str(cache)),
            patch("socket.socket") as socket,
            patch("socket.getaddrinfo") as resolve,
        ):
            status, stdout, stderr = run_cli("--html", str(self.path))
        socket.assert_not_called()
        resolve.assert_not_called()
        self.assertFalse(cache.exists())
        self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), before)
        self.assertEqual(status, 0)
        self.assertEqual(stderr, apiweave.BANNER + "\n\n")
        for line in (
            "OFFLINE HTML INSPECTION",
            "Title: Moonbeam Library",
            "Language: en",
            "Declared encoding: utf-8",
            "Detected encoding: utf-8",
            "Counts: meta: 3 | headings: 4 | links: 4 | forms: 2 | tables: 1",
            "Semantic structure: header: 1 | nav: 1 | main: 1 | section: 2",
            "property: og:title | content: Moonbeam Library",
            "Opening hours | href: hours.html",
            "Form 1 (2 fields): action: /search | method: get",
            "Form 2 (3 fields): action: /login | method: post",
            "password (input, type: password)",
            "Table 1: 3 rows | max 2 cells per row | caption: Featured books",
            "Headers: Title | Shelf",
            "Documented structure only. No requests sent.",
        ):
            self.assertIn(line, stdout)
        self.assertIn(
            "  H1: Moonbeam Library\n  H2: Catalogue\n"
            "  H2: Library accounts\n  H3: Member sign-in\n",
            stdout,
        )
        self.assertNotIn("Sample query", stdout + stderr)

    def test_preserves_declared_attributes_and_omits_control_values(self):
        status, stdout, stderr = self.inspect(
            b'<base href="https://example.invalid/">'
            b'<meta name="description" content="meta\x1b[31m">'
            b'<a href="../page?q=1&amp;b=2&#10;end">Link\x1b'
            b"<textarea>TEXTAREA-VALUE</textarea></a>"
            b'<form id="example" action="../form" method="PoSt" enctype="text/plain">'
            b'<input name="token" type="hidden" value="INPUT-VALUE">'
            b'<textarea name="note">NOTE-VALUE</textarea>'
            b'<select name="item" multiple><option value="OPTION-VALUE">'
            b"OPTION-TEXT</option></select></form>"
            b"<h6>Recovered"
            b'<button name="other" form="example" value="BUTTON-VALUE">'
            b'<img src="local.png" alt="">BUTTON-TEXT</button>'
        )
        self.assertEqual(status, 0)
        self.assertIn(r"content: meta\x1b[31m", stdout)
        self.assertIn(r"Link\x1b | href: ../page?q=1&b=2\nend", stdout)
        self.assertIn(
            "Form 1 (4 fields): action: ../form | method: PoSt | enctype: text/plain",
            stdout,
        )
        self.assertIn("note (textarea)", stdout)
        self.assertIn("item (select, multiple)", stdout)
        self.assertIn("other (button, type: (not declared))", stdout)
        self.assertIn("  H6: Recovered", stdout.splitlines())
        self.assertIn("Other elements: paragraphs: 0 | images: 1 | scripts: 0", stdout)
        for hidden in (
            "\x1b",
            "TEXTAREA-VALUE",
            "NOTE-VALUE",
            "INPUT-VALUE",
            "OPTION-VALUE",
            "OPTION-TEXT",
            "BUTTON-VALUE",
            "BUTTON-TEXT",
            "https://example.invalid/",
        ):
            self.assertNotIn(hidden, stdout + stderr)

    def test_control_descendants_count_without_detail_records(self):
        status, stdout, stderr = self.inspect(
            b"<output>"
            b"<title>CONTROL-TITLE</title>"
            b'<meta charset="CONTROL-CHARSET" content="CONTROL-META">'
            b"<h2>CONTROL-HEADING</h2>"
            b'<a href="/CONTROL-HREF">CONTROL-LINK</a>'
            b'<form action="/CONTROL-ACTION"><input name="CONTROL-FIELD"></form>'
            b"<table><tr><th>CONTROL-HEADER</th></tr></table>"
            b'<img src="CONTROL-IMAGE">'
            b"</output>"
            b'<title>Visible title</title><meta charset="utf-8">'
            b'<h2>Visible heading</h2><a href="/visible">Visible link</a>'
            b'<form action="/visible"><input name="query" type="search" value="CONTROL-VALUE">'
            b'<textarea name="note">CONTROL-TEXTAREA</textarea></form>'
            b"<table><tr><th>Visible header</th></tr></table>"
        )

        self.assertEqual(status, 0)
        for line in (
            "Title: Visible title",
            "Declared encoding: utf-8",
            "Counts: meta: 2 | headings: 2 | links: 2 | forms: 2 | tables: 2",
            "Counts include elements inside form controls; detail sections omit them.",
            "Other elements: paragraphs: 0 | images: 1 | scripts: 0",
            "  charset: utf-8",
            "  H2: Visible heading",
            "  Visible link | href: /visible",
            "  Form 1 (2 fields): action: /visible | method: (not declared) | enctype: (not declared)",
            "    query (input, type: search)",
            "    note (textarea)",
            "    Headers: Visible header",
        ):
            self.assertIn(line, stdout.splitlines())
        self.assertNotIn("CONTROL-", stdout + stderr)
        self.assertNotIn("Form 2", stdout)
        self.assertNotIn("Table 2", stdout)

    def test_deep_text_summary_skips_controls_and_preserves_order(self):
        status, stdout, stderr = self.inspect(
            b"<h2> Before "
            + b"<span>" * 2000
            + b" middle <!-- ignored --><button>CONTROL-TEXT</button> after "
            + b"<em>word</em>" * 2000
            + b"</span>" * 2000
            + b"</h2><h3>Next heading</h3>"
        )

        self.assertEqual(status, 0)
        self.assertIn("  H2: Before middle after word word", stdout)
        self.assertIn("  H3: Next heading", stdout.splitlines())
        self.assertNotIn("CONTROL-TEXT", stdout + stderr)
        self.assertNotIn("ignored", stdout)

    def test_nested_tables_count_own_rows_and_cells(self):
        status, stdout, _ = self.inspect(
            b"<table><caption>Outer<button>CAPTION-CONTROL</button></caption><thead><tr>"
            b'<th colspan="3">Outer header<button>HEADER-CONTROL</button>'
            b"<table><caption>Inner</caption>"
            b"<tr><th>Inner header</th></tr><tr><td>Inner data</td></tr></table></th>"
            b"</tr></thead><tbody><tr><td>Outer data</td></tr></tbody></table>"
        )
        self.assertEqual(status, 0)
        self.assertIn(
            "Table 1: 2 rows | max 1 cells per row | caption: Outer\n"
            "    Headers: Outer header\n",
            stdout,
        )
        self.assertIn(
            "Table 2: 2 rows | max 1 cells per row | caption: Inner\n"
            "    Headers: Inner header\n",
            stdout,
        )
        self.assertNotIn("-CONTROL", stdout)

    def test_encoding_declaration_and_decoding_are_distinct(self):
        for data, declared, detected, title in (
            (
                '\ufeff<meta charset="windows-1252"><title>Café</title>'.encode(),
                "windows-1252",
                "utf-8",
                "Café",
            ),
            (
                (
                    b'<meta http-equiv="Content-Type" content="text/html; charset=windows-1252">'
                    b"<title>\x80</title>"
                ),
                "windows-1252",
                "windows-1252",
                "€",
            ),
            (
                '<meta charset="unknown"><title>\ufffd</title>'.encode(),
                "unknown",
                "utf-8",
                "\ufffd",
            ),
        ):
            with self.subTest(declared=declared):
                with patch("bs4.dammit._chardet_dammit", return_value=None):
                    status, stdout, _ = self.inspect(data)
                self.assertEqual(status, 0)
                self.assertIn(f"Declared encoding: {declared}\n", stdout)
                self.assertIn(f"Detected encoding: {detected}\n", stdout)
                self.assertIn(f"Title: {title}\n", stdout)
                self.assertNotIn("Decoding warning", stdout)

    def test_decoding_replacements_are_reported(self):
        with (
            patch("bs4.dammit._chardet_dammit", return_value=None),
            self.assertLogs("bs4.dammit", "WARNING"),
        ):
            status, stdout, _ = self.inspect(b"<meta charset=utf-8><title>\x81</title>")
        self.assertEqual(status, 0)
        self.assertIn("Decoding warning: some bytes were replaced with U+FFFD.", stdout)
        self.assertIn("Title: \ufffd\n", stdout)

    def test_empty_and_sparse_documents_succeed(self):
        for data in (b"", b"https://example.invalid/"):
            with self.subTest(data=data):
                status, stdout, stderr = self.inspect(data)
                self.assertEqual((status, stderr), (0, apiweave.BANNER + "\n\n"))
                self.assertIn("Title: (not declared)", stdout)
                self.assertIn(
                    "Counts: meta: 0 | headings: 0 | links: 0 | forms: 0", stdout
                )
                self.assertNotIn("Decoding warning", stdout)
                if not data:
                    self.assertIn("Detected encoding: (unavailable)\n", stdout)

    def test_bom_only_documents_report_encoding(self):
        for data, encoding in (
            (BOM_UTF8, "utf-8"),
            (BOM_UTF16_BE, "utf-16be"),
            (BOM_UTF16_LE, "utf-16le"),
            (BOM_UTF32_BE, "utf-32be"),
            (BOM_UTF32_LE, "utf-32le"),
        ):
            with self.subTest(encoding=encoding):
                status, stdout, stderr = self.inspect(data)
                self.assertEqual((status, stderr), (0, apiweave.BANNER + "\n\n"))
                self.assertIn(f"Detected encoding: {encoding}\n", stdout)
                self.assertIn(
                    "Counts: meta: 0 | headings: 0 | links: 0 | forms: 0 | tables: 0",
                    stdout,
                )
                self.assertNotIn("Decoding warning", stdout)

    def test_bad_file_inputs_fail_without_partial_output(self):
        missing = self.path.parent / "missing-\n\x1b.html"
        fifo = self.path.parent / "fifo"
        os.mkfifo(fifo)
        with self.path.open("wb") as file:
            file.truncate(10 * 1024 * 1024 + 1)
        for path, error in (
            (missing, "No such file"),
            (fifo, "Expected a regular local file"),
            (self.path.parent, "Expected a regular local file"),
            (self.path, "exceeds the 10 MiB size limit"),
        ):
            with self.subTest(path=path):
                status, stdout, stderr = run_cli("--html", str(path))
                self.assertEqual((status, stdout), (1, ""))
                self.assertIn("[ERROR]", stderr)
                self.assertIn(error, stderr)
                self.assertNotIn("\x1b", stderr)

    def test_parser_error_is_sanitized(self):
        with patch(
            "html_reader.BeautifulSoup", side_effect=ParserRejectedMarkup("raw detail")
        ):
            status, stdout, stderr = self.inspect(b"<html>")
        self.assertEqual((status, stdout), (1, ""))
        self.assertIn("Could not decode or parse the HTML document.", stderr)
        self.assertNotIn("raw detail", stderr)

    def test_overlong_decimal_character_reference_is_sanitized(self):
        if not hasattr(sys, "set_int_max_str_digits"):
            self.skipTest("Python has no configurable integer conversion limit")
        limit = sys.int_info.str_digits_check_threshold
        self.addCleanup(sys.set_int_max_str_digits, sys.get_int_max_str_digits())
        sys.set_int_max_str_digits(limit)

        status, stdout, stderr = self.inspect(b"<p>&#" + b"9" * (limit + 1) + b";</p>")

        self.assertEqual((status, stdout), (1, ""))
        self.assertEqual(
            stderr.splitlines()[-1],
            f"[ERROR] Could not inspect {str(self.path)!a}: "
            "Could not decode or parse the HTML document.",
        )
        self.assertNotIn("Traceback", stderr)
        self.assertNotIn("Exceeds the limit", stderr)

    def test_invalid_args_fail_before_file_access(self):
        with patch("html_reader.read_local_bytes") as read:
            for other in (
                ("--html", "another.html"),
                ("--openapi", "spec.json"),
                ("--openapi-method", "GET"),
                ("--openapi-path", "/items"),
                ("--request", "postman-echo"),
                ("--param", "topic=test"),
                ("--json", "{}"),
                ("--save-response", "out.json"),
                ("--read-response", "snapshot.json"),
                ("--compare-responses", "before.json", "after.json"),
                ("--limit", "1"),
                ("--offset", "0"),
                ("--export-json", "out.json"),
                ("--inspect",),
                ("--version",),
            ):
                with self.subTest(other=other):
                    status, stdout, stderr = run_cli("--html", str(self.path), *other)
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertIn("error:", stderr)
            status, stdout, stderr = run_cli("--html")
            self.assertEqual((status, stdout), (2, ""))
            self.assertIn("error:", stderr)
        read.assert_not_called()

    def test_report_limit_keeps_counts_and_footer(self):
        with patch("html_reader.MAX_REPORT_BYTES", 400):
            status, stdout, _ = self.inspect(b"<h1>Heading</h1>" * 100)
        self.assertEqual(status, 0)
        _, _, overview = stdout.partition("\n")
        self.assertLessEqual(len(overview.encode()), 400)
        self.assertIn("headings: 100", overview)
        self.assertIn("Report truncated", overview)
        self.assertTrue(overview.endswith("No requests sent.\n"))


class HtmlExtractionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "page.html"

    def extract(self, *args):
        return run_cli("--html", str(self.path), *args)

    def test_examples_are_offline_and_do_not_modify_the_input(self):
        example = Path(__file__).resolve().parents[1] / "examples" / "page.html"
        self.path.write_bytes(
            example.read_bytes()
            + b'<script src="https://example.invalid/app.js"></script>'
            + b'<img src="https://example.invalid/book.jpg">'
        )
        before = self.path.read_bytes(), self.path.stat().st_mtime_ns
        cache = self.path.parent / "cache"
        with (
            patch.dict(os.environ, XDG_CACHE_HOME=str(cache)),
            patch(
                "socket.socket", side_effect=AssertionError("Unexpected network")
            ) as socket,
            patch(
                "socket.getaddrinfo", side_effect=AssertionError("Unexpected DNS")
            ) as resolve,
        ):
            for args, lines in (
                (
                    ("--select", "main h2"),
                    ("1. h2: Catalogue", "2. h2: Library accounts"),
                ),
                (
                    ("--select", "nav a", "--attr", "HREF"),
                    (
                        "1. a: #catalogue",
                        "2. a: hours.html",
                        "3. a: https://library.example/visit",
                    ),
                ),
                (
                    ("--tables",),
                    (
                        "Table 1 | caption: Featured books",
                        "    Cell 1 (th): Title",
                        "    Cell 1 (td): Cloud Maps",
                        "    Cell 1 (td): The Clockwork Garden",
                    ),
                ),
            ):
                with self.subTest(args=args):
                    status, stdout, stderr = self.extract(*args)
                    self.assertEqual((status, stderr), (0, apiweave.BANNER + "\n\n"))
                    self.assertTrue(stdout.startswith("OFFLINE HTML EXTRACTION\n"))
                    positions = [stdout.splitlines().index(line) for line in lines]
                    self.assertEqual(positions, sorted(positions))
                    self.assertTrue(stdout.endswith("No requests sent.\n"))
        socket.assert_not_called()
        resolve.assert_not_called()
        self.assertFalse(cache.exists())
        self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_attribute_states_and_zero_matches(self):
        self.path.write_bytes(
            b'<a></a><a href></a><a href="x&amp;y">Link</a>'
            b'<a href="(empty attribute)"></a>'
        )
        status, stdout, _ = self.extract("--select", "a", "--attr", "href")
        self.assertEqual(status, 0)
        self.assertEqual(
            stdout.splitlines()[2:6],
            [
                "1. a (missing attribute)",
                "2. a (empty attribute)",
                "3. a: x&y",
                "4. a: (empty attribute)",
            ],
        )
        status, stdout, _ = self.extract("--select", "p")
        self.assertEqual(status, 0)
        self.assertIn("No matching elements.", stdout)
        status, stdout, _ = self.extract("--tables")
        self.assertEqual(status, 0)
        self.assertIn("No tables found.", stdout)

    def test_selectors_cannot_read_controls_and_leave_tree_intact(self):
        self.path.write_bytes(
            b'<main><input value="CONTROL-VALUE"><output><a href="/CONTROL-HREF">'
            b'CONTROL-TEXT</a></output><p class="one two">Before '
            b"<button><em>CONTROL-BUTTON</em></button> after</p>"
            b'<a href="/visible">Visible</a></main>'
        )
        soup = html_reader.load_html(self.path)
        original = str(soup)
        with patch("html_reader.load_html", return_value=soup):
            for args, expected in (
                (
                    ("--select", "input, output a, button em, main:has(input[value])"),
                    "No matching elements.",
                ),
                (
                    ("--select", "main:-soup-contains('CONTROL-TEXT'), output + p"),
                    "No matching elements.",
                ),
                (("--select", "a", "--attr", "href"), "1. a: /visible"),
                (("--select", "main > p.one:first-child"), "1. p: Before after"),
            ):
                with self.subTest(args=args):
                    status, stdout, stderr = self.extract(*args)
                    self.assertEqual(status, 0)
                    self.assertIn(expected, stdout.splitlines())
                    self.assertNotIn("CONTROL-", stdout + stderr)
        self.assertEqual(str(soup), original)

    def test_selector_copy_limits_element_depth(self):
        heading = b"<h1>Deep heading</h1>"
        self.path.write_bytes(
            b"<div>" * 255 + heading + b"</div>" * 255 + b"<h1>Sibling heading</h1>"
        )
        status, stdout, _ = self.extract("--select", "h1")
        self.assertEqual(status, 0)
        self.assertIn("1. h1: Deep heading\n2. h1: Sibling heading\n", stdout)

        self.path.write_bytes(b"<div>" * 256 + heading + b"</div>" * 256)
        status, stdout, stderr = self.extract("--select", "h1")
        self.assertEqual((status, stdout), (1, ""))
        self.assertIn(
            "CSS selector extraction supports at most 256 nested elements.", stderr
        )
        self.assertNotIn("Deep heading", stderr)

        status, stdout, _ = self.extract()
        self.assertEqual(status, 0)
        self.assertIn("  H1: Deep heading", stdout)

    def test_tables_keep_source_rows_cells_and_declared_spans(self):
        self.path.write_bytes(
            b'<table><caption>Outer</caption><tfoot><tr><th colspan="2">Footer</th></tr></tfoot>'
            b'<tr><td rowspan="0">Outer value'
            b"<table><caption>Inner</caption><tr><td>Inner value</td></tr></table>"
            b"<button>CONTROL-CELL</button></td><td></td></tr>"
            b"<tbody><tr></tr><tr><td>Last</td></tr></tbody></table><table></table>"
            b"<output><table><tr><td>CONTROL-TABLE</td></tr></table></output>"
        )
        status, stdout, stderr = self.extract("--tables")
        self.assertEqual(status, 0)
        self.assertEqual(
            stdout.splitlines()[2:-2],
            [
                "Table 1 | caption: Outer",
                "  Row 1:",
                "    Cell 1 (th, colspan: 2): Footer",
                "  Row 2:",
                "    Cell 1 (td, rowspan: 0): Outer value",
                "    Cell 2 (td): (empty)",
                "  Row 3:",
                "    (no cells)",
                "  Row 4:",
                "    Cell 1 (td): Last",
                "Table 2 | caption: Inner",
                "  Row 1:",
                "    Cell 1 (td): Inner value",
                "Table 3 | caption: (not declared)",
                "  (no rows)",
            ],
        )
        self.assertNotIn("CONTROL-", stdout + stderr)

    def test_invalid_args_and_selectors_fail_before_reading(self):
        html = ("--html", str(self.path))
        with patch("html_reader.read_local_bytes") as read:
            for args, message in (
                (("--select", "p"), "require --html"),
                (("--attr", "href"), "require --html"),
                (("--request", "postman-echo", "--tables"), "require --html"),
                (html + ("--attr", "href"), "--attr requires --select"),
                (html + ("--select", "p", "--tables"), "cannot be combined"),
                (html + ("--tables", "--tables"), "only once"),
                (html + ("--select", "p", "--select", "a"), "only once"),
                (
                    html + ("--select", "p", "--attr", "id", "--attr", "class"),
                    "only once",
                ),
                (html + ("--select", "p", "--attr", "bad\x1bname"), "attribute name"),
                (html + ("--select", ""), "valid, supported CSS selector"),
                (html + ("--select", "[private\x1b"), "valid, supported CSS selector"),
                (html + ("--select", "p::before"), "valid, supported CSS selector"),
                (html + ("--select", "a" * 1025), "at most 1024 characters"),
                (html + ("--select", "p", "--limit", "1"), "--html accepts only"),
            ):
                with self.subTest(message=message):
                    status, stdout, stderr = run_cli(*args)
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertIn(message, stderr.splitlines()[-1])
                    self.assertNotIn("private", stderr)
                    self.assertNotIn("\x1b", stderr)
            read.assert_not_called()

    def test_extraction_escapes_values_and_filename_errors(self):
        self.path.write_bytes(b'<p data-note="a&#10;b\x1b&#8238;">Caf&#233;\x1b</p>')
        for args, line in (
            (("--select", "p"), r"1. p: Café\x1b"),
            (("--select", "p", "--attr", "data-note"), r"1. p: a\nb\x1b\u202e"),
        ):
            with self.subTest(args=args):
                status, stdout, stderr = self.extract(*args)
                self.assertEqual(status, 0)
                self.assertIn(line, stdout.splitlines())
                self.assertNotIn("\x1b", stdout + stderr)
                self.assertNotIn("\u202e", stdout + stderr)
        missing = self.path.with_name("missing-\n\x1b.html")
        status, stdout, stderr = run_cli("--html", str(missing), "--tables")
        self.assertEqual((status, stdout), (1, ""))
        self.assertIn(f"Could not inspect {str(missing)!a}", stderr)
        self.assertNotIn("\x1b", stderr)

    def test_parser_and_matching_errors_are_sanitized(self):
        self.path.write_bytes(b"<p>Fixture")
        for target, error, message in (
            (
                "BeautifulSoup",
                ParserRejectedMarkup("private"),
                "Could not decode or parse",
            ),
            ("selection_records", RecursionError("private"), "nested too deeply"),
        ):
            with (
                self.subTest(target=target),
                patch(f"html_reader.{target}", side_effect=error),
            ):
                status, stdout, stderr = self.extract("--select", "p")
                self.assertEqual((status, stdout), (1, ""))
                self.assertIn(message, stderr)
                self.assertNotIn("private", stderr)

    def test_truncation_stops_rendering_matches_and_cells(self):
        self.path.write_bytes(
            b"<p>Long text</p>" * 100
            + b"<table><tr>"
            + b"<td>Long text</td>" * 100
            + b"</tr></table>"
        )
        for args in (("--select", "p"), ("--tables",)):
            with (
                self.subTest(args=args),
                patch("html_reader.MAX_REPORT_BYTES", 400),
                patch("html_reader.report_text", wraps=html_reader.report_text) as text,
            ):
                status, stdout, _ = self.extract(*args)
                self.assertEqual(status, 0)
                _, _, report = stdout.partition("\n")
                self.assertLessEqual(len(report.encode()), 400)
                self.assertIn(
                    "Report truncated at 256 KiB; results are incomplete.", report
                )
                self.assertTrue(report.endswith("No requests sent.\n"))
                self.assertLess(text.call_count, 100)

    def test_help_version_and_existing_abbreviations(self):
        status, stdout, stderr = run_cli("--help")
        self.assertEqual((status, stderr), (0, ""))
        self.assertEqual(run_cli("--h"), (status, stdout, stderr))
        for flag in ("--select SELECTOR", "--attr ATTRIBUTE", "--tables"):
            self.assertIn(flag, stdout)
        self.assertEqual(run_cli("--v"), run_cli("--version"))
        self.path.write_bytes(b"<title>Example</title>")
        self.assertEqual(run_cli("--ht", str(self.path)), self.extract())
        for flag in ("--s", "--sa", "--save-response"):
            with (
                self.subTest(flag=flag),
                patch("apiweave.run_request", return_value=0) as run,
            ):
                status, _, _ = run_cli(
                    "--request", "postman-echo", flag, "snapshot.json"
                )
                self.assertEqual(status, 0)
                self.assertEqual(
                    run.call_args.kwargs["save_response"], Path("snapshot.json")
                )
        status, stdout, stderr = run_cli(
            "--request", "postman-echo", "--s=a.json", "--save-response=b.json"
        )
        self.assertEqual((status, stdout), (2, ""))
        self.assertIn("--save-response may be specified only once", stderr)


class HtmlExportTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.html = self.directory / "page.html"

    def export(self, destination, output_format, *options):
        return run_cli(
            "--html",
            str(self.html),
            *options,
            "--output",
            str(destination),
            "--format",
            output_format,
        )

    def test_selector_exports_complete_values_offline(self):
        value = "é" * 200
        data = (
            '<meta charset="utf-8"><output><a href="/private">Hidden</a></output>'
            f'<a href="{value}">Long</a><a href="">Empty</a><a>Missing</a>'
            '<img src="https://example.invalid/fixture.png">'
        ).encode()
        self.html.write_bytes(data)
        before = self.html.stat().st_mtime_ns
        json_path = self.directory / "links.json"
        csv_path = self.directory / "links.csv"
        with (
            patch("socket.socket", side_effect=AssertionError("Unexpected network")),
            patch("socket.getaddrinfo", side_effect=AssertionError("Unexpected DNS")),
        ):
            for path, fmt in ((json_path, "json"), (csv_path, "csv")):
                status, stdout, stderr = self.export(
                    path, fmt, "--select", "a", "--attr", "href"
                )
                self.assertEqual((status, stdout), (0, ""))
                self.assertIn(f"to {str(path)!a}", stderr)
                self.assertEqual(S_IMODE(path.stat().st_mode) & 0o077, 0)
        self.assertEqual(
            json.loads(json_path.read_bytes()),
            {
                "attribute": "href",
                "matches": [{"tag": "a", "value": text} for text in (value, "", None)],
            },
        )
        with csv_path.open(encoding="utf-8", newline="") as file:
            self.assertEqual(
                list(csv.reader(file)),
                [
                    ["tag", "value", "missing_attribute"],
                    ["a", value, "false"],
                    ["a", "", "false"],
                    ["a", "", "true"],
                ],
            )
        self.assertEqual(
            (self.html.read_bytes(), self.html.stat().st_mtime_ns), (data, before)
        )

    def test_empty_exports(self):
        self.html.write_bytes(b"<p>Fixture")
        for name, fmt, options, expected in (
            (
                "matches.json",
                "json",
                ("--select", "h1"),
                b'{"attribute":null,"matches":[]}\n',
            ),
            (
                "matches.csv",
                "csv",
                ("--select", "h1"),
                b'"tag","value","missing_attribute"\r\n',
            ),
            ("tables.json", "json", ("--tables",), b'{"tables":[]}\n'),
        ):
            with self.subTest(name=name):
                path = self.directory / name
                status, stdout, _ = self.export(path, fmt, *options)
                self.assertEqual((status, stdout), (0, ""))
                self.assertEqual(path.read_bytes(), expected)

    def test_csv_fields_are_guarded_without_changing_json(self):
        values = (
            "=1+1",
            " \t+1",
            "\r\n-1",
            "\u200b＠x",
            "\x1b@x",
            "＝1",
            'word,"x"\n=1',
        )
        self.html.write_text(
            '<meta charset="utf-8">'
            + "".join(f"<p data-value='{value}'></p>" for value in values),
            encoding="utf-8",
        )
        options = ("--select", "p", "--attr", "data-value")
        for fmt in ("csv", "json"):
            path = self.directory / f"values.{fmt}"
            status, stdout, _ = self.export(path, fmt, *options)
            self.assertEqual((status, stdout), (0, ""))
            if fmt == "csv":
                with path.open(encoding="utf-8", newline="") as file:
                    rows = list(csv.reader(file))[1:]
                self.assertEqual(
                    [row[1] for row in rows],
                    ["'" + value for value in values[:-1]] + [values[-1]],
                )
            else:
                matches = json.loads(path.read_bytes())["matches"]
                self.assertEqual([match["value"] for match in matches], list(values))

    def test_tables_keep_structure_in_json(self):
        self.html.write_bytes(
            b"<table><caption>Outer</caption><tr><th colspan='2'>Head</th></tr>"
            b"<tr></tr><tr><td rowspan='0'>Text<button>Hidden</button>"
            b"<table><tr><td>Inner</td></tr></table></td><td></td></tr></table>"
        )
        path = self.directory / "tables.json"
        status, stdout, _ = self.export(path, "json", "--tables")
        self.assertEqual((status, stdout), (0, ""))
        outer, inner = json.loads(path.read_bytes())["tables"]
        self.assertEqual((outer["caption"], inner["caption"]), ("Outer", None))
        head, empty, data = outer["rows"]
        self.assertEqual(
            head, [{"tag": "th", "text": "Head", "colspan": "2", "rowspan": None}]
        )
        self.assertEqual(empty, [])
        self.assertEqual(
            data,
            [
                {"tag": "td", "text": "Text", "colspan": None, "rowspan": "0"},
                {"tag": "td", "text": "", "colspan": None, "rowspan": None},
            ],
        )
        self.assertEqual(
            inner["rows"],
            [[{"tag": "td", "text": "Inner", "colspan": None, "rowspan": None}]],
        )

    def test_table_csv_requires_one_nonempty_unspanned_grid(self):
        path = self.directory / "books.csv"
        self.html.write_bytes(
            b"<table><caption>Books</caption><tr><th>Title</th><th>Shelf</th></tr>"
            b"<tr><td>=1+1</td><td></td></tr></table>"
        )
        status, stdout, _ = self.export(path, "csv", "--tables")
        self.assertEqual((status, stdout), (0, ""))
        self.assertEqual(path.read_bytes(), b'"Title","Shelf"\r\n"\'=1+1",""\r\n')
        rejected = self.directory / "rejected.csv"
        for html in (
            b"<p>No tables</p>",
            b"<table></table>",
            b"<table><tr></tr></table>",
            b"<table><tr><td>A</td></tr><tr><td>B</td><td>C</td></tr></table>",
            b"<table><tr><td colspan='1'>A</td></tr></table>",
            b"<table><tr><td><table><tr><td>A</td></tr></table></td></tr></table>",
        ):
            with self.subTest(html=html):
                self.html.write_bytes(html)
                status, stdout, stderr = self.export(rejected, "csv", "--tables")
                self.assertEqual((status, stdout), (1, ""))
                self.assertIn("use JSON", stderr)
                self.assertFalse(rejected.exists())

    def test_export_byte_limit_counts_complete_utf8(self):
        for fmt, overhead in (
            (
                "json",
                b'{"attribute":"title","matches":[{"tag":"p","value":"\\u00e9"}]}\n',
            ),
            (
                "csv",
                '"tag","value","missing_attribute"\r\n"p","é","false"\r\n'.encode(),
            ),
        ):
            with self.subTest(format=fmt):
                limit = 512 * 1024
                value = "é" + "x" * (limit - len(overhead))
                for extra, expected in (("", 0), ("x", 1)):
                    self.html.write_text(
                        f'<meta charset="utf-8"><p title="{value}{extra}"></p>',
                        encoding="utf-8",
                    )
                    path = self.directory / f"limit-{expected}.{fmt}"
                    status, stdout, stderr = self.export(
                        path, fmt, "--select", "p", "--attr", "title"
                    )
                    self.assertEqual((status, stdout), (expected, ""))
                    if expected:
                        self.assertIn("exceeds the 512 KiB limit", stderr)
                        self.assertFalse(path.exists())
                    else:
                        self.assertEqual(path.stat().st_size, limit)

    def test_oversized_selector_value_is_not_serialized(self):
        value = "=" + "x" * 128
        self.html.write_text(f'<p title="{value}"></p>', encoding="utf-8")
        options = ("--select", "p", "--attr", "title")
        encode = json.JSONEncoder.iterencode

        def encode_small(encoder, record):
            self.assertNotEqual(record, {"tag": "p", "value": value})
            return encode(encoder, record)

        writer = Mock()
        with (
            patch("html_reader.MAX_EXPORT_BYTES", 128),
            patch.object(
                json.JSONEncoder, "iterencode", autospec=True, side_effect=encode_small
            ),
            patch("html_reader.csv.writer", return_value=writer),
        ):
            for fmt in ("json", "csv"):
                with self.subTest(format=fmt):
                    path = self.directory / f"oversized.{fmt}"
                    status, stdout, stderr = self.export(path, fmt, *options)
                    self.assertEqual((status, stdout), (1, ""))
                    self.assertIn("exceeds the 512 KiB limit", stderr)
                    self.assertFalse(path.exists())
        writer.writerow.assert_called_once()

    def test_table_csv_stops_collecting_cells_at_width_or_size_limit(self):
        report_text = html_reader.report_text

        def read_cell(tag, *args):
            self.assertNotEqual(tag.string, "Do not read")
            return report_text(tag, *args)

        for rows, message in (
            (b"<tr><td>First</td></tr><tr><td>A</td><td>B</td>", "use JSON"),
            (b"<tr><td>" + b"x" * 32 + b"</td><td>" + b"y" * 32 + b"</td>", "exceeds"),
        ):
            with self.subTest(message=message):
                self.html.write_bytes(
                    b"<table>" + rows + b"<td>Do not read</td></tr></table>"
                )
                path = self.directory / "rejected.csv"
                with (
                    patch("html_reader.MAX_EXPORT_BYTES", 64),
                    patch("html_reader.report_text", side_effect=read_cell),
                ):
                    status, stdout, stderr = self.export(path, "csv", "--tables")
                self.assertEqual((status, stdout), (1, ""))
                self.assertIn(message, stderr)
                self.assertFalse(path.exists())

    def test_export_does_not_replace_paths_and_cleans_up_on_failure(self):
        self.html.write_bytes(b"<p>Fixture")
        existing = self.directory / "existing\n\x1b.json"
        existing.write_bytes(b"untouched")
        link = self.directory / "link.json"
        link.symlink_to("missing.json")
        for path in (existing, link, self.html):
            status, stdout, stderr = self.export(path, "json", "--select", "p")
            self.assertEqual((status, stdout), (1, ""))
            self.assertIn("destination already exists", stderr)
            self.assertNotIn("\x1b", stderr)
        self.assertEqual(existing.read_bytes(), b"untouched")
        self.assertEqual(link.readlink(), Path("missing.json"))
        self.assertEqual(self.html.read_bytes(), b"<p>Fixture")
        failed = self.directory / "failed.json"
        with patch.object(Path, "hardlink_to", side_effect=OSError("private detail")):
            status, stdout, stderr = self.export(failed, "json", "--select", "p")
        self.assertEqual((status, stdout), (1, ""))
        self.assertNotIn("private detail", stderr)
        self.assertEqual(set(self.directory.iterdir()), {existing, link, self.html})

    def test_export_usage_errors_precede_file_access(self):
        html = ("--html", str(self.html))
        output = ("--output", str(self.directory / "out.json"))
        fmt = ("--format", "json")
        select = ("--select", "p")
        with patch("apiweave.load_html") as load:
            for args in (
                output + fmt,
                ("--request", "postman-echo") + output + fmt,
                html + output + fmt,
                html + select + output,
                html + select + fmt,
                html + select + output + output + fmt,
                html + select + output + fmt + fmt,
                html + select + output + ("--format", "unsupported"),
                html + select + output + fmt + ("--export-json", "poke.json"),
            ):
                with self.subTest(args=args):
                    status, stdout, stderr = run_cli(*args)
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertIn("error:", stderr)
                    self.assertNotIn("unsupported", stderr)
            load.assert_not_called()
        for flag in ("--e", "--export", "--export-json"):
            with patch("apiweave.run_pokeapi", return_value=0) as run:
                self.assertEqual(run_cli(flag, "poke.json")[0], 0)
                self.assertEqual(run.call_args.kwargs["export_json"], Path("poke.json"))

    def test_export_reports_decoding_replacements(self):
        self.html.write_bytes(b"<meta charset=utf-8><title>\x81</title>")
        path = self.directory / "decoded.json"
        with (
            patch("bs4.dammit._chardet_dammit", return_value=None),
            self.assertLogs("bs4.dammit", "WARNING"),
        ):
            status, stdout, stderr = self.export(path, "json", "--select", "title")
        self.assertEqual((status, stdout), (0, ""))
        self.assertIn("Decoding warning: some bytes were replaced with U+FFFD.", stderr)
        self.assertEqual(
            json.loads(path.read_bytes()),
            {
                "attribute": None,
                "matches": [{"tag": "title", "value": "\ufffd"}],
            },
        )


class ExistingModeTests(unittest.TestCase):
    def test_general_request_flags_preserve_existing_prefixes(self):
        examples = Path(__file__).resolve().parents[1] / "examples"
        for alias, full, args in (
            ("--he", "--help", ()),
            ("--m", "--metadata", ("headers", str(examples / "headers.txt"))),
            ("--me", "--metadata", ("headers", str(examples / "headers.txt"))),
            ("--met", "--metadata", ("headers", str(examples / "headers.txt"))),
            (
                "--json-",
                "--json-path",
                ("/data/0", "--read-json", str(examples / "document.json")),
            ),
            ("--t", "--tables", ("--html", str(examples / "page.html"))),
        ):
            with self.subTest(alias=alias):
                result = run_cli(alias, *args)
                self.assertEqual(result[0], 0, result[2])
                self.assertEqual(result, run_cli(full, *args))

    def test_size_limit_prefixes_match_canonical_option(self):
        # --max-items must not steal the historical --max-response-size
        # prefixes --ma, --max and --max-.
        url = ("--url", "http://127.0.0.1:1/fixture")
        for alias, full in (
            ("--ma", "--max-response-size"),
            ("--max", "--max-response-size"),
            ("--max-", "--max-response-size"),
        ):
            with self.subTest(alias=alias):
                calls = []
                for spelling in (alias, full):
                    with patch("apiweave.run_url_request", return_value=0) as run:
                        status, stdout, stderr = run_cli(*url, spelling, "4")
                        self.assertEqual((status, stdout), (0, ""), stderr)
                        run.assert_called_once()
                        calls.append(run.call_args)
                self.assertEqual(calls[0], calls[1])
                self.assertEqual(
                    calls[0].kwargs["max_response_bytes"], 4 * apiweave.MIB
                )

    def test_pokeapi_default_dispatch_and_limit_abbreviation(self):
        for args, limit in (((), 1), (("--lim", "2"), 2)):
            with (
                self.subTest(args=args),
                patch("apiweave.run_pokeapi", return_value=0) as run,
            ):
                status, stdout, stderr = run_cli(*args)
                self.assertEqual((status, stdout), (0, ""))
                self.assertIn(f"APIWeave v{apiweave.VERSION}", stderr)
                run.assert_called_once_with(
                    limit, 0, export_json=None, inspect_responses=False
                )

    def test_pokeapi_oversize_response_is_not_cached(self):
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, {"XDG_CACHE_HOME": directory}),
            patch("apiweave.POKEAPI_MAX_BODY_BYTES", 8),
            patch("apiweave.requests.Session") as session,
        ):
            response = requests.Response()
            response.status_code = 200
            response.raw = BytesIO(b'{"x":123}')
            transport = session.return_value.__enter__.return_value
            transport.merge_environment_settings.return_value = {"stream": True}
            send = transport.get_adapter.return_value.send
            send.return_value = response

            with self.assertRaisesRegex(apiweave.ResponseError, "exceeds the 2 MiB"):
                apiweave.get_json(apiweave.SPECIES_LIST_URL, dict)

            self.assertTrue(send.call_args.kwargs["stream"])
            self.assertFalse((Path(directory) / "apiweave").exists())

    def test_pokeapi_oversize_cache_falls_back_to_bounded_response(self):
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, {"XDG_CACHE_HOME": directory}),
            patch("apiweave.POKEAPI_MAX_BODY_BYTES", 8),
            patch("apiweave.requests.Session") as session,
        ):
            cache_dir = Path(directory) / "apiweave"
            cache_dir.mkdir()
            digest = apiweave.hashlib.sha256(
                apiweave.SPECIES_LIST_URL.encode()
            ).hexdigest()
            cache_path = cache_dir / f"{digest}.json"
            cache_path.write_bytes(b'{"x":123}')
            response = requests.Response()
            response.status_code = 200
            response.raw = BytesIO(b'{"x":12}')
            transport = session.return_value.__enter__.return_value
            transport.merge_environment_settings.return_value = {"stream": True}
            send = transport.get_adapter.return_value.send
            send.return_value = response

            result = apiweave.get_json(apiweave.SPECIES_LIST_URL, dict)
            self.assertEqual(result, ({"x": 12}, False))
            self.assertEqual(cache_path.read_bytes(), b'{"x":12}')
            send.assert_called_once()

    def test_pokeapi_inspection_cache_and_export(self):
        species_url = "https://pokeapi.co/api/v2/pokemon-species/1/"
        chain_url = "https://pokeapi.co/api/v2/evolution-chain/1/"
        responses = []
        response_sizes = []
        for url, data in (
            (
                apiweave.SPECIES_LIST_URL,
                {"results": [{"name": "bulbasaur", "url": species_url}]},
            ),
            (species_url, {"name": "bulbasaur", "evolution_chain": {"url": chain_url}}),
            (
                chain_url,
                {"chain": {"species": {"name": "bulbasaur"}, "evolves_to": []}},
            ),
        ):
            response = requests.Response()
            response.request = requests.Request("GET", url).prepare()
            response.status_code = 200
            response.headers["Content-Type"] = "application/json; charset=utf-8"
            encoded = json.dumps(data).encode("utf-8")
            response.raw = BytesIO(encoded)
            responses.append(response)
            response_sizes.append(len(encoded))

        with (
            TemporaryDirectory() as directory,
            patch("apiweave.requests.Session") as session,
        ):
            transport = session.return_value.__enter__.return_value
            transport.merge_environment_settings.return_value = {}
            send = transport.get_adapter.return_value.send
            send.side_effect = responses
            output = Path(directory) / "result.json"
            with patch.dict(os.environ, {"XDG_CACHE_HOME": directory}):
                status, stdout, stderr = run_cli("--inspect")
                self.assertEqual(status, 0)
                self.assertIn("Evolution family for bulbasaur", stdout)
                self.assertEqual(
                    stderr.count("[INSPECT] HTTP | GET | 200 OK | application/json"), 3
                )
                for size in response_sizes:
                    self.assertIn(f"{size} B decoded", stderr)
                self.assertEqual(send.call_count, 3)
                for call in send.call_args_list:
                    self.assertEqual(
                        call.args[0].headers["Accept-Encoding"], "identity"
                    )
                cache_files = list((Path(directory) / "apiweave").glob("*.json"))
                self.assertEqual(len(cache_files), 3)

                send.side_effect = AssertionError("Unexpected network")
                status, stdout, stderr = run_cli(
                    "--inspect", "--export-json", str(output)
                )
                self.assertEqual(status, 0)
                self.assertIn("Evolution family for bulbasaur", stdout)
                self.assertEqual(
                    stderr.count("[INSPECT] cache | no HTTP request sent"), 3
                )
                self.assertEqual(send.call_count, 3)
                self.assertEqual(
                    json.loads(output.read_text(encoding="utf-8")),
                    {
                        "species": "bulbasaur",
                        "evolution": {"name": "bulbasaur", "evolves_to": []},
                    },
                )
                reference = Path(directory) / "default-permissions.json"
                reference.write_text("", encoding="utf-8")
                self.assertEqual(
                    S_IMODE(output.stat().st_mode), S_IMODE(reference.stat().st_mode)
                )
                output.write_bytes(b"existing export")
                status, _, stderr = run_cli(
                    "--limit", "1", "--export-json", str(output)
                )
                self.assertEqual(status, 1)
                self.assertIn("Could not export JSON", stderr)
                self.assertEqual(output.read_bytes(), b"existing export")
                self.assertEqual(send.call_count, 3)

    def test_offline_openapi_smoke(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "spec.json"
            path.write_text(
                json.dumps(
                    {
                        "openapi": "3.1.0",
                        "info": {"title": "Local fixture", "version": "1"},
                        "servers": [{"url": "https://example.invalid/"}],
                        "paths": {"/pets": {"get": {"summary": "List pets"}}},
                    }
                ),
                encoding="utf-8",
            )
            with (
                patch("apiweave.HTTPSConnection") as https,
                patch("apiweave.requests.Session") as session,
            ):
                status, stdout, stderr = run_cli("--openapi", str(path))
            self.assertEqual(status, 0)
            self.assertIn("GET /pets  List pets", stdout)
            self.assertIn("Documented behavior only. No requests sent.", stdout)
            self.assertNotIn("[INSPECT]", stderr)
            https.assert_not_called()
            session.assert_not_called()


class PokeapiPaginationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        cache = patch.dict(os.environ, {"XDG_CACHE_HOME": directory.name})
        cache.start()
        self.addCleanup(cache.stop)
        session = patch("apiweave.requests.Session")
        self.session = session.start()
        self.addCleanup(session.stop)
        transport = self.session.return_value.__enter__.return_value
        transport.merge_environment_settings.return_value = {"stream": True}
        self.send = transport.get_adapter.return_value.send
        self.send.side_effect = self.respond
        self.responses = {}

    def respond(self, request, **kwargs):
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.headers["Content-Type"] = "application/json"
        data = self.responses[request.url]
        response.status_code = 404 if data is None else 200
        response.raw = BytesIO(json.dumps(data).encode("utf-8"))
        return response

    def page(self, limit, offset, names):
        base = "https://pokeapi.co/api/v2/"
        page_url = f"{base}pokemon-species/?limit={limit}&offset={offset}"
        results = []
        expected_urls = [page_url]
        self.responses[page_url] = {
            "results": results,
            "next": f"{base}pokemon-species/?page=2",
        }
        for index, name in enumerate(names, offset + 1):
            species_url = f"{base}pokemon-species/{index}/"
            chain_url = f"{base}evolution-chain/{index}/"
            results.append({"name": name, "url": species_url})
            self.responses[species_url] = {
                "name": name,
                "evolution_chain": {"url": chain_url},
            }
            self.responses[chain_url] = {
                "chain": {"species": {"name": name}, "evolves_to": []}
            }
            expected_urls.extend((species_url, chain_url))
        return expected_urls

    def assert_requests(self, expected):
        self.assertEqual(
            [call.args[0].url for call in self.send.call_args_list], expected
        )

    def assert_results(self, stdout, names):
        self.assertEqual(
            [line for line in stdout.splitlines() if line.startswith("RESULT")],
            [f"RESULT | Evolution family for {name}" for name in names],
        )

    def test_limit_and_offset_preserve_default_and_process_the_requested_page(self):
        for index, (args, limit, offset, names) in enumerate(
            (
                ((), 1, 0, ("seed",)),
                (("--limit", "1"), 1, 0, ("seed",)),
                (("--limit", "3"), 3, 0, ("seed", "leaf", "bloom")),
                (("--offset", "3"), 1, 3, ("spark",)),
                (("--limit", "3", "--offset", "3"), 3, 3, ("spark", "ember", "flame")),
            )
        ):
            with (
                self.subTest(args=args),
                patch.dict(
                    os.environ, {"XDG_CACHE_HOME": str(self.directory / str(index))}
                ),
            ):
                self.send.reset_mock()
                urls = self.page(limit, offset, names)
                status, stdout, stderr = run_cli(*args)
                self.assertEqual(status, 0, stderr)
                self.assert_results(stdout, names)
                self.assert_requests(urls)
                self.assertEqual(stderr.count(apiweave.BANNER), 1)
                if offset == 0 and limit == 1:
                    self.assertEqual(
                        stdout, "\nRESULT | Evolution family for seed\nseed\n"
                    )
                    self.assertEqual(
                        stderr.splitlines()[-7:],
                        [
                            "[INFO] PokéAPI species evolution | limit=1 offset=0",
                            "[1/3] Loading species list...",
                            "[ OK ] Selected seed (HTTP)",
                            "[2/3] Loading species details...",
                            "[ OK ] Found evolution-chain URL for seed (HTTP)",
                            "[3/3] Loading evolution chain...",
                            "[ OK ] Parsed evolution tree (HTTP)",
                        ],
                    )

    def test_shared_chain_uses_cache_in_the_same_run_and_on_repeat(self):
        page, seed, chain, leaf, _ = self.page(2, 0, ("seed", "leaf"))
        self.responses[leaf]["evolution_chain"]["url"] = chain
        self.responses[chain]["chain"]["evolves_to"].append(
            {"species": {"name": "leaf"}, "evolves_to": []}
        )
        args = ("--limit", "2", "--inspect")
        status, stdout, stderr = run_cli(*args)
        self.assertEqual(status, 0, stderr)
        self.assert_results(stdout, ("seed", "leaf"))
        self.assertIn("[SPECIES 1/2] seed", stderr)
        self.assertIn("[SPECIES 2/2] leaf", stderr)
        self.assertEqual(stdout.count("`-- leaf"), 2)
        self.assertEqual(stderr.count("[INSPECT] HTTP"), 4)
        self.assertEqual(stderr.count("[INSPECT] cache"), 1)
        self.assert_requests([page, seed, chain, leaf])
        self.send.reset_mock()
        cached_status, cached_stdout, stderr = run_cli(*args)
        self.assertEqual((cached_status, cached_stdout), (0, stdout))
        self.assertEqual(stderr.count("[INSPECT] cache"), 5)
        self.send.assert_not_called()

    def test_shared_chain_missing_second_species_refetches_once_and_stops(self):
        page, seed, chain, leaf, *_ = self.page(3, 0, ("seed", "leaf", "bloom"))
        self.responses[leaf]["evolution_chain"]["url"] = chain

        status, stdout, stderr = run_cli("--limit", "3")

        self.assertEqual(status, 1)
        self.assertEqual(stdout, "\nRESULT | Evolution family for seed\nseed\n")
        self.assertIn(
            "[ERROR 3/3] leaf: Evolution chain does not contain leaf.", stderr
        )
        self.assert_requests([page, seed, chain, leaf, chain])

    def test_empty_short_and_oversized_pages_do_not_fetch_the_next_page(self):
        for limit, names in (
            (3, ()),
            (3, ("seed", "leaf")),
            (20, tuple(f"species-{index}" for index in range(21))),
        ):
            with self.subTest(limit=limit, returned=len(names)):
                self.send.reset_mock()
                offset = len(names)
                urls = self.page(limit, offset, names)
                if len(names) > limit:
                    self.responses[urls[0]]["results"][-1] = None
                status, stdout, stderr = run_cli(
                    "--limit", str(limit), "--offset", str(offset)
                )
                self.assertEqual(status, 0 if names else 1, stderr)
                self.assert_results(stdout, names[:limit])
                self.assert_requests(urls[: 1 + 2 * limit])
                if not names:
                    self.assertIn(
                        "[ERROR 1/3] No species found. Try a smaller --offset.", stderr
                    )

    def test_invalid_page_entries_stop_before_dependent_requests(self):
        for field, value, message in (
            ("name", "Invalid name", "Invalid species name"),
            ("url", "https://example.invalid/", "Expected an HTTPS resource URL"),
        ):
            with self.subTest(field=field):
                self.send.reset_mock()
                page, *_ = self.page(2, 0, ("seed", "leaf"))
                self.responses[page]["results"][1][field] = value
                status, stdout, stderr = run_cli("--limit", "2")
                self.assertEqual((status, stdout), (1, ""))
                self.assertIn(f"[ERROR 1/3] Species entry 2: {message}", stderr)
                self.assert_requests([page])

    def test_dependent_failure_leaves_completed_results_and_stops_the_run(self):
        urls = self.page(3, 0, ("seed", "leaf", "bloom"))
        self.responses[urls[4]] = None
        status, stdout, stderr = run_cli("--limit", "3")
        self.assertEqual(status, 1)
        self.assert_results(stdout, ("seed",))
        self.assertIn("[ERROR 3/3] leaf: PokéAPI returned HTTP 404.", stderr)
        self.assertNotIn("try a smaller --offset", stderr)
        self.assertNotIn("[SPECIES 3/3]", stderr)
        self.assert_requests(urls[:5])

    def test_multi_species_export_is_rejected_offline(self):
        destination = self.directory / "result.json"
        status, stdout, stderr = run_cli(
            "--limit", "2", "--export-json", str(destination)
        )
        self.assertEqual((status, stdout), (2, ""))
        self.assertIn("--export-json requires --limit 1", stderr)
        self.session.assert_not_called()
        self.assertEqual(list(self.directory.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
