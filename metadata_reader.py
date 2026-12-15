"""Summarize local website metadata without resolving or following references."""

import base64
import re
from collections import Counter
from datetime import datetime, timezone
from xml.etree import ElementTree
from xml.parsers import expat

from openapi_reader import MAX_REPORT_BYTES, bounded_join, read_local_bytes
from openapi_reader import text as safe_text

MAX_TEXT_BYTES = 512 * 1024
MAX_SITEMAP_BYTES = 1024 * 1024
MAX_XML_DEPTH = 32
MAX_XML_ELEMENTS = 20_000
MIN_EXPAT = (2, 7, 2)
UTC = timezone.utc  # noqa: UP017 - Python 3.10 has no datetime.UTC.
SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
PGP_MESSAGE = "-----BEGIN PGP SIGNED MESSAGE-----"
PGP_SIGNATURE = "-----BEGIN PGP SIGNATURE-----"
PGP_END = "-----END PGP SIGNATURE-----"
HASH_HEADER = re.compile(r"Hash: [A-Za-z0-9-]+(?:[ \t]*,[ \t]*[A-Za-z0-9-]+)*[ \t]*")
ARMOR_HEADER = re.compile(r"[A-Za-z0-9-]+: [\x20-\x7e]*")
RFC3339 = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:\.([0-9]+))?([Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.+)")
BASE_URL = re.compile(r" {0,3}Base URL:[ \t]*(\S.*)", re.IGNORECASE)
# shortcut: use line prefixes for prose; use a Markdown parser for nested blocks.
SECTION_PROSE = re.compile(r" {0,3}(?!>|(?:[-+*]|[0-9]+[.)])[ \t])\S.*")
# shortcut: recognize simple inline links; use a Markdown parser for nested syntax.
MARKDOWN_LINK = re.compile(
    r" {0,3}[-+*][ \t]+\[([^\[\]]+)\]\(([^()\s]+)\)(?:[ \t]*:[ \t]*(.*))?[ \t]*"
)
XML_DECLARATION = re.compile(r"<\?xml(?=[ \t\r\n])[^?]*\?>")
XML_ENCODING = re.compile(r"""\bencoding[ \t\r\n]*=[ \t\r\n]*(['"])(.*?)\1""")
XML_MARKUP = re.compile(
    r"<!--.*?(?:-->|\Z)|<!\[CDATA\[.*?(?:\]\]>|\Z)|<\?.*?(?:\?>|\Z)|<!DOCTYPE|<!ENTITY",
    re.DOTALL,
)
HTTP_STATUS_LINE = re.compile(r"(HTTP/1\.[01]) ([1-5][0-9]{2}) [^\n]*")
HTTP_TOKEN = r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+"
HTTP_FIELD_NAME = re.compile(HTTP_TOKEN)
HTTP_CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f]")
HEADER_VALUE_PATTERNS = {
    "content-type": re.compile(rf"{HTTP_TOKEN}/{HTTP_TOKEN}"),
    "content-length": re.compile(r"[0-9]+"),
    "date": re.compile(
        r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), (?:0[1-9]|[12][0-9]|3[01]) "
        r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) [0-9]{4} "
        r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:(?:[0-5][0-9]|60) GMT"
    ),
}
SECURITY_HEADER_NAMES = (
    "content-security-policy",
    "content-security-policy-report-only",
    "strict-transport-security",
    "x-content-type-options",
    "x-frame-options",
    "referrer-policy",
    "permissions-policy",
)


class MetadataError(ValueError):
    """A local metadata document could not be inspected."""


def display(value):
    """Escape terminal controls and cap a value without changing parser input."""
    return safe_text(value, "metadata text") or "(empty)"


def robots_lines(document):
    """Yield declared robots groups, rules and Sitemaps in source order."""
    yield "Document: robots.txt"
    group = 0
    has_rule = False
    found = False
    for line in document.split("\n"):
        field, colon, value = line.partition("#")[0].partition(":")
        if not colon:
            continue
        field, value = field.strip().lower(), value.strip()
        if field == "user-agent" and re.fullmatch(r"[A-Za-z_-]+|\*", value):
            # Only a rule ends the run of agents. Comments and other records
            # (including Sitemap) do not start a new group.
            if not group or has_rule:
                group += 1
                has_rule = False
                yield f"Group {group}:"
            found = True
            yield f"  User-agent: {display(value)}"
        elif (
            field in {"allow", "disallow"}
            and group
            and (not value or value.startswith("/"))
        ):
            has_rule = True
            yield f"  {field.capitalize()}: {display(value)}"
        elif field == "sitemap" and value:
            found = True
            yield f"Sitemap: {display(value)}"
    if not found:
        yield "No recognized records."


