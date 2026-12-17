"""
Word (.docx) contracts: their text, page by page, and where each paragraph
of that text sits in the file. Standard library only (a .docx is a zip of
XML files).
Location: lib/python/legal_platform/docx_reader.py

The same reading serves two steps:
  - upload: the page texts become the contract's pages (case_document_pages),
    exactly as a PDF's pages would;
  - export: the review's changes, found as character positions in those page
    texts, are mapped back to the paragraphs of the original file and written
    there as tracked changes (agreement_word_export.py).
Both steps read the file with layout(), so the positions always match.

Page text format: paragraphs separated by a blank line; a table as markdown
rows ("| cell | cell |", a "|---|" line after the first row). A page ends
where Word last broke the page (lastRenderedPageBreak), at a page break or
a section break; a page longer than MAX_PAGE_CHARS is cut at a paragraph.
"""

from __future__ import annotations

import io
import re
import zipfile
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = "{%s}" % W_NS
MAX_PAGE_CHARS = 3500
PARAGRAPH_GAP = "\n\n"

# Parts of a paragraph whose text is not the visible document text.
_SKIP = {W + "del", W + "moveFrom", W + "txbxContent", W + "pPr", W + "rPr", W + "instrText",
         W + "delText", W + "commentReference", W + "footnoteReference", W + "endnoteReference"}


def is_docx(data: bytes, filename: str = "") -> bool:
    """A Word 2007+ file (a zip holding word/document.xml)."""
    if not data or data[:2] != b"PK":
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            return "word/document.xml" in package.namelist()
    except zipfile.BadZipFile:
        return False


# ---------------------------------------------------------------------------
# Paragraph text
# ---------------------------------------------------------------------------
class Piece:
    """One text-bearing child of a run (w:t, w:tab, w:br ...) and its place
    in the paragraph's text."""
    __slots__ = ("run", "child", "parent", "start", "end", "text")

    def __init__(self, run, child, parent, start, end, text):
        self.run, self.child, self.parent = run, child, parent
        self.start, self.end, self.text = start, end, text


def _child_text(child) -> Optional[str]:
    tag = child.tag
    if tag == W + "t":
        return child.text or ""
    if tag == W + "tab":
        return "\t"
    if tag in (W + "br", W + "cr"):
        return "" if child.get(W + "type") in ("page", "column") else "\n"
    if tag == W + "noBreakHyphen":
        return "-"
    return None


def paragraph_pieces(paragraph) -> Tuple[str, List[Piece], bool]:
    """(text, pieces, page_break_before_text): the visible text of one w:p,
    the run children it comes from, and whether Word broke the page before
    the paragraph's first text."""
    pieces: List[Piece] = []
    parts: List[str] = []
    position = 0
    early_break = [False]

    def walk(element):
        nonlocal position
        for child in list(element):
            if child.tag in _SKIP or child.tag == W + "p" or child.tag == W + "tbl":
                continue
            if child.tag == W + "r":
                for item in list(child):
                    if item.tag in (W + "lastRenderedPageBreak",) or (
                            item.tag == W + "br" and item.get(W + "type") == "page"):
                        if position == 0:
                            early_break[0] = True
                    text = _child_text(item)
                    if text is None or (item.tag in _SKIP):
                        continue
                    pieces.append(Piece(child, item, element, position, position + len(text), text))
                    parts.append(text)
                    position += len(text)
            else:
                walk(child)

    walk(paragraph)
    return "".join(parts), pieces, early_break[0]


def _breaks_after(paragraph) -> bool:
    """Whether the page ends after this paragraph (a page break after its
    text, or the end of a section)."""
    ppr = paragraph.find(W + "pPr")
    if ppr is not None and ppr.find(W + "sectPr") is not None:
        return True
    text_seen = False
    for run in paragraph.iter(W + "r"):
        for item in run:
            if item.tag == W + "t" and (item.text or "").strip():
                text_seen = True
            elif text_seen and (item.tag == W + "lastRenderedPageBreak" or
                                (item.tag == W + "br" and item.get(W + "type") == "page")):
                return True
    return False


def _break_before(paragraph, early: bool) -> bool:
    ppr = paragraph.find(W + "pPr")
    return early or (ppr is not None and ppr.find(W + "pageBreakBefore") is not None)


