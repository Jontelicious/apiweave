import errno
import json
import os
import shutil
import socket
import ssl
import subprocess
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout, suppress
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO, StringIO, TextIOWrapper
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import apiweave
import response_snapshot


class FixtureHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def respond(self):
        target = urlsplit(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.requests.append((self.command, target, self.headers, body))
        if target.path in self.server.raw_responses:
            self.close_connection = True
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(self.server.raw_responses[target.path])
            return
        payload = b'{"value":"fixture-body-value"}'
        status, content_type, headers = 200, "application/json", {}
        if target.path == "/head":
            headers["Content-Length"] = str(32 * 1024 * 1024)
        elif target.path == "/no-content":
            status, payload = 204, b""
        elif target.path == "/empty":
            payload = b""
        elif target.path == "/missing":
            status, content_type = 404, "application/problem+json"
        elif target.path == "/redirect":
            status = 302
            headers["Location"] = self.server.redirect_to
        elif target.path == "/late":
            headers["Content-Length"] = "2"
        elif target.path == "/trailers":
            payload = b"2\r\n{}\r\n0\r\n" + b"X-Fixture: " + b"x" * 64000 + b"\r\n"
            payload += b"X-Fixture: " + b"x" * 2000 + b"\r\n\r\n"
            headers["Transfer-Encoding"] = "chunked"
        elif target.path == "/short":
            payload = b"{"
            headers["Content-Length"] = "2"
        elif target.path == "/broken-json":
            payload = b"{"
        elif target.path == "/json-controls":
            payload = json.dumps({"\x1b[31m\u202e": "fixture-body-value"}).encode(
                "ascii"
            )
        elif target.path == "/text-controls":
            content_type, payload = "text/plain", b"\x1b[31m\x7f\nfixture-body-value"
        elif target.path == "/unsafe-type":
            content_type = "text/plain\x1b[31m"
        elif target.path == "/binary":
            content_type, payload = "application/octet-stream", b"\x00\xff"
        elif target.path == "/many-items":
            payload = json.dumps(
                {"moves": [{"name": f"fixture-move-{i}"} for i in range(25)]}
            ).encode("ascii")
        elif target.path == "/matrix":
            payload = json.dumps(
                {"matrix": [list(range(12)), list(range(12, 24))]}
            ).encode("ascii")
        elif target.path == "/ten":
            payload = json.dumps(list(range(10))).encode("ascii")
        elif target.path == "/eleven":
            payload = json.dumps(list(range(11))).encode("ascii")

        self.send_response_only(status, "fixture-reason\x1b[31m")
        self.send_header("Content-Type", content_type)
        self.send_header("Connection", "close")
        if status != 204 and "Transfer-Encoding" not in headers:
            headers.setdefault("Content-Length", str(len(payload)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if target.path == "/late":
            self.server.release.wait(3)
        elif self.command != "HEAD":
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(payload)

    do_GET = do_HEAD = do_OPTIONS = do_POST = do_PUT = do_PATCH = do_DELETE = respond


class IPv6Server(HTTPServer):
    address_family = socket.AF_INET6


@contextmanager
def loopback_server(*, tls_context=None, ipv6=False):
    host = "::1" if ipv6 else "127.0.0.1"
    server_class = IPv6Server if ipv6 else HTTPServer
    with server_class((host, 0), FixtureHandler) as server:
        server.requests = []
        server.raw_responses = {}
        server.release = Event()
        scheme = "http"
        if tls_context is not None:
            server.socket = tls_context.wrap_socket(server.socket, server_side=True)
            scheme = "https"
        address = f"[{host}]" if ipv6 else host
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield server, f"{scheme}://{address}:{server.server_port}"
        finally:
            server.release.set()
            server.shutdown()
        thread.join()


def run_cli(*args):
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            status = apiweave.main(args)
        except SystemExit as error:
            status = error.code
    return status, stdout.getvalue(), stderr.getvalue()


class URLRequestTests(unittest.TestCase):
    def test_informational_responses_and_final_response_share_one_request(self):
        early = b"HTTP/1.1 103 Early Hints\r\nLink: </fixture>\r\n\r\n"
        interim = b"HTTP/1.1 100 Continue\r\n\r\n"
        final = (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Content-Length: 2\r\n\r\n{}"
        )
        with loopback_server() as (server, url):
            server.raw_responses.update(
                {
                    "/early": early + final,
                    "/continue": interim * 8 + final,
                    "/mixed": interim * 7 + early + final,
                    "/overflow": interim * 9 + final,
                    "/mixed-overflow": early + interim * 8 + final,
                    "/upgrade": (
                        b"HTTP/1.1 101 Switching Protocols\r\n"
                        b"Connection: Upgrade\r\nUpgrade: fixture\r\n\r\n"
                    ),
                    "/missing-final": early,
                }
            )
            for path, error in (
                ("/early", None),
                ("/continue", None),
                ("/mixed", None),
                ("/overflow", "Too many informational HTTP responses"),
                ("/mixed-overflow", "Too many informational HTTP responses"),
                ("/upgrade", "HTTP protocol upgrades are unsupported"),
                ("/missing-final", "Response headers were incomplete"),
            ):
                with self.subTest(path=path):
                    count = len(server.requests)
                    code, stdout, stderr = run_cli(
                        "--url", url + path, "--method", "POST", "--json", "{}"
                    )
                    self.assertEqual(len(server.requests), count + 1)
                    self.assertEqual(server.requests[count][3], b"{}")
                    if error is None:
                        self.assertEqual(code, 0, stderr)
                        self.assertIn("200 OK", stderr)
                        self.assertIn("Root: object", stdout)
                    else:
                        self.assertEqual((code, stdout), (1, ""))
                        self.assertIn(error, stderr)
                        self.assertNotIn("[INSPECT]", stderr)

    def test_bodyless_and_informational_headers_require_terminating_blank_line(self):
        with loopback_server() as (server, url):
            server.raw_responses.update(
                {
                    "/truncated-204": b"HTTP/1.1 204 No Content\r\nConnection: close\r\n",
                    "/truncated-head": b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n",
                    "/truncated-100": b"HTTP/1.1 100 Continue\r\nX-Fixture: interim\r\n",
                    "/truncated-103": b"HTTP/1.1 103 Early Hints\r\nLink: </fixture>",
                    "/head": b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n",
                    "/no-content": b"HTTP/1.1 204 No Content\r\n\r\n",
                    "/not-modified": b"HTTP/1.1 304 Not Modified\r\n\r\n",
                }
            )
            for path, method, status, message in (
                ("/truncated-204", "GET", 1, "Response headers were incomplete"),
                ("/truncated-head", "HEAD", 1, "Response headers were incomplete"),
                ("/truncated-100", "GET", 1, "Response headers were incomplete"),
                ("/truncated-103", "GET", 1, "Response headers were incomplete"),
                ("/head", "HEAD", 0, "200 OK"),
                ("/no-content", "GET", 0, "204 No Content"),
                ("/not-modified", "GET", 1, "304 Not Modified"),
            ):
                with self.subTest(path=path):
                    code, stdout, stderr = run_cli(
                        "--url", url + path, "--method", method
                    )
                    self.assertEqual((code, stdout), (status, ""))
                    self.assertIn(message, stderr)
                    if path.startswith("/truncated"):
                        self.assertNotIn("[INSPECT]", stderr)
                    else:
                        self.assertIn("0 B decoded", stderr)

    def test_chunk_separators_are_checked_after_exact_data_length(self):
        head = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Type: application/json\r\n\r\n"
        with loopback_server() as (server, url):
            server.raw_responses.update(
                {
                    "/valid": head + b"4\r\n{}\r\n\r\n0\r\n\r\n",
                    "/bad-separator": head + b"4\r\n{}\r\nXX0\r\n\r\n",
                    "/short-separator": head + b"4\r\n{}\r\n\r",
                }
            )
            code, stdout, stderr = run_cli("--url", url + "/valid")
            self.assertEqual(code, 0, stderr)
            self.assertIn("Root: object", stdout)
            self.assertIn("4 B decoded", stderr)
            for path in ("/bad-separator", "/short-separator"):
                with self.subTest(path=path):
                    code, stdout, stderr = run_cli("--url", url + path)
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertIn("Response body was incomplete or malformed", stderr)

    def test_transfer_encoding_allows_ows_but_rejects_conflicting_framing(self):
        head = (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding:"
        )
        chunked = b"\r\n2\r\n{}\r\n0\r\n\r\n"
        with loopback_server() as (server, url):
            for value, error in (
                (b" \tChUnKeD \t\r\n", False),
                (b" gzip, chunked \t\r\n", True),
                (b" chunked \t\r\nContent-Length: 2\r\n", True),
                (b" chunked\r\nTransfer-Encoding: chunked\r\n", True),
            ):
                with self.subTest(value=value):
                    server.raw_responses["/"] = head + value + chunked
                    code, stdout, stderr = run_cli(
                        "--url", url, "--max-response-size", "4"
                    )
                    if error:
                        self.assertEqual((code, stdout), (1, ""))
                        self.assertIn(
                            "unsupported or conflicting transfer framing", stderr
                        )
                    else:
                        self.assertEqual(code, 0, stderr)
                        self.assertIn("Root: object", stdout)
                        self.assertIn("2 B decoded", stderr)

    def test_delivery_methods_query_headers_and_json(self):
        with loopback_server() as (server, url), TemporaryDirectory() as directory:
            path = Path(directory) / "patch.json"
            file_body = b'[\n  {"op":"remove","path":"/obsolete"}\n]\n'
            path.write_bytes(file_body)
            status, stdout, stderr = run_cli(
                "--url",
                url.replace("127.0.0.1", "localhost")
                + "/items?tag=one&token=fixture-query",
                "--param",
                "tag=two=three",
                "--param",
                "tag=å",
                "--header",
                "Accept: application/problem+json",
                "--header",
                "X-Lab: fixture-header",
            )
            self.assertEqual(status, 0)
            self.assertIn("Root: object", stdout)
            self.assertIn('"/value": string', stdout)
            self.assertIn("GET | 200 OK | application/json", stderr)
            for value in ("fixture-body-value", "fixture-query", "fixture-header"):
                self.assertNotIn(value, stdout + stderr)
            method, target, headers, body = server.requests[0]
            self.assertEqual((method, target.path, body), ("GET", "/items", b""))
            self.assertEqual(
                parse_qsl(target.query),
                [
                    ("tag", "one"),
                    ("token", "fixture-query"),
                    ("tag", "two=three"),
                    ("tag", "å"),
                ],
            )
            self.assertEqual(headers["X-Lab"], "fixture-header")
            self.assertEqual(headers["Accept"], "application/problem+json")
            self.assertEqual(headers["Accept-Encoding"], "identity")
            self.assertEqual(
                headers["Host"], urlsplit(url).netloc.replace("127.0.0.1", "localhost")
            )

            inline = '{ "password": "synthetic å" }\n'
            for method, options, expected, media_type in (
                (
                    "POST",
                    ("--json", inline),
                    inline.encode("utf-8"),
                    "application/json",
                ),
                ("PUT", ("--json", "null"), b"null", "application/json"),
                (
                    "PATCH",
                    (
                        "--json-file",
                        str(path),
                        "--header",
                        "Content-Type: application/json-patch+json",
                    ),
                    file_body,
                    "application/json-patch+json",
                ),
                ("OPTIONS", (), b"", None),
                ("DELETE", (), b"", None),
            ):
                with self.subTest(method=method):
                    count = len(server.requests)
                    result = run_cli(
                        "--url",
                        url,
                        "--method",
                        method,
                        "--max-response-size",
                        "4",
                        *options,
                    )
                    self.assertEqual(result[0], 0, result[2])
                    self.assertEqual(len(server.requests), count + 1)
                    sent_method, target, headers, body = server.requests[count]
                    self.assertEqual(
                        (sent_method, target.path, body), (method, "/", expected)
                    )
                    self.assertEqual(headers.get("Content-Type"), media_type)
                    if expected:
                        self.assertEqual(headers["Content-Length"], str(len(body)))
            self.assertEqual(path.read_bytes(), file_body)

    def test_ipv6_literal(self):
        try:
            with loopback_server(ipv6=True) as (server, url):
                result = run_cli("--url", url)
                self.assertEqual(result[0], 0, result[2])
                self.assertEqual(server.requests[0][2]["Host"], urlsplit(url).netloc)
        except OSError as error:
            if error.errno not in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
                raise
            self.skipTest("IPv6 loopback is unavailable")

    def test_head_empty_error_and_redirect(self):
        with loopback_server() as (server, url), loopback_server() as (other, redirect):
            server.redirect_to = redirect + "/?token=fixture-redirect"
            for path, args, expected_status in (
                ("/head", ("--method", "HEAD"), "200 OK"),
                ("/no-content", (), "204 No Content"),
                ("/empty", (), "200 OK"),
            ):
                with self.subTest(path=path):
                    code, stdout, stderr = run_cli(
                        "--url", url + path, "--show-body", *args
                    )
                    self.assertEqual((code, stdout), (0, ""))
                    self.assertIn(expected_status, stderr)
                    self.assertIn("0 B decoded", stderr)
            code, stdout, stderr = run_cli("--url", url + "/missing", "--show-body")
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(stdout), {"value": "fixture-body-value"})
            self.assertIn("404 Not Found | application/problem+json", stderr)
            self.assertIn("Request returned HTTP 404", stderr)
            self.assertNotIn("fixture-reason", stderr)
            self.assertNotIn("fixture-body-value", stderr)

            code, stdout, stderr = run_cli("--url", url + "/redirect")
            self.assertEqual(code, 1)
            self.assertIn("Root: object", stdout)
            self.assertIn("302 Found", stderr)
            self.assertIn("Redirects are not followed", stderr)
            self.assertNotIn("fixture-redirect", stdout + stderr)
            self.assertEqual(other.requests, [])
            self.assertEqual(
                [request[1].path for request in server.requests],
                ["/head", "/no-content", "/empty", "/missing", "/redirect"],
            )

    def test_exact_and_oversized_response_bodies(self):
        prefix = (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\n"
            b"Connection: close\r\n"
        )
        # Spy on decoded body reads. HTTP framing and BufferedReader's socket
        # read-ahead happen underneath these application calls.
        real_readinto = apiweave.HTTPResponse.readinto

        def read_spy(response, buffer):
            requested = len(buffer)
            result = real_readinto(response, buffer)
            reads.append((requested, result))
            return result

        def unexpected_read(*_args, **_kwargs):
            self.fail("Unexpected response body read method")

        with loopback_server() as (server, url):
            for framing, mib, options in (
                ("length", 1, ()),
                ("chunked", 1, ()),
                ("close", 1, ()),
                ("length", 1, ("--max-response-size", "1")),
                ("chunked", 4, ("--max-response-size", "4")),
                ("close", 16, ("--max-response-size", "16")),
            ):
                extras = (0, 1) if framing == "length" else (0, 1, 4096)
                for extra in extras:
                    with self.subTest(framing=framing, options=options, extra=extra):
                        limit = mib * 1024 * 1024
                        size = limit + extra
                        if framing == "length":
                            wire = prefix + f"Content-Length: {size}\r\n\r\n".encode(
                                "ascii"
                            )
                            # An oversized declaration must fail even without data.
                            if not extra:
                                wire += b"x" * size
                        elif framing == "chunked":
                            wire = (
                                prefix
                                + b"Transfer-Encoding: chunked\r\n\r\n"
                                + f"{limit - 1:x}\r\n".encode("ascii")
                                + b"x" * (limit - 1)
                                + f"\r\n{extra + 1:x}\r\n".encode("ascii")
                                + b"x" * (extra + 1)
                                + b"\r\n0\r\n\r\n"
                            )
                        else:
                            wire = prefix + b"\r\n" + b"x" * size
                        server.raw_responses["/"] = wire
                        reads = []
                        with patch.multiple(
                            apiweave.HTTPResponse,
                            readinto=read_spy,
                            read=unexpected_read,
                            read1=unexpected_read,
                            readinto1=unexpected_read,
                            readline=unexpected_read,
                            readlines=unexpected_read,
                            peek=unexpected_read,
                        ):
                            code, stdout, stderr = run_cli("--url", url, *options)
                        self.assertEqual((code, stdout), (int(extra > 0), ""), stderr)
                        self.assertIn("200 OK", stderr)
                        if extra:
                            expected = (
                                [] if framing == "length" else [(limit + 1, limit + 1)]
                            )
                            self.assertEqual(reads, expected)
                            self.assertIn(
                                f"Response body exceeds the {mib} MiB limit.", stderr
                            )
                            self.assertIn("body size unavailable", stderr)
                        else:
                            self.assertEqual(reads, [(limit + 1, limit)])
                            self.assertIn(f"{size} B decoded", stderr)

    def test_json_decoding_budget_on_responses(self):
        prefix = (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Connection: close\r\n\r\n"
        )
        wide = b"[" + b"0," * 149999 + b"0]"
        deep = b"[" * 600 + b"0" + b"]" * 600
        escaped = b'{"a\\"{}[]:": "brace\\"{}[]:"}'
        big_string = b'["' + b"x" * (2 * 1024 * 1024) + b'"]'
        with loopback_server() as (server, url):
            for body, options, status, marker in (
                (wide, (), 0, "Root: array (150000 items)"),
                (escaped, (), 0, json.dumps('/a"{}[]:')),
                (
                    big_string,
                    ("--max-response-size", "4"),
                    0,
                    "Root: array (1 items)",
                ),
                (deep, (), 1, "Response contained invalid or unsupported JSON."),
            ):
                with self.subTest(size=len(body)):
                    server.raw_responses["/"] = prefix + body
                    code, stdout, stderr = run_cli("--url", url, *options)
                    self.assertEqual(code, status, stderr)
                    if status:
                        self.assertEqual(stdout, "")
                        self.assertIn(marker, stderr)
                    else:
                        self.assertIn(marker, stdout)
            with patch.object(response_snapshot, "MAX_JSON_UNITS", 3):
                server.raw_responses["/"] = prefix + escaped
                code, stdout, stderr = run_cli("--url", url)
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn(
                    "Response JSON exceeds the structural complexity budget.", stderr
                )
            with patch.object(response_snapshot, "MAX_JSON_UNITS", 16):
                server.raw_responses["/"] = prefix + wide
                code, stdout, stderr = run_cli("--url", url)
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn(
                    "Response JSON exceeds the structural complexity budget.", stderr
                )

    def test_show_body_renders_deep_json_and_handles_encoder_recursion_error(self):
        prefix = (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Connection: close\r\n\r\n"
        )
        with loopback_server() as (server, url):
            for depth in (505, 511):
                with self.subTest(depth=depth):
                    body = b"[" * depth + b"0" + b"]" * depth
                    server.raw_responses["/"] = prefix + body
                    code, stdout, stderr = run_cli("--url", url, "--show-body")
                    self.assertEqual(code, 0, stderr)
                    self.assertEqual(
                        stdout, json.dumps(json.loads(body), indent=2) + "\n"
                    )
                    if depth == 511:
                        self.assertEqual(len(stdout), 512 * 1024)
            with patch.object(
                apiweave.json.JSONEncoder, "iterencode", side_effect=RecursionError
            ):
                code, stdout, stderr = run_cli("--url", url, "--show-body")
            self.assertEqual((code, stdout), (1, ""))
            self.assertIn("Response JSON is too deeply nested to render.", stderr)
            server.raw_responses["/"] = prefix + b"[" * 512 + b"0" + b"]" * 512
            code, stdout, stderr = run_cli("--url", url, "--show-body")
            self.assertEqual((code, stdout), (1, ""))
            self.assertIn("Formatted JSON exceeds the 512 KiB limit.", stderr)

    def test_show_headers_redacts_escapes_and_orders_final_response(self):
        payload = b'{"value":"fixture-body-value"}'
        final = (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"X-Fixture: one\r\nX-Fixture: two\r\n"
            b"Set-Cookie: session=fixture-secret\r\n"
            b"SeT-CoOkIe: fixture-secret\r\n"
            b"WWW-Authenticate: Bearer fixture-secret\r\n"
            b"Proxy-Authenticate: Basic fixture-secret\r\n"
            b"X-Access-Token: fixture-secret\r\n"
            b"x-csrf-token: fixture-secret\r\n"
            b"X-Unsafe: \x1b[31m\x07bad\r\n"
            b"X-Folded: first\r\n\tsecond\r\n"
            b"X-Long: " + b"x" * 200 + b"\r\n"
            b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
        )
        with loopback_server() as (server, url):
            server.raw_responses["/headers"] = final
            code, stdout, stderr = run_cli("--url", url + "/headers", "--show-headers")
            self.assertEqual(code, 0, stderr)
            self.assertIn("RESPONSE HEADERS | 200 OK", stdout)
            for shown in (
                "Content-Type: application/json",
                "X-Fixture: one",
                "X-Fixture: two",
                "Set-Cookie: [REDACTED]",
                "SeT-CoOkIe: [REDACTED]",
                "Proxy-Authenticate: [REDACTED]",
                "WWW-Authenticate: [REDACTED]",
                "X-Access-Token: [REDACTED]",
                "x-csrf-token: [REDACTED]",
                r"X-Unsafe: \x1b[31m\x07bad",
                "X-Long: " + "x" * 160 + "...",
                "Root: object",
            ):
                self.assertIn(shown, stdout)
            # The folded header renders on one safe output line; the exact
            # wire folding sequence is not assumed to survive header parsing.
            folded = next(
                line for line in stdout.split("\n") if line.startswith("  X-Folded:")
            )
            self.assertIn("first", folded)
            self.assertIn("second", folded)
            # Sorted by name; repeated X-Fixture keeps arrival order (stable sort).
            order = [
                "Content-Type: application/json",
                "Proxy-Authenticate: [REDACTED]",
                "Set-Cookie: [REDACTED]",
                "WWW-Authenticate: [REDACTED]",
                "X-Access-Token: [REDACTED]",
                "x-csrf-token: [REDACTED]",
                "X-Fixture: one",
                "X-Fixture: two",
                "X-Folded:",
                "X-Long: " + "x" * 160,
                r"X-Unsafe: \x1b[31m",
            ]
            positions = [stdout.index("  " + shown) for shown in order]
            self.assertEqual(positions, sorted(positions))
            # Redaction and escaping happen before anything is emitted.
            self.assertNotIn("fixture-secret", stdout + stderr)
            for unsafe in ("\x1b", "\x07", "\t", "\r"):
                self.assertNotIn(unsafe, stdout)
            # Headers precede the default bounded structure report.
            self.assertLess(
                stdout.index("RESPONSE HEADERS"), stdout.index("Root: object")
            )

            code, stdout, stderr = run_cli("--url", url + "/headers")
            self.assertEqual(code, 0, stderr)
            self.assertNotIn("RESPONSE HEADERS", stdout)
            self.assertNotIn("Set-Cookie", stdout)
            self.assertIn("Root: object", stdout)

            code, stdout, stderr = run_cli(
                "--url", url + "/headers", "--show-headers", "--show-body"
            )
            self.assertEqual(code, 0, stderr)
            self.assertIn('"value": "fixture-body-value"', stdout)
            self.assertLess(
                stdout.index("RESPONSE HEADERS"),
                stdout.index('"value": "fixture-body-value"'),
            )

    def test_show_headers_report_only_the_final_response(self):
        early = b"HTTP/1.1 103 Early Hints\r\nLink: </fixture>\r\n\r\n"
        payload = b'{"value":"fixture-body-value"}'
        final = (
            b"HTTP/1.1 200 OK\r\nX-Final: fixture-final\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
        )
        with loopback_server() as (server, url):
            server.raw_responses["/interim"] = early + final
            code, stdout, stderr = run_cli("--url", url + "/interim", "--show-headers")
            self.assertEqual(code, 0, stderr)
            self.assertIn("X-Final: fixture-final", stdout)
            self.assertNotIn("Link:", stdout)

    def test_show_headers_on_http_error_and_redirect(self):
        with loopback_server() as (server, url), loopback_server() as (other, redirect):
            server.redirect_to = redirect + "/?token=fixture-redirect"
            code, stdout, stderr = run_cli("--url", url + "/missing", "--show-headers")
            self.assertEqual(code, 1)
            self.assertIn("RESPONSE HEADERS | 404 Not Found", stdout)
            self.assertIn("Content-Type: application/problem+json", stdout)
            self.assertIn("Request returned HTTP 404", stderr)
            code, stdout, stderr = run_cli("--url", url + "/redirect", "--show-headers")
            self.assertEqual(code, 1)
            self.assertIn("RESPONSE HEADERS | 302 Found", stdout)
            self.assertIn("Location: [REDACTED]", stdout)
            self.assertIn("Redirects are not followed", stderr)
            self.assertNotIn("fixture-redirect", stdout + stderr)
            self.assertEqual(other.requests, [])
            server.raw_responses["/declared-oversize"] = (
                b"HTTP/1.1 200 OK\r\nX-Fixture: fixture-value\r\n"
                b"Content-Length: 1048577\r\n\r\n"
            )
            code, stdout, stderr = run_cli(
                "--url", url + "/declared-oversize", "--show-headers"
            )
            # Body-read failures suppress the header block like body output.
            self.assertEqual((code, stdout), (1, ""))
            self.assertIn("Response body exceeds the 1 MiB limit.", stderr)

    def test_show_headers_redacts_uri_valued_headers(self):
        payload = b'{"value":"fixture-body-value"}'
        wire = (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Location: https://fixture.example/d?token=fixture-secret"
            b"&sig=fixture-signature\r\n"
            b"Content-Location: https://admin:fixture-password@fixture.example\r\n"
            b'Link: </next?page=2&sig=fixture-signature>; rel="next"\r\n'
            b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
        )
        with loopback_server() as (server, url):
            server.raw_responses["/uris"] = wire
            code, stdout, stderr = run_cli("--url", url + "/uris", "--show-headers")
            self.assertEqual(code, 0, stderr)
            for shown in (
                "Location: [REDACTED]",
                "Content-Location: [REDACTED]",
                "Link: [REDACTED]",
            ):
                self.assertIn(shown, stdout)
            for secret in (
                "fixture-secret",
                "fixture-signature",
                "fixture-password",
                "admin:",
                "https://fixture.example",
            ):
                self.assertNotIn(secret, stdout + stderr)

    def test_headers_only_displays_headers_without_body_output(self):
        payload = b'{"value":"fixture-body-value"}'
        wire = (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Set-Cookie: session=fixture-secret\r\n"
            b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
        )
        with loopback_server() as (server, url):
            server.raw_responses["/headers-only"] = wire
            code, stdout, stderr = run_cli(
                "--url", url + "/headers-only", "--headers-only"
            )
            self.assertEqual(code, 0, stderr)
            self.assertIn("RESPONSE HEADERS | 200 OK", stdout)
            self.assertIn("Set-Cookie: [REDACTED]", stdout)
            self.assertIn("Content-Type: application/json", stdout)
            self.assertIn("GET | 200 OK | application/json", stderr)
            # The body is still ingested in full: presentation only.
            self.assertIn(f"{len(payload)} B decoded", stderr)
            self.assertNotIn("Root:", stdout)
            self.assertNotIn("Selected path:", stdout)
            self.assertNotIn("fixture-body-value", stdout)
            self.assertNotIn("fixture-secret", stdout + stderr)
            # The request stays a GET; --headers-only never switches to HEAD.
            self.assertEqual(server.requests[0][0], "GET")

    def test_headers_only_preserves_response_size_enforcement(self):
        with loopback_server() as (server, url):
            server.raw_responses["/declared-oversize"] = (
                b"HTTP/1.1 200 OK\r\nX-Fixture: fixture-value\r\n"
                b"Content-Length: 1048577\r\n\r\n"
            )
            code, stdout, stderr = run_cli(
                "--url", url + "/declared-oversize", "--headers-only"
            )
            # Header-only output never bypasses body ingestion limits.
            self.assertEqual((code, stdout), (1, ""))
            self.assertIn("Response body exceeds the 1 MiB limit.", stderr)

    def test_headers_only_still_validates_json(self):
        prefix = (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Connection: close\r\n"
        )
        valid = b'{"value":"fixture-body-value"}'
        malformed = b'{"value":'
        deep = b"[" * 600 + b"0" + b"]" * 600
        with loopback_server() as (server, url):
            for label, body, status in (
                ("valid", valid, 0),
                ("malformed", malformed, 1),
                ("deep", deep, 1),
            ):
                with self.subTest(label=label):
                    server.raw_responses[f"/{label}"] = (
                        prefix
                        + b"Content-Length: "
                        + str(len(body)).encode()
                        + b"\r\n\r\n"
                        + body
                    )
                    # Ordinary inspection defines the exit contract.
                    plain_code, _, _ = run_cli("--url", url + f"/{label}")
                    self.assertEqual(plain_code, status)
                    code, stdout, stderr = run_cli(
                        "--url", url + f"/{label}", "--headers-only"
                    )
                    # Header-only output matches that contract and suppresses
                    # every form of body display.
                    self.assertEqual(code, status, stderr)
                    self.assertIn("RESPONSE HEADERS | 200 OK", stdout)
                    self.assertNotIn("Root:", stdout)
                    self.assertNotIn("Selected path:", stdout)
                    self.assertNotIn("fixture-body-value", stdout)
                    if status:
                        self.assertIn(
                            "Response contained invalid or unsupported JSON.", stderr
                        )
            # Non-JSON and empty responses keep their ordinary handling.
            for path in ("/text-controls", "/empty"):
                with self.subTest(path=path):
                    code, stdout, stderr = run_cli(
                        "--url", url + path, "--headers-only"
                    )
                    self.assertEqual(code, 0, stderr)
                    self.assertIn("RESPONSE HEADERS | 200 OK", stdout)
                    self.assertNotIn("Root:", stdout)

    def test_url_json_path_selection_depth_and_errors(self):
        payload = json.dumps(
            {"moves": [{"name": f"fixture-move-{i}"} for i in range(25)]}
        ).encode("ascii")
        wire = (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Connection: close\r\nContent-Length: "
            + str(len(payload)).encode()
            + b"\r\n\r\n"
        )
        with loopback_server() as (server, url):
            server.raw_responses["/many"] = wire + payload
            for options, status, markers in (
                (
                    ("--json-path", ""),
                    0,
                    ('Selected path: ""', "Root: object (1 fields)"),
                ),
                (
                    ("--json-path", "/moves"),
                    0,
                    ('Selected path: "/moves"', "Root: array (25 items)"),
                ),
                (
                    ("--json-path", "/moves/24"),
                    0,
                    ('Selected path: "/moves/24"', "Root: object (1 fields)"),
                ),
                (
                    ("--json-path", "/moves", "--depth", "0"),
                    0,
                    (
                        "Root: array (25 items)",
                        "... (depth limit; 25 children not shown)",
                    ),
                ),
                (
                    ("--json-path", "/moves/25"),
                    1,
                    ("JSON Pointer does not resolve in this document.",),
                ),
                (
                    ("--json-path", "/missing"),
                    1,
                    ("JSON Pointer does not resolve in this document.",),
                ),
            ):
                with self.subTest(options=options):
                    code, stdout, stderr = run_cli("--url", url + "/many", *options)
                    self.assertEqual(code, status, stderr)
                    target = stderr if status else stdout
                    if status:
                        self.assertEqual(stdout, "")
                    for marker in markers:
                        self.assertIn(marker, target)
                    self.assertNotIn("fixture-move", stdout + stderr)
            # --show-body renders the selected value, not the whole document.
            code, stdout, stderr = run_cli(
                "--url", url + "/many", "--json-path", "/moves/0/name", "--show-body"
            )
            self.assertEqual(code, 0, stderr)
            self.assertEqual(stdout, '"fixture-move-0"\n')
            # Navigation of non-JSON and empty bodies is rejected, not a success.
            code, stdout, stderr = run_cli(
                "--url", url + "/text-controls", "--json-path", ""
            )
            self.assertEqual((code, stdout), (1, ""))
            self.assertIn("JSON navigation requires a JSON response.", stderr)
            code, stdout, stderr = run_cli(
                "--url", url + "/many", "--method", "HEAD", "--json-path", ""
            )
            self.assertEqual((code, stdout), (1, ""))
            self.assertIn("JSON navigation requires a JSON response.", stderr)

    def test_compact_array_rendering_and_max_items_boundaries(self):
        def response(payload):
            return (
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Connection: close\r\nContent-Length: "
                + str(len(payload)).encode()
                + b"\r\n\r\n"
                + payload
            )

        matrix = json.dumps({"matrix": [list(range(12)), list(range(12, 24))]}).encode(
            "ascii"
        )
        with loopback_server() as (server, url):
            server.raw_responses.update(
                {
                    "/ten": response(json.dumps(list(range(10))).encode("ascii")),
                    "/eleven": response(json.dumps(list(range(11))).encode("ascii")),
                    "/matrix": response(matrix),
                }
            )
            cases = (
                ("/ten", (), ('"/9": number',), ("item limit",)),
                (
                    "/eleven",
                    (),
                    ('"/9": number', "... (item limit; 1 items not shown)"),
                    ('"/10":',),
                ),
                (
                    "/eleven",
                    ("--max-items", "1"),
                    ('"/0": number', "... (item limit; 10 items not shown)"),
                    ('"/1":',),
                ),
                ("/eleven", ("--max-items", "11"), ('"/10": number',), ("item limit",)),
                (
                    "/matrix",
                    ("--depth", "3"),
                    ('"/matrix/0/9": number', "... (item limit; 2 items not shown)"),
                    ('"/matrix/0/10":',),
                ),
            )
            for path, options, shown, hidden in cases:
                with self.subTest(path=path, options=options):
                    code, stdout, stderr = run_cli("--url", url + path, *options)
                    self.assertEqual(code, 0, stderr)
                    for marker in shown:
                        self.assertIn(marker, stdout)
                    for marker in hidden:
                        self.assertNotIn(marker, stdout)
            # Each nested array is capped independently.
            code, stdout, stderr = run_cli("--url", url + "/matrix", "--depth", "3")
            self.assertEqual(code, 0, stderr)
            self.assertEqual(stdout.count("item limit; 2 items not shown"), 2)

    def test_json_path_suppresses_raw_body_fallback_on_invalid_json(self):
        # Malformed JSON whose unselected "private" member must not leak.
        malformed = b'{"public": "fixture-public", "private": "fixture-secret"'
        # Over-deep JSON is also a JSON-validation failure after parsing.
        deep = b"[" * 600 + b'"fixture-secret"' + b"]" * 600
        with loopback_server() as (server, url):
            for label, body in (("invalid", malformed), ("deep", deep)):
                wire = (
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Connection: close\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\n\r\n"
                    + body
                )
                server.raw_responses[f"/{label}"] = wire
                for pointer in ("/public", ""):
                    with self.subTest(label=label, pointer=pointer):
                        code, stdout, stderr = run_cli(
                            "--url",
                            url + f"/{label}",
                            "--json-path",
                            pointer,
                            "--show-body",
                        )
                        self.assertEqual((code, stdout), (1, ""), stderr)
                        self.assertIn(
                            "Response contained invalid or unsupported JSON.", stderr
                        )
                        self.assertNotIn("fixture-secret", stdout + stderr)
                        self.assertNotIn("fixture-public", stdout + stderr)
            # Without a pointer, --show-body keeps its established fallback.
            code, stdout, stderr = run_cli("--url", url + "/invalid", "--show-body")
            self.assertEqual(code, 1)
            self.assertIn("fixture-public", stdout)
            self.assertIn("fixture-secret", stdout)
            self.assertIn("Response contained invalid or unsupported JSON.", stderr)

    def test_max_response_size_prefix_aliases_resolve_to_the_size_limit(self):
        # --max-items made --ma, --max and --max- ambiguous; the hidden
        # aliases restore their established --max-response-size meaning.
        oversized = (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Connection: close\r\nContent-Length: 1048577\r\n\r\n"
        )
        with loopback_server() as (server, url):
            server.raw_responses["/"] = oversized
            for alias in ("--ma", "--max", "--max-"):
                with self.subTest(alias=alias):
                    code, stdout, stderr = run_cli("--url", url, alias, "1")
                    self.assertEqual((code, stdout), (1, ""), stderr)
                    self.assertIn("Response body exceeds the 1 MiB limit.", stderr)
            # Canonical --max-items keeps its own meaning on the same wire.
            code, stdout, stderr = run_cli("--url", url, "--max-items", "10")
            self.assertEqual(code, 1, stderr)
            self.assertIn("Response body exceeds the 1 MiB limit.", stderr)

    def test_legacy_show_body_abbreviations_resolve_to_show_body(self):
        payload = b'{"value":"fixture-body-value"}'
        wire = (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
        )
        with loopback_server() as (server, url):
            server.raw_responses["/legacy"] = wire
            for spelling in ("--sh", "--sho", "--show", "--show-"):
                with self.subTest(spelling=spelling):
                    code, stdout, stderr = run_cli("--url", url + "/legacy", spelling)
                    self.assertEqual(code, 0, stderr)
                    self.assertIn('"value": "fixture-body-value"', stdout)
                    self.assertNotIn("RESPONSE HEADERS", stdout)
            for args in (
                ("--sh", "--sho"),
                ("--show", "--show-body"),
                ("--show-", "--show"),
            ):
                with self.subTest(args=args):
                    code, stdout, stderr = run_cli("--url", url + "/legacy", *args)
                    self.assertEqual((code, stdout), (2, ""))
            code, stdout, stderr = run_cli("--url", url + "/legacy", "--show-headers")
            self.assertEqual(code, 0, stderr)
            self.assertIn("RESPONSE HEADERS", stdout)
            self.assertNotIn('"value": "fixture-body-value"', stdout)

    def test_show_headers_escapes_characters_the_stream_cannot_encode(self):
        wire = (
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
            b"X-Locale: caf\xc3\xa9\r\n"
            b"Content-Length: 0\r\n\r\n"
        )
        with loopback_server() as (server, url):
            server.raw_responses["/locale"] = wire
            buffer = BytesIO()
            stream = TextIOWrapper(buffer, encoding="ascii", errors="strict")
            stderr = StringIO()
            with redirect_stdout(stream), redirect_stderr(stderr):
                code = apiweave.main(("--url", url + "/locale", "--show-headers"))
            self.assertEqual(code, 0, stderr.getvalue())
            stream.flush()
            text = buffer.getvalue().decode("ascii")
            self.assertIn(r"X-Locale: caf\xc3\xa9", text)
            self.assertNotIn("transport failed", stderr.getvalue())

    def test_header_renderer_escapes_control_characters_exactly(self):
        metadata = apiweave.ResponseMetadata(
            source="HTTP", method="GET", status=200, reason="OK"
        )
        output = StringIO()
        with redirect_stdout(output):
            apiweave.show_url_headers(
                [("X-Folded", "first\r\n\tsecond"), ("X-Unsafe", "\x1b[31m\x07")],
                metadata,
            )
        lines = output.getvalue().split("\n")
        self.assertIn("RESPONSE HEADERS | 200 OK", lines[0])
        # Exact control-character escaping at the rendering boundary.
        self.assertIn(r"  X-Folded: first\r\n\tsecond", lines)
        self.assertIn(r"  X-Unsafe: \x1b[31m\x07", lines)
        for line in lines:
            for unsafe in ("\r", "\x1b", "\x07", "\t"):
                self.assertNotIn(unsafe, line)

    def test_invalid_length_and_truncated_chunked_bodies(self):
        prefix = b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
        with loopback_server() as (server, url):
            for wire, error in (
                (b"Content-Length: -2\r\n\r\n{}", "invalid Content-Length"),
                (
                    b"Content-Length: 2\r\nContent-Length: 3\r\n\r\n{}",
                    "invalid Content-Length",
                ),
                (
                    b"Transfer-Encoding: chunked\r\n\r\n3\r\n{}",
                    "incomplete or malformed",
                ),
                (
                    b"Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n",
                    "incomplete or malformed",
                ),
            ):
                with self.subTest(wire=wire):
                    server.raw_responses["/"] = prefix + wire
                    code, stdout, stderr = run_cli(
                        "--url", url, "--max-response-size", "4"
                    )
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertIn(error, stderr)
                    self.assertIn("body size unavailable", stderr)

    def test_timeout_and_independent_chunk_metadata_limit(self):
        with loopback_server() as (_, url):
            options = ("--timeout", "0.5", "--max-response-size", "16")
            for path, error in (
                ("/trailers", "Response chunk metadata exceeds the 64 KiB limit"),
                ("/short", "Response body was incomplete"),
                ("/broken-json", "Response contained invalid or unsupported JSON"),
                ("/late", "HTTP request timed out"),
            ):
                with self.subTest(path=path):
                    code, stdout, stderr = run_cli("--url", url + path, *options)
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertIn("200 OK", stderr)
                    self.assertIn(error, stderr)

    def test_response_display_limits_are_independent(self):
        prefix = b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: "
        large_json = b'{"value":"' + b"x" * (1024 * 1024) + b'"}'
        array = b"[" + b"0," * 20000 + b"0]"
        too_deep = b"[" * 513 + b"null" + b"]" * 513
        large_raw = b"x" * (64 * 1024 + 1)
        json_type = b"application/json"
        show = ("--show-body",)
        invalid_json = "invalid or unsupported JSON"
        raw_limit = "Raw body display exceeds the 64 KiB limit."
        with loopback_server() as (server, url):
            for body, media_type, options, output, error in (
                (large_json, json_type, (), "Root: object", None),
                (
                    large_json,
                    json_type,
                    show,
                    "",
                    "Formatted JSON exceeds the 512 KiB limit.",
                ),
                (array, json_type, (), "item limit; 19991 items not shown", None),
                (too_deep, json_type, (), "", invalid_json),
                (large_raw, json_type, show, "", invalid_json),
                (large_raw, b"text/plain", show, "", raw_limit),
                (large_raw, b"application/octet-stream", show, "", raw_limit),
            ):
                with self.subTest(
                    size=len(body), media_type=media_type, options=options
                ):
                    server.raw_responses["/"] = prefix + media_type + b"\r\n\r\n" + body
                    code, stdout, stderr = run_cli(
                        "--url", url, "--max-response-size", "4", *options
                    )
                    self.assertIn(f"{len(body)} B decoded", stderr)
                    if error:
                        self.assertEqual((code, stdout), (1, ""))
                        self.assertIn(error, stderr)
                    else:
                        self.assertEqual(code, 0, stderr)
                        self.assertIn(output, stdout)
                        self.assertLessEqual(len(stdout.encode("utf-8")), 256 * 1024)

    def test_terminal_safe_structure_and_body(self):
        with loopback_server() as (_, url), patch.dict(os.environ, {"NO_COLOR": "1"}):
            for path, args, shown in (
                ("/json-controls", (), r"\u001b[31m\u202e"),
                ("/json-controls", ("--show-body",), r"\u001b[31m\u202e"),
                ("/text-controls", (), ""),
                (
                    "/text-controls",
                    ("--show-body",),
                    r"\u001b[31m\u007f\nfixture-body-value",
                ),
                ("/binary", ("--show-body",), r"\x00\xff"),
                ("/unsafe-type", (), ""),
            ):
                with self.subTest(path=path, args=args):
                    code, stdout, stderr = run_cli("--url", url + path, *args)
                    self.assertEqual(code, 0)
                    if shown:
                        self.assertIn(shown, stdout)
                    else:
                        self.assertEqual(stdout, "")
                    for unsafe in ("\x1b", "\x7f", "\u202e", "fixture-reason"):
                        self.assertNotIn(unsafe, stdout + stderr)

    def test_invalid_inputs_fail_before_connection(self):
        http = ("--url", "http://127.0.0.1/path?token=fixture-secret")
        https = ("--url", "https://127.0.0.1/")
        post = http + ("--method", "POST")
        with (
            TemporaryDirectory() as directory,
            patch("apiweave.HTTPConnection") as cleartext,
            patch("apiweave.HTTPSConnection") as tls,
            patch("apiweave.run_pokeapi") as pokeapi,
            patch.dict(os.environ, {"FIXTURE_TOKEN": "fixture-secret\r\n"}, clear=True),
        ):
            file = Path(directory) / "body.json"
            file.write_bytes(b'"\xff"')
            cases = (
                ("--method", "GET"),
                http + ("--openapi", "missing.json"),
                http + ("--url", http[1]),
                http + ("--save-response", "missing.json"),
                ("--url", "ftp://localhost/path"),
                ("--url", "http://fixture-secret@localhost"),
                ("--url", "http://localhost:65536"),
                ("--url", "http://localhost:"),
                ("--url", "http://[::1]x/"),
                ("--url", "http://999.0.0.1"),
                ("--url", "http://local\t host"),
                ("--url", "http://localhost/#fixture-secret"),
                ("--url", "http://localhost/%0d/"),
                ("--url", "http://localhost/%zz/"),
                http + ("--param", "=fixture-secret"),
                http + ("--timeout", "nan"),
                http + ("--timeout", "61"),
                http + ("--max-response-size",),
                http + ("--max-response-size", "fixture-secret"),
                http + ("--max-response-size", "1.5"),
                http + ("--max-response-size", "0"),
                http + ("--max-response-size", "-1"),
                http + ("--max-response-size", "17"),
                http + ("--max-response-size", "1", "--max-response-size=4"),
                ("--max-response-size", "4"),
                ("--request", "postman-echo", "--max-response-size", "4"),
                ("--read-json", "missing.json", "--max-response-size", "4"),
                http + ("--header", "Authorization: fixture-secret"),
                http + ("--header-env", "X-Lab=FIXTURE_TOKEN"),
                http + ("--header", "Host: fixture-secret"),
                http + ("--header", "Content-Length: 1"),
                http + ("--header", "Connection: keep-alive"),
                http + ("--header", "Accept-Encoding: gzip"),
                post + ("--header", "Content-Encoding: gzip", "--json", "{}"),
                http + ("--header", "X-Lab: one", "--header", "x-lab: fixture-secret"),
                http + ("--header", "X-Lab: fixture-secret\r\n"),
                http + ("--ca-bundle", "fixture-secret"),
                https + ("--header-env", "Authorization=FIXTURE_TOKEN"),
                https + ("--header-env", "Authorization=MISSING_TOKEN"),
                https + ("--header-env", "Authorization=fixture-secret"),
                http + ("--json", "{}"),
                post + ("--header", "Content-Type: fixture-secret", "--json", "{}"),
                post + ("--json", "{}", "--json-file", str(file)),
                post + ("--json-file", str(file)),
                post + ("--json", '{"a":1,"a":"fixture-secret"}'),
                post + ("--json", "1e9999"),
                post + ("--json", "NaN"),
                post + ("--json", "[" * 514 + "null" + "]" * 514),
                ("--show-headers",),
                http + ("--show-headers", "--show-headers"),
                ("--request", "postman-echo", "--show-headers"),
                ("--headers-only",),
                http + ("--headers-only", "--show-body"),
                http + ("--headers-only", "--show-headers"),
                http + ("--headers-only", "--json-path", ""),
                http + ("--headers-only", "--depth", "1"),
                http + ("--headers-only", "--max-items", "5"),
                http + ("--headers-only", "--headers-only"),
                http + ("--json-path", "no-slash"),
                http + ("--json-path", "", "--json-path", "/x"),
                http + ("--depth", "11"),
                http + ("--depth", "1", "--depth", "2"),
                http + ("--max-items", "0"),
                http + ("--max-items", "1001"),
                http + ("--max-items", "5", "--max-items", "6"),
                ("--max-items", "5"),
                ("--json-path", ""),
                ("--depth", "1"),
                ("--request", "postman-echo", "--max-items", "5"),
                http + ("--show-body", "--depth", "0"),
                http + ("--show-body", "--depth", "2"),
                http + ("--sh", "--depth", "1"),
                http + ("--show-body", "--max-items", "10"),
                http + ("--show-body", "--max-items", "1000"),
                http + ("--max", "1", "--max-response-size", "4"),
                http + ("--ma", "1", "--max", "4"),
            )
            for args in cases:
                with self.subTest(option=args[-2] if len(args) > 1 else args[0]):
                    code, stdout, stderr = run_cli(*args)
                    self.assertEqual((code, stdout), (2, ""), stderr)
                    self.assertNotIn("fixture-secret", stderr)
            cleartext.assert_not_called()
            tls.assert_not_called()
            pokeapi.assert_not_called()

    @unittest.skipUnless(shutil.which("openssl"), "OpenSSL CLI is unavailable")
    def test_https_ca_and_explicit_authentication(self):
        with TemporaryDirectory() as directory:
            cert_dir = Path(directory)
            (cert_dir / "extensions").write_text(
                "subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n",
                encoding="ascii",
            )
            for command in (
                (
                    "req",
                    "-new",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-days",
                    "1",
                    "-subj",
                    "/CN=APIWeave Test CA",
                    "-keyout",
                    "ca.key",
                    "-out",
                    "ca.pem",
                    "-addext",
                    "basicConstraints=critical,CA:TRUE",
                    "-addext",
                    "keyUsage=critical,keyCertSign,cRLSign",
                ),
                (
                    "req",
                    "-new",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-subj",
                    "/CN=loopback",
                    "-keyout",
                    "server.key",
                    "-out",
                    "server.csr",
                ),
                (
                    "x509",
                    "-req",
                    "-in",
                    "server.csr",
                    "-CA",
                    "ca.pem",
                    "-CAkey",
                    "ca.key",
                    "-set_serial",
                    "1",
                    "-days",
                    "1",
                    "-extfile",
                    "extensions",
                    "-out",
                    "server.pem",
                ),
            ):
                subprocess.run(
                    ("openssl", *command),
                    cwd=cert_dir,
                    capture_output=True,
                    timeout=15,
                    check=True,
                )
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert_dir / "server.pem", cert_dir / "server.key")
            (cert_dir / ".netrc").write_text(
                "machine 127.0.0.1 login synthetic password fixture-ambient\n",
                encoding="ascii",
            )
            with (
                loopback_server(tls_context=context) as (server, url),
                loopback_server() as (
                    proxy,
                    proxy_url,
                ),
                patch.dict(
                    os.environ,
                    {
                        "HOME": directory,
                        "NETRC": str(cert_dir / ".netrc"),
                        "HTTPS_PROXY": proxy_url,
                        "HTTP_PROXY": proxy_url,
                        "FIXTURE_AUTH": "Bearer fixture-auth",
                    },
                    clear=True,
                ),
            ):
                code, stdout, stderr = run_cli(
                    "--url", url, "--header-env", "Authorization=FIXTURE_AUTH"
                )
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn("TLS certificate or hostname verification failed", stderr)
                self.assertEqual(server.requests, [])
                ca = ("--ca-bundle", str(cert_dir / "ca.pem"))
                code, stdout, stderr = run_cli(
                    "--url", url.replace("127.0.0.1", "localhost"), *ca
                )
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn("TLS certificate or hostname verification failed", stderr)
                self.assertEqual(server.requests, [])
                self.assertEqual(run_cli("--url", url, *ca)[0], 0)
                self.assertNotIn("Authorization", server.requests[0][2])
                auth = ("--header-env", "Authorization=FIXTURE_AUTH")
                code, stdout, stderr = run_cli(
                    "--url", url, *ca, *auth, "--max-response-size", "4"
                )
                self.assertEqual(code, 0, stderr)
                self.assertEqual(
                    server.requests[1][2]["Authorization"], "Bearer fixture-auth"
                )
                self.assertEqual(proxy.requests, [])
                self.assertNotIn("fixture-auth", stdout + stderr)


if __name__ == "__main__":
    unittest.main()
