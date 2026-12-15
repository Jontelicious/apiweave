"""Describe a local HTML document without loading any of its resources."""

import re
import warnings
from codecs import BOM_UTF8, BOM_UTF16_BE, BOM_UTF16_LE, BOM_UTF32_BE, BOM_UTF32_LE
from collections import Counter, defaultdict

from bs4 import BeautifulSoup, ParserRejectedMarkup, Tag, UnusualUsageWarning

from openapi_reader import MAX_BYTES, MAX_REPORT_BYTES, bounded_join, read_local_bytes
from openapi_reader import text as safe_text

HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
FIELDS = ("input", "select", "textarea", "button")
CONTROL_CONTENTS = (*FIELDS, "option", "datalist", "output")
SEMANTIC_ELEMENTS = ("header", "nav", "main", "section", "article", "aside", "footer")
COUNTED_TAGS = {
    "meta",
    *HEADINGS,
    "a",
    "form",
    "table",
    *SEMANTIC_ELEMENTS,
    "p",
    "img",
    "script",
}
DETAIL_TAGS = {"title", "html", "meta", *HEADINGS, "a", "form", "table", *FIELDS}
METADATA_ATTRIBUTES = (
    "charset",
    "name",
    "property",
    "http-equiv",
    "itemprop",
    "content",
)
LEGACY_CHARSET = re.compile(
    r""";\s*charset\s*=\s*(?:"([^"]*)"|'([^']*)'|([^;\s]+))""", re.IGNORECASE
)
BOM_ENCODINGS = {
    BOM_UTF8: "utf-8",
    BOM_UTF16_BE: "utf-16be",
    BOM_UTF16_LE: "utf-16le",
    BOM_UTF32_BE: "utf-32be",
    BOM_UTF32_LE: "utf-32le",
}


class HTMLReaderError(ValueError):
    """The HTML document could not be inspected."""


def load_html(path):
    data = read_local_bytes(path, MAX_BYTES, HTMLReaderError)
    if len(data) > MAX_BYTES:
        raise HTMLReaderError("Document exceeds the 10 MiB size limit.")
    encoding = BOM_ENCODINGS.get(data) if len(data) <= 4 else None
    if not data or encoding is not None:
        # Beautiful Soup can flag empty decoded text as a replacement.
        data = ""
    with warnings.catch_warnings():
        # A local file may contain only text resembling a URL or filename.
        warnings.simplefilter("ignore", UnusualUsageWarning)
        try:
            soup = BeautifulSoup(data, "html.parser", multi_valued_attributes=None)
        except (ParserRejectedMarkup, ValueError):
            raise HTMLReaderError(
                "Could not decode or parse the HTML document."
            ) from None
    if encoding is not None:
        soup.original_encoding = encoding
    return soup


def display(value, missing="(not declared)"):
    if value is None:
        return missing
    return safe_text(value, "HTML text") or "(empty)"


def declared_encoding(metadata):
    for meta in metadata:
        if meta.has_attr("charset"):
            return meta["charset"]
        if meta.get("http-equiv", "").strip().lower() == "content-type":
            match = LEGACY_CHARSET.search(meta.get("content", ""))
            if match:
                return next(value for value in match.groups() if value is not None)
    return None


def report_nodes(tag, skip=CONTROL_CONTENTS):
    """Yield descendants in order without entering excluded subtrees."""
    children = [iter(tag.children)]
    while children:
        node = next(children[-1], None)
        if node is None:
            children.pop()
            continue
        yield node
        if isinstance(node, Tag) and node.contents and node.name not in skip:
            children.append(iter(node.children))


def form_fields(controls, forms):
    forms_by_id = {}
    enclosing_forms = {}
    for form in forms:
        if form.get("id"):
            forms_by_id.setdefault(form["id"], form)
        # A nested form collects its own controls.
        for node in report_nodes(form, (*CONTROL_CONTENTS, "form")):
            if isinstance(node, Tag) and node.name in FIELDS:
                enclosing_forms[id(node)] = form
    fields = defaultdict(list)
    for field in controls:
        if field.has_attr("form"):
            form = forms_by_id.get(field["form"])
        else:
            form = enclosing_forms.get(id(field))
        if form is not None:
            fields[id(form)].append(field)
    return fields


def form_lines(controls, forms):
    fields = form_fields(controls, forms)
    for index, form in enumerate(forms, 1):
        form_controls = fields[id(form)]
        yield (
            f"  Form {index} ({len(form_controls)} fields): "
            f"action: {display(form.get('action'))} | "
            f"method: {display(form.get('method'))} | "
            f"enctype: {display(form.get('enctype'))}"
        )
        for field in form_controls:
            kind = field.name
            if kind in ("input", "button"):
                kind = f"{kind}, type: {display(field.get('type'))}"
            elif kind == "select" and field.has_attr("multiple"):
                kind = "select, multiple"
            yield f"    {display(field.get('name'), '(unnamed)')} ({kind})"


