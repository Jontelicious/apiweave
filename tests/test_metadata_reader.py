"""Exercise the local metadata readers through the CLI and their safety limits."""

import os
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_apiweave import run_cli

import metadata_reader

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
SITEMAP_SUPPORTED = metadata_reader.expat.version_info >= metadata_reader.MIN_EXPAT
SIGNED = (
    "-----BEGIN PGP SIGNED MESSAGE-----\n"
    "Hash: SHA256, SHA512\n\n"
    "Contact: https://example.com/security#report\n"
    "- -----BEGIN PGP SIGNATURE-----\n"
    "- Contact: mailto:security@example.com\n"
    "Expires: 2099-12-31T23:59:59Z\n"
    "-----BEGIN PGP SIGNATURE-----\n"
    "Comment: Synthetic armor fixture\n\n"
    "dGVzdA==\n=abcd\n"
    "-----END PGP SIGNATURE-----\n"
)


class MetadataTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "metadata.txt"
        for target in (
            "socket.socket",
            "socket.getaddrinfo",
            "apiweave.run_request",
            "apiweave.run_pokeapi",
        ):
            patcher = patch(target, side_effect=AssertionError(target))
            patcher.start()
            self.addCleanup(patcher.stop)

    def inspect(self, kind, document):
        """Run the CLI on a fixture and check that its bytes were preserved."""
        data = document.encode("utf-8") if isinstance(document, str) else document
        self.path.write_bytes(data)
        result = run_cli("--metadata", kind, str(self.path))
        self.assertEqual(self.path.read_bytes(), data)
        return result

    def assert_report(self, kind, document):
        code, stdout, stderr = self.inspect(kind, document)
        self.assertEqual(code, 0, stderr)
        self.assertTrue(
            stdout.endswith("Documented metadata only. No requests sent.\n")
        )
        return stdout

    def assert_error(self, kind, document, message):
        code, stdout, stderr = self.inspect(kind, document)
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn(message, stderr)
        self.assertNotIn("Traceback", stderr)

    def test_examples_are_local_and_read_only(self):
        for kind, filename, expected in (
            ("robots", "robots.txt", "Group 2:"),
            ("security", "security.txt", "https://example.com/security#report"),
            ("llms", "llms.txt", "Section: Optional"),
            ("sitemap", "sitemap.xml", "Entries: 2"),
            ("sitemap", "sitemap-index.xml", "Entries: 1"),
            ("headers", "headers.txt", "Status: 200"),
        ):
            with self.subTest(filename=filename):
                path = EXAMPLES / filename
                before = path.read_bytes()
                code, stdout, stderr = run_cli("--m", kind, str(path))
                if kind == "sitemap" and not SITEMAP_SUPPORTED:
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertIn("requires Expat 2.7.2 or newer", stderr)
                else:
                    self.assertEqual(code, 0, stderr)
                    self.assertIn(expected, stdout)
                self.assertEqual(path.read_bytes(), before)

    def test_cli_errors_precede_file_access_and_do_not_echo_untrusted_input(self):
        metadata = ("--metadata", "robots", "missing.txt")
        combinations = (
            ("--metadata",),
            ("--metadata", "robots"),
            ("--metadata", "\x1b[31m", "missing.txt"),
            ("--metadata", "robots", ""),
            ("--metadata", "robots", "path/\0"),
            (*metadata, *metadata),
            (*metadata, "\x1b[31m"),
        )
        options = (
            ("--version",),
            ("--html", "doc"),
            ("--openapi", "doc"),
            ("--request", "postman-echo"),
            ("--read-response", "doc"),
            ("--compare-responses", "before", "after"),
            ("--select", "a"),
            ("--attr", "href"),
            ("--tables",),
            ("--output", "out"),
            ("--format", "csv"),
            ("--openapi-method", "GET"),
            ("--openapi-path", "/"),
            ("--param", "q=1"),
            ("--json", "{}"),
            ("--s", "snapshot.json"),
            ("--limit", "1"),
            ("--offset", "0"),
            ("--export-json", "result.json"),
            ("--inspect",),
        )
        with patch(
            "metadata_reader.read_local_bytes", side_effect=AssertionError("read")
        ):
            for args in (*combinations, *((*metadata, *option) for option in options)):
                with self.subTest(args=args):
                    code, stdout, stderr = run_cli(*args)
                    self.assertEqual((code, stdout), (2, ""))
                    self.assertNotIn("\x1b", stderr)
                    self.assertNotIn("missing.txt", stderr)

    def test_metadata_type_guidance_uses_the_registry(self):
        with patch.dict(metadata_reader.PARSERS, {"synthetic-kind": None}):
            code, stdout, stderr = run_cli("--help")
            self.assertEqual((code, stderr), (0, ""))
            self.assertIn("synthetic-kind", stdout)
            code, stdout, stderr = run_cli("--metadata", "invalid-type", "missing.txt")
            self.assertEqual((code, stdout), (2, ""))
            self.assertIn(
                f"--metadata TYPE must be one of: {', '.join(metadata_reader.PARSERS)}",
                stderr,
            )
            self.assertNotIn("invalid-type", stderr)

    def test_path_errors_are_sanitized_and_nonregular_files_are_rejected(self):
        path = self.path.with_name("missing\x1b\n")
        code, stdout, stderr = run_cli("--metadata", "robots", str(path))
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn(r"missing\x1b\n", stderr)
        self.assertNotIn("\x1b", stderr)
        os.mkfifo(self.path)
        code, stdout, stderr = run_cli("--metadata", "robots", str(self.path))
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn("Expected a regular local file.", stderr)

    def test_robots_groups_and_global_sitemap(self):
        stdout = self.assert_report(
            "robots",
            "\ufeffDisallow: /before-agent\r\n"
            "SITEMAP: https://example.com/sitemap.xml # comment\r\n"
            "USER-agent: Alpha\r\n\n# comment\nUnknown: record\n"
            "User-agent: Beta\nDisallow:\nUser-agent: *\n"
            "Allow: /public/*$\rDisallow: /private/ # comment\n",
        )
        self.assertIn("Group 1:\n  User-agent: Alpha\n  User-agent: Beta", stdout)
        self.assertIn("Disallow: (empty)\nGroup 2:\n  User-agent: *", stdout)
        self.assertIn("Allow: /public/*$\n  Disallow: /private/", stdout)
        self.assertIn("Sitemap: https://example.com/sitemap.xml", stdout)
        for omitted in ("before-agent", "Unknown", "comment"):
            self.assertNotIn(omitted, stdout)

    def test_only_path_and_empty_robots_rules_split_groups(self):
        stdout = self.assert_report(
            "robots",
            "User-agent: Alpha\nDisallow: private\nAllow: public\n"
            "User-agent: Beta\nAllow: /public\nUser-agent: Gamma\n"
            "Disallow: # empty\nUser-agent: *\n",
        )
        self.assertIn(
            "Group 1:\n  User-agent: Alpha\n  User-agent: Beta\n  Allow: /public\n"
            "Group 2:\n  User-agent: Gamma\n  Disallow: (empty)\nGroup 3:\n  User-agent: *",
            stdout,
        )
        self.assertNotIn("Disallow: private", stdout)
        self.assertNotIn("Allow: public", stdout)

    def test_security_fields_repeat_and_keep_fragments(self):
        stdout = self.assert_report(
            "security",
            "# Full line comment\nContact: mailto:security@example.com\n"
            "contact: https://example.com/security#report\n"
            "Canonical: https://example.com/.well-known/security.txt#policy\n"
            "X-Example: retained\nExpires: 2000-01-01T00:00:00Z\nExpires: invalid\n",
        )
        for expected in (
            "Contact: mailto:security@example.com",
            "contact: https://example.com/security#report",
            "Canonical: https://example.com/.well-known/security.txt#policy",
            "X-Example: retained",
            "2000-01-01T00:00:00Z (expired)",
            "invalid (invalid timestamp)",
        ):
            self.assertIn(expected, stdout)
        self.assertNotIn("Missing required field", stdout)
        stdout = self.assert_report("security", "Contact: \n")
        self.assertIn("Missing required field: Contact", stdout)
        self.assertIn("Missing required field: Expires", stdout)

    def test_expiration_handles_offsets_fractional_seconds_invalid_dates_and_overflow(
        self,
    ):
        now = datetime(2026, 1, 1, tzinfo=metadata_reader.UTC)
        for stamp, status in (
            ("2025-12-31T23:00:00-01:00", "expired"),
            ("2026-01-01t00:00:00.1z", "not expired"),
            ("2026-01-01T00:00:00.0000001Z", "not expired"),
            ("2026-01-01T00:00:00", "invalid timestamp"),
            ("2026-01-01T00:00:00+00:60", "invalid timestamp"),
            ("2026-02-29T00:00:00Z", "invalid or unrepresentable timestamp"),
            ("2016-12-31T23:59:60Z", "invalid or unrepresentable timestamp"),
            ("0001-01-01T00:00:00+00:01", "invalid or unrepresentable timestamp"),
            ("9999-12-31T23:59:59-00:01", "invalid or unrepresentable timestamp"),
        ):
            with self.subTest(stamp=stamp):
                self.assertEqual(metadata_reader.expiration_status(stamp, now), status)
        stdout = self.assert_report("security", "Expires: 9999-12-31T23:59:59-00:01\n")
        self.assertIn("(invalid or unrepresentable timestamp)", stdout)

    def test_openpgp_cleartext_boundaries_and_dash_escape(self):
        stdout = self.assert_report("security", SIGNED.replace("\n", "\r\n"))
        self.assertIn("OpenPGP signature: unverified", stdout)
        self.assertIn("Contact: https://example.com/security#report", stdout)
        self.assertIn("Contact: mailto:security@example.com", stdout)
        self.assertIn("2099-12-31T23:59:59Z (not expired)", stdout)
        for omitted in ("-----BEGIN", "SHA256", "dGVzdA", "Synthetic armor fixture"):
            self.assertNotIn(omitted, stdout)

    def test_openpgp_accepts_ascii_whitespace_in_armor_payload(self):
        spaced = SIGNED.replace("dGVzdA==", " \tdG Vz\n\n\td\r\x0bA\x0c= =\t")
        stdout = self.assert_report("security", spaced)
        self.assertIn("OpenPGP signature: unverified", stdout)
        self.assertIn("Contact: https://example.com/security#report", stdout)

    def test_openpgp_rejects_malformed_or_incomplete_envelopes(self):
        for document in (
            SIGNED.partition("-----END PGP SIGNATURE-----")[0],
            SIGNED.replace("-----BEGIN PGP SIGNED MESSAGE-----\n", ""),
            SIGNED.replace("-----BEGIN PGP", "-----begin PGP"),
            SIGNED.replace("\n\nContact:", "\nContact:"),
            SIGNED.replace("\n\ndGVzdA", "\ndGVzdA"),
            SIGNED.replace("dGVzdA==\n=abcd\n", ""),
            SIGNED.replace("dGVzdA==", "dG%!A==="),
            SIGNED.replace("dGVzdA==", "dG\u00a0VzdA=="),
            SIGNED.replace("dGVzdA==", " \t\n\t"),
            SIGNED.replace("dGVzdA==", "Zm9v="),
            SIGNED.replace("Hash: SHA256, SHA512", "Contact: header"),
            SIGNED.replace("- Contact:", "-Contact:"),
            SIGNED + "Contact: outside@example.com",
        ):
            with self.subTest(document=document):
                self.assert_error(
                    "security", document, "Malformed or incomplete OpenPGP"
                )

    def test_llms_summary_sections_links_and_fenced_code(self):
        stdout = self.assert_report(
            "llms",
            "# Example #\n\n> Summary one\n> Summary two\n\nIntro text\n> Not summary\n"
            "## Docs\n- [Guide](https://example.com/guide#step): Description\n"
            "````markdown\n## Fake heading\n```\n- [Fake](https://example.com/)\n````\n"
            "    - [Indented](https://example.com/)\n"
            "## Optional\n+ [Notes](local.md)\n",
        )
        for expected in (
            "Title: Example\n",
            "Summary: Summary one",
            "Summary: Summary two",
            "Section: Docs",
            "Guide: https://example.com/guide#step | Description",
            "Section: Optional",
            "Notes: local.md",
        ):
            self.assertIn(expected, stdout)
        for omitted in ("Not summary", "Fake", "Indented"):
            self.assertNotIn(omitted, stdout)
        self.assertIn(
            "No level-one title found.", self.assert_report("llms", "## Docs")
        )

    def test_llms_base_url_section_descriptions_and_tilde_fences(self):
        stdout = self.assert_report(
            "llms",
            "# Example\nBase URL: https://EXAMPLE.com/docs/?x=%2F#start\n"
            "> The summary.\n\n## Guides\n\n"
            "Start here.\nThis line continues the paragraph.\n\n"
            "Then explore.\n\n"
            "- [Local](../api.md#methods): API methods\n"
            "- [Remote](https://example.org/guide?q=%2f#top): Remote guide\n\n"
            "~~~~markdown\n## Fake heading\n~~~\n"
            "- [Fake](bad.md)\nFake prose.\n~~~~\n\n"
            "## Optional\nMore reading.\n",
        )
        for expected in (
            "Base URL: https://EXAMPLE.com/docs/?x=%2F#start\nSummary: The summary.\n",
            "Section: Guides\n  Description: Start here.\n    This line continues the paragraph.",
            "Description: Then explore.",
            "Local: ../api.md#methods | API methods",
            "Remote: https://example.org/guide?q=%2f#top | Remote guide",
            "Section: Optional\n  Description: More reading.",
        ):
            self.assertIn(expected, stdout)
        self.assertNotIn("Fake", stdout)

    def test_header_report_keeps_occurrences_and_withholds_values_by_default(self):
        code, stdout, stderr = self.inspect(
            "headers",
            "HTTP/1.1 200 synthetic-reason\r\n"
            "Content-Type: text/html; note=synthetic-parameter\r\n"
            "cOnTeNt-TyPe: invalid-synthetic-type\r\n"
            "CONTENT-TYPE: application/json\r\n"
            "Content-Length:\t00042 \r\n"
            "content-length: ４２\r\n"
            "Date: Tue, 15 Dec 2026 12:00:00 GMT\r\n"
            "date: Tue, 15 Dez 2026 12:00:00 GMT\r\n"
            "Set-Cookie: synthetic-cookie-one\r\n"
            "set-cookie: synthetic-cookie-two\r\n"
            "Authorization: Bearer synthetic-auth\r\n"
            "WWW-Authenticate: synthetic-challenge\r\n"
            "X-Example-Token: synthetic-token\r\n"
            "Content-Security-Policy: synthetic-policy\r\n"
            "Location: https://example.com/synthetic-redirect\r\n\r\n",
        )
        self.assertEqual(code, 0, stderr)
        for expected in (
            "Protocol: HTTP/1.1\nStatus: 200\n",
            "Header fields: 14 occurrences | 9 distinct names",
            "content-type (3)\n    text/html\n    (value withheld)\n    application/json",
            "content-length (2)\n    00042\n    (value withheld)",
            "date (2)\n    Tue, 15 Dec 2026 12:00:00 GMT\n    (value withheld)",
            "set-cookie (2)\n  authorization (1)\n  www-authenticate (1)",
            "x-example-token (1)",
            "content-security-policy: present",
            "strict-transport-security: not present",
            "location (1)",
        ):
            self.assertIn(expected, stdout)
        self.assertNotIn("synthetic-", stdout + stderr)
        self.assertNotIn("example.com", stdout + stderr)
        self.assertNotIn("４２", stdout + stderr)

    def test_header_status_bounds_eof_and_ascii_field_tokens(self):
        for protocol, status, ending in (
            ("HTTP/1.0", "100", ""),
            ("HTTP/1.1", "599", "\n"),
        ):
            with self.subTest(protocol=protocol, status=status):
                stdout = self.assert_report(
                    "headers", f"{protocol} {status} \nX!#$%&'*+-.^_`|~0:\t{ending}"
                )
                self.assertIn(f"Protocol: {protocol}\nStatus: {status}", stdout)
                self.assertIn("x!#$%&'*+-.^_`|~0 (1)", stdout)
        stdout = self.assert_report("headers", "HTTP/1.1 204 No Content")
        self.assertIn("Header fields: 0 occurrences | 0 distinct names", stdout)

    def test_header_parser_rejects_malformed_or_extra_content_without_echoing_it(self):
        status = "HTTP/1.1 200 OK\n"
        for document, error in (
            ("HTTP/2 200 synthetic-reason\n", "status line"),
            ("HTTP/1.1 099 synthetic-reason\n", "status line"),
            ("HTTP/1.1 600 synthetic-reason\n", "status line"),
            ("HTTP/1.1 2000 synthetic-reason\n", "status line"),
            ("HTTP/1.1 ２０0 synthetic-reason\n", "status line"),
            (status.replace("OK", "\x1bsynthetic-reason"), "status line"),
            (
                status + "Set-Cookie: synthetic-cookie\n\tcontinuation",
                "Folded HTTP header",
            ),
            (status + "Set-Cookie : synthetic-cookie", "Malformed HTTP header"),
            (status + "X/Broken: synthetic-value", "Malformed HTTP header"),
            (status + "X-Café: synthetic-value", "Malformed HTTP header"),
            (status + "Set-Cookie: synthetic\x00cookie", "Malformed HTTP header"),
            (status + "Set-Cookie: synthetic\rcookie", "Malformed HTTP header"),
            (status + "Set-Cookie: synthetic\x85cookie", "Malformed HTTP header"),
            (status + "no-colon-synthetic-header", "Malformed HTTP header"),
            (status + "HTTP/1.0 200 synthetic-second\n", "Malformed HTTP header"),
            (
                status + "\nHTTP/1.0 200 synthetic-second\n",
                "after the HTTP header terminator",
            ),
            (status + "\nsynthetic-body", "after the HTTP header terminator"),
            (status + "\n\n", "after the HTTP header terminator"),
        ):
            with self.subTest(document=document):
                code, stdout, stderr = self.inspect("headers", document)
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn(error, stderr)
                self.assertNotIn("synthetic", stderr)
                self.assertNotIn("Traceback", stderr)
                self.assertNotIn("\x1b", stderr)

    def test_header_validation_runs_past_output_cutoff(self):
        capture = (
            "HTTP/1.1 200 OK\nContent-Length: "
            + "9" * 5000
            + "\n"
            + ("Content-Length: " + "9" * 170 + "\n") * 19
        )
        with patch.object(metadata_reader, "MAX_REPORT_BYTES", 1024):
            stdout = self.assert_report("headers", capture)
            self.assertIn("content-length (20)", stdout)
            self.assertIn("    " + "9" * 160 + "...", stdout)
            self.assertIn("Report truncated", stdout)
            self.assertLessEqual(len(stdout.partition("\n")[2].encode("utf-8")), 1024)
            self.assert_error(
                "headers", capture + "Bad header", "Malformed HTTP header"
            )

    @unittest.skipUnless(SITEMAP_SUPPORTED, "requires Expat 2.7.2 or newer")
    def test_sitemap_reports_only_supported_direct_fields(self):
        stdout = self.assert_report(
            "sitemap",
            '<s:urlset xmlns:s="http://www.sitemaps.org/schemas/sitemap/0.9" '
            'xmlns:x="urn:example"><s:url><s:loc>https://example.com/?a=1&amp;b=2</s:loc>'
            "<s:lastmod>2026-01-01</s:lastmod><s:changefreq>daily</s:changefreq>"
            "<s:priority>0.5</s:priority><x:loc>ignored</x:loc></s:url><s:url>"
            "<x:wrapper><s:loc>ignored</s:loc></x:wrapper></s:url></s:urlset>",
        )
        self.assertIn("Entries: 2", stdout)
        self.assertIn("loc: https://example.com/?a=1&b=2", stdout)
        self.assertIn(
            "lastmod: 2026-01-01\n  changefreq: daily\n  priority: 0.5", stdout
        )
        self.assertIn("URL 2:\n  loc: (missing)", stdout)
        self.assertNotIn("ignored", stdout)
        self.assertIn(
            "Sitemap 1:",
            self.assert_report("sitemap", "<sitemapindex><sitemap/></sitemapindex>"),
        )
        self.assert_error(
            "sitemap", '<urlset xmlns="urn:example"/>', "Expected a sitemap"
        )
        self.assert_error("sitemap", "<urlset>", "Invalid sitemap XML")

    @unittest.skipUnless(SITEMAP_SUPPORTED, "requires Expat 2.7.2 or newer")
    def test_xml_preflight_rejects_prohibited_input_before_creating_a_parser(self):
        with patch.object(
            metadata_reader.ElementTree,
            "XMLParser",
            side_effect=AssertionError("XML parser"),
        ):
            for document, message in (
                ('<?xml version="1.0" encoding="ISO-8859-1"?><urlset/>', "Unsupported"),
                ("<urlset/>".encode("utf-16"), "Unsupported"),
                (b"<urlset/>\0", "NUL"),
                (
                    "<!DOCTYPE urlset SYSTEM 'https://example.com/file'><urlset/>",
                    "DTDs",
                ),
                ("<!ENTITY custom 'value'><urlset/>", "custom entity"),
            ):
                with self.subTest(document=document):
                    self.assert_error("sitemap", document, message)
        stdout = self.assert_report(
            "sitemap",
            '\ufeff<?xml version="1.0" encoding="utf-8"?>'
            "<!-- <!DOCTYPE harmless> --><?example <!ENTITY harmless>?>"
            "<urlset><url><loc><![CDATA[<!ENTITY text>]]></loc></url></urlset>",
        )
        self.assertIn("loc: <!ENTITY text>", stdout)
        self.assert_error(
            "sitemap", "<urlset>&unknown;</urlset>", "Invalid sitemap XML"
        )

    @unittest.skipUnless(SITEMAP_SUPPORTED, "requires Expat 2.7.2 or newer")
    def test_xml_limits_interrupt_parsing_and_allow_exact_boundaries(self):
        nested = "<x>" * 31 + "</x>" * 31
        items = "<x/>" * 19_968
        stdout = self.assert_report("sitemap", f"<urlset>{nested}{items}</urlset>")
        self.assertIn("Entries: 0", stdout)
        # A syntax error after the limit must never reach the parser.
        self.assert_error(
            "sitemap", "<urlset>" + "<x>" * 32 + "<!", "32-level XML depth"
        )
        self.assert_error(
            "sitemap", "<urlset>" + "<x/>" * 20_000 + "<!", "20,000-element"
        )

    def test_old_expat_blocks_only_sitemap(self):
        with patch.object(metadata_reader.expat, "version_info", (2, 7, 1)):
            with patch(
                "metadata_reader.read_local_bytes", side_effect=AssertionError("read")
            ):
                self.assert_error(
                    "sitemap", "<urlset/>", "requires Expat 2.7.2 or newer"
                )
            for kind, data in (
                ("robots", "User-agent: *"),
                ("security", "Contact: example"),
                ("llms", "# Example"),
                ("headers", "HTTP/1.1 200 OK"),
            ):
                self.assert_report(kind, data)
        if SITEMAP_SUPPORTED:
            with patch.object(metadata_reader.expat, "version_info", (2, 7, 2)):
                self.assert_report("sitemap", "<urlset/>")

    def test_input_limits_and_invalid_utf8(self):
        for kind, valid, size, label in (
            ("robots", "", 512 * 1024, "512 KiB"),
            ("security", "", 512 * 1024, "512 KiB"),
            ("llms", "", 512 * 1024, "512 KiB"),
            ("headers", "HTTP/1.1 200 OK\nX-Filler:", 512 * 1024, "512 KiB"),
            ("sitemap", "<urlset/>", 1024 * 1024, "1 MiB"),
        ):
            if kind == "sitemap" and not SITEMAP_SUPPORTED:
                continue
            with self.subTest(kind=kind):
                self.assert_report(kind, valid.ljust(size))
                self.assert_error(kind, valid.ljust(size + 1), f"{label} size limit")
                self.assert_error(kind, b"\xff", "expected UTF-8")

    def test_report_and_detail_limits_escape_terminal_controls(self):
        stdout = self.assert_report(
            "robots",
            "User-agent: *\nDisallow: /\x1b\u202e"
            + "é" * 200
            + "\n"
            + "Disallow: /"
            + "é" * 148
            + "\n"
            + ("Disallow: /" + "é" * 148 + "\n") * 1200,
        )
        self.assertIn(r"/\x1b\u202e", stdout)
        self.assertNotIn("\u202e", stdout)
        self.assertNotIn("\x1b", stdout)
        self.assertIn("...\n", stdout)
        self.assertIn("Report truncated at 256 KiB", stdout)
        self.assertLessEqual(len(stdout.partition("\n")[2].encode("utf-8")), 256 * 1024)