# ---------------------------------------------------------------------------
# Layout: pages and the paragraph behind each character
# ---------------------------------------------------------------------------
class Segment:
    """A paragraph's text inside a page text: page[start:start+len(text)]."""
    __slots__ = ("paragraph", "start", "text", "pieces")

    def __init__(self, paragraph, start, text, pieces):
        self.paragraph, self.start, self.text, self.pieces = paragraph, start, text, pieces

    @property
    def end(self) -> int:
        return self.start + len(self.text)


class Page:
    def __init__(self, number: int):
        self.number = number
        self.parts: List[str] = []
        self.length = 0
        self.segments: List[Segment] = []

    @property
    def text(self) -> str:
        return "".join(self.parts)

    def add(self, text: str) -> int:
        start = self.length
        self.parts.append(text)
        self.length += len(text)
        return start

    def gap(self) -> None:
        if self.length:
            self.add(PARAGRAPH_GAP)


def _body_items(body) -> List[Any]:
    """The body's paragraphs and tables in reading order (content controls
    opened)."""
    items = []
    for child in body:
        if child.tag in (W + "p", W + "tbl"):
            items.append(child)
        elif child.tag == W + "sdt":
            content = child.find(W + "sdtContent")
            if content is not None:
                items += _body_items(content)
    return items


def _cell_text(cell) -> Tuple[str, List[Tuple[Any, int, str, List[Piece]]]]:
    """A table cell as one line: its paragraphs joined by a space, with no
    newline or "|" (they would break the markdown row; same length kept)."""
    out, segments, length = [], [], 0
    for paragraph in cell.iter(W + "p"):
        text, pieces, _ = paragraph_pieces(paragraph)
        if not text.strip():
            continue
        if out:
            out.append(" ")
            length += 1
        safe = text.replace("|", "/").replace("\n", " ").replace("\t", " ")
        segments.append((paragraph, length, safe, pieces))
        out.append(safe)
        length += len(safe)
    return "".join(out), segments


def layout(root) -> List[Page]:
    """The document's pages (see the module note) from a parsed
    word/document.xml root."""
    body = root.find(W + "body")
    pages = [Page(1)]
    if body is None:
        return pages

    def new_page():
        if pages[-1].length:
            pages.append(Page(len(pages) + 1))

    for item in _body_items(body):
        if item.tag == W + "p":
            text, pieces, early = paragraph_pieces(item)
            if _break_before(item, early):
                new_page()
            if text.strip():
                if pages[-1].length + len(text) > MAX_PAGE_CHARS and pages[-1].length:
                    new_page()
                page = pages[-1]
                page.gap()
                start = page.add(text)
                page.segments.append(Segment(item, start, text, pieces))
            if _breaks_after(item):
                new_page()
            continue

        # a table: one markdown row per table row
        rows = [row for row in item if row.tag == W + "tr"]
        lines = []
        for row in rows:
            cells = [_cell_text(cell) for cell in row if cell.tag == W + "tc"]
            if any(text for text, _ in cells):
                lines.append(cells)
        if not lines:
            continue
        page = pages[-1]
        page.gap()
        for index, cells in enumerate(lines):
            if index:
                page.add("\n")
            page.add("| ")
            for number, (text, segments) in enumerate(cells):
                if number:
                    page.add(" | ")
                start = page.add(text)
                for paragraph, offset, safe, pieces in segments:
                    page.segments.append(Segment(paragraph, start + offset, safe, pieces))
            page.add(" |")
            if index == 0 and len(lines) > 1:
                page.add("\n|" + "---|" * len(cells))
    if not pages[-1].length and len(pages) > 1:
        pages.pop()
    return pages


def parse_document(data: bytes):
    """(raw document.xml text, parsed root) of a .docx."""
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        raw = package.read("word/document.xml").decode("utf-8")
    register_namespaces(raw)
    return raw, ET.fromstring(raw)


def register_namespaces(raw_xml: str) -> Dict[str, str]:
    """Keep the file's own namespace prefixes when ElementTree writes it back
    (Word refers to some prefixes by name, e.g. in mc:Ignorable)."""
    found = dict(re.findall(r'xmlns:([A-Za-z_][\w.\-]*)="([^"]+)"', raw_xml))
    for prefix, uri in found.items():
        if re.match(r"ns\d+$", prefix):
            continue
        try:
            ET.register_namespace(prefix, uri)
        except ValueError:
            pass
    return found


def docx_pages(data: bytes) -> List[str]:
    """The page texts of a .docx contract (upload step)."""
    _, root = parse_document(data)
    return [page.text for page in layout(root)]
