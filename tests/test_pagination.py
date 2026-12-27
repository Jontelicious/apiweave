import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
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


class OffsetPaginationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def definition(self, url, *, params=(), headers=None, method="GET", **overrides):
        profile = profile_payload(url, method=method)
        profile["request"]["params"] = list(params)
        if headers is not None:
            profile["request"]["headers"] = headers
        write_json(self.directory, "request-offset.json", profile)
        document = {
            "schema": "apiweave-offset-pagination-v1",
            "profile": "request-offset.json",
            "offset_param": "skip",
            "limit_param": "take",
            "start_offset": 0,
            "page_size": 2,
            "items_pointer": "/items",
            "total_pointer": "/totalResults",
            "max_pages": 3,
        }
        document.update(overrides)
        return write_json(self.directory, "paginate-offset.json", document)

    def assert_targets(self, server, *targets):
        self.assertEqual(
            [request[1].geturl() for request in server.requests], list(targets)
        )

    def test_partial_last_page_preserves_the_fixed_request_and_ignores_display_limits(
        self,
    ):
        with loopback_server() as (server, url):
            definition = self.definition(
                url + "/fixed/%2F?tag=in%2fline&tag=x;unrelated=y",
                params=(("tag", "first"), ("tag", "second")),
                headers={"X-Fixture": "fixed"},
                items_pointer="/page/data~1items",
                total_pointer="/meta/hidden/nested/total~0count",
            )
            static = "/fixed/%2F?tag=in%2fline&tag=x;unrelated=y&tag=first&tag=second"
            targets = [f"{static}&skip={offset}&take=2" for offset in (0, 2, 4)]
            for target, items in zip(targets, (["fixture-record", 2], [3, 4], [5])):
                set_json_response(
                    server,
                    target,
                    {
                        "page": {"data/items": items},
                        "meta": {"hidden": {"nested": {"total~count": 5}}},
                    },
                )
            code, stdout, stderr = run_cli(
                "--paginate",
                definition,
                "--depth",
                "3",
                "--max-items",
                "1",
                "--timeout",
                "2",
                "--max-response-size",
                "1",
            )
            self.assertEqual(code, 0, stderr)
            self.assert_targets(server, *targets)
            for method, _, headers, body in server.requests:
                self.assertEqual((method, body), ("GET", b""))
                self.assertEqual(headers["Host"], url.removeprefix("http://"))
                self.assertEqual(headers["X-Fixture"], "fixed")
            self.assertIn(
                "PAGINATION SUMMARY | 3 pages completed | 0 failed | stop: end of collection",
                stdout,
            )
            self.assertEqual(stdout.count("Root: object"), 3)
            self.assertEqual(stdout.count("item limit; 1 item not shown"), 2)
            self.assertEqual(stdout.count('"/page/data~1items/0"'), 3)
            self.assertNotIn('"/page/data~1items/1"', stdout)
            self.assertNotIn("total~count", stdout)
            self.assertEqual(stderr.count("[NEXT] Continuation available"), 2)
            for value in (static, "skip=", "take=", "fixture-record"):
                self.assertNotIn(value, stderr)
                self.assertNotIn(value, repr(apiweave.parse_pagination(definition)))

    def test_page_limit_and_nonzero_start(self):
        with loopback_server() as (server, url):
            targets = ("/items?skip=2&take=2", "/items?skip=4&take=2")
            set_json_response(server, targets[0], {"items": [3, 4], "totalResults": 5})
            set_json_response(server, targets[1], {"items": [5], "totalResults": 5})
            for max_pages, reason, pages in (
                (1, "page limit reached", "1 page"),
                (2, "end of collection", "2 pages"),
            ):
                with self.subTest(max_pages=max_pages):
                    server.requests.clear()
                    definition = self.definition(
                        url + "/items", start_offset=2, max_pages=max_pages
                    )
                    code, stdout, stderr = run_cli("--paginate", definition)
                    self.assertEqual(code, 0, stderr)
                    self.assertIn(
                        f"{pages} completed | 0 failed | stop: {reason}", stdout
                    )
                    self.assert_targets(server, *targets[:max_pages])
                    self.assertNotIn("complete collection", stdout + stderr)

    def test_empty_collection_and_offsets_at_or_beyond_total(self):
        with loopback_server() as (server, url):
            for offset, total in ((0, 0), (5, 5), (8, 5), (2**63 - 1, 2**63 - 1)):
                with self.subTest(offset=offset, total=total):
                    server.requests.clear()
                    target = f"/items?skip={offset}&take=1000"
                    set_json_response(
                        server, target, {"items": [], "totalResults": total}
                    )
                    definition = self.definition(
                        url + "/items", start_offset=offset, page_size=1000, max_pages=1
                    )
                    code, stdout, stderr = run_cli("--paginate", definition)
                    self.assertEqual(code, 0, stderr)
                    self.assertIn(
                        "1 page completed | 0 failed | stop: end of collection", stdout
                    )
                    self.assert_targets(server, target)

    def test_invalid_definition_fields_and_profiles_fail_offline(self):
        with loopback_server() as (server, url):
            for overrides, message in (
                ({"extra": None}, "requires exactly"),
                ({"profile": False}, "requires a profile file path"),
                ({"profile": "missing.json"}, "Could not read the profile file"),
                ({"method": "HEAD"}, "must be one of: GET"),
                ({"offset_param": "take"}, "must be distinct"),
                ({"offset_param": ""}, "valid nonempty query parameter name"),
                ({"limit_param": "x=\n"}, "valid nonempty query parameter name"),
                ({"limit_param": 2}, "valid nonempty query parameter name"),
                ({"offset_param": "api_key"}, "credential-like name"),
                ({"limit_param": "authorization"}, "credential-like name"),
                ({"items_pointer": "/~2"}, "invalid '~' escape"),
                ({"items_pointer": 0}, "valid Unicode JSON Pointer string"),
                ({"total_pointer": "items"}, "empty or start with '/'"),
                ({"total_pointer": "/\ud800"}, "valid Unicode JSON Pointer string"),
            ):
                with self.subTest(overrides=overrides):
                    code, stdout, stderr = run_cli(
                        "--paginate", self.definition(url + "/items", **overrides)
                    )
                    self.assertEqual((code, stdout), (2, ""))
                    self.assertIn(message, stderr)
            definition = self.definition(url + "/items")
            path = Path(definition)
            document = path.read_text(encoding="utf-8")
            for field in json.loads(document):
                with self.subTest(missing=field):
                    fields = json.loads(document)
                    del fields[field]
                    path.write_text(json.dumps(fields), encoding="utf-8")
                    code, stdout, stderr = run_cli("--paginate", definition)
                    self.assertEqual((code, stdout), (2, ""))
                    self.assertIn("requires exactly", stderr)
            for data, message in (
                (
                    document.replace(
                        '"start_offset": 0', '"start_offset": 0, "start_offset": 1'
                    ),
                    "valid, bounded UTF-8 JSON",
                ),
                (" " * (128 * 1024 + 1), "128 KiB size limit"),
            ):
                path.write_text(data, encoding="utf-8")
                code, stdout, stderr = run_cli("--paginate", definition)
                self.assertEqual((code, stdout), (2, ""))
                self.assertIn(message, stderr)
            self.assert_targets(server)

    def test_invalid_numbers_and_scheduled_offset_overflow_fail_offline(self):
        with loopback_server() as (server, url):
            for field, values in (
                ("start_offset", (True, 1.0, "1", -1, 2**63)),
                ("page_size", (True, 1.0, "1", 0, 1001)),
                ("max_pages", (True, 1.0, "1", 0, 9)),
            ):
                for value in values:
                    with self.subTest(field=field, value=value):
                        definition = self.definition(url + "/items", **{field: value})
                        code, stdout, stderr = run_cli("--paginate", definition)
                        self.assertEqual((code, stdout), (2, ""))
                        self.assertIn(f"{field} must be", stderr)
            definition = self.definition(url + "/items", start_offset=2**63 - 2)
            code, stdout, stderr = run_cli("--paginate", definition)
            self.assertEqual((code, stdout), (2, ""))
            self.assertIn(
                "highest scheduled offset exceeds the signed 64-bit range", stderr
            )
            self.assert_targets(server)

    def test_query_collisions_and_count_reservation_fail_offline(self):
        with loopback_server() as (server, url):
            for query, overrides in (
                ("", {"params": [("skip", "fixture-secret")]}),
                ("", {"params": [("take", "fixture-secret")]}),
                ("?%73kip", {}),
                ("?tag=x;ta%6be=fixture-secret", {}),
                ("?tag;take=fixture-secret", {"limit_param": "tag;take"}),
            ):
                with self.subTest(query=query, overrides=overrides):
                    definition = self.definition(url + "/items" + query, **overrides)
                    code, stdout, stderr = run_cli("--paginate", definition)
                    self.assertEqual((code, stdout), (2, ""))
                    self.assertIn("already exists", stderr)
                    self.assertNotIn("fixture-secret", stderr)
            params = [("tag", "x")] * 31
            definition = self.definition(url + "/items", params=params)
            code, stdout, stderr = run_cli("--paginate", definition)
            self.assertEqual((code, stdout), (2, ""))
            self.assertIn("Reserve two of the 32", stderr)
            self.assert_targets(server)
            target = "/items?" + "tag=x&" * 30 + "skip=0&take=2"
            set_json_response(server, target, {"items": [], "totalResults": 0})
            definition = self.definition(url + "/items", params=params[:30])
            code, _, stderr = run_cli("--paginate", definition)
            self.assertEqual(code, 0, stderr)
            self.assert_targets(server, target)

    def test_largest_scheduled_encoded_target_is_checked_offline(self):
        with loopback_server() as (server, url):
            # The first target fits exactly; the next offset adds one digit.
            tag = "x" * (8192 - len("/items?tag=&skip=9&take=1"))
            definition = self.definition(
                url + "/items",
                params=[("tag", tag)],
                start_offset=9,
                page_size=1,
                max_pages=2,
            )
            code, stdout, stderr = run_cli("--paginate", definition)
            self.assertEqual((code, stdout), (2, ""))
            self.assertIn("Encoded request target exceeds the 8 KiB limit", stderr)
            self.assert_targets(server)

    def test_invalid_response_pointers_and_counts_fail_fast(self):
        with loopback_server() as (server, url):
            target = "/items?skip=2&take=2"
            definition = self.definition(url + "/items", start_offset=2)
            for payload, message in (
                ({"totalResults": 4}, "does not resolve"),
                ({"items": []}, "does not resolve"),
                (
                    {"items": {"fixture-secret": 1}, "totalResults": 4},
                    "must resolve to an array",
                ),
                *(
                    (
                        {"items": [], "totalResults": total},
                        "nonnegative signed 64-bit integer",
                    )
                    for total in (None, True, 4.0, "fixture-secret", -1, 2**63)
                ),
                *(
                    (
                        {"items": items, "totalResults": total},
                        "Page item count does not match",
                    )
                    for items, total in (
                        ([3, 4, 5], 5),
                        ([3], 5),
                        ([], 5),
                        ([3], 2),
                        ([3], 1),
                    )
                ),
            ):
                with self.subTest(payload=payload):
                    server.requests.clear()
                    set_json_response(server, target, payload)
                    code, stdout, stderr = run_cli(
                        "--paginate", definition, "--depth", "0", "--max-items", "1"
                    )
                    self.assertEqual(code, 1)
                    self.assertIn(message, stderr)
                    self.assertIn(
                        "0 pages completed | 1 failed | stop: validation failure",
                        stdout,
                    )
                    self.assertNotIn("fixture-secret", stderr)
                    self.assertNotIn("[NEXT]", stderr)
                    self.assert_targets(server, target)

    def test_invalid_final_page_is_not_counted_as_complete(self):
        with loopback_server() as (server, url):
            definition = self.definition(url + "/broken-json", max_pages=2)
            first = "/broken-json?skip=0&take=2"
            final = "/broken-json?skip=2&take=2"
            set_json_response(server, first, {"items": [1, 2], "totalResults": 5})
            for payload, message in (
                (None, "Response contained invalid or unsupported JSON"),
                ({"items": [3, 4], "totalResults": 4}, "Reported total changed"),
                ({"items": [3], "totalResults": 5}, "Page item count does not match"),
            ):
                with self.subTest(message=message):
                    server.requests.clear()
                    if payload is not None:
                        set_json_response(server, final, payload)
                    code, stdout, stderr = run_cli("--paginate", definition)
                    self.assertEqual(code, 1)
                    self.assertIn(f"Page 2 failed: {message}", stderr)
                    self.assertIn(
                        "1 page completed | 1 failed | stop: validation failure", stdout
                    )
                    self.assert_targets(server, first, final)

    def test_http_failure_preserves_completed_page_without_following_redirect(self):
        with loopback_server() as (server, url):
            definition = self.definition(url + "/items")
            first = "/items?skip=0&take=2"
            second = "/items?skip=2&take=2"
            set_json_response(server, first, {"items": [1, 2], "totalResults": 5})
            server.raw_responses[second] = (
                f"HTTP/1.1 302 Found\r\nLocation: {url}/other\r\n"
                "Content-Length: 0\r\nConnection: close\r\n\r\n"
            ).encode("ascii")
            code, stdout, stderr = run_cli("--paginate", definition)
            self.assertEqual(code, 1)
            self.assertIn("Redirects are not followed.", stderr)
            self.assertNotIn("/other", stderr)
            self.assertIn("1 page completed | 1 failed | stop: HTTP failure", stdout)
            self.assert_targets(server, first, second)

    def test_diagnostic_and_presentation_failures_block_continuation(self):
        with loopback_server() as (server, url):
            definition = self.definition(url + "/items")
            first = "/items?skip=0&take=2"
            set_json_response(server, first, {"items": [1, 2], "totalResults": 3})
            stderr = LimitedStream(fail_after=6)
            with redirect_stdout(StringIO()) as stdout, patch("sys.stderr", stderr):
                code = apiweave.main(("--paginate", definition))
            self.assertEqual((code, stderr.writes), (1, 7))
            self.assertIn(
                "1 page completed | 0 failed | stop: diagnostic failure",
                stdout.getvalue(),
            )
            self.assert_targets(server, first)

            server.requests.clear()
            with patch("apiweave.display_url_body", side_effect=BrokenPipeError()):
                code, stdout, stderr = run_cli("--paginate", definition)
            self.assertEqual(code, 1)
            self.assertIn("Could not write the response output", stderr)
            self.assertIn(
                "0 pages completed | 1 failed | stop: presentation failure", stdout
            )
            self.assert_targets(server, first)

    def test_buffered_page_flush_failure_stops_both_schemas(self):
        class BufferedOutput(StringIO):
            def __init__(self, failed_page):
                super().__init__()
                self.failed_page = failed_page
                self.reports_at_flush = []

            def flush(self):
                self.reports_at_flush.append(self.getvalue().count("Root: object"))
                if len(self.reports_at_flush) == self.failed_page:
                    raise BrokenPipeError()

        with loopback_server() as (server, url):
            offset = self.definition(url + "/items")
            cursor = write_json(
                self.directory,
                "paginate-cursor.json",
                {
                    "schema": "apiweave-pagination-v1",
                    "profile": "request-offset.json",
                    "cursor_param": "cursor",
                    "cursor_pointer": "/next_cursor",
                    "max_pages": 3,
                },
            )
            for definition, targets in (
                (cursor, ("/items", "/items?cursor=page-2", "/items?cursor=page-3")),
                (offset, tuple(f"/items?skip={skip}&take=2" for skip in (0, 2, 4))),
            ):
                for target, next_cursor in zip(targets, ("page-2", "page-3", None)):
                    set_json_response(
                        server,
                        target,
                        {
                            "items": [1, 2],
                            "totalResults": 6,
                            "next_cursor": next_cursor,
                        },
                    )
                for failed_page, completed in ((1, "0 pages"), (2, "1 page")):
                    with self.subTest(definition=definition, failed_page=failed_page):
                        server.requests.clear()
                        stdout = BufferedOutput(failed_page)
                        with (
                            redirect_stdout(stdout),
                            redirect_stderr(StringIO()) as stderr,
                        ):
                            code = apiweave.main(("--paginate", definition))
                        self.assert_targets(server, *targets[:failed_page])
                        self.assertEqual(
                            stdout.reports_at_flush, list(range(1, failed_page + 1))
                        )
                        self.assertEqual(code, 1)
                        self.assertIn(
                            f"Page {failed_page} failed: Could not write the response output",
                            stderr.getvalue(),
                        )
                        self.assertIn(
                            f"{completed} completed | 1 failed | stop: presentation failure",
                            stdout.getvalue(),
                        )
