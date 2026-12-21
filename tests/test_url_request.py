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
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import apiweave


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
            headers["Content-Length"] = str(2 * apiweave.REQUEST_MAX_BODY_BYTES)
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
        elif target.path == "/at-limit":
            payload = b" " * (apiweave.REQUEST_MAX_BODY_BYTES - len(payload)) + payload
        elif target.path == "/oversize":
            content_type = "text/plain"
            body = b"x" * (apiweave.REQUEST_MAX_BODY_BYTES + 1)
            payload = f"{len(body):x}\r\n".encode("ascii") + body + b"\r\n0\r\n\r\n"
            headers["Transfer-Encoding"] = "chunked"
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
                    code, stdout, stderr = run_cli("--url", url)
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
                    result = run_cli("--url", url, "--method", method, *options)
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

    def test_timeout_and_response_bounds(self):
        with loopback_server() as (_, url):
            code, stdout, stderr = run_cli("--url", url + "/at-limit")
            self.assertEqual(code, 0)
            self.assertIn("Root: object", stdout)
            self.assertIn("65536 B decoded", stderr)
            for path, error in (
                ("/oversize", "Response body exceeds the 64 KiB limit"),
                ("/trailers", "Response chunk metadata exceeds the 64 KiB limit"),
                ("/short", "Response body was incomplete"),
                ("/broken-json", "Response contained invalid or unsupported JSON"),
                ("/late", "HTTP request timed out"),
            ):
                with self.subTest(path=path):
                    code, stdout, stderr = run_cli(
                        "--url", url + path, "--timeout", "0.5"
                    )
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertIn("200 OK", stderr)
                    self.assertIn(error, stderr)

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
            )
            for args in cases:
                with self.subTest(option=args[-2] if len(args) > 1 else args[0]):
                    code, stdout, stderr = run_cli(*args)
                    self.assertEqual((code, stdout), (2, ""), stderr)
                    self.assertNotIn("fixture-secret", stderr)
            cleartext.assert_not_called()
            tls.assert_not_called()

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
                code, stdout, stderr = run_cli(
                    "--url", url, *ca, "--header-env", "Authorization=FIXTURE_AUTH"
                )
                self.assertEqual(code, 0, stderr)
                self.assertEqual(
                    server.requests[1][2]["Authorization"], "Bearer fixture-auth"
                )
                self.assertEqual(proxy.requests, [])
                self.assertNotIn("fixture-auth", stdout + stderr)


if __name__ == "__main__":
    unittest.main()