def security_cleartext(lines):
    """Return security.txt lines and whether a complete cleartext envelope was present."""
    malformed = "Malformed or incomplete OpenPGP cleartext signature envelope."
    if lines[0].rstrip(" \t") != PGP_MESSAGE:
        if any(
            line.lstrip(" \t").upper().startswith(("-----BEGIN PGP", "-----END PGP"))
            for line in lines
        ):
            raise MetadataError(malformed)
        return lines, False

    try:
        header_end = lines.index("", 1)
        signature = next(
            index
            for index in range(header_end + 1, len(lines))
            if lines[index].rstrip(" \t") == PGP_SIGNATURE
        )
        armor_start = lines.index("", signature + 1)
        armor_end = next(
            index
            for index in range(armor_start + 1, len(lines))
            if lines[index].rstrip(" \t") == PGP_END
        )
        if (
            not all(HASH_HEADER.fullmatch(line) for line in lines[1:header_end])
            or not all(
                ARMOR_HEADER.fullmatch(line)
                for line in lines[signature + 1 : armor_start]
            )
            or any(line.strip(" \t") for line in lines[armor_end + 1 :])
        ):
            raise ValueError
        armor = lines[armor_start + 1 : armor_end]
        if armor and re.fullmatch(r"=[A-Za-z0-9+/]{4}", armor[-1].rstrip(" \t")):
            armor.pop()
        # Ignore ASCII whitespace in the radix-64 body only. Check armor syntax
        # without parsing signature packets or performing cryptographic verification.
        payload = re.sub(r"\s+", "", "".join(armor), flags=re.ASCII).encode("ascii")
        decoded = base64.b64decode(payload, validate=True)
        if not decoded or base64.b64encode(decoded) != payload:
            raise ValueError
    except (ValueError, StopIteration):
        raise MetadataError(malformed) from None

    # Find the signature boundary before undoing dash escaping; an escaped
    # marker belongs to the cleartext. Armor syntax alone proves no authenticity.
    cleartext = lines[header_end + 1 : signature]
    if any(line.startswith("-") and not line.startswith("- ") for line in cleartext):
        raise MetadataError(malformed)
    return [line.removeprefix("- ") for line in cleartext], True


def expiration_status(value, now):
    """Classify an RFC 3339 expiration against a timezone-aware UTC datetime."""
    match = RFC3339.fullmatch(value)
    if not match:
        return "invalid timestamp"
    seconds, fraction, offset = match.groups(default="")
    micros = fraction[:6].ljust(6, "0")
    if offset in "Zz":
        offset = "+00:00"
    try:
        # Python 3.10 expects six digits for microseconds. UTC conversion can
        # overflow near years 1 and 9999 even for a representable local time.
        timestamp = f"{seconds}.{micros}{offset}"
        expires = datetime.fromisoformat(timestamp).astimezone(UTC)
    except (ValueError, OverflowError):
        return "invalid or unrepresentable timestamp"
    # A fractional remainder matters only when the UTC microseconds tie.
    if expires < now or (expires == now and not fraction[6:].strip("0")):
        return "expired"
    return "not expired"


def security_lines(document):
    """Yield security.txt fields in order and flag missing required fields."""
    lines, signed = security_cleartext(document.split("\n"))
    yield "Document: security.txt"
    if signed:
        yield "OpenPGP signature: unverified"
    now = datetime.now(UTC)
    missing = {"contact", "expires"}
    for line in lines:
        field, colon, value = line.partition(":")
        if not colon or not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", field):
            continue
        value = value.strip(" \t")
        name = field.lower()
        if value:
            missing.discard(name)
        status = f" ({expiration_status(value, now)})" if name == "expires" else ""
        yield f"{display(field)}: {display(value)}{status}"
    for field in ("Contact", "Expires"):
        if field.lower() in missing:
            yield f"Missing required field: {field}"


