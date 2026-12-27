import errno
import json
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qsl

from test_url_request import BrokenStream, LimitedStream, loopback_server, run_cli

import apiweave


def write_json(directory, name, payload):
    path = Path(directory) / name
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return str(path)


def profile_payload(url, *, method="GET"):
    return {
        "schema": "apiweave-request-v1",
        "request": {"method": method, "url": url, "params": [], "headers": {}},
    }


def workflow_payload(*steps, schema="apiweave-workflow-v1"):
    return {"schema": schema, "steps": list(steps)}


class WorkflowModeTests(unittest.TestCase):
    def write_workflow(self, directory, url, *, second_url=None):
        write_json(directory, "request-alpha.json", profile_payload(url))
        write_json(
            directory,
            "request-beta.json",
            profile_payload(second_url or url),
        )
        return write_json(
            directory,
            "workflow.json",
            workflow_payload(
                {"id": "alpha", "profile": "request-alpha.json"},
                {"id": "beta", "profile": "request-beta.json"},
            ),
        )

    def test_two_steps_run_in_declared_order_with_one_request_each(self):
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            workflow = self.write_workflow(directory, url)
            code, stdout, stderr = run_cli("--workflow", workflow)
            self.assertEqual(code, 0, stderr)
            # Exactly one request per executed step, in declared order.
            self.assertEqual(
                [(request[0], request[1].path) for request in server.requests],
                [("GET", "/"), ("GET", "/")],
            )
            # The banner is rendered once for the whole workflow, each step
            # reports its request and inspection lines, and rendering stays
            # structural (values stay off stdout).
            self.assertEqual(stderr.count("APIWeave v"), 1)
            self.assertIn(f"[STEP 1/2] alpha\n[REQUEST] GET {url}\n", stderr)
            self.assertIn(f"[STEP 2/2] beta\n[REQUEST] GET {url}\n", stderr)
            self.assertNotIn("[BIND]", stderr)
            self.assertIn("Step 1/2 'alpha' completed", stderr)
            self.assertIn("Step 2/2 'beta' completed", stderr)
            self.assertIn("Root: object (1 field)", stdout)
            self.assertNotIn("fixture-body-value", stdout)
            self.assertIn("2 steps | 2 completed | 0 failed | 0 unexecuted", stdout)

    def test_relative_profile_paths_resolve_against_the_workflow_directory(self):
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            # The workflow lives in a subdirectory; resolution must use that
            # directory rather than the process working directory.
            nested = Path(directory) / "nested"
            nested.mkdir()
            workflow = self.write_workflow(nested, url)
            code, _stdout, stderr = run_cli("--workflow", workflow)
            self.assertEqual(code, 0, stderr)
            self.assertEqual(len(server.requests), 2)

    def test_failed_banner_or_announcement_aborts_before_the_request(self):
        """R2-01/R3-01: a failed workflow diagnostic aborts cleanly and offline."""
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            workflow = self.write_workflow(directory, url)
            with (
                redirect_stdout(StringIO()) as stdout,
                patch("sys.stderr", BrokenStream()),
            ):
                code = apiweave.main(("--workflow", workflow))
            self.assertEqual(code, 1)
            self.assertEqual(server.requests, [])
            self.assertEqual(stdout.getvalue(), "")

            for fail_after in (2, 4):
                with self.subTest(fail_after=fail_after):
                    stderr = LimitedStream(fail_after=fail_after)
                    with (
                        redirect_stdout(StringIO()) as stdout,
                        patch("sys.stderr", stderr),
                    ):
                        code = apiweave.main(("--workflow", workflow))
                    self.assertEqual(code, 1)
                    self.assertEqual(server.requests, [])
                    self.assertEqual(stderr.writes, fail_after + 1)
                    self.assertIn(
                        "2 steps | 0 completed | 1 failed | 1 unexecuted",
                        stdout.getvalue(),
                    )

    def test_mid_workflow_diagnostic_failure_stops_later_requests(self):
        """R4: once stderr fails, later steps stay unexecuted and unsent."""
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            workflow = self.write_workflow(directory, url)
            stderr = LimitedStream(fail_after=6)
            with redirect_stdout(StringIO()) as stdout, patch("sys.stderr", stderr):
                code = apiweave.main(("--workflow", workflow))
            # The completed step keeps its outcome; the diagnostic stream
            # failure stopped every later request before it was sent.
            self.assertEqual(code, 1)
            self.assertEqual(len(server.requests), 1)
            self.assertIn(
                "2 steps | 1 completed | 0 failed | 1 unexecuted", stdout.getvalue()
            )
            # Banner, STEP, and REQUEST (2 writes each) succeeded. The first INSPECT
            # failed once, and no later write touched the broken stream.
            self.assertEqual(stderr.writes, 7)

    def test_fail_fast_stops_after_the_first_failure(self):
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            workflow = self.write_workflow(directory, url + "/missing")
            code, stdout, stderr = run_cli("--workflow", workflow)
            self.assertEqual(code, 1)
            # Exactly one request was sent; the second step never executed.
            self.assertEqual(len(server.requests), 1)
            self.assertIn("Request returned HTTP 404", stderr)
            self.assertIn("Step 1/2 'alpha' failed", stderr)
            self.assertIn("2 steps | 0 completed | 1 failed | 1 unexecuted", stdout)

    def test_general_http_success_semantics(self):
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            # Valid HTML, plain text, HTTP 204, an empty 200 JSON body, and a
            # JSON null are all successful steps; every later step runs.
            server.raw_responses["/html"] = (
                b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                b"Content-Type: text/html\r\nContent-Length: 14\r\n\r\n"
                b"<html>fixture</html>"
            )
            server.raw_responses["/plain"] = (
                b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                b"Content-Type: text/plain\r\nContent-Length: 5\r\n\r\nhello"
            )
            server.raw_responses["/null"] = (
                b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                b"Content-Type: application/json\r\nContent-Length: 4\r\n\r\nnull"
            )
            steps = [
                ("alpha", "/html"),
                ("beta", "/plain"),
                ("gamma", "/no-content"),
                ("delta", "/empty"),
                ("epsilon", "/null"),
            ]
            for identifier, path in steps:
                write_json(
                    directory, f"request-{identifier}.json", profile_payload(url + path)
                )
            workflow = write_json(
                directory,
                "workflow.json",
                workflow_payload(
                    *[
                        {"id": identifier, "profile": f"request-{identifier}.json"}
                        for identifier, _path in steps
                    ]
                ),
            )
            code, stdout, stderr = run_cli("--workflow", workflow)
            self.assertEqual(code, 0, stderr)
            self.assertEqual(len(server.requests), 5)
            self.assertIn("Step 5/5 'epsilon' completed", stderr)
            self.assertIn("5 steps | 5 completed | 0 failed | 0 unexecuted", stdout)
            # Structural JSON output appears when validated JSON is
            # available; the JSON null step reports its document type.
            self.assertIn("null", stdout)
            # Non-JSON steps do not render response values.
            self.assertNotIn("<html>fixture</html>", stdout)
            self.assertNotIn("hello", stdout)

    def test_head_steps_complete_on_the_2xx_status_alone(self):
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            write_json(
                directory, "request-probe.json", profile_payload(url, method="HEAD")
            )
            workflow = write_json(
                directory,
                "workflow.json",
                workflow_payload({"id": "probe", "profile": "request-probe.json"}),
            )
            code, stdout, stderr = run_cli("--workflow", workflow)
            self.assertEqual(code, 0, stderr)
            self.assertEqual(server.requests[0][0], "HEAD")
            self.assertIn("1 steps | 1 completed | 0 failed | 0 unexecuted", stdout)

    def test_reuses_json_and_response_size_protections(self):
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            # A 2xx response with malformed declared JSON fails ingestion
            # while its metadata stays available.
            workflow = self.write_workflow(directory, url + "/broken-json")
            code, _stdout, stderr = run_cli("--workflow", workflow)
            self.assertEqual(code, 1)
            self.assertIn("200 OK", stderr)
            self.assertIn("invalid or unsupported JSON", stderr)
            self.assertIn("2 steps | 0 completed | 1 failed | 1 unexecuted", _stdout)

            # A body over the response-size limit fails before JSON parsing.
            server.raw_responses["/huge"] = (
                b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                b"Content-Type: application/json\r\n\r\n"
                + b'{"value":"'
                + b"x" * (1024 * 1024 + 1)
                + b'"}'
            )
            server.requests.clear()
            workflow = self.write_workflow(directory, url + "/huge")
            code, _stdout, stderr = run_cli("--workflow", workflow)
            self.assertEqual(code, 1)
            self.assertIn("exceeds the 1 MiB limit", stderr)
            self.assertNotIn("invalid or unsupported JSON", stderr)

    def test_display_limits_do_not_hide_malformed_json_in_omitted_entry(self):
        with TemporaryDirectory() as directory, loopback_server() as (server, url):
            workflow = self.write_workflow(
                directory, url + "/users", second_url=url + "/posts"
            )
            args = ("--workflow", workflow, "--depth", "1", "--max-items", "1")
            set_json_response(server, "/users", [{"id": 42}, {"hidden": {"id": 43}}])
            code, stdout, stderr = run_cli(*args)
            self.assertEqual(code, 0, stderr)
            self.assertIn("item limit; 1 item not shown", stdout)

            server.requests.clear()
            server.raw_responses["/users"] = server.raw_responses["/users"].replace(
                b'"id": 43', b'"id":'
            )
            code, stdout, stderr = run_cli(*args)
            self.assertEqual(code, 1)
            self.assertIn("200 OK", stderr)
            self.assertIn(
                "Step 1/2 'alpha' failed: Response contained invalid or unsupported JSON.",
                stderr,
            )
            self.assertEqual(
                stdout,
                "WORKFLOW SUMMARY | 2 steps | 0 completed | 1 failed | 1 unexecuted\n",
            )
            self.assertEqual(
                [request[1].path for request in server.requests], ["/users"]
            )

    def test_output_write_failure_stops_the_workflow_in_a_controlled_way(self):
        """R1-04: the workflow reports a presentation failure, exit nonzero."""
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            workflow = self.write_workflow(directory, url)
            with patch(
                "apiweave.display_url_body",
                side_effect=BrokenPipeError(errno.EPIPE, "Broken pipe"),
            ):
                code, _stdout, stderr = run_cli("--workflow", workflow)
            self.assertEqual(code, 1)
            self.assertIn(
                "Step 1/2 'alpha' failed: Could not write the response output: "
                "Broken pipe",
                stderr,
            )
            self.assertNotIn("Traceback", stderr)
            self.assertEqual(len(server.requests), 1)

    def test_transport_failure_stops_the_workflow(self):
        with (
            TemporaryDirectory() as directory,
        ):
            # No server: both steps target a closed loopback port.
            closed = "http://127.0.0.1:1/"
            workflow = self.write_workflow(directory, closed)
            code, stdout, stderr = run_cli("--workflow", workflow)
            self.assertEqual(code, 1)
            self.assertIn("HTTP transport failed", stderr)
            self.assertIn("2 steps | 0 completed | 1 failed | 1 unexecuted", stdout)

    def test_shared_options_use_the_established_bounds(self):
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            workflow = self.write_workflow(directory, url)
            for args, message in (
                (("--timeout", "0"), "--timeout must be between 0.1 and 60 seconds"),
                (("--timeout", "61"), "--timeout must be between 0.1 and 60 seconds"),
                (
                    ("--max-response-size", "0"),
                    "--max-response-size must be between 1 and 16 MiB",
                ),
                (
                    ("--max-response-size", "17"),
                    "--max-response-size must be between 1 and 16 MiB",
                ),
                (("--timeout", "1", "--timeout", "2"), "only once"),
                (("--depth", "-1"), "--depth must be between 0 and 10"),
                (("--depth", "11"), "--depth must be between 0 and 10"),
                (("--max-items", "0"), "--max-items must be between 1 and 1000"),
                (("--max-items", "1001"), "--max-items must be between 1 and 1000"),
                (("--depth", "0", "--depth", "1"), "only once"),
                (("--max-items", "1", "--max-items", "2"), "only once"),
                (("--show-body",), "--workflow accepts only"),
                (("--show-headers",), "--workflow accepts only"),
                (("--save-response", "out.json"), "--workflow accepts only"),
                (("--json-path", "/a"), "--workflow accepts only"),
                (("--ca-bundle", "ca.pem"), "--workflow accepts only"),
            ):
                with self.subTest(args=args):
                    code, _stdout, stderr = run_cli("--workflow", workflow, *args)
                    self.assertEqual((code, _stdout), (2, ""))
                    self.assertIn(message, stderr)
                    self.assertEqual(server.requests, [])
            # --workflow is a mode and cannot combine with other modes.
            code, _stdout, stderr = run_cli(
                "--url", "http://127.0.0.1:1/", "--workflow", workflow
            )
            self.assertEqual((code, _stdout), (2, ""))
            self.assertIn("invalid use of --workflow", stderr)

    def test_shared_options_are_accepted(self):
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            workflow = self.write_workflow(directory, url)
            code, _stdout, stderr = run_cli(
                "--workflow", workflow, "--timeout", "5", "--max-response-size", "2"
            )
            self.assertEqual(code, 0, stderr)
            self.assertEqual(len(server.requests), 2)