def table_rows(table):
    for child in table.find_all(("tr", "thead", "tbody", "tfoot"), recursive=False):
        if child.name == "tr":
            yield child
        else:
            yield from child.find_all("tr", recursive=False)


def report_text(tag, skip=CONTROL_CONTENTS):
    string_types = tag.interesting_string_types or Tag.MAIN_CONTENT_STRING_TYPES
    strings = (
        node.strip() for node in report_nodes(tag, skip) if type(node) in string_types
    )
    return " ".join(filter(None, strings))


def table_lines(tables):
    skip = (*CONTROL_CONTENTS, "table")
    for index, table in enumerate(tables, 1):
        rows = list(table_rows(table))
        max_cells = max(
            (len(row.find_all(("th", "td"), recursive=False)) for row in rows),
            default=0,
        )
        caption = table.find("caption", recursive=False)
        caption_text = report_text(caption, skip) if caption is not None else None
        yield (
            f"  Table {index}: {len(rows)} rows | max {max_cells} cells per row | "
            f"caption: {display(caption_text)}"
        )
        headers = (
            display(report_text(cell, skip))
            for row in rows
            for cell in row.find_all("th", recursive=False)
        )
        yield f"    Headers: {bounded_join(headers, ' | ') or '(none)'}"


def report_lines(soup):
    details = [
        node
        for node in report_nodes(soup)
        if isinstance(node, Tag) and node.name in DETAIL_TAGS
    ]
    title = next((tag for tag in details if tag.name == "title"), None)
    root = next((tag for tag in details if tag.name == "html"), None)
    metadata = [tag for tag in details if tag.name == "meta"]
    headings = [tag for tag in details if tag.name in HEADINGS]
    links = [tag for tag in details if tag.name == "a" and tag.has_attr("href")]
    forms = [tag for tag in details if tag.name == "form"]
    tables = [tag for tag in details if tag.name == "table"]
    structure = Counter(
        tag.name
        for tag in soup.descendants
        if isinstance(tag, Tag)
        and tag.name in COUNTED_TAGS
        and (tag.name != "a" or tag.has_attr("href"))
    )
    counts = (
        ("meta", structure["meta"], len(metadata)),
        ("headings", sum(structure[name] for name in HEADINGS), len(headings)),
        ("links", structure["a"], len(links)),
        ("forms", structure["form"], len(forms)),
        ("tables", structure["table"], len(tables)),
    )

    yield f"Title: {display(report_text(title) if title else None)}"
    yield f"Language: {display(root.get('lang') if root else None)}"
    yield f"Declared encoding: {display(declared_encoding(metadata))}"
    yield f"Detected encoding: {display(soup.original_encoding, '(unavailable)')}"
    if soup.contains_replacement_characters:
        yield "Decoding warning: some bytes were replaced with U+FFFD."
    yield "Counts: " + " | ".join(f"{label}: {total}" for label, total, _ in counts)
    if any(total != shown for _, total, shown in counts):
        yield "Counts include elements inside form controls; detail sections omit them."
    yield "Semantic structure: " + " | ".join(
        f"{tag}: {structure[tag]}" for tag in SEMANTIC_ELEMENTS
    )
    yield (
        f"Other elements: paragraphs: {structure['p']} | images: {structure['img']} | "
        f"scripts: {structure['script']}"
    )

    if metadata:
        yield "\nMetadata:"
        for meta in metadata:
            description = " | ".join(
                f"{key}: {display(meta[key])}"
                for key in METADATA_ATTRIBUTES
                if meta.has_attr(key)
            )
            yield f"  {description or '(no recognized attributes)'}"
    if headings:
        yield "\nHeadings:"
        for heading in headings:
            yield f"  {heading.name.upper()}: {display(report_text(heading))}"
    if links:
        yield "\nHyperlinks:"
        for link in links:
            yield f"  {display(report_text(link))} | href: {display(link['href'])}"
    if forms:
        yield "\nForms:"
        yield from form_lines((tag for tag in details if tag.name in FIELDS), forms)
    if tables:
        yield "\nTables:"
        yield from table_lines(tables)


def inspect_html(path):
    footer = "\n\nDocumented structure only. No requests sent."
    try:
        overview = bounded_join(
            report_lines(load_html(path)),
            "\n",
            limit=MAX_REPORT_BYTES - len(footer) - 1,
            notice="\nReport truncated at the 256 KiB overview limit.",
        )
    except RecursionError:
        raise HTMLReaderError("HTML is nested too deeply.") from None
    return overview + footer