def llms_lines(document):
    """Yield llms.txt headings, summary, Base URL, prose and simple list links."""
    yield "Document: llms.txt"
    fence = None
    title = False
    summary = False
    top_section = True
    in_section = False
    describing = False
    for line in document.split("\n"):
        # Track fenced code so examples are not interpreted as document metadata.
        match = FENCE.fullmatch(line)
        if fence:
            if (
                match
                and match[1][0] == fence[0]
                and len(match[1]) >= len(fence)
                and not match[2].strip(" \t")
            ):
                fence = None
            continue
        if match and (match[1][0] == "~" or "`" not in match[2]):
            fence = match[1]
            summary = describing = False
            continue
        heading = HEADING.fullmatch(line)
        if heading:
            in_section = heading[1] == "##"
            describing = False
            value = heading[2].strip(" \t")
            without_closer = value.rstrip("#")
            if without_closer.endswith((" ", "\t")):
                value = without_closer.rstrip(" \t")
            if heading[1] == "#" and not title:
                yield f"Title: {display(value)}"
                title = summary = True
            else:
                # The first heading after the title ends the top section;
                # only H2 headings start sections with reportable prose.
                top_section = summary = False
                if in_section:
                    yield f"Section: {display(value)}"
            continue
        base_url = BASE_URL.fullmatch(line) if top_section else None
        if base_url:
            yield f"Base URL: {display(base_url[1])}"
            continue
        quote = re.fullmatch(r" {0,3}>[ \t]?(.*)", line)
        if summary and quote:
            yield f"Summary: {display(quote[1])}"
        elif line.strip(" \t"):
            summary = False
        link = MARKDOWN_LINK.fullmatch(line)
        if link:
            label, destination, description = link.groups()
            detail = f" | {display(description)}" if description else ""
            yield f"  {display(label)}: {display(destination)}{detail}"
        elif in_section and SECTION_PROSE.fullmatch(line):
            # Keep wrapped prose together without accumulating a whole paragraph.
            prefix = "    " if describing else "  Description: "
            value = line.strip(" \t")
            yield f"{prefix}{display(value)}"
            describing = True
            continue
        describing = False
    if not title:
        yield "No level-one title found."


class SitemapTree(ElementTree.TreeBuilder):
    """Stop XML parsing before a start tag can exceed the tree budget."""

    def __init__(self):
        """Track all elements, including unknown namespaces and extensions."""
        super().__init__()
        self.depth = self.count = 0

    def start(self, tag, attrs):
        """Count and check the new element before adding it to the tree."""
        self.depth += 1
        self.count += 1
        if self.depth > MAX_XML_DEPTH:
            raise MetadataError(
                f"Sitemap exceeds the {MAX_XML_DEPTH}-level XML depth limit."
            )
        if self.count > MAX_XML_ELEMENTS:
            raise MetadataError(
                f"Sitemap exceeds the {MAX_XML_ELEMENTS:,}-element XML limit."
            )
        return super().start(tag, attrs)

    def end(self, tag):
        """Release one level when the current element closes."""
        self.depth -= 1
        return super().end(tag)


def sitemap_lines(document):
    """Parse a bounded sitemap tree and yield direct URL or index entry fields."""
    if "\0" in document:
        raise MetadataError(
            "Sitemap contains a NUL or uses an unsupported XML encoding."
        )
    declaration = XML_DECLARATION.match(document)
    encoding = XML_ENCODING.search(declaration[0]) if declaration else None
    if encoding and encoding[2].lower() != "utf-8":
        raise MetadataError("Unsupported sitemap XML encoding; expected UTF-8.")
    # Reject declarations before Expat sees them, ignoring declaration-like
    # text inside comments, CDATA and processing instructions.
    if any(
        match[0] in {"<!DOCTYPE", "<!ENTITY"} for match in XML_MARKUP.finditer(document)
    ):
        raise MetadataError(
            "Sitemaps must not contain DTDs or custom entity declarations."
        )
    try:
        root = ElementTree.fromstring(
            document,
            parser=ElementTree.XMLParser(encoding="utf-8", target=SitemapTree()),
        )
    except ElementTree.ParseError as error:
        line, column = error.position
        raise MetadataError(
            f"Invalid sitemap XML at line {line}, column {column}."
        ) from None

    namespace = SITEMAP_NS if root.tag.startswith(SITEMAP_NS) else ""
    if root.tag == namespace + "urlset":
        kind, entry, label = "urlset", "url", "URL"
        fields = ("loc", "lastmod", "changefreq", "priority")
    elif root.tag == namespace + "sitemapindex":
        kind, entry, label = "sitemapindex", "sitemap", "Sitemap"
        fields = ("loc", "lastmod")
    else:
        raise MetadataError("Expected a sitemap urlset or sitemapindex root.")
    entries = root.findall(namespace + entry)
    field_names = {namespace + field: field for field in fields}
    yield f"Document: {kind}"
    yield f"Entries: {len(entries)}"
    for index, item in enumerate(entries, 1):
        yield f"{label} {index}:"
        if not any(field.tag == namespace + "loc" and not len(field) for field in item):
            yield "  loc: (missing)"
        for field in item:
            if field.tag in field_names and not len(field):
                yield f"  {field_names[field.tag]}: {display((field.text or '').strip())}"