class WorkflowValidationTests(unittest.TestCase):
    """Invalid workflow configuration fails before any network activity."""

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.directory_path = Path(self.directory.name)

    def invalid(self, document):
        workflow = write_json(self.directory_path, "workflow.json", document)
        code, _stdout, stderr = run_cli("--workflow", workflow)
        return code, stderr

    def test_document_shape_and_bounds(self):
        cases = (
            ({"schema": "apiweave-workflow-v1", "steps": []}, "between 1 and 8 steps"),
            (
                {"schema": "apiweave-workflow-v1", "steps": [{"id": "a"}]},
                "exactly the fields id and profile",
            ),
            (
                {
                    "schema": "apiweave-workflow-v1",
                    "steps": [{"id": "a", "profile": "p.json", "extra": 1}],
                },
                "exactly the fields id and profile",
            ),
            (
                {"schema": "apiweave-workflow-v1", "steps": "nope"},
                "between 1 and 8 steps",
            ),
            (
                {
                    "schema": "apiweave-workflow-v1",
                    "steps": [{"id": "a", "profile": "p.json"}] * 9,
                },
                "between 1 and 8 steps",
            ),
            (
                {"schema": "apiweave-request-v1", "steps": []},
                "Expected an apiweave-workflow-v1 workflow schema",
            ),
            (
                {"schema": "apiweave-workflow-v1", "steps": [], "extra": True},
                "exactly the fields schema and steps",
            ),
            ([], "Workflow must contain a JSON object"),
        )
        for document, message in cases:
            with self.subTest(document=document):
                code, stderr = self.invalid(document)
                self.assertEqual(code, 2)
                self.assertIn(message, stderr)

    def test_step_identifier_rules(self):
        for identifier in (
            "",
            "../escape",
            "a/b",
            "a b",
            ".",
            "..",
            "x" * 65,
            "\u00e9",
        ):
            with self.subTest(identifier=identifier):
                code, stderr = self.invalid(
                    workflow_payload({"id": identifier, "profile": "p.json"})
                )
                self.assertEqual(code, 2)
                self.assertIn("id must be", stderr)

    def test_duplicate_and_oversized_identifiers_stay_out_of_diagnostics(self):
        # R1-01: invalid, duplicated, and oversized identifiers are reported
        # by step number only, never as unvalidated terminal text, and never
        # after any network activity.
        with loopback_server() as (server, url):
            write_json(self.directory_path, "request-a.json", profile_payload(url))
            cases = (
                # Duplicate valid identifiers.
                (
                    workflow_payload(
                        {"id": "first-step", "profile": "request-a.json"},
                        {"id": "first-step", "profile": "request-a.json"},
                    ),
                    "repeats a step id",
                    "first-step",
                ),
                # Duplicate invalid identifiers containing control characters.
                (
                    workflow_payload(
                        {"id": "bad\x1b[31m", "profile": "request-a.json"},
                        {"id": "bad\x1b[31m", "profile": "request-a.json"},
                    ),
                    "id must be",
                    "\x1b",
                ),
                # Oversized identifiers.
                (
                    workflow_payload({"id": "x" * 65, "profile": "request-a.json"}),
                    "id must be",
                    "x" * 65,
                ),
                (
                    workflow_payload({"id": "y" * 4096, "profile": "request-a.json"}),
                    "id must be",
                    "y" * 4096,
                ),
            )
            for document, message, forbidden in cases:
                with self.subTest(forbidden=forbidden[:12]):
                    code, stderr = self.invalid(document)
                    self.assertEqual(code, 2)
                    self.assertIn(message, stderr)
                    self.assertNotIn(forbidden, stderr)
                    self.assertEqual(server.requests, [])

    def test_missing_or_invalid_profile_fails_before_any_request(self):
        with loopback_server() as (server, url):
            # The second step references a profile that does not exist.
            write_json(self.directory_path, "request-alpha.json", profile_payload(url))
            workflow = write_json(
                self.directory_path,
                "workflow.json",
                workflow_payload(
                    {"id": "alpha", "profile": "request-alpha.json"},
                    {"id": "beta", "profile": "request-beta.json"},
                ),
            )
            code, _stdout, stderr = run_cli("--workflow", workflow)
            self.assertEqual((code, _stdout), (2, ""))
            self.assertIn("Could not read the profile file", stderr)
            self.assertEqual(server.requests, [])

            # A POST profile is outside the initial GET and HEAD methods.
            write_json(
                self.directory_path,
                "request-post.json",
                profile_payload(url, method="POST"),
            )
            workflow = write_json(
                self.directory_path,
                "workflow.json",
                workflow_payload({"id": "poster", "profile": "request-post.json"}),
            )
            code, _stdout, stderr = run_cli("--workflow", workflow)
            self.assertEqual((code, _stdout), (2, ""))
            self.assertIn("must be one of: GET, HEAD", stderr)
            self.assertEqual(server.requests, [])

    def test_cross_origin_workflows_are_rejected(self):
        with loopback_server() as (server, url):
            workflow = write_json(
                self.directory_path,
                "workflow.json",
                workflow_payload(
                    {"id": "alpha", "profile": "request-alpha.json"},
                    {"id": "beta", "profile": "request-beta.json"},
                ),
            )
            write_json(self.directory_path, "request-alpha.json", profile_payload(url))
            write_json(self.directory_path, "request-beta.json", profile_payload(url))
            self.assertEqual(run_cli("--workflow", workflow)[0], 0)
            server.requests.clear()
            write_json(
                self.directory_path,
                "request-beta.json",
                profile_payload(url.replace("127.0.0.1", "localhost")),
            )
            code, _stdout, stderr = run_cli("--workflow", workflow)
            self.assertEqual((code, _stdout), (2, ""))
            self.assertIn("must share one origin", stderr)
            self.assertEqual(server.requests, [])


