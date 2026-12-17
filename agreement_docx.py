"""
The reviewed contract as a Word file: the agreement's extracted text with
every proposed wording change as a Word tracked change (the lawyer accepts
or rejects each one) and its reason as a comment. Written with the
standard library only (a .docx is a zip of XML files).
Location: lib/python/legal_platform/agreement_docx.py

contract_docx(contract, title, language) -> bytes, where `contract` is
agreement_markup.contract_document(...).
"""

from __future__ import annotations

import io
import math
import re
import zipfile
from datetime import datetime, timezone
from xml.sax.saxutils import escape

AUTHOR = "BSF contract review (AI)"
_ARABIC = re.compile(r"[؀-ۿݐ-ݿﭐ-﷿ﹰ-﻿]")
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")
W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
RED, GREEN, GREY = "C00000", "00804A", "6B6B6B"
R_NS = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
SPACE_AFTER = 0.3            # space after a paragraph, as a share of the font size
LINE_HEIGHT = 1.22           # a single-spaced line, as a share of the font size
CHAR_WIDTH = 0.5             # an average character, as a share of the font size
MIN_SIZE, MAX_SIZE = 6.0, 14.0

TEXT = {
    "ar": {"note": "التعديلات المقترحة ظاهرة كتعديلات متعقّبة: راجع كل تعديل واختر قبول أو رفض. سبب كل تعديل في التعليق المرفق به.",
           "note_clean": "نسخة نظيفة: التعديلات المقبولة مطبّقة على النص، والتعديلات المرفوضة أو التي لم يُبت فيها غير مضمّنة.",
           "other": "تعديلات مقترحة أخرى", "other_note": "لم يُعثر على هذه العبارات حرفياً في النص المستخرج، لذا لم تُوضع في موضعها.",
           "advice": "توصيات المراجعة (ليست صياغة للعقد)",
           "clause": "البند", "delete": "حذف", "add": "إضافة", "title": "مراجعة العقد"},
    "en": {"note": "Proposed changes are shown as tracked changes: review each one and choose Accept or Reject. "
                   "The reason for each change is in its comment.",
           "other": "Other proposed changes", "other_note": "These words were not found exactly in the extracted text, "
                                                            "so they are not placed in it.",
           "advice": "Advice from the review (not contract wording)",
           "note_clean": "Clean copy: the accepted changes are applied to the text; rejected and undecided changes "
                         "are not included.",
           "clause": "Clause", "delete": "delete", "add": "add", "title": "Contract review"},
}


def _clean(text) -> str:
    return _INVALID_XML.sub("", str(text or "").replace("\r", "").replace("\n", " "))


def _is_arabic(text: str) -> bool:
    letters = re.findall(r"[^\W\d_]", text or "")
    return bool(letters) and sum(1 for ch in letters if _ARABIC.match(ch)) * 2 >= len(letters)