def header_lines(document):
    """Validate one LF-normalized HTTP response header block and yield a report."""
    # Remove the last line ending, keeping any blank header terminator visible.
    lines = document.removesuffix("\n").split("\n")
    status = HTTP_STATUS_LINE.fullmatch(lines[0])
    if not status or HTTP_CONTROL.search(lines[0]):
        raise MetadataError("Expected a valid HTTP/1.0 or HTTP/1.1 status line.")

    counts = Counter()
    values = {}
    # Finish validation before yielding: bounded_join may stop consuming the report.
    for number, line in enumerate(lines[1:], 2):
        if not line:
            if number != len(lines):
                raise MetadataError(
                    "Unexpected content after the HTTP header terminator."
                )
            break
        if line.startswith((" ", "\t")):
            raise MetadataError(f"Folded HTTP header at line {number}.")
        name, colon, value = line.partition(":")
        if (
            not colon
            or not HTTP_FIELD_NAME.fullmatch(name)
            or HTTP_CONTROL.search(value)
        ):
            raise MetadataError(f"Malformed HTTP header at line {number}.")
        name = name.lower()
        counts[name] += 1
        # Withhold every value outside the allowlist, including arbitrary extensions.
        if name in HEADER_VALUE_PATTERNS:
            if name == "content-type":
                value = value.partition(";")[0]
            value = value.strip(" \t")
            recognized = value if HEADER_VALUE_PATTERNS[name].fullmatch(value) else None
            values.setdefault(name, []).append(recognized)

    yield "Document: HTTP response headers"
    yield f"Protocol: {status[1]}"
    yield f"Status: {status[2]}"
    yield f"Header fields: {sum(counts.values())} occurrences | {len(counts)} distinct names"
    yield "\nSecurity-related header presence:"
    for name in SECURITY_HEADER_NAMES:
        yield f"  {name}: {'present' if name in counts else 'not present'}"
    if counts:
        yield "\nHeaders:"
    for name, count in counts.items():
        yield f"  {display(name)} ({count})"
        for value in values.get(name, ()):
            yield f"    {display(value) if value is not None else '(value withheld)'}"


PARSERS = {
    "robots": robots_lines,
    "security": security_lines,
    "llms": llms_lines,
    "sitemap": sitemap_lines,
    "headers": header_lines,
}


def inspect_metadata(kind, path):
    """Read one bounded regular file and return a terminal-safe inspection report."""
    sitemap = kind == "sitemap"
    # Gate XML only, using the linked library version rather than Python's version.
    if sitemap and expat.version_info < MIN_EXPAT:
        raise MetadataError("Sitemap inspection requires Expat 2.7.2 or newer.")
    limit = MAX_SITEMAP_BYTES if sitemap else MAX_TEXT_BYTES
    data = read_local_bytes(path, limit, MetadataError)
    if len(data) > limit:
        label = "1 MiB" if sitemap else "512 KiB"
        raise MetadataError(f"Document exceeds the {label} size limit.")
    try:
        document = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise MetadataError("Unsupported document encoding; expected UTF-8.") from None
    if not sitemap:
        document = document.replace("\r\n", "\n")
    if kind == "robots":
        document = document.replace("\r", "\n")
    footer = "\n\nDocumented metadata only. No requests sent."
    # Keep room for the footer and print's newline even when the report truncates.
    overview = bounded_join(
        PARSERS[kind](document),
        "\n",
        limit=MAX_REPORT_BYTES - len(footer) - 1,
        notice="Report truncated at 256 KiB; results are incomplete.",
    )
    return overview + footer
