import errno
import json
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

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


def workflow_payload(*steps):
    return {"schema": "apiweave-workflow-v1", "steps": list(steps)}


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

    def test_mid_workflow_diagnostic_failure_stops_later_requests(self):
        """R4: once stderr fails, later steps stay unexecuted and unsent."""
        with (
            TemporaryDirectory() as directory,
            loopback_server() as (server, url),
        ):
            workflow = self.write_workflow(directory, url)
            stderr = LimitedStream(fail_after=4)
            with redirect_stdout(StringIO()) as stdout, patch("sys.stderr", stderr):
                code = apiweave.main(("--workflow", workflow))
            # The completed step keeps its outcome; the diagnostic stream
            # failure stopped every later request before it was sent.
            self.assertEqual(code, 1)
            self.assertEqual(len(server.requests), 1)
            self.assertIn(
                "2 steps | 1 completed | 0 failed | 1 unexecuted", stdout.getvalue()
            )
            # Banner (2) + step REQUEST (2) succeeded, the first INSPECT
            # failed once, and no later write touched the broken stream.
            self.assertEqual(stderr.writes, 5)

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
        ):
            workflow = self.write_workflow(directory, "http://127.0.0.1:1/")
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
                (("--show-body",), "--workflow accepts only"),
                (("--save-response", "out.json"), "--workflow accepts only"),
                (("--json-path", "/a"), "--workflow accepts only"),
                (("--ca-bundle", "ca.pem"), "--workflow accepts only"),
            ):
                with self.subTest(args=args):
                    code, _stdout, stderr = run_cli("--workflow", workflow, *args)
                    self.assertEqual((code, _stdout), (2, ""))
                    self.assertIn(message, stderr)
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
