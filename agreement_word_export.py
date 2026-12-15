"""
The review's changes written into the Word file the client uploaded: the
same document (its fonts, styles, numbering, headers, logos and layout),
with every proposed change as a Word tracked change (deleted words struck
through in red, new words inserted) and its reason as a comment. The lawyer
accepts or rejects each change in Word. Standard library only.
Location: lib/python/legal_platform/agreement_word_export.py

tracked_original_docx(docx_bytes, rows, edits, placements) -> bytes
  rows, edits, placements: agreement_markup.edit_placements(...) for the
  pages of this one Word document. Each change's character positions in
  those page texts are mapped back to the paragraphs they came from
  (docx_reader.layout reads the file the same way the upload did).

accept_review_changes(docx_bytes) -> bytes
  The same file with the review's own tracked changes accepted (deleted
  words gone, new words kept as ordinary text) and the review's comments
  removed: the clean copy. Changes and comments by anyone else stay.
"""

from __future__ import annotations

import copy
import io
import re
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .docx_reader import _SKIP, W, W_NS, _child_text, layout, paragraph_pieces, register_namespaces

AUTHOR = "BSF contract review (AI)"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_ARABIC = re.compile(r"[؀-ۿ]")
_STOPS = ".،,؛;:!?؟)»”\"'"
_DECLARATION = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
COMMENTS_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"
COMMENTS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments"

WORDS = {"ar": {"original": "الصياغة الحالية المقترح تعديلها: «{}»"},
         "en": {"original": "Current wording proposed for change: “{}”"}}


# ---------------------------------------------------------------------------
# XML helpers
# ---------------------------------------------------------------------------
def _serialize(root, raw: str) -> str:
    """Root written back with the file's own root tag (all its namespace
    declarations and mc:Ignorable kept; any namespace ElementTree had to
    move to the root is added)."""
    out = ET.tostring(root, encoding="unicode")
    body = re.sub(r"^\s*<\?xml[^>]*\?>\s*", "", raw)
    original = re.match(r"<[^>]+>", body).group(0)
    written = re.match(r"<[^>]+>", out).group(0)
    declared = {m.group(1) for m in re.finditer(r'xmlns(?::([\w.\-]+))?="', original)}
    extra = [m.group(0) for m in re.finditer(r'xmlns(?::([\w.\-]+))?="[^"]*"', written)
             if m.group(1) not in declared]
    empty = written.endswith("/>")                # the root has no children left (e.g. every comment removed)
    merged = original[:-1].rstrip().rstrip("/").rstrip() + "".join(" " + item for item in extra) + ("/>" if empty else ">")
    declaration = re.match(r"\s*(<\?xml[^>]*\?>)", raw)
    return (declaration.group(1) if declaration else _DECLARATION) + merged + out[len(written):]


def _preserve(text_element) -> None:
    text_element.set(XML_SPACE, "preserve")


def _parents(root) -> Dict[Any, Any]:
    return {child: parent for parent in root.iter() for child in parent}


# ---------------------------------------------------------------------------
# Runs: one text child per run, cut at the change boundaries
# ---------------------------------------------------------------------------
def _explode(paragraph) -> None:
    """Every run touched below holds one content child (with its own copy of
    the run's formatting), so a change can start or end at any run."""
    _, pieces, _ = paragraph_pieces(paragraph)
    for run, parent in {id(p.run): (p.run, p.parent) for p in pieces}.values():
        children = [c for c in run if c.tag != W + "rPr"]
        if len(children) <= 1:
            continue
        rpr = run.find(W + "rPr")
        index = list(parent).index(run)
        parent.remove(run)
        for offset, child in enumerate(children):
            single = ET.Element(run.tag, dict(run.attrib))
            if rpr is not None:
                single.append(copy.deepcopy(rpr))
            single.append(child)
            parent.insert(index + offset, single)


def _split_at(paragraph, positions: List[int]) -> None:
    """Cut text runs so that every position falls between two runs."""
    while True:
        _, pieces, _ = paragraph_pieces(paragraph)
        cut = next(((p, pos) for p in pieces for pos in positions
                     if p.start < pos < p.end and p.child.tag == W + "t"), None)
        if not cut:
            return
        piece, position = cut
        k = position - piece.start
        second = copy.deepcopy(piece.run)
        first_text, second_text = piece.child, second.find(W + "t")
        first_text.text, second_text.text = piece.text[:k], piece.text[k:]
        _preserve(first_text)
        _preserve(second_text)
        piece.parent.insert(list(piece.parent).index(piece.run) + 1, second)