class _Writer:
    def __init__(self, contract: dict, language: str):
        self.contract = contract
        self.edits = contract.get("edits") or {}
        self.words = TEXT["ar" if language == "ar" else "en"]
        self.language = language
        self.date = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.revision = 0
        self.comments = []
        self.size = None            # points, while writing a page over its background
        self.fonts = None           # (latin font, arabic font) of the PDF page being written
        self.color = None           # the page's usual text colour (hex), when not black
        self.bold_headings = True
        self.clean = False          # the clean copy: no struck-through old wording

    # -- runs -------------------------------------------------------------
    def _rpr(self, text: str, extra: str = "") -> str:
        rtl = "<w:rtl/>" if _ARABIC.search(text) else ""
        size = f'<w:sz w:val="{round(self.size * 2)}"/><w:szCs w:val="{round(self.size * 2)}"/>' if self.size else ""
        fonts = ""
        if self.fonts:
            latin, arabic = self.fonts
            latin, arabic = (escape(name, {'"': "&quot;"}) for name in (latin or arabic, arabic or latin))
            fonts = f'<w:rFonts w:ascii="{latin}" w:hAnsi="{latin}" w:eastAsia="{latin}" w:cs="{arabic}"/>'
        color = f'<w:color w:val="{self.color}"/>' if self.color and "<w:color" not in extra else ""
        return f"<w:rPr>{fonts}{extra}{color}{size}{rtl}</w:rPr>" if (fonts or extra or rtl or size or color) else ""

    def run(self, text: str, extra: str = "") -> str:
        text = _clean(text)
        if not text:
            return ""
        return f'<w:r>{self._rpr(text, extra)}<w:t xml:space="preserve">{escape(text)}</w:t></w:r>'

    def deleted(self, text: str, extra: str = "") -> str:
        text = _clean(text)
        if not text:
            return ""
        self.revision += 1
        return (f'<w:del w:id="{self.revision}" w:author="{AUTHOR}" w:date="{self.date}"><w:r>{self._rpr(text, extra)}'
                f'<w:delText xml:space="preserve">{escape(text)}</w:delText></w:r></w:del>')

    def inserted(self, text: str, extra: str = "") -> str:
        text = _clean(text)
        if not text:
            return ""
        self.revision += 1
        return (f'<w:ins w:id="{self.revision}" w:author="{AUTHOR}" w:date="{self.date}"><w:r>{self._rpr(text, extra)}'
                f'<w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:ins>')

    def note(self) -> str:
        return self.words["note_clean" if self.clean else "note"]

    def reason(self, edit: dict) -> str:
        first, second = ("reason_ar", "reason_en") if self.language == "ar" else ("reason_en", "reason_ar")
        return str(edit.get(first) or edit.get(second) or "").strip()

    def commented(self, inner: str, edit: dict) -> str:
        text = self.reason(edit)
        if not text:
            return inner
        number = len(self.comments)
        self.comments.append(text)
        return (f'<w:commentRangeStart w:id="{number}"/>{inner}<w:commentRangeEnd w:id="{number}"/>'
                f'<w:r><w:commentReference w:id="{number}"/></w:r>')

    def runs(self, runs: list, extra: str = "") -> str:
        out = []
        for item in runs or []:
            edit = self.edits.get(item.get("edit_id") or "") or {}
            if item.get("kind") == "mark":
                piece = self.deleted(item.get("text", ""), extra)
                if item.get("last"):
                    new = edit.get("replacement") if edit.get("type") != "delete" else ""
                    piece += self.inserted(new or "", extra)    # in the deleted words' place (their space stays)
                    piece = self.commented(piece, edit)
                out.append(piece)
            elif item.get("kind") == "insert":
                # a change whose words were not found in the text: its old wording shown struck through
                detached = self.run(" " + str(edit.get("original") or ""), f'<w:strike/><w:color w:val="{RED}"/>') \
                    if edit.get("detached") and edit.get("original") and not self.clean else ""
                new = self.inserted(" " + str(edit.get("replacement") or ""), extra) if edit.get("type") != "delete" else ""
                out.append(self.commented(detached + new, edit))
            else:
                out.append(self.run(item.get("text", ""), extra))
        return "".join(out)

    # -- blocks -----------------------------------------------------------
    def paragraph(self, inner: str, plain: str, style: str = "", extra_ppr: str = "") -> str:
        if self.size:               # on a page background: the page's own size, no heading styles
            style = ""
            extra_ppr += f'<w:spacing w:before="0" w:after="{round(self.size * 20 * SPACE_AFTER)}" w:line="240" w:lineRule="auto"/>'
        ppr = (f'<w:pStyle w:val="{style}"/>' if style else "") + ("<w:bidi/>" if _is_arabic(plain) else "") + extra_ppr
        return f"<w:p>{f'<w:pPr>{ppr}</w:pPr>' if ppr else ''}{inner}</w:p>"

    def block(self, block: dict) -> str:
        kind = block.get("type")
        plain = "".join(r.get("text", "") for r in block.get("runs") or [])
        if kind == "document":
            return self.paragraph(self.run(block.get("text", "")), block.get("text", ""), "Heading1")
        if kind == "page":
            return ""
        if kind == "heading":
            style = {1: "Heading1", 2: "Heading2"}.get(int(block.get("level") or 2), "Heading3")
            bold = "<w:b/><w:bCs/>" if self.size and self.bold_headings else ""
            return self.paragraph(self.runs(block["runs"], bold), plain, style)
        if kind == "item":
            return self.paragraph(self.run("• ") + self.runs(block["runs"]), plain)
        if kind == "table":
            return self.table(block)
        return self.paragraph(self.runs(block.get("runs")), plain)

    def table(self, block: dict) -> str:
        rows = block.get("rows") or []
        width = max((len(r.get("cells") or []) for r in rows), default=0)
        if not width:
            return ""
        total = getattr(self, "table_width", 9000)
        texts = "".join("".join(x.get("text", "") for x in cell) for r in rows for cell in r.get("cells") or [])
        bidi = "<w:bidiVisual/>" if _is_arabic(texts) else ""
        grid = "".join('<w:gridCol w:w="{}"/>'.format(total // width) for _ in range(width))
        out = [f'<w:tbl><w:tblPr><w:tblStyle w:val="TableGrid"/>{bidi}<w:tblW w:w="{total // width * width}" w:type="dxa"/></w:tblPr>'
               f"<w:tblGrid>{grid}</w:tblGrid>"]
        for row in rows:
            header = '<w:trPr><w:tblHeader/></w:trPr>' if row.get("header") else ""
            cells = []
            for cell in (row.get("cells") or []) + [[]] * (width - len(row.get("cells") or [])):
                plain = "".join(x.get("text", "") for x in cell)
                inner = self.runs(cell, "<w:b/>" if row.get("header") else "")
                shade = '<w:shd w:val="clear" w:color="auto" w:fill="EDEFF2"/>' if row.get("header") else ""
                cells.append(f'<w:tc><w:tcPr><w:tcW w:w="{total // width}" w:type="dxa"/>{shade}</w:tcPr>'
                             f"{self.paragraph(inner, plain)}</w:tc>")
            out.append(f"<w:tr>{header}{''.join(cells)}</w:tr>")
        out.append("</w:tbl>")
        return "".join(out) + (self.paragraph("", "") if self.size else "<w:p/>")

    def other_changes(self) -> str:
        listed = [self.edits[e] for e in self.contract.get("unplaced") or [] if e in self.edits]
        unplaced = [e for e in listed if e.get("type") != "advice"]
        advice = [e for e in listed if e.get("type") == "advice"]
        words = self.words
        out = []
        for edit in unplaced:                       # every change is placed now; kept for older data
            label = "{} {}: ".format(words["clause"], edit.get("clause_number") or edit.get("clause_id") or "").strip()
            old = edit.get("original") or ""
            new = edit.get("replacement") or ""
            parts = [self.run(label + " ", "<w:b/>")]
            if edit.get("type") != "add" and old:
                parts.append(self.run(old, f'<w:strike/><w:color w:val="{RED}"/>'))
                parts.append(self.run(" ← " if _is_arabic(old) else " → ", f'<w:color w:val="{RED}"/>'))
            if edit.get("type") == "delete":
                parts.append(self.run(words["delete"], f'<w:i/><w:color w:val="{RED}"/>'))
            else:
                parts.append(self.run(new, f'<w:b/><w:color w:val="{GREEN}"/>'))
            out.append(self.paragraph("".join(parts), label + old + new))
            reason = self.reason(edit)
            if reason:
                out.append(self.paragraph(self.run(reason, f'<w:i/><w:color w:val="{GREY}"/>'), reason))
        if advice:
            out.append(self.paragraph(self.run(words["advice"]), words["advice"], "Heading1"))
        for edit in advice:
            label = "{} {}: ".format(words["clause"], edit.get("clause_number") or edit.get("clause_id") or "").strip()
            text = str(edit.get("replacement") or "")
            out.append(self.paragraph(self.run(label + " ", "<w:b/>") + self.run(text, "<w:i/>"), label + text))
        return "".join(out)

    def document(self, title: str) -> str:
        words = self.words
        body = [self.paragraph(self.run(title or words["title"]), title or words["title"], "Title"),
                self.paragraph(self.run(self.note(), f'<w:i/><w:color w:val="{GREY}"/>'), self.note())]
        body += [self.block(b) for b in self.contract.get("blocks") or []]
        body.append(self.other_changes())
        bidi = "<w:bidi/>" if self.language == "ar" else ""
        section = ('<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
                   '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134" w:header="567" '
                   f'w:footer="567" w:gutter="0"/>{bidi}</w:sectPr>')
        return (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document {W}><w:body>'
                f'{"".join(body)}{section}</w:body></w:document>')

    # -- the contract page by page, over its own pages ----------------------
    def paged_document(self, backgrounds: dict) -> tuple[str, list]:
        """(document.xml, headers): each page of the contract is one Word page
        of the PDF page's size, its cleared original (letterhead, logos,
        stamps) behind the text, the reviewed text inside the area where the
        page's own text was, in the largest size that fits. headers: one
        (header xml, png or None) per page; a page without a background gets
        an empty header (it would otherwise repeat the previous page's)."""
        by_page: dict = {}
        for block in self.contract.get("blocks") or []:
            if block.get("page_id") and block.get("type") not in {"document", "page"}:
                by_page.setdefault(block["page_id"], []).append(block)
        pages = [p for p in self.contract.get("pages") or [] if p.get("page_id")]
        body, headers, sections = [], [], []
        for page in pages:
            blocks = by_page.get(page["page_id"]) or []
            background = backgrounds.get(page["page_id"]) or {}
            layout, png = background.get("layout") or {}, background.get("png")
            width_pt = float(layout.get("width") or 595.3)
            height_pt = float(layout.get("height") or 841.9)
            if layout.get("available") and png:
                left, top, right, bottom = (float(x) for x in layout["text_box"])
                margins = [top * height_pt, (1 - right) * width_pt, max(0.0, (1 - bottom) * height_pt), left * width_pt]
                base = float(layout.get("font") or 0.018) * width_pt
                self.fonts = (layout.get("font_name") or "", layout.get("font_name_ar") or "") \
                    if (layout.get("font_name") or layout.get("font_name_ar")) else None
                self.color = layout.get("color") or None
                self.bold_headings = layout.get("bold_headings", True)
            else:
                png = None
                margins = [56.7, 56.7, 56.7, 56.7]
                base = 11.0
            margins = [max(14.0, m) for m in margins]                # Word needs some margin
            area_w = width_pt - margins[1] - margins[3]
            area_h = height_pt - margins[0] - margins[2]
            self.size = _fit(self._lengths(blocks), area_w, area_h, base)
            self.table_width = int(area_w * 20)
            content = "".join(self.block(b) for b in blocks)
            self.size, self.fonts, self.color, self.bold_headings = None, None, None, True
            headers.append((_header_xml(len(headers) + 1, width_pt, height_pt) if png else _EMPTY_HEADER, png))
            sections.append(_section(f"rIdH{len(headers)}", width_pt, height_pt, margins, self.language))
            body.append(content)
        # the advice and the note on a last, ordinary page
        tail = [self.paragraph(self.run(self.note(), f'<w:i/><w:color w:val="{GREY}"/>'), self.note())]
        tail.append(self.other_changes())
        headers.append((_EMPTY_HEADER, None))
        sections.append(_section(f"rIdH{len(headers)}", 595.3, 841.9, [56.7] * 4, self.language))
        body.append("".join(tail))
        parts = []
        for index, content in enumerate(body):
            if index < len(body) - 1:          # a section ends in its last paragraph
                parts.append(content + f'<w:p><w:pPr><w:spacing w:before="0" w:after="0" w:line="20" w:lineRule="exact"/>'
                                       f'{sections[index]}</w:pPr></w:p>')
            else:
                parts.append(content + sections[index])
        document = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document {W} {R_NS}><w:body>'
                    f'{"".join(parts)}</w:body></w:document>')
        return document, headers

    def _lengths(self, blocks: list) -> list:
        """The characters each block shows (deleted and inserted words both
        shown), and how many columns it is split into (tables)."""
        out = []
        for block in blocks:
            if block.get("type") == "table":
                for row in block.get("rows") or []:
                    cells = row.get("cells") or []
                    out.append((max([self._chars(c) for c in cells] or [0]), max(1, len(cells))))
            else:
                out.append((self._chars(block.get("runs") or []) + (2 if block.get("type") == "item" else 0), 1))
        return out

    def _chars(self, runs: list) -> int:
        total = 0
        for run in runs or []:
            edit = self.edits.get(run.get("edit_id") or "") or {}
            total += len(run.get("text") or "")
            if run.get("kind") == "mark" and run.get("last") and edit.get("type") != "delete":
                total += len(str(edit.get("replacement") or "")) + 1
            if run.get("kind") == "insert":
                total += len(str(edit.get("replacement") or "")) + 1
                if edit.get("detached"):
                    total += len(str(edit.get("original") or "")) + 1
        return total

    def comments_xml(self) -> str:
        items = "".join(
            f'<w:comment w:id="{n}" w:author="{AUTHOR}" w:date="{self.date}" w:initials="AI">'
            f'{self.paragraph(self.run(text), text)}</w:comment>'
            for n, text in enumerate(self.comments))
        return f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:comments {W}>{items}</w:comments>'


def _fit(lengths: list, width: float, height: float, base: float) -> float:
    """The largest font size (points, at most the page's own) at which the
    page's text fits its area."""
    size = max(MIN_SIZE, min(MAX_SIZE, base or 11.0))
    while size > MIN_SIZE:
        per_line = max(8.0, width / (size * CHAR_WIDTH))
        lines = sum(max(1, math.ceil(chars / max(4.0, per_line / columns))) for chars, columns in lengths)
        needed = lines * size * LINE_HEIGHT + len(lengths) * size * SPACE_AFTER
        if needed <= height * 0.97:
            break
        size -= 0.5
    return max(MIN_SIZE, size)


def _section(header_id: str, width: float, height: float, margins: list, language: str) -> str:
    top, right, bottom, left = (int(round(m * 20)) for m in margins)
    bidi = "<w:bidi/>" if language == "ar" else ""
    return (f'<w:sectPr><w:headerReference w:type="default" r:id="{header_id}"/><w:type w:val="nextPage"/>'
            f'<w:pgSz w:w="{int(round(width * 20))}" w:h="{int(round(height * 20))}"/>'
            f'<w:pgMar w:top="{top}" w:right="{right}" w:bottom="{bottom}" w:left="{left}" w:header="0" w:footer="0" '
            f'w:gutter="0"/>{bidi}</w:sectPr>')


_HEADER_NS = (f'{W} {R_NS} xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
              'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
              'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"')
_TINY = '<w:pPr><w:spacing w:before="0" w:after="0" w:line="20" w:lineRule="exact"/></w:pPr>'
_EMPTY_HEADER = f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:hdr {_HEADER_NS}><w:p>{_TINY}</w:p></w:hdr>'


def _header_xml(number: int, width: float, height: float) -> str:
    """A header holding only the page's background: the whole page, behind
    the text, fixed to the page."""
    cx, cy = int(width * 12700), int(height * 12700)
    return (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:hdr {_HEADER_NS}><w:p>{_TINY}<w:r><w:drawing>'
            f'<wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" relativeHeight="0" behindDoc="1" '
            f'locked="1" layoutInCell="1" allowOverlap="1"><wp:simplePos x="0" y="0"/>'
            f'<wp:positionH relativeFrom="page"><wp:posOffset>0</wp:posOffset></wp:positionH>'
            f'<wp:positionV relativeFrom="page"><wp:posOffset>0</wp:posOffset></wp:positionV>'
            f'<wp:extent cx="{cx}" cy="{cy}"/><wp:effectExtent l="0" t="0" r="0" b="0"/><wp:wrapNone/>'
            f'<wp:docPr id="{1000 + number}" name="Page {number}"/><wp:cNvGraphicFramePr/>'
            f'<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:pic>'
            f'<pic:nvPicPr><pic:cNvPr id="{1000 + number}" name="page{number}.png"/><pic:cNvPicPr/></pic:nvPicPr>'
            f'<pic:blipFill><a:blip r:embed="rIdImg"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
            f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
            f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic></a:graphicData></a:graphic>'
            f'</wp:anchor></w:drawing></w:r></w:p></w:hdr>')


STYLES = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles {W}>
<w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Arial" w:hAnsi="Arial" w:eastAsia="Arial" w:cs="Arial"/>
<w:sz w:val="22"/><w:szCs w:val="24"/><w:lang w:val="en-US" w:bidi="ar-SA"/></w:rPr></w:rPrDefault>
<w:pPrDefault><w:pPr><w:spacing w:after="120" w:line="300" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>
<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>
<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/>
<w:pPr><w:spacing w:after="200"/></w:pPr><w:rPr><w:b/><w:bCs/><w:color w:val="0B4F4A"/><w:sz w:val="40"/><w:szCs w:val="40"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/>
<w:pPr><w:keepNext/><w:spacing w:before="360" w:after="120"/><w:outlineLvl w:val="0"/></w:pPr>
<w:rPr><w:b/><w:bCs/><w:color w:val="0B4F4A"/><w:sz w:val="32"/><w:szCs w:val="32"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/>
<w:pPr><w:keepNext/><w:spacing w:before="240" w:after="80"/><w:outlineLvl w:val="1"/></w:pPr>
<w:rPr><w:b/><w:bCs/><w:color w:val="0B4F4A"/><w:sz w:val="26"/><w:szCs w:val="28"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Heading3"><w:name w:val="heading 3"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/>
<w:pPr><w:keepNext/><w:spacing w:before="200" w:after="60"/><w:outlineLvl w:val="2"/></w:pPr>
<w:rPr><w:b/><w:bCs/><w:sz w:val="24"/><w:szCs w:val="26"/></w:rPr></w:style>
<w:style w:type="table" w:styleId="TableGrid"><w:name w:val="Table Grid"/><w:tblPr><w:tblBorders>
<w:top w:val="single" w:sz="4" w:space="0" w:color="A6A6A6"/><w:left w:val="single" w:sz="4" w:space="0" w:color="A6A6A6"/>
<w:bottom w:val="single" w:sz="4" w:space="0" w:color="A6A6A6"/><w:right w:val="single" w:sz="4" w:space="0" w:color="A6A6A6"/>
<w:insideH w:val="single" w:sz="4" w:space="0" w:color="A6A6A6"/><w:insideV w:val="single" w:sz="4" w:space="0" w:color="A6A6A6"/>
</w:tblBorders><w:tblCellMar><w:left w:w="100" w:type="dxa"/><w:right w:w="100" w:type="dxa"/></w:tblCellMar></w:tblPr></w:style>
</w:styles>"""

CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
<Override PartName="/word/settings.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml"/>
<Override PartName="/word/comments.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"/>
<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
</Types>"""

ROOT_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
</Relationships>"""

DOCUMENT_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/settings" Target="settings.xml"/>
<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments" Target="comments.xml"/>
</Relationships>"""

SETTINGS = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:settings {W}><w:defaultTabStop w:val="720"/><w:characterSpacingControl w:val="doNotCompress"/></w:settings>"""


def _core(title: str, date: str) -> str:
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
            f"<dc:title>{escape(_clean(title))}</dc:title><dc:creator>{AUTHOR}</dc:creator>"
            f'<dcterms:created xsi:type="dcterms:W3CDTF">{date}</dcterms:created></cp:coreProperties>')


def contract_docx(contract: dict, title: str = "", language: str = "ar", backgrounds: dict | None = None,
                  clean: bool = False) -> bytes:
    """The Word file of the reviewed contract (see the module note).
    backgrounds: page_id -> {"layout", "png"} (agreement_pages); when any
    page has one, the file follows the PDF page by page over the original
    pages, otherwise it is one flowing document."""
    writer = _Writer(contract or {}, "ar" if str(language).lower().startswith("ar") else "en")
    writer.clean = clean
    backgrounds = backgrounds or {}
    paged = any((b or {}).get("png") and ((b or {}).get("layout") or {}).get("available") for b in backgrounds.values())
    headers: list = []
    if paged:
        document, headers = writer.paged_document(backgrounds)
    else:
        document = writer.document(title)
    rels = DOCUMENT_RELS
    types = CONTENT_TYPES
    if headers:
        rels = rels.replace("</Relationships>", "".join(
            f'<Relationship Id="rIdH{n}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" '
            f'Target="header{n}.xml"/>' for n in range(1, len(headers) + 1)) + "</Relationships>")
        types = types.replace("</Types>", '<Default Extension="png" ContentType="image/png"/>' + "".join(
            f'<Override PartName="/word/header{n}.xml" '
            f'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>'
            for n in range(1, len(headers) + 1)) + "</Types>")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as package:
        package.writestr("[Content_Types].xml", types)
        package.writestr("_rels/.rels", ROOT_RELS)
        package.writestr("docProps/core.xml", _core(title or writer.words["title"], writer.date))
        package.writestr("word/_rels/document.xml.rels", rels)
        package.writestr("word/document.xml", document)
        package.writestr("word/styles.xml", STYLES)
        package.writestr("word/settings.xml", SETTINGS)
        package.writestr("word/comments.xml", writer.comments_xml())
        for number, (header, png) in enumerate(headers, start=1):
            package.writestr(f"word/header{number}.xml", header)
            if png:
                package.writestr(f"word/media/page{number}.png", png)
                package.writestr(f"word/_rels/header{number}.xml.rels",
                                 '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                                 '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                                 '<Relationship Id="rIdImg" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                                 f'relationships/image" Target="media/page{number}.png"/></Relationships>')
    return buffer.getvalue()