class WorkflowOriginTests(unittest.TestCase):
    def test_step_origin_normalizes_the_effective_port(self):
        target, _path = apiweave.url_request_target("http://localhost/", ())
        self.assertEqual(apiweave.workflow_origin(target), ("http", "localhost", 80))
        target, _path = apiweave.url_request_target("https://localhost:8443/x", ())
        self.assertEqual(apiweave.workflow_origin(target), ("https", "localhost", 8443))

    def test_equivalent_ipv6_literal_spellings_share_one_origin(self):
        # No live IPv6 connectivity is needed: only the canonical spelling
        # of the validated literal matters.
        expanded, _path = apiweave.url_request_target(
            "http://[2001:0db8:0000:0000:0000:0000:0000:0001]:8080/x", ()
        )
        compressed, _path = apiweave.url_request_target(
            "http://[2001:db8::1]:8080/x", ()
        )
        self.assertEqual(
            apiweave.workflow_origin(expanded), apiweave.workflow_origin(compressed)
        )
        self.assertEqual(apiweave.workflow_origin(compressed)[1], "2001:db8::1")

    def test_different_hosts_stay_different_origins(self):
        expanded, _path = apiweave.url_request_target(
            "http://[2001:db8:0:0:0:0:0:2]/", ()
        )
        compressed, _path = apiweave.url_request_target("http://[2001:db8::1]/", ())
        self.assertNotEqual(
            apiweave.workflow_origin(expanded), apiweave.workflow_origin(compressed)
        )

    def test_port_and_scheme_differences_stay_different_origins(self):
        plain, _path = apiweave.url_request_target("http://localhost/", ())
        tls, _path = apiweave.url_request_target("https://localhost/", ())
        self.assertNotEqual(
            apiweave.workflow_origin(plain), apiweave.workflow_origin(tls)
        )