class _Writer:
    def __init__(self, first_id: int, language: str):
        self.next_id = first_id
        self.date = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.language = language
        self.first: Dict[str, Any] = {}
        self.last: Dict[str, Any] = {}
        self.ours: set = set()

    def revision(self, tag: str):
        self.next_id += 1
        return ET.Element(W + tag, {W + "id": str(self.next_id), W + "author": AUTHOR, W + "date": self.date})

    def note(self, edit_id: str, element) -> None:
        self.first.setdefault(edit_id, element)
        self.last[edit_id] = element

    def apply(self, paragraph, deletions: list, insertions: list) -> None:
        """deletions [(start, end, edit_id)], insertions [(position, text,
        edit_id)] in this paragraph's own text (positions as read on upload;
        deleted words keep their place)."""
        _explode(paragraph)
        _split_at(paragraph, sorted({p for s, e, _ in deletions for p in (s, e)} | {p for p, _, _ in insertions}))

        for start, end, edit_id in deletions:
            chosen = [e for e in self._entries(paragraph)
                      if e[2] >= start and e[3] <= end and e[3] > e[2] and e[1] not in self.ours]
            groups: List[list] = []
            for entry in chosen:
                if groups and groups[-1][-1][1] is entry[1] and \
                        list(entry[1]).index(entry[0]) == list(entry[1]).index(groups[-1][-1][0]) + 1:
                    groups[-1].append(entry)
                else:
                    groups.append([entry])
            for group in groups:
                parent = group[0][1]
                index = list(parent).index(group[0][0])
                deleted = self.revision("del")
                self.ours.add(deleted)
                for run, _, _, _ in group:
                    parent.remove(run)
                    for child in run:
                        if child.tag == W + "t":
                            child.tag = W + "delText"
                            _preserve(child)
                    deleted.append(run)
                parent.insert(index, deleted)
                self.note(edit_id, deleted)

        placed_after: Dict[int, Any] = {}
        for position, text, edit_id in insertions:
            entries = self._entries(paragraph)
            parents = _parents(paragraph)
            container, before = None, False
            if position in placed_after:
                container = placed_after[position]
            else:
                ending = [e for e in entries if e[3] == position and e[3] > e[2]]
                starting = [e for e in entries if e[2] == position]
                if ending:
                    run, parent = ending[-1][0], ending[-1][1]
                    container = parent if parent in self.ours else run      # after the deleted words
                elif starting:
                    run, parent = starting[0][0], starting[0][1]
                    container, before = (parent if parent in self.ours else run), True
            neighbour = next((e[0] for e in reversed(entries) if e[3] <= max(position, 1)), None) \
                or (entries[0][0] if entries else None)
            element = self._inserted(text, neighbour) if text else ET.Element(W + "commentRangeStart")
            if container is None:
                paragraph.append(element)
            else:
                holder = parents.get(container, paragraph)
                index = list(holder).index(container)
                holder.insert(index if before else index + 1, element)
            self.ours.add(element)
            placed_after[position] = element
            self.note(edit_id, element)

    def _entries(self, paragraph) -> List[tuple]:
        """(run, parent, start, end) of every text child, in the paragraph's
        text as it was read on upload: words this review deleted keep their
        place, words it inserted are not counted."""
        out, position = [], 0

        def walk(element):
            nonlocal position
            for child in list(element):
                if child in self.ours:
                    if child.tag == W + "del":
                        walk(child)
                    continue
                if child.tag in _SKIP or child.tag in (W + "p", W + "tbl"):
                    continue
                if child.tag == W + "r":
                    for item in child:
                        if element in self.ours and item.tag in (W + "t", W + "delText"):
                            text = item.text or ""
                        else:
                            text = _child_text(item)
                        if text is None:
                            continue
                        out.append((child, element, position, position + len(text)))
                        position += len(text)
                else:
                    walk(child)

        walk(paragraph)
        return out

    def _inserted(self, text: str, neighbour) -> Any:
        inserted = self.revision("ins")
        run = ET.SubElement(inserted, W + "r")
        rpr = neighbour.find(W + "rPr") if neighbour is not None else None
        if rpr is not None:
            run.append(copy.deepcopy(rpr))
        elif _ARABIC.search(text):
            ET.SubElement(ET.SubElement(run, W + "rPr"), W + "rtl")
        element = ET.SubElement(run, W + "t")
        element.text = text
        _preserve(element)
        return inserted


