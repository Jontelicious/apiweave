import errno
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout, suppress
from http.client import IncompleteRead, RemoteDisconnected
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO, StringIO, TextIOWrapper, UnsupportedOperation
from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qsl, urlsplit

import apiweave
import request_profiles
import response_snapshot


class FixtureHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def respond(self):
        target = urlsplit(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.requests.append((self.command, target, self.headers, body))
        raw_response = self.server.raw_responses.get(
            self.path, self.server.raw_responses.get(target.path)
        )
        if raw_response is not None:
            self.close_connection = True
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(raw_response)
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
        elif target.path == "/short-404":
            status, content_type, payload = 404, "application/problem+json", b"{"
            headers["Content-Length"] = "4"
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


@contextmanager
def silent_listener():
    """Loopback connections a peer accepts and closes without response bytes.

    Deterministic R3-03 fixture: no response bytes are ever sent, so the
    client observes a clean peer close before any status line.
    """
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def accept_and_close():
        try:
            while True:
                connection, _ = listener.accept()
                connection.close()
        except OSError:
            # The listener socket closed at context exit: stop serving.
            return

    thread = Thread(target=accept_and_close, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        listener.close()
        thread.join(timeout=5)


def run_cli(*args):
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            status = apiweave.main(args)
        except SystemExit as error:
            status = error.code
    return status, stdout.getvalue(), stderr.getvalue()


class BrokenStream:
    """A terminal stream whose every write fails immediately."""

    def isatty(self):
        return False

    def write(self, _data):
        raise OSError(errno.EPIPE, "Broken pipe")

    def flush(self):
        raise OSError(errno.EPIPE, "Broken pipe")


class LimitedStream:
    """A stream whose writes start failing after a fixed number of writes."""

    def __init__(self, fail_after):
        self.writes = 0
        self.fail_after = fail_after

    def isatty(self):
        return False

    def write(self, data):
        self.writes += 1
        if self.writes > self.fail_after:
            raise OSError(errno.EPIPE, "Broken pipe")
        return len(data)


def open_fd_count():
    return len(os.listdir("/proc/self/fd"))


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
                    "Root: array (1 item)",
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
                    ('Selected path: ""', "Root: object (1 field)"),
                ),
                (
                    ("--json-path", "/moves"),
                    0,
                    ('Selected path: "/moves"', "Root: array (25 items)"),
                ),
                (
                    ("--json-path", "/moves/24"),
                    0,
                    ('Selected path: "/moves/24"', "Root: object (1 field)"),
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
                    ('"/9": number', "... (item limit; 1 item not shown)"),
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

    def test_save_response_round_trip_and_comparison(self):
        def wire(path, payload, content_type=b"application/json"):
            return (
                b"HTTP/1.1 200 OK\r\nContent-Type: " + content_type + b"\r\n"
                b"Connection: close\r\nX-Fixture: fixture-header-secret\r\n"
                b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
            )

        before = b'{"value":"fixture-body-value"}'
        after = json.dumps({"moves": [{"name": "fixture-move"}]}).encode("ascii")
        with (
            loopback_server() as (server, url),
            TemporaryDirectory() as directory,
        ):
            server.raw_responses["/before"] = wire("/before", before)
            server.raw_responses["/after"] = wire("/after", after)
            target = Path(directory)
            snapshots = []
            for name, path, payload in (
                ("before.json", "/before", before),
                ("after.json", "/after", after),
            ):
                saved = target / name
                with patch("apiweave.time.perf_counter", side_effect=(1.0, 1.25)):
                    code, stdout, stderr = run_cli(
                        "--url",
                        url + path,
                        "--param",
                        "token=fixture-query-secret",
                        "--save-response",
                        str(saved),
                    )
                self.assertEqual(code, 0, stderr)
                # Ordinary output is unchanged; the warning precedes the request.
                self.assertIn("Root: object (1 field)", stdout)
                self.assertIn("Snapshot mode:", stderr)
                self.assertIn("may contain sensitive information", stderr)
                self.assertLess(
                    stderr.index("Snapshot mode:"), stderr.index("[REQUEST]")
                )
                self.assertIn(f"Saved response snapshot to {str(saved)!a}", stderr)
                self.assertEqual(S_IMODE(saved.stat().st_mode), 0o600)
                snapshot = response_snapshot.load_snapshot(saved)
                self.assertEqual(
                    snapshot,
                    {
                        "schema": "apiweave-response-v1",
                        "apiweave_version": apiweave.VERSION,
                        "operation": "url-get",
                        "metadata": {
                            "source": "HTTP",
                            "method": "GET",
                            "status": 200,
                            "reason": "OK",
                            "media_type": "application/json",
                            "duration_ms": 250.0,
                            "decoded_bytes": len(payload),
                        },
                        "response": json.loads(payload),
                    },
                )
                # Only the response JSON is stored: no target, query, header or
                # environment name becomes snapshot metadata.
                stored = saved.read_bytes()
                for private in (
                    b"127.0.0.1",
                    b"/before",
                    b"/after",
                    b"fixture-query-secret",
                    b"fixture-header-secret",
                    b"X-Fixture",
                ):
                    self.assertNotIn(private, stored)
                snapshots.append(saved)
                # Only the snapshot is published: no temporary files remain.
                self.assertEqual(
                    sorted(p.name for p in target.iterdir()),
                    sorted(s.name for s in snapshots),
                )
            code, stdout, stderr = run_cli(
                "--read-response", str(snapshots[0]), "--json-path", "/value"
            )
            self.assertEqual(code, 0, stderr)
            self.assertIn('operation: "url-get"', stdout)
            self.assertIn("Root: string", stdout)
            code, stdout, stderr = run_cli(
                "--compare-responses", *(str(p) for p in snapshots)
            )
            self.assertEqual(code, 0, stderr)
            self.assertIn("OFFLINE RESPONSE COMPARISON", stdout)
            self.assertIn(
                "Warning: url-get snapshots do not record request targets.", stdout
            )
            self.assertIn(
                "Confirm that both responses came from the intended target.", stdout
            )
            self.assertIn('Removed "/value" (string)', stdout)
            self.assertIn('Added "/moves" (array)', stdout)

    def test_save_response_supports_each_json_root_type(self):
        with loopback_server() as (server, url), TemporaryDirectory() as directory:
            for label, payload, content_type in (
                ("null", b"null", b"application/json"),
                ("array", b"[1,null]", b"application/json"),
                ("number", b"1.5", b"application/vnd.fixture+json"),
                ("string", b'"fixture"', b"application/json"),
                ("true", b"true", b"application/json"),
                ("false", b"false", b"application/json"),
            ):
                with self.subTest(label=label):
                    server.raw_responses[f"/{label}"] = (
                        b"HTTP/1.1 200 OK\r\nContent-Type: "
                        + content_type
                        + b"\r\nConnection: close\r\nContent-Length: "
                        + str(len(payload)).encode()
                        + b"\r\n\r\n"
                        + payload
                    )
                    saved = Path(directory) / f"{label}.json"
                    # --show-body is a compatible rendering option.
                    code, stdout, stderr = run_cli(
                        "--url",
                        url + f"/{label}",
                        "--show-body",
                        "--save-response",
                        str(saved),
                    )
                    self.assertEqual(code, 0, stderr)
                    self.assertEqual(json.loads(stdout), json.loads(payload))
                    self.assertEqual(
                        response_snapshot.load_snapshot(saved)["response"],
                        json.loads(payload),
                    )

    def test_save_response_destination_preflight_precedes_the_request(self):
        with loopback_server() as (server, url), TemporaryDirectory() as directory:
            parent = Path(directory)
            existing = parent / "existing.json"
            existing.write_text("untouched", encoding="utf-8")
            for path, message in (
                (existing, "The destination already exists."),
                (
                    parent / "missing" / "snapshot.json",
                    "The parent directory must exist.",
                ),
            ):
                with self.subTest(path=path):
                    code, stdout, stderr = run_cli(
                        "--url", url, "--save-response", str(path)
                    )
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertIn(
                        f"Could not save response snapshot to {str(path)!a}: {message}",
                        stderr,
                    )
            self.assertEqual(server.requests, [])
            self.assertEqual(existing.read_text(encoding="utf-8"), "untouched")
            self.assertEqual(list(parent.iterdir()), [existing])

    def test_save_response_publication_admission_follows_the_request(self):
        with loopback_server() as (server, url), TemporaryDirectory() as directory:
            parent = Path(directory)
            saved = parent / "snapshot.json"
            parent.chmod(0o777)
            code, stdout, stderr = run_cli(
                "--url", url, "--save-response", str(saved), "--show-body"
            )
            self.assertEqual(code, 1, stderr)
            self.assertEqual(json.loads(stdout), {"value": "fixture-body-value"})
            self.assertIn("must be sticky", " ".join(stderr.split()))
            [(method, target, _, _)] = server.requests
            self.assertEqual((method, target.path), ("GET", "/"))
            self.assertEqual(list(parent.iterdir()), [])

    def test_save_response_rejects_ineligible_responses(self):
        # Exact decoded-body boundary of the 64 KiB snapshot limit.
        array_prefix = b"[" + b"0," * 32766
        within = array_prefix + b"0]"  # 65,535 bytes
        at_limit = array_prefix + b"10]"  # 65,536 bytes
        too_large = array_prefix + b"100]"  # 65,537 bytes
        self.assertEqual(
            (len(within), len(at_limit), len(too_large)), (65535, 65536, 65537)
        )
        deep = 0
        for _ in range(10):
            deep = [deep]
        unserializable = json.dumps([deep] * 2800).encode("ascii")
        self.assertLessEqual(len(unserializable), 64 * 1024)

        def response(status, content_type=b"application/json", body=b"", headers=b""):
            return (
                b"HTTP/1.1 "
                + status
                + b"\r\nContent-Type: "
                + content_type
                + b"\r\nConnection: close\r\n"
                + headers
                + b"Content-Length: "
                + str(len(body)).encode()
                + b"\r\n\r\n"
                + body
            )

        with loopback_server() as (server, url), TemporaryDirectory() as directory:
            target = Path(directory)
            cases = (
                (
                    "malformed",
                    response(b"200 OK", body=b"{"),
                    "invalid or unsupported JSON",
                ),
                (
                    "non-json",
                    response(b"200 OK", b"text/plain", b"fixture"),
                    "requires exactly one valid JSON Content-Type field",
                ),
                ("empty", response(b"200 OK"), "Only nonempty JSON responses"),
                (
                    "redirect",
                    response(b"302 Found", headers=b"Location: /elsewhere\r\n"),
                    "Request returned HTTP 302",
                ),
                (
                    "error",
                    response(b"500 Internal Server Error", body=b'{"error":1}'),
                    "Request returned HTTP 500",
                ),
                (
                    "partial",
                    response(b"206 Partial Content", body=b"{}"),
                    "Partial responses (HTTP 206)",
                ),
                (
                    "too-large",
                    response(b"200 OK", body=too_large),
                    "exceeds the 64 KiB snapshot limit",
                ),
                (
                    "unserializable",
                    response(b"200 OK", body=unserializable),
                    "Snapshot exceeds the 512 KiB limit",
                ),
            )
            for label, wire, message in cases:
                with self.subTest(label=label):
                    server.raw_responses[f"/{label}"] = wire
                    saved = target / f"{label}.json"
                    code, _, stderr = run_cli(
                        "--url", url + f"/{label}", "--save-response", str(saved)
                    )
                    self.assertEqual(code, 1, stderr)
                    self.assertIn(message, stderr)
                    self.assertFalse(saved.exists())
                    # A failed save leaves neither a snapshot nor temporary files.
            self.assertEqual(list(target.iterdir()), [])
            for label, body, size in (
                ("within", within, 65535),
                ("at-limit", at_limit, 65536),
                ("too-large", too_large, None),
            ):
                with self.subTest(label=label):
                    server.raw_responses[f"/{label}"] = response(b"200 OK", body=body)
                    saved = target / f"{label}.json"
                    code, _, stderr = run_cli(
                        "--url", url + f"/{label}", "--save-response", str(saved)
                    )
                    if size is None:
                        self.assertEqual(code, 1, stderr)
                        self.assertIn("exceeds the 64 KiB snapshot limit", stderr)
                        self.assertFalse(saved.exists())
                        continue
                    # Accepted bodies round-trip through the offline reader.
                    self.assertEqual(code, 0, stderr)
                    snapshot = response_snapshot.load_snapshot(saved)
                    self.assertEqual(snapshot["metadata"]["decoded_bytes"], size)
                    self.assertEqual(len(snapshot["response"]), 32767)
            self.assertEqual(
                sorted(p.name for p in target.iterdir()),
                ["at-limit.json", "within.json"],
            )

    def test_show_body_renders_without_a_usable_content_type(self):
        # A missing or invalid Content-Type is not an error: --show-body shows
        # the escaped byte representation, exactly as before --save-response.
        payload = b'{"value":"fixture-body-value"}'
        with loopback_server() as (server, url), TemporaryDirectory() as directory:
            for label, content_type in (
                ("missing", b""),
                ("invalid", b"Content-Type: not-a-media-type\r\n"),
            ):
                with self.subTest(label=label):
                    server.raw_responses[f"/{label}"] = (
                        b"HTTP/1.1 200 OK\r\n" + content_type + b"Connection: close\r\n"
                        b"Content-Length: "
                        + str(len(payload)).encode()
                        + b"\r\n\r\n"
                        + payload
                    )
                    for options, expected in (
                        ((), ""),
                        (("--show-body",), ascii(bytearray(payload)) + "\n"),
                    ):
                        code, stdout, stderr = run_cli(
                            "--url", url + f"/{label}", *options
                        )
                        self.assertEqual((code, stdout), (0, expected), stderr)
                        saved = Path(directory) / f"{label}-{len(options)}.json"
                        code, saved_stdout, stderr = run_cli(
                            "--url",
                            url + f"/{label}",
                            *options,
                            "--save-response",
                            str(saved),
                        )
                        # Ordinary stdout is kept; only the snapshot is refused.
                        self.assertEqual((code, saved_stdout), (1, expected), stderr)
                        self.assertIn(
                            "requires exactly one valid JSON Content-Type field", stderr
                        )
                        self.assertFalse(saved.exists())
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_snapshot_requires_one_unambiguous_json_content_type(self):
        payload = b'{"value":"fixture-body-value"}'

        def response(content_type):
            return (
                b"HTTP/1.1 200 OK\r\n" + content_type + b"Connection: close\r\n"
                b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
            )

        json_type = b"Content-Type: application/json\r\n"
        for label, content_type, media_type in (
            ("single", json_type, "application/json"),
            (
                "vendor",
                b"Content-Type: application/vnd.fixture+json\r\n",
                "application/vnd.fixture+json",
            ),
            (
                "parameters",
                b"Content-Type: Application/JSON; charset=utf-8\r\n",
                "application/json",
            ),
            ("conflicting", json_type + b"Content-Type: text/plain\r\n", None),
            ("reversed", b"Content-Type: text/plain\r\n" + json_type, None),
            ("identical", json_type * 2, None),
            ("combined", b"Content-Type: application/json, text/plain\r\n", None),
            (
                "combined-parameters",
                b"Content-Type: application/json; charset=utf-8, text/plain\r\n",
                None,
            ),
            (
                "quoted-profile",
                (
                    b"Content-Type: application/json; "
                    b'profile="http://example.test/a, http://example.test/b"\r\n'
                ),
                "application/json",
            ),
            (
                "quoted-charset",
                b'Content-Type: application/json;charset="utf-8,strict"\r\n',
                "application/json",
            ),
            (
                "parameter-without-value",
                b"Content-Type: application/json; charset\r\n",
                None,
            ),
            (
                "trailing-spaces",
                b"Content-Type: application/json   \r\n",
                "application/json",
            ),
            (
                "trailing-tabs",
                b"Content-Type: application/json\t\t\r\n",
                "application/json",
            ),
            (
                "tab-after-semicolon",
                b"Content-Type: application/json;\tcharset=utf-8\r\n",
                "application/json",
            ),
            (
                "space-before-separator",
                b"Content-Type: application/json ; charset=utf-8\r\n",
                "application/json",
            ),
            (
                "quoted-with-whitespace",
                (
                    b'Content-Type: application/json ;\tprofile="a, b" ;\t'
                    b'charset="utf-8,strict" \t\r\n'
                ),
                "application/json",
            ),
            (
                "malformed-with-whitespace",
                b"Content-Type: application/json ;\tcharset\r\n",
                None,
            ),
            (
                "combined-with-whitespace",
                b"Content-Type: application/json ;\tcharset=utf-8, text/plain\r\n",
                None,
            ),
            (
                "repeated-with-whitespace",
                b"Content-Type: application/json \r\nContent-Type: application/json\r\n",
                None,
            ),
            ("space-in-media-type", b"Content-Type: application /json\r\n", None),
            (
                "quoted-escapes",
                b'Content-Type: application/json; profile="a\\"b\\\\c, d"\r\n',
                "application/json",
            ),
            (
                "long-trailing-whitespace",
                b"Content-Type: application/json" + b" " * 4096 + b"\r\n",
                "application/json",
            ),
            (
                "long-whitespace-around-separator",
                b"Content-Type: application/json"
                + b" " * 2000
                + b";\t"
                + b" " * 2000
                + b"charset=utf-8\r\n",
                "application/json",
            ),
            (
                "long-tab-run-without-semicolon",
                b"Content-Type: application/json" + b"\t" * 4096 + b"end\r\n",
                None,
            ),
            (
                "long-whitespace-malformed-parameter",
                b"Content-Type: application/json" + b" \t" * 1000 + b"charset\r\n",
                None,
            ),
            ("invalid", b"Content-Type: not-a-media-type\r\n", None),
            ("missing", b"", None),
        ):
            with (
                self.subTest(label=label),
                loopback_server() as (server, url),
                TemporaryDirectory() as directory,
            ):
                server.raw_responses["/"] = response(content_type)
                ordinary = run_cli("--url", url)
                self.assertEqual(ordinary[0], 0, ordinary[2])
                saved = Path(directory) / "snapshot.json"
                code, stdout, stderr = run_cli(
                    "--url", url, "--save-response", str(saved)
                )
                if media_type is None:
                    self.assertEqual((code, stdout), (1, ordinary[1]), stderr)
                    self.assertIn(
                        "requires exactly one valid JSON Content-Type field", stderr
                    )
                    self.assertFalse(saved.exists())
                    self.assertEqual(list(Path(directory).iterdir()), [])
                else:
                    self.assertEqual(code, 0, stderr)
                    metadata = response_snapshot.load_snapshot(saved)["metadata"]
                    self.assertEqual(metadata["media_type"], media_type)
                    self.assertEqual(metadata["decoded_bytes"], len(payload))

    def test_save_response_publication_failures_keep_output_and_clean_up(self):
        with loopback_server() as (_, url), TemporaryDirectory() as directory:
            parent = Path(directory)
            original = apiweave.display_url_body

            def colliding_display(*args, **kwargs):
                # Another writer claims the destination after preflight.
                (parent / "snapshot.json").write_text("other", encoding="utf-8")
                return original(*args, **kwargs)

            # A read-only directory fails the real temporary-file creation.
            parent.chmod(0o500)
            try:
                code, stdout, stderr = run_cli(
                    "--url", url, "--save-response", str(parent / "snapshot.json")
                )
            finally:
                parent.chmod(0o700)
            self.assertEqual(code, 1)
            self.assertIn("Root: object (1 field)", stdout)
            self.assertIn("Could not save response snapshot", stderr)
            self.assertEqual(list(parent.iterdir()), [])

            # A failed link still removes the private temporary directory.
            with patch(
                "apiweave.os.link", side_effect=OSError(errno.ENOSPC, "No space")
            ):
                code, stdout, stderr = run_cli(
                    "--url", url, "--save-response", str(parent / "snapshot.json")
                )
            self.assertEqual(code, 1)
            self.assertIn("Root: object (1 field)", stdout)
            self.assertIn("Could not save response snapshot", stderr)
            self.assertEqual(list(parent.iterdir()), [])

            # A late collision never replaces the existing file.
            with patch("apiweave.display_url_body", side_effect=colliding_display):
                code, stdout, stderr = run_cli(
                    "--url",
                    url,
                    "--show-body",
                    "--save-response",
                    str(parent / "snapshot.json"),
                )
            self.assertEqual(code, 1)
            self.assertIn('"fixture-body-value"', stdout)
            self.assertIn("The destination already exists.", stderr)
            self.assertEqual(
                (parent / "snapshot.json").read_text(encoding="utf-8"), "other"
            )
            self.assertEqual([p.name for p in parent.iterdir()], ["snapshot.json"])

    def test_snapshot_filesystem_admission_fails_after_request(self):
        mounts = b"42 1 0:9 / / rw - nfs4 dev rw\n"
        with loopback_server() as (server, url), TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            original_open = Path.open

            def open_path(candidate, *args, **kwargs):
                if candidate == Path("/proc/self/mountinfo"):
                    return BytesIO(mounts)
                return original_open(candidate, *args, **kwargs)

            with (
                patch("apiweave.publication_mount_id", return_value=b"42"),
                patch.object(Path, "open", autospec=True, side_effect=open_path),
            ):
                code, stdout, stderr = run_cli(
                    "--url", url, "--save-response", str(path)
                )
            self.assertEqual(code, 1)
            self.assertIn("Root: object (1 field)", stdout)
            self.assertIn("Publication requires a local Linux", stderr)
            self.assertEqual(len(server.requests), 1)
            self.assertEqual(list(path.parent.iterdir()), [])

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
        save = ("--save-response", "snapshot.json")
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
                http + save + ("--method", "POST"),
                http + save + ("--header", "X-Fixture: value"),
                http + save + ("--header-env", "FIXTURE_NAME"),
                http + save + ("--json-path", ""),
                http + save + ("--headers-only",),
                http + save + save,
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


class ProfileRequestTests(unittest.TestCase):
    """Focused tests for --profile request profiles (apiweave-request-v1)."""

    def write_profile(self, directory, payload, name="profile.json"):
        path = Path(directory) / name
        if isinstance(payload, bytes):
            path.write_bytes(payload)
        elif isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def profile(self, url, **request):
        request.setdefault("url", url)
        return {"schema": request_profiles.PROFILE_SCHEMA, "request": request}

    def test_profile_executes_exactly_one_get_request(self):
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            profile = self.write_profile(directory, self.profile(url))
            code, stdout, stderr = run_cli("--profile", profile)
            self.assertEqual(code, 0, stderr)
            # Default reporting stays structural: values stay off stdout.
            self.assertIn("Root: object (1 field)", stdout)
            self.assertIn('"/value": string', stdout)
            self.assertNotIn("fixture-body-value", stdout)
            self.assertEqual(len(server.requests), 1)
            command, target, headers, body = server.requests[0]
            self.assertEqual((command, target.path, body), ("GET", "/", b""))
            self.assertEqual(headers.get("User-Agent"), f"APIWeave/{apiweave.VERSION}")
            self.assertEqual(headers.get("Accept-Encoding"), "identity")

    def test_profile_methods_params_headers_and_json_bodies(self):
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            # Repeated parameter names keep their order through the shared
            # request-target path.
            profile = self.write_profile(
                directory,
                self.profile(
                    url,
                    params=[["tag", "a"], ["tag", "b"], ["query", "x y"]],
                ),
            )
            code, _stdout, stderr = run_cli("--profile", profile)
            self.assertEqual(code, 0, stderr)
            self.assertEqual(len(server.requests), 1)
            self.assertEqual(
                parse_qsl(server.requests[0][1].query),
                [("tag", "a"), ("tag", "b"), ("query", "x y")],
            )

            server.requests.clear()
            profile = self.write_profile(
                directory,
                self.profile(
                    url,
                    method="POST",
                    headers={"X-Fixture": "fixture-header-value"},
                    json={"topic": "fixture"},
                ),
            )
            code, _stdout, stderr = run_cli("--profile", profile)
            self.assertEqual(code, 0, stderr)
            command, _target, headers, body = server.requests[0]
            self.assertEqual(command, "POST")
            self.assertEqual(headers.get("X-Fixture"), "fixture-header-value")
            self.assertEqual(headers.get("Content-Type"), "application/json")
            # The json member's source bytes are transmitted, including the
            # file's spacing around values.
            self.assertEqual(body, b'{"topic": "fixture"}')

            server.requests.clear()
            profile = self.write_profile(
                directory,
                self.profile(url, method="PUT", json=None),
            )
            code, _stdout, stderr = run_cli("--profile", profile)
            self.assertEqual(code, 0, stderr)
            # An explicit JSON null is a real body, distinct from no json field.
            self.assertEqual(server.requests[0][3], b"null")

            server.requests.clear()
            profile = self.write_profile(
                directory,
                self.profile(url, method="PATCH", json=[1, 2]),
            )
            self.assertEqual(run_cli("--profile", profile)[0], 0)
            self.assertEqual(server.requests[0][3], b"[1, 2]")
            self.assertEqual(server.requests[0][0], "PATCH")

    def test_profile_inspection_and_snapshot_options(self):
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            profile = self.write_profile(directory, self.profile(url))
            code, stdout, stderr = run_cli(
                "--profile", profile, "--show-headers", "--json-path", "/value"
            )
            self.assertEqual(code, 0, stderr)
            self.assertIn("RESPONSE HEADERS", stdout)
            self.assertIn('Selected path: "/value"', stdout)
            self.assertIn("Root: string", stdout)

            code, stdout, stderr = run_cli("--profile", profile, "--headers-only")
            self.assertEqual(code, 0, stderr)
            self.assertIn("RESPONSE HEADERS | 200 OK", stdout)
            self.assertNotIn("fixture-body-value", stdout)

            profile = self.write_profile(directory, self.profile(url + "/many-items"))
            code, stdout, stderr = run_cli("--profile", profile, "--max-items", "3")
            self.assertEqual(code, 0, stderr)
            self.assertIn('"/moves/2"', stdout)
            self.assertIn("item limit; 22 items not shown", stdout)
            self.assertNotIn('"/moves/3"', stdout)

            snapshot = Path(directory) / "snapshot.json"
            profile = self.write_profile(directory, self.profile(url))
            code, stdout, stderr = run_cli(
                "--profile", profile, "--save-response", str(snapshot)
            )
            self.assertEqual(code, 0, stderr)
            self.assertIn("Snapshot mode:", stderr)
            self.assertIn(f"Saved response snapshot to {str(snapshot)!a}", stderr)
            self.assertEqual(S_IMODE(snapshot.stat().st_mode), 0o600)
            code, stdout, stderr = run_cli(
                "--read-response", str(snapshot), "--json-path", "/value"
            )
            self.assertEqual(code, 0, stderr)
            self.assertIn("Root: string", stdout)
            self.assertEqual(len(server.requests), 4)

    def test_profile_json_bodies_reach_the_wire_with_source_numbers(self):
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            cases = (
                (
                    "big-precision",
                    '{"schema": "apiweave-request-v1", "request": {"url": "'
                    + url
                    + '",'
                    ' "method": "POST", "json": {"n": 9007199254740993.0}}}',
                    b'{"n": 9007199254740993.0}',
                ),
                (
                    "underflow",
                    '{"schema": "apiweave-request-v1", "request": {"url": "'
                    + url
                    + '",'
                    ' "method": "POST", "json": 1e-400}}',
                    b"1e-400",
                ),
                (
                    "nested-and-escaped",
                    '{"schema": "apiweave-request-v1", "request": {"url": "'
                    + url
                    + '",'
                    ' "method": "POST", "json": {"a\\"{}:": [ 1e-400 ,'
                    ' {"json": "9007199254740993.0"} ]}}}',
                    b'{"a\\"{}:": [ 1e-400 , {"json": "9007199254740993.0"} ]}',
                ),
                (
                    "array-root",
                    '{"schema": "apiweave-request-v1", "request": {"url": "'
                    + url
                    + '",'
                    ' "method": "PATCH", "json": [ 1 , {"n": 9007199254740993.0} ]}}',
                    b'[ 1 , {"n": 9007199254740993.0} ]',
                ),
                (
                    "explicit-null",
                    '{"schema": "apiweave-request-v1", "request": {"url": "'
                    + url
                    + '",'
                    ' "method": "PUT", "json":   null  }}',
                    b"null",
                ),
            )
            for label, text, expected in cases:
                with self.subTest(label=label):
                    profile = self.write_profile(directory, text, name=f"{label}.json")
                    code, _stdout, stderr = run_cli("--profile", profile)
                    self.assertEqual(code, 0, stderr)
                    sent = server.requests[-1][3]
                    # The HTTP server observed the original source bytes, not
                    # rounded or underflowed reserializations.
                    self.assertEqual(sent, expected)
            self.assertEqual(len(server.requests), len(cases))

    def test_profile_json_survives_separator_whitespace(self):
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            # All four JSON whitespace characters sit on both sides of the
            # colons and commas at the profile root, inside the request
            # object, and around the body's own separators. Members are
            # reordered, and the body keeps the corrected numeric spellings.
            text = (
                '{\r\n"request" :\t{\n"url"\t :  "' + url + '" ,\r\n'
                '"json"\t:\t{"n" : 9007199254740993.0 ,\n"x" : 1e-400} ,\r\n'
                '"method" : "POST"\t}\n,\n"schema"\t :\t"apiweave-request-v1"\r\n}'
            )
            profile = self.write_profile(directory, text, name="whitespace.json")
            code, _stdout, stderr = run_cli("--profile", profile)
            self.assertEqual(code, 0, stderr)
            command, _target, headers, body = server.requests[0]
            self.assertEqual(command, "POST")
            self.assertEqual(headers.get("Content-Type"), "application/json")
            # The transmitted bytes are the json member's original source,
            # including its internal whitespace and numeric spellings.
            self.assertEqual(body, b'{"n" : 9007199254740993.0 ,\n"x" : 1e-400}')

    def test_profile_header_accounting_boundary(self):
        name = "X-Lab"
        at_limit = "v" * (apiweave.MAX_HEADER_BYTES - 4 - len(name))
        self.assertEqual(len(name) + len(at_limit) + 4, apiweave.MAX_HEADER_BYTES)
        over = at_limit + "v"
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            # Exactly the accepted accounting limit succeeds; the shared
            # validator no longer charges the profile a phantom space byte.
            profile = self.write_profile(
                directory, self.profile(url, headers={name: at_limit})
            )
            code, _stdout, stderr = run_cli("--profile", profile)
            self.assertEqual(code, 0, stderr)
            self.assertEqual(server.requests[0][2][name], at_limit)
            server.requests.clear()

            profile = self.write_profile(
                directory, self.profile(url, headers={name: over}), name="over.json"
            )
            code, stdout, stderr = run_cli("--profile", profile)
            self.assertEqual((code, stdout), (2, ""), stderr)
            self.assertIn("Custom headers exceed the 16 KiB limit", stderr)

            # A leading space in the value counts, matching the equivalent
            # "--header NAME: VALUE" spelling.
            profile = self.write_profile(
                directory,
                self.profile(url, headers={name: " " + at_limit}),
                name="space.json",
            )
            code, stdout, stderr = run_cli("--profile", profile)
            self.assertEqual((code, stdout), (2, ""), stderr)
            self.assertIn("Custom headers exceed the 16 KiB limit", stderr)
            self.assertEqual(server.requests, [])

            # The equivalent --url header hits the same accounting limit.
            code, _stdout, stderr = run_cli(
                "--url", url, "--header", f"{name}: {at_limit[:-1]}"
            )
            self.assertEqual(code, 0, stderr)
            self.assertEqual(server.requests[0][2][name], at_limit[:-1])

    def test_profile_configuration_errors_fail_before_network(self):
        # Every case is rejected during configuration; the connection-class
        # patches below prove no connection is attempted for any destination.
        cases = (
            ("malformed UTF-8", b'{"schema": "\xff"}', "valid UTF-8 JSON"),
            ("invalid JSON", b"{", "valid UTF-8 JSON"),
            (
                "duplicate JSON key",
                b'{"schema": "apiweave-request-v1", "schema": "x", "request": {}}',
                "Profile JSON: Duplicate JSON object key.",
            ),
            (
                "non-finite number",
                (
                    b'{"schema": "apiweave-request-v1", "request": '
                    b'{"url": "http://x/", "method": "POST", "json": NaN}}'
                ),
                "Profile JSON: JSON numbers must be finite.",
            ),
            ("deep nesting", b"[" * 600 + b"]" * 600, "nested too deeply"),
            (
                "oversized profile",
                b'{"schema": "apiweave-request-v1", "request": {"url": "'
                + b"a" * (128 * 1024)
                + b'"}}',
                "Profile exceeds the 128 KiB size limit",
            ),
            (
                "unknown field",
                {"request": {"url": "http://x/", "query": []}},
                "Profile request contains an unknown field",
            ),
            (
                "missing request field",
                {"schema_only": True},
                "exactly the fields schema and request",
            ),
            (
                "non-object request",
                {"request": []},
                "Profile request must contain a JSON object",
            ),
            (
                "wrong schema",
                {"schema": "other-v1", "request": {}},
                "Expected an apiweave-request-v1 profile schema",
            ),
            ("missing url", {"request": {}}, "requires a url string"),
            ("non-string url", {"request": {"url": 5}}, "requires a url string"),
            (
                "invalid profile url",
                {"request": {"url": "ftp://x/"}},
                "Profile request url requires HTTP or HTTPS",
            ),
            (
                "unsupported method",
                {"request": {"url": "http://x/", "method": "TRACE"}},
                "Profile request method must be one of",
            ),
            (
                "json body with GET",
                {"request": {"url": "http://x/", "json": {}}},
                "Profile JSON bodies require method POST, PUT, or PATCH",
            ),
            (
                "params not an array",
                {"request": {"url": "http://x/", "params": {}}},
                "Profile request params must be a JSON array",
            ),
            (
                "parameter wrong shape",
                {"request": {"url": "http://x/", "params": [["a"]]}},
                "Profile parameter #1 must be a pair of strings",
            ),
            (
                "parameter name with equals sign",
                {"request": {"url": "http://x/", "params": [["a=b", "c"]]}},
                "Profile parameter #1 name must be nonempty without '='",
            ),
            (
                "empty parameter name",
                {"request": {"url": "http://x/", "params": [["", "c"]]}},
                "Profile parameter #1 name must be nonempty without '='",
            ),
            (
                "headers not an object",
                {"request": {"url": "http://x/", "headers": []}},
                "Profile request headers must map names to strings",
            ),
            (
                "header value not a string",
                {"request": {"url": "http://x/", "headers": {"A": 5}}},
                "Profile request headers must map names to strings",
            ),
            (
                "header name with colon",
                {"request": {"url": "http://x/", "headers": {"A:B": "c"}}},
                "Profile header name must not contain ':'",
            ),
            (
                "oversized serialized body",
                {
                    "request": {
                        "url": "http://x/",
                        "method": "POST",
                        "json": "x" * 70000,
                    }
                },
                "Profile JSON body exceeds the 64 KiB limit",
            ),
        )
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, _url),
            patch("apiweave.HTTPConnection") as cleartext,
            patch("apiweave.HTTPSConnection") as tls,
        ):
            for index, (label, payload, expected) in enumerate(cases):
                with self.subTest(case=label):
                    if isinstance(payload, dict):
                        payload = {
                            "schema": request_profiles.PROFILE_SCHEMA,
                            **payload,
                        }
                    profile = self.write_profile(
                        directory, payload, name=f"bad-{index}.json"
                    )
                    code, stdout, stderr = run_cli("--profile", profile)
                    self.assertEqual((code, stdout), (2, ""), (label, stderr))
                    self.assertIn(expected, " ".join(stderr.split()))
            self.assertEqual(server.requests, [])
            # Rejection happened entirely before connection construction.
            cleartext.assert_not_called()
            tls.assert_not_called()

        with TemporaryDirectory() as directory:
            for label, path, expected in (
                (
                    "missing file",
                    str(Path(directory) / "missing.json"),
                    "Could not read the profile file.",
                ),
                ("directory", directory, "Expected a regular local file."),
                ("current directory", ".", None),
                (
                    "NUL byte in path",
                    str(Path(directory) / "bad\0path.json"),
                    "Could not read the profile file.",
                ),
            ):
                with self.subTest(case=label):
                    code, stdout, stderr = run_cli("--profile", path)
                    self.assertEqual((code, stdout), (2, ""), stderr)
                    if expected is not None:
                        self.assertIn(expected, " ".join(stderr.split()))

    def test_profile_rejects_conflicting_options(self):
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            profile = self.write_profile(directory, self.profile(url))
            for conflict, expected in (
                (("--url", url), "invalid use of --url; see --help"),
                (("--method", "POST"), "cannot be combined with --method"),
                (("--param", "key=value"), "cannot be combined with --param"),
                (("--header", "X-Fixture: value"), "cannot be combined with --header"),
                (("--json", "{}"), "cannot be combined with --json"),
                (("--json-file", profile), "cannot be combined with --json-file"),
                (
                    ("--limit", "2"),
                    "--profile accepts only general-purpose request options",
                ),
                (
                    ("--read-json", profile),
                    "invalid use of --read-json; see --help",
                ),
            ):
                with self.subTest(conflict=conflict[0]):
                    code, stdout, stderr = run_cli("--profile", profile, *conflict)
                    self.assertEqual((code, stdout), (2, ""), stderr)
                    self.assertIn(expected, " ".join(stderr.split()))
            self.assertEqual(server.requests, [])
            # The established --p abbreviation still resolves to --param.
            code, stdout, stderr = run_cli("--profile", profile, "--p", "key=value")
            self.assertEqual((code, stdout), (2, ""), stderr)
            self.assertIn("cannot be combined with --param", " ".join(stderr.split()))
            # Repeated --profile options are rejected.
            code, stdout, stderr = run_cli("--profile", profile, "--profile", profile)
            self.assertEqual((code, stdout), (2, ""), stderr)
            self.assertIn("--profile may be specified only once", stderr)
            # Single-value request options keep their limits.
            code, stdout, stderr = run_cli("--profile", profile, "--timeout", "99")
            self.assertEqual((code, stdout), (2, ""), stderr)
            self.assertIn("--timeout must be between 0.1 and 60 seconds", stderr)

    def test_profile_protections_cannot_be_bypassed(self):
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):

            def bad_profile(request, expected, name):
                profile = self.write_profile(
                    directory,
                    {"schema": request_profiles.PROFILE_SCHEMA, "request": request},
                    name=name,
                )
                code, stdout, stderr = run_cli("--profile", profile)
                self.assertEqual((code, stdout), (2, ""), stderr)
                self.assertIn(expected, " ".join(stderr.split()))

            bad_profile(
                {"url": url, "headers": {"Authorization": "Bearer x"}},
                "Profile header #1 uses a credential-like name",
                "credential-header.json",
            )
            bad_profile(
                {"url": url, "headers": {"Host": "fixture.invalid"}},
                "Profile header #1 uses a reserved transport header",
                "reserved-header.json",
            )
            bad_profile(
                {"url": url, "headers": {"X-One": "a", "x-one": "b"}},
                "Profile header #2 repeats a header name",
                "duplicate-header.json",
            )
            bad_profile(
                {"url": url, "headers": {"X-Fixture": "\x1b"}},
                "Profile header #1 value must contain only printable ASCII",
                "escape-header.json",
            )
            bad_profile(
                {"url": url, "params": [["k", "\t"]]},
                "Profile parameter #1 contains a control or invalid character",
                "control-param.json",
            )
            bad_profile(
                {"url": url + "/" + "x" * 9000},
                "Profile request url must be an ASCII URL of at most 8 KiB",
                "long-url.json",
            )
            bad_profile(
                {"url": url, "params": [[f"p{i}", "v"] for i in range(33)]},
                "Profile parameter exceeds the count or request-target limit",
                "many-params.json",
            )
            bad_profile(
                {"url": url, "headers": {f"X-H{i:02d}": "v" for i in range(33)}},
                "Specify at most 32 custom headers",
                "many-headers.json",
            )
            self.assertEqual(server.requests, [])

            profile = self.write_profile(directory, self.profile(url))

            # --header-env keeps its HTTPS-only rule in profile mode.
            code, stdout, stderr = run_cli(
                "--profile", profile, "--header-env", "X-Token=FIXTURE_TOKEN"
            )
            self.assertEqual((code, stdout), (2, ""), stderr)
            self.assertIn("--header-env requires HTTPS", " ".join(stderr.split()))
            # Missing environment variables fail before any network activity.
            # The check needs an HTTPS target; no connection is attempted.
            # MISSING_ENV_VAR is scoped out of the process environment, so
            # the case holds even when the parent environment defines it.
            env = dict(os.environ)
            env.pop("MISSING_ENV_VAR", None)
            missing_env = self.write_profile(
                directory,
                self.profile(f"https://127.0.0.1:{urlsplit(url).port}/"),
                name="https-missing-env.json",
            )
            with (
                patch.dict(os.environ, env, clear=True),
                patch("apiweave.HTTPConnection") as cleartext,
                patch("apiweave.HTTPSConnection") as tls,
            ):
                code, stdout, stderr = run_cli(
                    "--profile", missing_env, "--header-env", "X-Token=MISSING_ENV_VAR"
                )
                self.assertEqual((code, stdout), (2, ""), stderr)
                self.assertIn(
                    "environment variable is missing or empty",
                    " ".join(stderr.split()),
                )
                cleartext.assert_not_called()
                tls.assert_not_called()

            # A headerless GET profile stays snapshot-eligible.
            snapshot = Path(directory) / "snapshot.json"
            code, stdout, stderr = run_cli(
                "--profile", profile, "--save-response", str(snapshot)
            )
            self.assertEqual(code, 0, stderr)
            self.assertIn(f"Saved response snapshot to {str(snapshot)!a}", stderr)
            # Profile-defined headers restore the custom-header prohibition.
            with_headers = self.write_profile(
                directory,
                self.profile(url, headers={"X-Fixture": "value"}),
                name="with-headers.json",
            )
            code, stdout, stderr = run_cli(
                "--profile", with_headers, "--save-response", str(snapshot)
            )
            self.assertEqual((code, stdout), (2, ""), stderr)
            self.assertIn(
                "--save-response cannot be combined with profile headers", stderr
            )
            self.assertEqual(len(server.requests), 1)

            # Non-GET profiles cannot save snapshots.
            post_profile = self.write_profile(
                directory,
                self.profile(url, method="POST", json={}),
                name="post.json",
            )
            code, stdout, stderr = run_cli(
                "--profile", post_profile, "--save-response", str(snapshot)
            )
            self.assertEqual((code, stdout), (2, ""), stderr)
            self.assertIn(
                "--save-response with --profile requires a GET request", stderr
            )

            # Redirects are still not followed through profile mode.
            server.redirect_to = url + "/target"
            redirect_profile = self.write_profile(
                directory, self.profile(url + "/redirect"), name="redirect.json"
            )
            code, stdout, stderr = run_cli("--profile", redirect_profile)
            self.assertEqual(code, 1)
            self.assertIn("Root: object", stdout)
            self.assertIn("Request returned HTTP 302.", stderr)
            self.assertIn("Redirects are not followed.", stderr)
            self.assertNotIn("/target", stdout + stderr)
            self.assertEqual(len(server.requests), 2)

    def test_profile_rejects_lone_surrogates_without_echoing(self):
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
            patch("apiweave.HTTPConnection") as cleartext,
            patch("apiweave.HTTPSConnection") as tls,
        ):
            header_profile = self.write_profile(
                directory,
                self.profile(url, headers={"X-Bad": "ok\ud800after"}),
                name="surrogate-header.json",
            )
            code, stdout, stderr = run_cli("--profile", header_profile)
            self.assertEqual((code, stdout), (2, ""), stderr)
            self.assertIn(
                "Profile header #1 value must contain only printable ASCII",
                " ".join(stderr.split()),
            )
            param_profile = self.write_profile(
                directory,
                self.profile(url, params=[["q", "ok\udbffafter"]]),
                name="surrogate-param.json",
            )
            code, stdout, stderr = run_cli("--profile", param_profile)
            self.assertEqual((code, stdout), (2, ""), stderr)
            self.assertIn(
                "Profile parameter #1 contains a control or invalid character",
                " ".join(stderr.split()),
            )
            # The unsanitizable values never reach the diagnostics.
            for stream in (stdout, stderr):
                self.assertNotIn("\ud800", stream)
                self.assertNotIn("\udbff", stream)
            cleartext.assert_not_called()
            tls.assert_not_called()
            self.assertEqual(server.requests, [])

    def test_nul_profile_path_raises_profile_error_in_process(self):
        with self.assertRaises(request_profiles.ProfileError):
            request_profiles.parse_request_profile(
                "bad\0path.json", url_methods=("GET",), json_body_methods={"POST"}
            )

    @unittest.skipUnless(shutil.which("openssl"), "OpenSSL CLI is unavailable")
    def test_profile_https_and_ca_bundle(self):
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
            with (
                loopback_server(tls_context=context) as (server, url),
                TemporaryDirectory() as profiles,
            ):
                profile = self.write_profile(profiles, self.profile(url))
                # An unverifiable CA bundle fails before connecting.
                code, stdout, stderr = run_cli(
                    "--profile", profile, "--ca-bundle", str(cert_dir / "missing.pem")
                )
                self.assertEqual((code, stdout), (1, ""), stderr)
                self.assertIn("TLS CA bundle is missing or invalid", stderr)
                self.assertEqual(server.requests, [])
                # A verified HTTPS profile request succeeds with explicit trust.
                code, stdout, stderr = run_cli(
                    "--profile", profile, "--ca-bundle", str(cert_dir / "ca.pem")
                )
                self.assertEqual(code, 0, stderr)
                self.assertIn("Root: object", stdout)
                self.assertEqual(len(server.requests), 1)
                # A cleartext profile rejects --ca-bundle outright.
                with loopback_server() as (_server, http_url):
                    plain = self.write_profile(
                        profiles, self.profile(http_url), name="plain.json"
                    )
                    code, stdout, stderr = run_cli(
                        "--profile", plain, "--ca-bundle", str(cert_dir / "ca.pem")
                    )
                    self.assertEqual((code, stdout), (2, ""), stderr)
                    self.assertIn(
                        "--ca-bundle requires an HTTPS URL and a valid path", stderr
                    )