def set_json_response(server, path, value):
    server.raw_responses[path] = (
        b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: application/json\r\n\r\n"
        + json.dumps(value).encode("ascii")
    )


class DependentWorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def write_profile(self, name, url, *, method="GET", params=()):
        profile = profile_payload(url, method=method)
        profile["request"]["params"] = list(params)
        write_json(self.directory, f"request-{name}.json", profile)

    def steps(self, url, *names):
        for name in names:
            self.write_profile(name, f"{url}/{name}")
        return [{"id": name, "profile": f"request-{name}.json"} for name in names]

    def write_workflow(self, steps, schema="apiweave-workflow-v2"):
        return write_json(
            self.directory, "workflow.json", workflow_payload(*steps, schema=schema)
        )

    def test_example_binds_user_id_to_posts(self):
        examples = Path(__file__).resolve().parents[1] / "examples"
        document = json.loads((examples / "workflow-user-posts.json").read_bytes())
        with loopback_server() as (server, url):
            for step in document["steps"]:
                filename = step["profile"]
                profile = json.loads((examples / filename).read_bytes())
                target = profile["request"]["url"]
                profile["request"]["url"] = url + target.removeprefix(
                    "https://jsonplaceholder.typicode.com"
                )
                write_json(self.directory, filename, profile)
            workflow = write_json(self.directory, "workflow.json", document)
            set_json_response(server, "/users", [{"id": 42}])
            set_json_response(server, "/posts", [{"userId": 42}])
            code, stdout, stderr = run_cli("--workflow", workflow)
            self.assertEqual(code, 0, stderr)
            self.assertEqual(
                [
                    (method, target.path, target.query)
                    for method, target, _, _ in server.requests
                ],
                [("GET", "/users", ""), ("GET", "/posts", "userId=42")],
            )
            self.assertIn("2 steps | 2 completed | 0 failed | 0 unexecuted", stdout)

    def test_multiple_bindings_preserve_destination_and_static_query_order(self):
        with loopback_server() as (server, url):
            steps = self.steps(url, "users", "label", "probe", "tail")
            special = "fixture-value ä/?x=1&next=//other.invalid/# +%"
            self.write_profile(
                "probe",
                url + "/fixed/%2F?filter=inline?",
                method="HEAD",
                params=(("filter", "static"), ("filter", "again")),
            )
            set_json_response(
                server, "/users", [{"a/b": {"id": -(2**63), "empty": ""}}]
            )
            set_json_response(server, "/label", special)
            steps[2]["query_from"] = [
                {"name": "filter", "step": "label", "pointer": ""},
                {"name": "user", "step": "users", "pointer": "/0/a~1b/id"},
                {"name": "empty", "step": "users", "pointer": "/0/a~1b/empty"},
            ]
            steps[3]["query_from"] = [{"name": "label", "step": "label", "pointer": ""}]

            code, stdout, stderr = run_cli("--workflow", self.write_workflow(steps))

            self.assertEqual(code, 0, stderr)
            self.assertEqual(
                [(method, target.path) for method, target, _, _ in server.requests],
                [
                    ("GET", "/users"),
                    ("GET", "/label"),
                    ("HEAD", "/fixed/%2F"),
                    ("GET", "/tail"),
                ],
            )
            _, probe, headers, body = server.requests[2]
            self.assertEqual(headers["Host"], url.removeprefix("http://"))
            self.assertNotIn("Authorization", headers)
            self.assertEqual(body, b"")
            self.assertEqual(
                parse_qsl(probe.query, keep_blank_values=True),
                [
                    ("filter", "inline?"),
                    ("filter", "static"),
                    ("filter", "again"),
                    ("filter", special),
                    ("user", "-9223372036854775808"),
                    ("empty", ""),
                ],
            )
            self.assertIn("%C3%A4%2F%3Fx%3D1%26next%3D%2F%2F", probe.query)
            self.assertEqual(
                parse_qsl(server.requests[3][1].query), [("label", special)]
            )
            for text in (stdout, stderr):
                self.assertNotIn("fixture-value", text)
                self.assertNotIn(probe.query, text)
            self.assertNotIn("/fixed/%2F", stderr)
            self.assertNotIn("?filter=", stderr)
            self.assertEqual(
                [line for line in stderr.splitlines() if line.startswith("[BIND]")],
                [
                    "[BIND] users -> probe | 2 values resolved",
                    "[BIND] label -> probe | 1 value resolved",
                    "[BIND] label -> tail | 1 value resolved",
                ],
            )
            self.assertLess(
                stderr.index("[BIND] label -> tail"), stderr.index("[STEP 3/4]")
            )
            self.assertIn("4 steps | 4 completed | 0 failed | 0 unexecuted", stdout)

    def test_display_limits_apply_to_both_schemas_without_changing_requests(self):
        with loopback_server() as (server, url):
            payload = [{"details": {"id": index}} for index in range(12)]
            set_json_response(server, "/users", payload)
            set_json_response(server, "/posts", payload)
            for schema in ("apiweave-workflow-v1", "apiweave-workflow-v2"):
                with self.subTest(schema=schema):
                    steps = self.steps(url, "users", "posts")
                    query = ""
                    if schema == "apiweave-workflow-v2":
                        steps[1]["query_from"] = [
                            {
                                "name": "userId",
                                "step": "users",
                                "pointer": "/11/details/id",
                            }
                        ]
                        query = "userId=11"
                    workflow = self.write_workflow(steps, schema=schema)
                    reports = []
                    for args in (
                        (),
                        ("--depth", "2", "--max-items", "10"),
                        ("--depth", "1", "--max-items", "1"),
                        ("--depth", "0"),
                        ("--depth", "10", "--max-items", "1000"),
                    ):
                        server.requests.clear()
                        code, stdout, stderr = run_cli("--workflow", workflow, *args)
                        self.assertEqual(code, 0, stderr)
                        self.assertEqual(
                            [
                                (method, target.path, target.query)
                                for method, target, _, _ in server.requests
                            ],
                            [("GET", "/users", ""), ("GET", "/posts", query)],
                        )
                        reports.append(stdout)
                    default, explicit_defaults, limited, root_only, expanded = reports
                    self.assertEqual(default, explicit_defaults)
                    self.assertEqual(default.count("item limit; 2 items not shown"), 2)
                    self.assertEqual(limited.count("item limit; 11 items not shown"), 2)
                    self.assertEqual(limited.count("depth limit; 1 child not shown"), 2)
                    self.assertEqual(
                        root_only.count("depth limit; 12 children not shown"), 2
                    )
                    self.assertNotIn('"/0"', root_only)
                    self.assertNotIn('"/11/details/id"', limited)
                    self.assertEqual(expanded.count('"/11/details/id": number'), 2)

    def test_v2_without_bindings_and_v1_strict_schema(self):
        with loopback_server() as (server, url):
            steps = self.steps(url, "users", "posts")
            steps[1]["query_from"] = []
            code, stdout, stderr = run_cli("--workflow", self.write_workflow(steps))
            self.assertEqual(code, 0, stderr)
            self.assertEqual(len(server.requests), 2)
            self.assertIn("2 steps | 2 completed | 0 failed | 0 unexecuted", stdout)
            server.requests.clear()
            code, stdout, stderr = run_cli(
                "--workflow", self.write_workflow(steps, schema="apiweave-workflow-v1")
            )
            self.assertEqual((code, stdout), (2, ""))
            self.assertIn("exactly the fields id and profile", stderr)
            self.assertEqual(server.requests, [])

    def test_rejects_malformed_bindings_and_references_before_networking(self):
        binding = {"name": "userId", "step": "users", "pointer": "/id"}
        cases = (
            (None, "array"),
            ([binding] * 9, "up to 8 bindings"),
            ([{"name": "id"}], "exactly name, step, and pointer"),
            ([dict(binding, extra=0)], "exactly name, step, and pointer"),
            ([binding, binding], "repeats a binding name"),
            ([dict(binding, name="id=\x1b")], "query parameter name"),
            ([dict(binding, name="access_token")], "credential-like"),
            ([dict(binding, step="posts")], "earlier step"),
            ([dict(binding, step="tail")], "earlier step"),
            ([dict(binding, step="unknown")], "earlier step"),
            ([dict(binding, step=[])], "earlier step"),
            ([dict(binding, pointer=1)], "JSON Pointer string"),
            ([dict(binding, pointer="/~2")], "invalid '~' escape"),
        )
        with loopback_server() as (server, url):
            steps = self.steps(url, "users", "posts", "tail")
            for query_from, message in cases:
                with self.subTest(message=message, query_from=query_from):
                    steps[1]["query_from"] = query_from
                    code, stdout, stderr = run_cli(
                        "--workflow", self.write_workflow(steps)
                    )
                    self.assertEqual((code, stdout), (2, ""))
                    self.assertIn(message, stderr)
                    self.assertNotIn("\x1b", stderr)
                    self.assertEqual(server.requests, [])

    def test_rejects_head_source_cross_origin_and_static_query_limits(self):
        with loopback_server() as (server, url):
            steps = self.steps(url, "users", "posts")
            steps[1]["query_from"] = [{"name": "id", "step": "users", "pointer": "/id"}]
            workflow = self.write_workflow(steps)
            for source_method, destination, params, message in (
                ("HEAD", url + "/posts", (), "cannot use a HEAD step"),
                (
                    "GET",
                    url.replace("127.0.0.1", "localhost") + "/posts",
                    (),
                    "one origin",
                ),
                ("GET", url + "/posts", [("tag", "x")] * 32, "exceed 32 entries"),
                (
                    "GET",
                    url + "/posts",
                    [("tag", "\n")],
                    "control or invalid character",
                ),
                ("GET", url + "/posts", [("tag", "x" * 8180)], "8 KiB limit"),
            ):
                with self.subTest(message=message):
                    self.write_profile("users", url + "/users", method=source_method)
                    self.write_profile("posts", destination, params=params)
                    code, stdout, stderr = run_cli("--workflow", workflow)
                    self.assertEqual((code, stdout), (2, ""))
                    self.assertIn(message, stderr)
                    self.assertEqual(server.requests, [])

    def test_binding_failure_belongs_to_source_and_stops_before_later_steps(self):
        query_value = apiweave.workflow_query_value

        def check_http_result(result, pointer):
            self.assertTrue(result.successful)
            self.assertIsNone(result.failure)
            self.assertNotIn("fixture-sensitive", repr(result))
            return query_value(result, pointer)

        cases = (
            ({"id": None}, "must be a string"),
            ({"id": True}, "must be a string"),
            ({"id": 1.5}, "must be a string"),
            ({"id": []}, "must be a string"),
            ({"id": {}}, "must be a string"),
            ({"id": 2**63}, "outside the signed 64-bit range"),
            ({"id": "é" * 513}, "exceeds 1024 UTF-8 bytes"),
            ({"id": "fixture-sensitive\n"}, "prohibited control"),
            ({"id": "\u202e"}, "prohibited control"),
            ({"id": "\ud800"}, "invalid Unicode"),
            ({}, "does not resolve"),
            (None, "has no validated JSON"),
        )
        with (
            loopback_server() as (server, url),
            patch("apiweave.workflow_query_value", new=check_http_result),
        ):
            steps = self.steps(url, "users", "posts", "tail")
            steps[1]["query_from"] = [{"name": "id", "step": "users", "pointer": "/id"}]
            workflow = self.write_workflow(steps)
            for document, message in cases:
                with self.subTest(message=message):
                    server.requests.clear()
                    if document is None:
                        server.raw_responses["/users"] = (
                            b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                            b"Content-Type: text/plain\r\n\r\nfixture-sensitive"
                        )
                    else:
                        set_json_response(server, "/users", document)
                    code, stdout, stderr = run_cli("--workflow", workflow)
                    self.assertEqual(code, 1)
                    self.assertIn(
                        "Step 1/3 'users' failed: Workflow binding failed:", stderr
                    )
                    self.assertIn(message, stderr)
                    self.assertIn("200 OK", stderr)
                    self.assertNotIn("transport", stderr)
                    self.assertNotIn("[BIND]", stderr)
                    if document is not None:
                        self.assertIn("Root: object", stdout)
                    self.assertNotIn("fixture-sensitive", stdout + stderr)
                    self.assertIn(
                        "3 steps | 0 completed | 1 failed | 2 unexecuted", stdout
                    )
                    self.assertEqual(
                        [request[1].path for request in server.requests], ["/users"]
                    )

    def test_final_query_limit_counts_encoding_and_stops_before_sending(self):
        with loopback_server() as (server, url):
            steps = self.steps(url, "users", "posts", "tail")
            set_json_response(server, "/users", "é" * 512)
            steps[1]["query_from"] = [
                {"name": f"item{index}", "step": "users", "pointer": ""}
                for index in range(3)
            ]
            code, stdout, stderr = run_cli("--workflow", self.write_workflow(steps))
            self.assertEqual(code, 1)
            self.assertIn("Step 1/3 'users' completed", stderr)
            self.assertIn("Step 2/3 'posts' failed: Workflow binding failed:", stderr)
            self.assertIn("Encoded request target exceeds the 8 KiB limit", stderr)
            self.assertNotIn("%C3%A9", stderr)
            self.assertIn("3 steps | 1 completed | 1 failed | 1 unexecuted", stdout)
            self.assertEqual(
                [request[1].path for request in server.requests], ["/users"]
            )

    def test_source_failure_reports_no_partial_binding_success(self):
        with loopback_server() as (server, url):
            steps = self.steps(url, "users", "posts", "tail")
            steps[1]["query_from"] = [
                {"name": "id", "step": "users", "pointer": "/value"}
            ]
            steps[2]["query_from"] = [
                {"name": "id", "step": "users", "pointer": "/missing"}
            ]
            code, stdout, stderr = run_cli("--workflow", self.write_workflow(steps))
            self.assertEqual(code, 1)
            self.assertIn("Step 1/3 'users' failed: Workflow binding failed:", stderr)
            self.assertNotIn("[BIND]", stderr)
            self.assertIn("3 steps | 0 completed | 1 failed | 2 unexecuted", stdout)
            self.assertEqual(
                [request[1].path for request in server.requests], ["/users"]
            )

    def test_diagnostic_failure_does_not_retry_or_send_bound_request(self):
        with loopback_server() as (server, url):
            steps = self.steps(url, "users", "posts")
            steps[1]["query_from"] = [
                {"name": "id", "step": "users", "pointer": "/value"}
            ]
            workflow = self.write_workflow(steps)
            for fail_after, label in ((6, "INSPECT"), (8, "BIND")):
                with self.subTest(diagnostic=label):
                    server.requests.clear()
                    stderr = LimitedStream(fail_after=fail_after)
                    with (
                        redirect_stdout(StringIO()) as stdout,
                        patch("sys.stderr", stderr),
                        patch("apiweave.os.dup2") as dup2,
                    ):
                        code = apiweave.main(("--workflow", workflow))
                        stdout.write("caller still owns this stream")
                    self.assertEqual(code, 1)
                    self.assertEqual(stderr.writes, fail_after + 1)
                    dup2.assert_not_called()
                    self.assertEqual(
                        [request[1].path for request in server.requests], ["/users"]
                    )
                    self.assertIn(
                        "2 steps | 1 completed | 0 failed | 1 unexecuted",
                        stdout.getvalue(),
                    )
                    self.assertTrue(
                        stdout.getvalue().endswith("caller still owns this stream")
                    )


class WorkflowFileTests(unittest.TestCase):
    def test_large_and_unreadable_workflow_files(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "workflow.json"
            path.write_text("x" * (128 * 1024 + 1), encoding="utf-8")
            code, _stdout, stderr = run_cli("--workflow", str(path))
            self.assertEqual((code, _stdout), (2, ""))
            self.assertIn("128 KiB size limit", stderr)

            directory_path = Path(directory) / "missing.json"
            code, _stdout, stderr = run_cli("--workflow", str(directory_path))
            self.assertEqual((code, _stdout), (2, ""))
            self.assertIn("Could not read the workflow file", stderr)

    def test_invalid_json_is_rejected(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "workflow.json"
            path.write_text("{oops", encoding="utf-8")
            code, _stdout, stderr = run_cli("--workflow", str(path))
            self.assertEqual((code, _stdout), (2, ""))
            self.assertIn("valid UTF-8 JSON", stderr)


if __name__ == "__main__":
    unittest.main()
