import json
import os
import ssl
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import requests

import apiweave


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
                headers = self.connection.request.call_args.kwargs["headers"]
                self.assertEqual(headers["Accept-Encoding"], "identity")
                credential_headers = {"Authorization", "Cookie", "Proxy-Authorization"}
                self.assertTrue(credential_headers.isdisjoint(headers))
                self.connection.close.assert_called_once()
                self.assertTrue(response.closed)

    def test_help_and_incompatible_arguments_are_offline(self):
        status, stdout, stderr = run_cli("--help")
        self.assertEqual((status, stderr), (0, ""))
        for text in (
            "v0.5.0",
            "jsonplaceholder-post",
            "postman-echo",
            "--openapi",
            "--param KEY=VALUE",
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
        ):
            with self.subTest(args=args):
                status, stdout, stderr = run_cli(*args)
                self.assertEqual((status, stdout), (2, ""))
                self.assertIn("error:", stderr)
        self.https.assert_not_called()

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


class ExistingModeTests(unittest.TestCase):
    def test_pokeapi_inspection_cache_and_export(self):
        species_url = "https://pokeapi.co/api/v2/pokemon-species/1/"
        chain_url = "https://pokeapi.co/api/v2/evolution-chain/1/"
        responses = []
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
            response.raw = BytesIO(json.dumps(data).encode("utf-8"))
            responses.append(response)

        with (
            TemporaryDirectory() as directory,
            patch("apiweave.requests.Session") as session,
        ):
            transport = session.return_value.__enter__.return_value
            transport.merge_environment_settings.return_value = {}
            transport.get.side_effect = responses
            output = Path(directory) / "result.json"
            with patch.dict(os.environ, {"XDG_CACHE_HOME": directory}):
                status, stdout, stderr = run_cli("--inspect")
                self.assertEqual(status, 0)
                self.assertIn("Evolution family for bulbasaur", stdout)
                self.assertEqual(
                    stderr.count("[INSPECT] HTTP | GET | 200 OK | application/json"), 3
                )
                for response in responses:
                    self.assertIn(f"{len(response.content)} B decoded", stderr)
                self.assertEqual(transport.get.call_count, 3)
                cache_files = list((Path(directory) / "apiweave").glob("*.json"))
                self.assertEqual(len(cache_files), 3)

                transport.get.side_effect = AssertionError("Unexpected network")
                status, stdout, stderr = run_cli(
                    "--inspect", "--export-json", str(output)
                )
                self.assertEqual(status, 0)
                self.assertIn("Evolution family for bulbasaur", stdout)
                self.assertEqual(
                    stderr.count("[INSPECT] cache | no HTTP request sent"), 3
                )
                self.assertEqual(transport.get.call_count, 3)
                self.assertEqual(
                    json.loads(output.read_text(encoding="utf-8")),
                    {
                        "species": "bulbasaur",
                        "evolution": {"name": "bulbasaur", "evolves_to": []},
                    },
                )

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


if __name__ == "__main__":
    unittest.main()