class HttpRequestResultTests(unittest.TestCase):
    """Structured-result distinctions shared by the request modes."""

    def result_for(self, url, path="/"):
        target, request_path = apiweave.url_request_target(url + path, ())
        with redirect_stderr(StringIO()):
            return apiweave.execute_http_request(
                target,
                request_path,
                method="GET",
                headers={
                    "accept": "application/json",
                    "accept-encoding": "identity",
                    "user-agent": f"APIWeave/{apiweave.VERSION}",
                },
                body=None,
                timeout=5,
                ca_bundle=None,
                max_response_bytes=apiweave.DEFAULT_MAX_RESPONSE_MIB * apiweave.MIB,
            )

    def ingested(self, url, path="/"):
        result = self.result_for(url, path)
        return apiweave.ingest_response_body(result)

    def test_json_null_and_absence_and_selection_stay_distinct(self):
        with loopback_server() as (server, url):
            server.raw_responses["/null"] = (
                b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                b"Content-Type: application/json\r\nContent-Length: 4\r\n\r\nnull"
            )
            result = self.ingested(url, "/null")
            self.assertIsNone(result.failure)
            self.assertTrue(result.successful)
            # An explicit JSON null is complete validated data with the
            # value None, not the absence of JSON data.
            self.assertTrue(result.has_json)
            self.assertIsNone(result.data)

            result = self.ingested(url, "/empty")
            self.assertTrue(result.successful)
            self.assertIsNone(result.failure)
            self.assertEqual(result.body, b"")
            # An empty JSON-type body carries no JSON data at all.
            self.assertFalse(result.has_json)
            self.assertIsNone(result.data)

            # Display selection renders a subtree, while the ingested result
            # keeps the complete validated document.
            pointer = apiweave.parse_pointer("/value")
            result = self.ingested(url)
            with redirect_stdout(StringIO()) as output:
                apiweave.display_url_body(
                    result.body,
                    result.metadata.media_type,
                    False,
                    json_path=pointer,
                    document=result.data,
                )
            self.assertEqual(result.data, {"value": "fixture-body-value"})
            self.assertNotEqual(result.data, "fixture-body-value")
            # The selected subtree renders structurally; the value stays off
            # stdout.
            self.assertIn('Selected path: "/value"', output.getvalue())
            self.assertIn("Root: string", output.getvalue())
            self.assertNotIn("fixture-body-value", output.getvalue())

    def test_presentation_failure_keeps_the_validated_document(self):
        with loopback_server() as (_server, url):
            pointer = apiweave.parse_pointer("/missing")
            result = self.ingested(url)
            self.assertTrue(result.has_json)
            self.assertIsNone(result.failure)
            with (
                redirect_stdout(StringIO()),
                self.assertRaises(apiweave.ResponseError),
            ):
                apiweave.display_url_body(
                    result.body,
                    result.metadata.media_type,
                    False,
                    json_path=pointer,
                    document=result.data,
                )
            # A failed consumer operation did not erase or invalidate the
            # already validated JSON document.
            self.assertEqual(result.data, {"value": "fixture-body-value"})
            self.assertTrue(result.has_json)
            self.assertIsNone(result.failure)

    def test_result_representation_excludes_response_payloads(self):
        with loopback_server() as (_server, url):
            result = self.ingested(url)
            representation = repr(result)
            self.assertIn("has_json=True", representation)
            self.assertIn("status=200", representation)
            self.assertNotIn("fixture-body-value", representation)
            self.assertNotIn("b'{", representation)

    def test_successful_and_unsuccessful_status_with_and_without_json(self):
        with loopback_server() as (_server, url):
            # Successful HTTP with malformed declared JSON: status and
            # metadata exist, but ingestion failed.
            result = self.ingested(url, "/broken-json")
            self.assertTrue(result.successful)
            self.assertIsNotNone(result.metadata)
            self.assertEqual(result.metadata.status, 200)
            self.assertEqual(result.failure_kind, "validation")
            self.assertIn("invalid or unsupported JSON", result.failure)
            self.assertFalse(result.has_json)

            # Unsuccessful HTTP with a valid JSON body: the response, its
            # status, and the bounded body are available while the status
            # stays unsuccessful.
            result = self.result_for(url, "/missing")
            self.assertFalse(result.successful)
            self.assertIsNotNone(result.metadata)
            self.assertEqual(result.metadata.status, 404)
            self.assertIsNone(result.failure)
            self.assertIn(b"fixture-body-value", result.body)

    def test_metadata_survives_read_failures_after_successful_headers(self):
        """R1-03: a known HTTP 200 stays known when reading the body fails."""
        target, path = apiweave.url_request_target("http://127.0.0.1:1/", ())

        def failing_response(read_error):
            response = MagicMock()
            response.__enter__.return_value = response
            response.status = 200

            def getheader(name, default=None):
                name = name.lower()
                if name == "content-type":
                    return "application/json"
                if name == "content-encoding":
                    return "identity"
                if name == "transfer-encoding":
                    return None
                if name == "content-length":
                    return "4"
                return default

            response.getheader.side_effect = getheader
            response.length = 4
            response.chunked = False
            response.readinto.side_effect = read_error
            return response

        for read_error, kind, message in (
            (TimeoutError(), "timeout", "HTTP request timed out."),
            (
                ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
                "transport",
                "HTTP transport failed while connecting or reading the response.",
            ),
            # Incomplete framing stays a validation failure, distinct from
            # an actual connection failure.
            (
                IncompleteRead(b""),
                "validation",
                "Response body was incomplete or malformed.",
            ),
        ):
            with self.subTest(kind=kind):
                connection = MagicMock()
                connection.getresponse.return_value = failing_response(read_error)
                with (
                    redirect_stderr(StringIO()),
                    patch("apiweave.HTTPConnection", return_value=connection),
                ):
                    result = apiweave.execute_http_request(
                        target,
                        path,
                        method="GET",
                        headers={"accept": "application/json"},
                        body=None,
                        timeout=5,
                        ca_bundle=None,
                        max_response_bytes=apiweave.MIB,
                    )
                # The 200 metadata is retained independently of the later
                # failure, and the classification follows the cause.
                self.assertIsNotNone(result.metadata)
                self.assertEqual(result.metadata.status, 200)
                self.assertTrue(result.successful)
                self.assertEqual(result.failure_kind, kind)
                self.assertEqual(result.failure, message)
                self.assertFalse(result.has_json)
                self.assertIsNone(result.data)

    def test_output_write_failure_is_a_presentation_failure(self):
        """R1-04: a failed stdout write is controlled and never transport."""
        with loopback_server() as (_server, url):
            with (
                redirect_stdout(StringIO()),
                patch(
                    "apiweave.display_url_body",
                    side_effect=BrokenPipeError(errno.EPIPE, "Broken pipe"),
                ),
            ):
                code, _stdout, _stderr = run_cli("--url", url, "--show-body")
            self.assertEqual(code, 1)
            self.assertIn("Could not write the response output: Broken pipe", _stderr)
            # The output failure is not classified as an HTTP transport or
            # response-validation outcome.
            self.assertNotIn("HTTP transport failed", _stderr)
            self.assertNotIn("invalid or unsupported JSON", _stderr)

    def test_transport_failure_has_no_http_metadata(self):
        # Port 1 on the loopback interface refuses connections without any
        # external network activity.
        result = self.result_for("http://127.0.0.1:1")
        self.assertIsNone(result.metadata)
        self.assertFalse(result.successful)
        self.assertEqual(result.failure_kind, "transport")
        self.assertEqual(
            result.failure,
            "HTTP transport failed while connecting or reading the response.",
        )

    def test_malformed_response_headers_classify_as_validation(self):
        """R2-03: parser-rejected headers are validation, not transport."""
        with loopback_server() as (server, url):
            server.raw_responses["/overlong-header"] = (
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"X-Fixture: " + b"x" * 70000 + b"\r\n\r\n"
            )
            server.raw_responses["/bad-status"] = (
                b"HTTP/1.1 NOT-A-STATUS\r\nConnection: close\r\n\r\n"
            )
            for path in ("/overlong-header", "/bad-status"):
                with self.subTest(path=path):
                    result = self.result_for(url, path)
                    # No metadata is fabricated before a valid response,
                    # and the diagnostic never echoes raw header content.
                    self.assertIsNone(result.metadata)
                    self.assertFalse(result.successful)
                    self.assertEqual(result.failure_kind, "validation")
                    self.assertEqual(
                        result.failure, "Response headers were unparsable."
                    )
            code, _stdout, stderr = run_cli("--url", url + "/overlong-header")
            self.assertEqual(code, 1)
            self.assertIn("Response headers were unparsable.", stderr)
            self.assertNotIn("transport", stderr)
            self.assertNotIn("x" * 1000, stderr)

    def test_initial_clean_disconnect_is_a_transport_failure(self):
        """R3-03: a peer close before any response bytes is transport."""
        with silent_listener() as url:
            code, stdout, stderr = run_cli("--url", url)
            self.assertEqual(code, 1)
            self.assertIn(
                "HTTP transport failed while connecting or reading the response.",
                stderr,
            )
            self.assertNotIn("[INSPECT]", stderr)
            self.assertNotIn("Traceback", stderr)
            self.assertEqual(stdout, "")
            # Structured level: no status or metadata is fabricated for a
            # response that never started.
            target, path = apiweave.url_request_target(url, ())
            result = apiweave.execute_http_request(
                target,
                path,
                method="GET",
                headers={"accept": "application/json"},
                body=None,
                timeout=5,
                ca_bundle=None,
                max_response_bytes=apiweave.MIB,
            )
        self.assertIsNone(result.metadata)
        self.assertFalse(result.successful)
        self.assertEqual(result.failure_kind, "transport")
        self.assertEqual(
            result.failure,
            "HTTP transport failed while connecting or reading the response.",
        )

    def test_disconnects_and_resets_stay_transport_failures(self):
        """R2-03: peer disconnects keep transport classification."""
        target, path = apiweave.url_request_target("http://127.0.0.1:1/", ())
        for disconnect in (
            RemoteDisconnected("Remote end closed connection without response"),
            ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
        ):
            with self.subTest(disconnect=type(disconnect).__name__):
                connection = MagicMock()
                connection.getresponse.side_effect = disconnect
                with (
                    redirect_stderr(StringIO()),
                    patch("apiweave.HTTPConnection", return_value=connection),
                ):
                    result = apiweave.execute_http_request(
                        target,
                        path,
                        method="GET",
                        headers={"accept": "application/json"},
                        body=None,
                        timeout=5,
                        ca_bundle=None,
                        max_response_bytes=apiweave.MIB,
                    )
                self.assertIsNone(result.metadata)
                self.assertFalse(result.successful)
                self.assertEqual(result.failure_kind, "transport")
                self.assertEqual(
                    result.failure,
                    "HTTP transport failed while connecting or reading the response.",
                )