# ---------------------------------------------------------------------------
# Comments
# ---------------------------------------------------------------------------
def _comment_xml(number: int, text: str, date: str) -> Any:
    comment = ET.Element(W + "comment", {W + "id": str(number), W + "author": AUTHOR, W + "date": date,
                                          W + "initials": "AI"})
    for line in [x for x in str(text).split("\n") if x.strip()] or [""]:
        paragraph = ET.SubElement(comment, W + "p")
        if _ARABIC.search(line):
            ET.SubElement(ET.SubElement(paragraph, W + "pPr"), W + "bidi")
        run = ET.SubElement(paragraph, W + "r")
        if _ARABIC.search(line):
            ET.SubElement(ET.SubElement(run, W + "rPr"), W + "rtl")
        element = ET.SubElement(run, W + "t")
        element.text = line
        _preserve(element)
    return comment


def _reason(edit: dict, language: str) -> str:
    first, second = ("reason_ar", "reason_en") if language == "ar" else ("reason_en", "reason_ar")
    text = str(edit.get(first) or edit.get(second) or "").strip()
    if edit.get("detached") and edit.get("original"):
        extra = WORDS[language]["original"].format(edit["original"])
        text = f"{text}\n{extra}" if text else extra
    return text


# ---------------------------------------------------------------------------
# The file
# ---------------------------------------------------------------------------
def tracked_original_docx(docx_bytes: bytes, rows: List[dict], edits: Dict[str, dict],
                          placements: Dict[str, list], language: str = "ar") -> bytes:
    """The uploaded Word file with the review's changes tracked in it (see
    the module note)."""
    language = "ar" if str(language).lower().startswith("ar") else "en"
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as package:
        entries = [(info, package.read(info.filename)) for info in package.infolist()]
    files = {info.filename: data for info, data in entries}
    raw = files["word/document.xml"].decode("utf-8")
    register_namespaces(raw)
    root = ET.fromstring(raw)
    pages = layout(root)
    used = [int(x) for x in re.findall(r'w:id="(\d+)"', raw)]
    writer = _Writer(max(used + [0]) + 1000, language)

    # Every change, as positions in the paragraphs of the file.
    work: Dict[int, dict] = {}

    def task(segment) -> dict:
        return work.setdefault(id(segment.paragraph), {"paragraph": segment.paragraph, "del": [], "ins": []})

    for row in sorted(rows, key=lambda r: r["page_number"]):
        number = int(row["page_number"])
        if not 1 <= number <= len(pages):
            continue
        page = pages[number - 1]
        lead = len(page.text) - len(page.text.lstrip())       # the stored page text was trimmed
        segments = page.segments
        if not segments:
            continue
        for start, end, edit_id, kind in sorted(placements.get(row["page_id"]) or [], key=lambda m: (m[0], m[1])):
            edit = edits.get(edit_id) or {}
            if edit.get("type") == "advice":
                continue
            start, end = start + lead, end + lead
            replacement = "" if edit.get("type") == "delete" else str(edit.get("replacement") or "").strip()
            touched = [s for s in segments if s.start < end and start < s.end] if kind == "mark" else []
            if touched:
                for segment in touched:
                    task(segment)["del"].append((max(start, segment.start) - segment.start,
                                                 min(end, segment.end) - segment.start, edit_id))
                last = touched[-1]
                if replacement:            # in the deleted words' place (the space before them stays)
                    task(last)["ins"].append((min(end, last.end) - last.start, replacement, edit_id))
                continue
            # an addition (after its anchor) or a change whose words are not in the text
            before = [s for s in segments if s.start <= end] or segments[:1]
            segment = before[-1]
            position = min(max(end, segment.start), segment.end) - segment.start
            while position < len(segment.text) and segment.text[position] in _STOPS:
                position += 1                  # after the anchor sentence's own full stop
            text = (" " + replacement) if replacement and position else replacement
            task(segment)["ins"].append((position, text, edit_id))

    for item in work.values():
        writer.apply(item["paragraph"], item["del"], item["ins"])

    # Comments: the reason of each change, around its marks.
    comments_raw = files.get("word/comments.xml")
    if comments_raw:
        comments_text = comments_raw.decode("utf-8")
        register_namespaces(comments_text)
        comments_root = ET.fromstring(comments_text)
        existing = [int(c.get(W + "id")) for c in comments_root.findall(W + "comment") if (c.get(W + "id") or "").isdigit()]
        next_comment = max(existing + [-1]) + 1
    else:
        comments_text = f'{_DECLARATION}<w:comments xmlns:w="{W_NS}"></w:comments>'
        comments_root = ET.fromstring(comments_text)
        next_comment = 0
    parents = _parents(root)
    added = 0
    for edit_id, first in writer.first.items():
        reason = _reason(edits.get(edit_id) or {}, language)
        if not reason:
            if first.tag == W + "commentRangeStart":
                parents[first].remove(first)
            continue
        number = str(next_comment)
        next_comment += 1
        added += 1
        if first.tag == W + "commentRangeStart":
            first.set(W + "id", number)
        else:
            holder = parents[first]
            holder.insert(list(holder).index(first), ET.Element(W + "commentRangeStart", {W + "id": number}))
        last = writer.last[edit_id]
        holder = parents[last]
        index = list(holder).index(last) + 1
        reference = ET.Element(W + "r")
        ET.SubElement(reference, W + "commentReference", {W + "id": number})
        holder.insert(index, ET.Element(W + "commentRangeEnd", {W + "id": number}))
        holder.insert(index + 1, reference)
        comments_root.append(_comment_xml(int(number), reason, writer.date))

    files["word/document.xml"] = _serialize(root, raw).encode("utf-8")
    if added:
        files["word/comments.xml"] = _serialize(comments_root, comments_text).encode("utf-8")
        if not comments_raw:
            files["[Content_Types].xml"] = _with_comments_type(files["[Content_Types].xml"].decode("utf-8")).encode("utf-8")
            rels_name = "word/_rels/document.xml.rels"
            files[rels_name] = _with_comments_rel(files[rels_name].decode("utf-8")).encode("utf-8")

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as package:
        names = [info.filename for info, _ in entries]
        for name in names + [n for n in files if n not in names]:
            package.writestr(name, files[name])
    return out.getvalue()


