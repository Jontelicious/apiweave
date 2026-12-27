import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qsl

from test_url_request import LimitedStream, loopback_server, run_cli
from test_workflow import profile_payload, set_json_response, write_json

import apiweave


class PaginationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def definition(self, url, *, params=(), headers=None, method="GET", **overrides):
        profile = profile_payload(url, method=method)
        profile["request"]["params"] = list(params)
        if headers is not None:
            profile["request"]["headers"] = headers
        write_json(self.directory, "request-items.json", profile)
        document = {
            "schema": "apiweave-pagination-v1",
            "profile": "request-items.json",
            "cursor_param": "cursor",
            "cursor_pointer": "/next_cursor",
            "max_pages": 5,
        }
        document.update(overrides)
        return write_json(self.directory, "paginate.json", document)

    def test_fixed_target_preserves_query_and_extracts_hidden_cursors(self):
        with loopback_server() as (server, url):
            cursor = "https://other.invalid/x?sentinel=one&raw=# +é"
            path = "/fixed/%2F"
            query = "tag=inline&tag=first&tag=second"
            static = f"{path}?{query}"
            encoded = (
                "https%3A%2F%2Fother.invalid%2Fx%3Fsentinel%3Done%26raw%3D%23+%2B%C3%A9"
            )
            definition = self.definition(
                url + path + "?tag=inline",
                params=(("tag", "first"), ("tag", "second")),
                cursor_pointer="/meta/next_cursor",
            )
            for target, next_cursor in (
                (static, cursor),
                (f"{static}&cursor={encoded}", -42),
                (f"{static}&cursor=-42", None),
            ):
                set_json_response(
                    server,
                    target,
                    {"items": [1, 2], "meta": {"next_cursor": next_cursor}},
                )
            code, stdout, stderr = run_cli(
                "--paginate", definition, "--depth", "1", "--max-items", "1"
            )
            self.assertEqual(code, 0, stderr)
            self.assertEqual(len(server.requests), 3)
            for request, extra in zip(
                server.requests, ([], [("cursor", cursor)], [("cursor", "-42")])
            ):
                method, target, headers, body = request
                self.assertEqual((method, target.path, body), ("GET", path, b""))
                self.assertEqual(headers["Host"], url.removeprefix("http://"))
                self.assertEqual(
                    parse_qsl(target.query),
                    [("tag", "inline"), ("tag", "first"), ("tag", "second")] + extra,
                )
            self.assertTrue(server.requests[1][1].query.endswith(f"&cursor={encoded}"))
            self.assertIn(
                "3 pages completed | 0 failed | stop: end of collection", stdout
            )
            self.assertEqual(stdout.count("Root: object"), 3)
            self.assertNotIn("/meta/next_cursor", stdout)
            self.assertEqual(stderr.count("APIWeave v"), 1)
            self.assertIn(f"[PAGE] 1/5\n[REQUEST] GET {url}\n", stderr)
            self.assertEqual(stderr.count("[NEXT] Continuation available"), 2)
            representation = repr(apiweave.parse_pagination(definition))
            for secret in (path, query, "sentinel", "cursor", encoded):
                self.assertNotIn(secret, stderr)
                self.assertNotIn(secret, representation)

    def test_page_cap_and_end_markers_on_last_page(self):
        with loopback_server() as (server, url):
            definition = self.definition(url + "/items", max_pages=2, cursor_pointer="")
            set_json_response(server, "/items", "second")
            for cursor, reason in (
                ("third", "page limit reached"),
                (None, "end of collection"),
                ("", "end of collection"),
            ):
                with self.subTest(cursor=cursor):
                    server.requests.clear()
                    set_json_response(server, "/items?cursor=second", cursor)
                    code, stdout, stderr = run_cli("--paginate", definition)
                    self.assertEqual(code, 0, stderr)
                    self.assertIn(
                        f"2 pages completed | 0 failed | stop: {reason}", stdout
                    )
                    self.assertEqual(stderr.count("[NEXT]"), 1)
                    self.assertEqual(
                        [request[1].query for request in server.requests],
                        ["", "cursor=second"],
                    )

    def test_repeated_encoded_cursor_fails_even_on_last_page(self):
        with loopback_server() as (server, url):
            definition = self.definition(url + "/items", max_pages=2, cursor_pointer="")
            set_json_response(server, "/items", 37)
            set_json_response(server, "/items?cursor=37", "37")
            code, stdout, stderr = run_cli("--paginate", definition)
            self.assertEqual(code, 1)
            self.assertIn("Page 2 failed: Repeated continuation cursor.", stderr)
            self.assertIn(
                "1 page completed | 1 failed | stop: validation failure", stdout
            )
            self.assertIn("Root: string", stdout)
            self.assertEqual(len(server.requests), 2)

    def test_invalid_cursor_contract_fails_on_final_page(self):
        with loopback_server() as (server, url):
            definition = self.definition(url + "/items", max_pages=1)
            for document, message in (
                ({}, "does not resolve"),
                ({"next_cursor": True}, "must be a string"),
                ({"next_cursor": 1.5}, "must be a string"),
                ({"next_cursor": []}, "must be a string"),
                ({"next_cursor": {}}, "must be a string"),
                ({"next_cursor": 2**63}, "signed 64-bit range"),
                ({"next_cursor": "ä" * 513}, "1024 UTF-8 bytes"),
                ({"next_cursor": "fixture-secret\n"}, "prohibited control"),
                ({"next_cursor": "\ud800"}, "invalid Unicode"),
            ):
                with self.subTest(message=message):
                    server.requests.clear()
                    set_json_response(server, "/items", document)
                    code, stdout, stderr = run_cli("--paginate", definition)
                    self.assertEqual(code, 1)
                    self.assertIn(message, stderr)
                    self.assertIn("Root: object", stdout)
                    self.assertIn(
                        "0 pages completed | 1 failed | stop: validation failure",
                        stdout,
                    )
                    self.assertNotIn("fixture-secret", stdout + stderr)
                    self.assertNotIn("[NEXT]", stderr)
                    self.assertEqual(len(server.requests), 1)

    def test_requires_complete_valid_json_and_a_bounded_encoded_target(self):
        with loopback_server() as (server, url):
            for path, error in (
                ("/empty", "no validated JSON"),
                ("/broken-json", "invalid or unsupported JSON"),
                (
                    "/items?static=" + "x" * 8100,
                    "Encoded request target exceeds the 8 KiB limit",
                ),
            ):
                with self.subTest(error=error):
                    server.requests.clear()
                    set_json_response(server, "/items", {"next_cursor": "é" * 100})
                    definition = self.definition(url + path, max_pages=1)
                    code, stdout, stderr = run_cli(
                        "--paginate", definition, "--depth", "0"
                    )
                    self.assertEqual(code, 1)
                    self.assertIn(error, stderr)
                    self.assertIn(
                        "0 pages completed | 1 failed | stop: validation failure",
                        stdout,
                    )
                    self.assertEqual(len(server.requests), 1)

    def test_invalid_configuration_stops_before_networking(self):
        with loopback_server() as (server, url):
            for overrides, message in (
                ({"schema": "apiweave-workflow-v1"}, "apiweave-pagination-v1"),
                ({"extra": None}, "requires exactly"),
                ({"profile": "missing.json"}, "Could not read the profile file"),
                ({"method": "HEAD"}, "must be one of: GET"),
                (
                    {"headers": {"Authorization": "fixture-secret"}},
                    "credential-like name",
                ),
                ({"cursor_param": "x=\n"}, "query parameter name"),
                ({"cursor_param": "api_key"}, "credential-like name"),
                ({"cursor_pointer": "/~2"}, "invalid '~' escape"),
                ({"max_pages": True}, "integer between 1 and 8"),
                ({"max_pages": 0}, "integer between 1 and 8"),
                ({"max_pages": 9}, "integer between 1 and 8"),
                ({"params": [("tag", "x")] * 32}, "Reserve one of the 32"),
                ({"params": [("cursor", "fixture-secret")]}, "already exists"),
            ):
                with self.subTest(overrides=overrides):
                    code, stdout, stderr = run_cli(
                        "--paginate", self.definition(url + "/items", **overrides)
                    )
                    self.assertEqual((code, stdout), (2, ""))
                    self.assertIn(message, stderr)
                    self.assertNotIn("fixture-secret", stderr)
            for cursor_param, query in (
                ("cursor", "cu%72sor="),
                ("cursor", "%63ursor"),
                ("cursor", "tag=x;cur%73or=fixture-secret"),
                ("page;cursor", "page;cursor=initial"),
            ):
                with self.subTest(cursor_param=cursor_param, query=query):
                    code, stdout, stderr = run_cli(
                        "--paginate",
                        self.definition(
                            f"{url}/items?{query}", cursor_param=cursor_param
                        ),
                    )
                    self.assertEqual(server.requests, [])
                    self.assertEqual((code, stdout), (2, ""))
                    self.assertIn("already exists", stderr)
                    self.assertNotIn("fixture-secret", stderr)
            self.assertEqual(server.requests, [])

    def test_invalid_files_and_cli_options_fail_offline(self):
        with loopback_server() as (server, url):
            definition = self.definition(url + "/items")
            for args in (
                ("--timeout", "0"),
                ("--max-response-size", "17"),
                ("--depth", "11"),
                ("--max-items", "0"),
                ("--max-items", "1", "--max-items", "2"),
                ("--timeout", "1", "--timeout", "2"),
                ("--paginate", definition),
                ("--url", url),
                ("--show-body",),
                ("--json-path", ""),
            ):
                with self.subTest(args=args):
                    code, stdout, _ = run_cli("--paginate", definition, *args)
                    self.assertEqual((code, stdout), (2, ""))
            for body, message in (
                (
                    b'{"schema": "apiweave-pagination-v1", "schema": "apiweave-pagination-v1"}',
                    "valid, bounded UTF-8 JSON",
                ),
                (b" " * (128 * 1024 + 1), "128 KiB size limit"),
            ):
                Path(definition).write_bytes(body)
                code, stdout, stderr = run_cli("--paginate", definition)
                self.assertEqual((code, stdout), (2, ""))
                self.assertIn(message, stderr)
            self.assertEqual(server.requests, [])

    def test_http_failure_preserves_completed_page_and_never_redirects(self):
        with loopback_server() as (server, url):
            definition = self.definition(url + "/items")
            set_json_response(server, "/items", {"next_cursor": "second"})
            server.raw_responses["/items?cursor=second"] = (
                f"HTTP/1.1 302 Found\r\nLocation: {url}/other\r\n"
                "Content-Length: 0\r\nConnection: close\r\n\r\n"
            ).encode("ascii")
            code, stdout, stderr = run_cli("--paginate", definition)
            self.assertEqual(code, 1)
            self.assertIn("Redirects are not followed.", stderr)
            self.assertNotIn("/other", stderr)
            self.assertIn("Root: object", stdout)
            self.assertIn("1 page completed | 1 failed | stop: HTTP failure", stdout)
            self.assertEqual(
                [request[1].path for request in server.requests], ["/items", "/items"]
            )

    def test_diagnostic_failure_stops_requests_without_retrying_stream(self):
        with loopback_server() as (server, url):
            definition = self.definition(url + "/items")
            set_json_response(server, "/items", {"next_cursor": "second"})
            for writes, requests, counts in (
                (0, 0, ""),
                (2, 0, "0 pages completed | 1 failed"),
                (4, 0, "0 pages completed | 1 failed"),
                (6, 1, "1 page completed | 0 failed"),
                (10, 1, "1 page completed | 0 failed"),
            ):
                with self.subTest(writes=writes):
                    server.requests.clear()
                    stderr = LimitedStream(fail_after=writes)
                    with (
                        redirect_stdout(StringIO()) as stdout,
                        patch("sys.stderr", stderr),
                    ):
                        code = apiweave.main(("--paginate", definition))
                    self.assertEqual(code, 1)
                    self.assertEqual(stderr.writes, writes + 1)
                    self.assertEqual(len(server.requests), requests)
                    if counts:
                        self.assertIn(
                            f"{counts} | stop: diagnostic failure", stdout.getvalue()
                        )
                    else:
                        self.assertEqual(stdout.getvalue(), "")

    def test_presentation_failure_does_not_send_continuation(self):
        with loopback_server() as (server, url):
            definition = self.definition(url + "/items")
            set_json_response(server, "/items", {"next_cursor": "second"})
            with patch("apiweave.display_url_body", side_effect=BrokenPipeError()):
                code, stdout, stderr = run_cli("--paginate", definition)
            self.assertEqual(code, 1)
            self.assertIn("Could not write the response output", stderr)
            self.assertIn(
                "0 pages completed | 1 failed | stop: presentation failure", stdout
            )
            self.assertEqual(len(server.requests), 1)

    def test_existing_param_prefix_remains_usable(self):
        with loopback_server() as (server, url):
            code, _, stderr = run_cli("--url", url, "--pa", "tag=one")
            self.assertEqual(code, 0, stderr)
            self.assertEqual(server.requests[0][1].query, "tag=one")