class DiagnosticIsolationTests(unittest.TestCase):
    """R2-01: HTTP execution is independent of terminal diagnostics."""

    def test_http_execution_succeeds_with_broken_terminal_streams(self):
        with loopback_server() as (_server, url):
            target, path = apiweave.url_request_target(url, ())
            with (
                patch("sys.stdout", BrokenStream()),
                patch("sys.stderr", BrokenStream()),
            ):
                result = apiweave.execute_http_request(
                    target,
                    path,
                    method="GET",
                    headers={
                        "accept": "application/json",
                        "accept-encoding": "identity",
                    },
                    body=None,
                    timeout=5,
                    ca_bundle=None,
                    max_response_bytes=apiweave.MIB,
                )
        self.assertIsNone(result.failure)
        self.assertTrue(result.successful)
        self.assertEqual(result.metadata.status, 200)
        self.assertIn(b"fixture-body-value", result.body)

    def test_stderr_failure_after_response_keeps_body_and_validated_json(self):
        # The banner and the REQUEST announcement write four lines; the
        # INSPECT write is the first one that fails.
        with loopback_server() as (_server, url):
            stderr = LimitedStream(fail_after=4)
            with (
                redirect_stdout(StringIO()) as stdout,
                patch("sys.stderr", stderr),
            ):
                code = apiweave.main(("--url", url, "--show-body"))
            self.assertEqual(code, 1)
            # The complete received and validated body still reached stdout.
            self.assertIn("fixture-body-value", stdout.getvalue())
            self.assertNotIn("Traceback", stdout.getvalue())

    def test_diagnostic_failure_does_not_mask_a_genuine_read_failure(self):
        target, path = apiweave.url_request_target("http://127.0.0.1:1/", ())
        connection = MagicMock()
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.getheader.side_effect = lambda name, default=None: {
            "content-type": "application/json",
            "content-encoding": "identity",
            "transfer-encoding": None,
            "content-length": "4",
        }.get(name.lower(), default)
        response.length = 4
        response.chunked = False
        response.readinto.side_effect = ConnectionResetError(
            errno.ECONNRESET, "Connection reset by peer"
        )
        connection.getresponse.return_value = response
        with (
            patch("sys.stdout", BrokenStream()),
            patch("sys.stderr", BrokenStream()),
            patch("apiweave.HTTPConnection", return_value=connection),
        ):
            result = apiweave.execute_http_request(
                target,
                path,
                method="GET",
                headers={"accept": "application/json"},
                body=None,
                timeout=5,
                ca_bundle=None,
                max_response_bytes=apiweave.MIB,
            )
        # The failed diagnostics changed neither the classification nor the
        # retained response metadata.
        self.assertEqual(result.failure_kind, "transport")
        self.assertEqual(
            result.failure,
            "HTTP transport failed while connecting or reading the response.",
        )
        self.assertIsNotNone(result.metadata)
        self.assertEqual(result.metadata.status, 200)

    def test_failed_request_announcement_sends_no_network_activity(self):
        with loopback_server() as (server, url):
            # The banner succeeds (two writes); the REQUEST announcement
            # itself is the first failing write.
            with (
                redirect_stdout(StringIO()) as stdout,
                patch("sys.stderr", LimitedStream(fail_after=2)),
            ):
                code = apiweave.main(("--url", url))
            self.assertEqual(code, 1)
            self.assertEqual(server.requests, [])
            self.assertEqual(stdout.getvalue(), "")

    def test_request_inspect_error_ordering_remains_compatible(self):
        with loopback_server() as (_server, url):
            code, _stdout, stderr = run_cli("--url", url + "/missing")
            self.assertEqual(code, 1)
            request_at = stderr.index("[REQUEST]")
            inspect_at = stderr.index("[INSPECT]")
            error_at = stderr.index("Request returned HTTP 404")
            self.assertLess(request_at, inspect_at)
            self.assertLess(inspect_at, error_at)

    def test_failed_stderr_is_not_retried_within_an_invocation(self):
        """R3-01: one failed write stops all later diagnostics of the run."""
        with loopback_server() as (_server, url):
            stderr = LimitedStream(fail_after=4)
            with redirect_stdout(StringIO()) as stdout, patch("sys.stderr", stderr):
                code = apiweave.main(("--url", url + "/missing"))
            self.assertEqual(code, 1)
            # Banner (2) + REQUEST (2) succeeded; the INSPECT write failed;
            # the HTTP status note, body report, and every later diagnostic
            # were skipped instead of retried.
            self.assertEqual(stderr.writes, 5)
            self.assertIn("Root:", stdout.getvalue())

    def test_invalid_snapshot_destination_with_failed_stderr_stays_controlled(self):
        with loopback_server() as (_server, url):
            stderr = LimitedStream(fail_after=2)
            with (
                TemporaryDirectory() as directory,
                redirect_stdout(StringIO()) as stdout,
                patch("sys.stderr", stderr),
            ):
                code = apiweave.main(
                    (
                        "--url",
                        url,
                        "--save-response",
                        str(Path(directory) / "missing-dir" / "snapshot.json"),
                    )
                )
            self.assertEqual(code, 1)
            self.assertEqual(stdout.getvalue(), "")
            # The destination ERROR was attempted once after the banner and
            # never retried; no exception escaped.
            self.assertLessEqual(stderr.writes, 4)

    def test_unresolved_pointer_with_failed_stderr_stays_controlled(self):
        with loopback_server() as (_server, url):
            stderr = LimitedStream(fail_after=4)
            with redirect_stdout(StringIO()) as stdout, patch("sys.stderr", stderr):
                code = apiweave.main(("--url", url, "--json-path", "/absent"))
            self.assertEqual(code, 1)
            self.assertEqual(stdout.getvalue(), "")
            self.assertLessEqual(stderr.writes, 5)

    def test_invalid_declared_json_with_failed_stderr_keeps_raw_fallback(self):
        with loopback_server() as (_server, url):
            stderr = LimitedStream(fail_after=4)
            with redirect_stdout(StringIO()) as stdout, patch("sys.stderr", stderr):
                code = apiweave.main(("--url", url + "/broken-json", "--show-body"))
            self.assertEqual(code, 1)
            # The bounded raw-body fallback still reached stdout.
            self.assertIn('"{"', stdout.getvalue())
            self.assertLessEqual(stderr.writes, 5)

    def test_non2xx_status_reported_before_body_read_failure(self):
        """R4-02: the non-2xx diagnostic survives a later read failure."""
        with loopback_server() as (_server, url):
            code, _stdout, stderr = run_cli("--url", url + "/short-404")
        self.assertEqual(code, 1)
        self.assertIn("Request returned HTTP 404.", stderr)
        self.assertIn("Response body was incomplete.", stderr)
        inspect_at = stderr.index("[INSPECT]")
        note_at = stderr.index("Request returned HTTP 404.")
        failure_at = stderr.index("Response body was incomplete.")
        self.assertLess(inspect_at, note_at)
        self.assertLess(note_at, failure_at)

    def test_snapshot_cleanup_warning_uses_invocation_sink(self):
        """AW1400: the cleanup warning honours the invocation diagnostic sink."""

        metadata = apiweave.ResponseMetadata(
            source="HTTP", method="GET", status=200, media_type="application/json"
        )
        with TemporaryDirectory() as directory:
            destination = Path(directory) / "snapshot.json"
            with patch(
                "apiweave.os.rmdir",
                side_effect=OSError(errno.EACCES, "Permission denied"),
            ):
                # A healthy sink: the cleanup warning is written and the
                # publication stays successful.
                healthy = apiweave.Diagnostics()
                status = apiweave.save_response_snapshot(
                    destination,
                    apiweave.URL_SNAPSHOT_OPERATION,
                    metadata,
                    {"value": "fixture-body-value"},
                    reporter=healthy.write,
                )
                self.assertEqual(status, 0)
                self.assertTrue(destination.is_file())
                self.assertTrue(healthy.ok)
                # An already-failed sink: the warning is not retried, the
                # publication stays successful, and the run surfaces the
                # earlier diagnostic failure with a nonzero status.
                destination.unlink()
                broken = apiweave.Diagnostics()
                broken.ok = False
                status = apiweave.save_response_snapshot(
                    destination,
                    apiweave.URL_SNAPSHOT_OPERATION,
                    metadata,
                    {"value": "fixture-body-value"},
                    reporter=broken.write,
                )
                self.assertEqual(status, 1)
                self.assertTrue(destination.is_file())

    def test_snapshot_reporting_failure_after_validated_response(self):
        """R3-01: a failed snapshot [ OK ] diagnostic fails the run, once."""
        with loopback_server() as (_server, url):
            stderr = LimitedStream(fail_after=6)
            with (
                TemporaryDirectory() as directory,
                redirect_stdout(StringIO()) as stdout,
                patch("sys.stderr", stderr),
            ):
                code = apiweave.main(
                    (
                        "--url",
                        url,
                        "--save-response",
                        str(Path(directory) / "snapshot.json"),
                    )
                )
                snapshot = Path(directory) / "snapshot.json"
                self.assertEqual(code, 1)
                self.assertTrue(snapshot.is_file())
                # Ordinary structural output is still shown; values stay
                # reserved for the snapshot file itself.
                self.assertIn("Root: object (1 field)", stdout.getvalue())
                self.assertNotIn("fixture-body-value", stdout.getvalue())
                # Banner (2) + REQUEST (2) + WARN (2) succeeded; the INSPECT
                # write failed once, and the snapshot diagnostic shared the
                # sink, so no further write reached the broken stream.
                self.assertEqual(stderr.writes, 7)