def _with_comments_type(content_types: str) -> str:
    if "/word/comments.xml" in content_types:
        return content_types
    return content_types.replace("</Types>", f'<Override PartName="/word/comments.xml" ContentType="{COMMENTS_TYPE}"/></Types>')


def _with_comments_rel(rels: str) -> str:
    if COMMENTS_REL in rels:
        return rels
    numbers = [int(n) for n in re.findall(r'Id="rId(\d+)"', rels)]
    rel_id = f"rId{max(numbers + [0]) + 1}"
    return rels.replace("</Relationships>",
                        f'<Relationship Id="{rel_id}" Type="{COMMENTS_REL}" Target="comments.xml"/></Relationships>')


def accept_review_changes(docx_bytes: bytes) -> bytes:
    """See the module note."""
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as package:
        entries = [(info, package.read(info.filename)) for info in package.infolist()]
    files = {info.filename: data for info, data in entries}

    ours = set()
    comments_raw = files.get("word/comments.xml")
    if comments_raw:
        comments_text = comments_raw.decode("utf-8")
        register_namespaces(comments_text)
        comments_root = ET.fromstring(comments_text)
        for comment in list(comments_root.findall(W + "comment")):
            if comment.get(W + "author") == AUTHOR:
                ours.add(comment.get(W + "id"))
                comments_root.remove(comment)
        files["word/comments.xml"] = _serialize(comments_root, comments_text).encode("utf-8")

    raw = files["word/document.xml"].decode("utf-8")
    register_namespaces(raw)
    root = ET.fromstring(raw)
    parents = _parents(root)
    for element in list(root.iter()):
        if element.get(W + "author") == AUTHOR and element.tag == W + "del":
            parents[element].remove(element)
        elif element.get(W + "author") == AUTHOR and element.tag == W + "ins":
            holder = parents[element]
            index = list(holder).index(element)
            holder.remove(element)
            for offset, child in enumerate(list(element)):
                holder.insert(index + offset, child)
                parents[child] = holder
        elif element.tag in {W + "commentRangeStart", W + "commentRangeEnd"} and element.get(W + "id") in ours:
            parents[element].remove(element)
        elif element.tag == W + "r" and any(ref.get(W + "id") in ours for ref in element.findall(W + "commentReference")):
            parents[element].remove(element)
    files["word/document.xml"] = _serialize(root, raw).encode("utf-8")

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as package:
        for info, _ in entries:
            package.writestr(info.filename, files[info.filename])
    return out.getvalue()