class CallerOwnedStreamsTests(unittest.TestCase):
    """R3-02: reusable functions never replace a caller's output streams."""

    def test_streams_without_fileno_do_not_leak_a_descriptor(self):
        error = BrokenPipeError(errno.EPIPE, "Broken pipe")
        before = open_fd_count()
        with redirect_stdout(StringIO()):
            # The exit-boundary redirect tolerates a missing fileno().
            apiweave.redirect_broken_stdout_to_devnull()
            message = apiweave.output_failure_message(error)
        after = open_fd_count()
        self.assertEqual(before, after)
        self.assertIn("Could not write the response output", message)

    def test_failed_dup2_still_closes_the_descriptor(self):
        before = open_fd_count()
        with patch(
            "apiweave.os.dup2", side_effect=OSError(errno.EBADF, "Bad file descriptor")
        ):
            apiweave.redirect_broken_stdout_to_devnull()
        after = open_fd_count()
        self.assertEqual(before, after)

    def test_programmatic_main_keeps_caller_stdout_after_output_failure(self):
        with loopback_server() as (_server, url):
            caller_stdout = StringIO()
            original_stdout = sys.stdout
            with (
                redirect_stderr(StringIO()) as stderr,
                patch("sys.stdout", caller_stdout),
                patch(
                    "apiweave.display_url_body",
                    side_effect=BrokenPipeError(errno.EPIPE, "Broken pipe"),
                ),
                patch("apiweave.os.dup2") as dup2,
            ):
                code = apiweave.main(("--url", url, "--show-body"))
        # The caller's stdout object and descriptor state survive the run,
        # and no process-wide redirection ever happened.
        self.assertEqual(code, 1)
        self.assertIs(sys.stdout, original_stdout)
        self.assertEqual(caller_stdout.getvalue(), "")
        dup2.assert_not_called()
        self.assertIn(
            "Could not write the response output: Broken pipe", stderr.getvalue()
        )

    def test_run_console_is_the_only_exit_boundary_redirect(self):
        class FlushBroken:
            """A stream whose flush reports a broken pipe and has no fd."""

            def fileno(self):
                raise UnsupportedOperation("fileno")

            def flush(self):
                raise BrokenPipeError(errno.EPIPE, "Broken pipe")

        with (
            patch("apiweave.main", return_value=7) as main_mock,
            patch("apiweave.redirect_broken_stdout_to_devnull") as redirect,
        ):
            # A healthy flush never redirects and returns main's status.
            with redirect_stdout(StringIO()):
                status = apiweave.run_console()
            self.assertEqual(status, 7)
            main_mock.assert_called_once_with()
            redirect.assert_not_called()
            # A broken-pipe flush at the boundary redirects exactly once
            # and keeps an already nonzero status.
            with patch("sys.stdout", FlushBroken()):
                status = apiweave.run_console()
            self.assertEqual(status, 7)
            redirect.assert_called_once_with()
            # A broken-pipe flush on a successful run becomes nonzero.
            with (
                patch("apiweave.main", return_value=0),
                patch("sys.stdout", FlushBroken()),
            ):
                status = apiweave.run_console()
            self.assertEqual(status, 1)
            self.assertEqual(redirect.call_count, 2)


if __name__ == "__main__":
    unittest.main()
