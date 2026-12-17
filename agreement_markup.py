"""
The contract review shown on the agreement's own pages: each wording edit
of the clause review (agreement_analysis.clean_edits) is found in the
page text, so the screen can show the words to change in red and an
arrow to how they should read.
Location: lib/python/legal_platform/agreement_markup.py

mark_pages(pages, documents, clause_reviews) ->
  {"pages": [{page_id, document_name, page_number, changes,
              segments: [{"text": ..., "edit_id": ""|id, "kind": "text"|"mark"|"insert"}]}],
   "edits": {edit_id: edit + risk_level, clause_number, heading, page_id},
   "unplaced": [edit_id, ...]}
An edit whose words are not found on any page (the model changed them, or
they run across a page break) is listed in "unplaced", never put in the
wrong place.
"""

from __future__ import annotations

import difflib
import hashlib
import re
from typing import Any, Optional

from .arabic_text import repair_ligatures

# Arabic diacritics and tatweel, ignored when matching.
_IGNORABLE = "ـًٌٍَُِّْٰ"
_TRIM = " \t\r\n.,;:،؛!?\"'«»()[]"


def _records(value: Any) -> list[dict]:
    if value is None:
        return []
    if hasattr(value, "fillna") and hasattr(value, "to_dict"):
        return value.fillna("").to_dict("records")
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


# Words are matched on a projection of the text that ignores diacritics,
# tatweel, punctuation, spacing, letter case, and the letters a PDF often
# stores out of order (alef forms and lam: "املادة" and "المادة" match, and
# "خلال (15) ،يوم" matches "خلال (15) يوم"). Each projected character keeps
# its position in the real text, so the marked span is exact.
_DROP_FOR_MATCH = set(_IGNORABLE) | set("اأإآٱل")
_MATCH_MAP = {"ة": "ه", "ى": "ي", "ؤ": "و", "ئ": "ي"}
_DROPPABLE_LETTERS = set("اأإآٱل")


def _projection(text: str) -> tuple[str, list[int]]:
    chars, index, space = [], [], True
    for position, char in enumerate(text):
        if char in _DROP_FOR_MATCH:
            continue
        char = _MATCH_MAP.get(char, char).lower()[:1]
        if not char.isalnum():
            if not space:
                chars.append(" ")
                index.append(position)
                space = True
            continue
        chars.append(char)
        index.append(position)
        space = False
    return "".join(chars), index


def _find(text: str, words: str, taken: list, minimum: int = 3) -> Optional[tuple]:
    projected, index = _projection(text)
    needle = _projection(words)[0].strip()
    if len(needle.replace(" ", "")) < minimum:
        return None
    start = 0
    while True:
        at = projected.find(needle, start)
        if at < 0:
            return None
        stop = at + len(needle)
        if (at == 0 or projected[at - 1] == " ") and (stop == len(projected) or projected[stop] == " "):
            a, b = index[at], index[stop - 1] + 1
            while a > 0 and text[a - 1] in _DROPPABLE_LETTERS:          # the word's own leading alef / lam
                a -= 1
            while b < len(text) and (text[b] in _DROPPABLE_LETTERS or text[b] in _IGNORABLE):
                b += 1
            if all(b <= x or a >= y for x, y in taken):
                return a, b
        start = at + 1


# -----------------------------------------------------------------------------
# Changes worked out from a clause's proposed wording
# -----------------------------------------------------------------------------
# When a clause review has no exact edits but proposes a new wording for the
# clause, the changes are found by comparing the clause text with that
# wording word by word: only the words that differ are marked. Words are
# compared on a skeleton that ignores diacritics, tatweel, alef / lam forms
# and ta marbuta / alef maqsura, so the PDF's letter-order damage
# ("املادة" for "المادة", "الالزمة" for "اللازمة") is not taken for a change.
_SKELETON_DROP = set("اأإآٱلـ") | set(_IGNORABLE)
_SKELETON_MAP = str.maketrans({"ة": "ه", "ى": "ي", "ؤ": "و", "ئ": "ي"})
_PLACEHOLDER = re.compile(r"_{3,}|\[[^\]]*\]|…|\.\.\.")
_NODE_ID = re.compile(r"\s*[(\[]?\s*NODE_[0-9A-Za-z]{6,}\s*[)\]]?")
# Advice about the clause, not wording for it ("يُستحسن إضافة جملة ...",
# "يُعدل النص ليُشترط ...", "Add a reference to ...").
_ADVICE = re.compile(
    r"يُ?ستحسن|يُ?قترح|نقترح|يُ?نصح|نوصي|يُ?وصى|يُ?عدل النص|تعديل (النص|البند|الصياغة)|يُ?ضاف|إضافة (جملة|بند|فقرة|نص|شرط|عبارة)"
    r"|بعد ذكر|ليُ?شترط|ينبغي|يجب (تعديل|إضافة|حذف)|استبدال (النص|البند|عبارة|الجملة)|حذف (عبارة|الجملة|النص)"
    r"|^\s*(add|consider|recommend|suggest|amend|insert|replace|include|ensure|clarify|specify|revise|delete)\b"
    r"|\bit is (recommended|advisable)\b|\bshould be (amended|added|replaced|revised)\b", re.IGNORECASE)
_QUOTED = re.compile(r"[\"'«“‘]([^\"'«»“”‘’]{12,})[\"'»”’]")
SIMILAR_ENOUGH = 0.6            # at least this alike: only the differing words are marked
MAX_CHANGES = 5                 # more separate changes than this: the clause is replaced whole
CONTEXT_WORDS = 2               # unchanged words kept around a change to find it in the right place


def _skeleton(word: str) -> str:
    core = str(word).strip(_TRIM + "-–—").translate(_SKELETON_MAP).casefold()
    return "".join(ch for ch in core if ch not in _SKELETON_DROP) or core


def _arabic_share(text: str) -> float:
    letters = re.findall(r"[^\W\d_]", text or "")
    return sum(1 for ch in letters if "؀" <= ch <= "ۿ") / len(letters) if letters else 0.0


_LATIN = re.compile(r"[A-Za-z]")
BILINGUAL = (0.25, 0.75)        # a clause with this share of Arabic letters has Arabic and English lines


def text_language(text: str) -> str:
    """"ar", "en" or "" (no letters: numbers, punctuation)."""
    if _arabic_share(text) >= 0.5:
        return "ar"
    return "en" if _LATIN.search(text or "") else ""


def language_mismatch(edit: dict, clause_text: str = "") -> bool:
    """True when an edit's new wording is not in the language of the line it
    changes (its original words, or the sentence an addition follows; for an
    addition without one, the clause when the clause has one language)."""
    if not isinstance(edit, dict) or edit.get("type") in {"delete", "advice"}:
        return False
    new = text_language(str(edit.get("replacement") or ""))
    line = text_language(str(edit.get("original") or ""))
    if not line and clause_text and not BILINGUAL[0] <= _arabic_share(clause_text) <= BILINGUAL[1]:
        line = text_language(clause_text)
    return bool(new and line and new != line)


def derive_edits(review: dict, clause_text: str) -> list[dict]:
    """Edits for one clause review, from its proposed wording (see above):
    - advice instead of wording: a quoted sentence in it is added at the end
      of the clause; otherwise it is listed apart (type "advice");
    - a wording close to the clause: only the differing words are marked;
    - a rewrite: the clause is replaced whole.
    A bilingual clause (Arabic and English lines) is compared language by
    language: its Arabic lines with the Arabic proposal, its English lines
    with the English one, so no line gets wording in the other language."""
    share = _arabic_share(clause_text)
    if not BILINGUAL[0] <= share <= BILINGUAL[1]:
        return _derive(review, clause_text, share >= 0.5, True)
    lines = [line for line in clause_text.split("\n") if line.strip()]
    edits = []
    for arabic in (True, False):
        mine = [i for i, line in enumerate(lines) if (text_language(line) == "ar") == arabic and text_language(line)]
        if not mine:
            continue
        contiguous = mine == list(range(mine[0], mine[-1] + 1))
        edits += _derive(review, "\n".join(lines[i] for i in mine), arabic, contiguous)
    clause_id = str(review.get("clause_id") or "")
    return [dict(edit, edit_id=f"{clause_id}-D{n}") for n, edit in enumerate(edits, 1)]


def _derive(review: dict, clause_text: str, arabic: bool, whole_ok: bool) -> list[dict]:
    """derive_edits for text in one language; whole_ok: the text is one
    stretch of the page, so a rewrite may replace it whole."""
    proposed = _NODE_ID.sub("", str(review.get("proposed_wording_ar" if arabic else "proposed_wording_en") or "")).strip()
    clause_id = str(review.get("clause_id") or "")
    if not proposed or not clause_text.strip() or (_arabic_share(proposed) >= 0.5) != arabic:
        return []
    reason = {"reason_ar": _NODE_ID.sub("", str(review.get("recommended_change_ar") or "")).strip()[:400],
              "reason_en": _NODE_ID.sub("", str(review.get("recommended_change_en") or "")).strip()[:400],
              "derived": True}
    old = clause_text.split()

    if _ADVICE.search(proposed):
        quoted = [q.strip() for q in _QUOTED.findall(proposed) if (_arabic_share(q) >= 0.5) == arabic]
        if quoted and not _PLACEHOLDER.search(quoted[0]):
            return [{"edit_id": f"{clause_id}-D1", "clause_id": clause_id, "type": "add",
                     "original": clause_text.strip(), "fallback_original": " ".join(old[-CONTEXT_WORDS - 1:]),
                     "replacement": _end_without_stop(quoted[0], clause_text), **reason}]
        return [{"edit_id": f"{clause_id}-D1", "clause_id": clause_id, "type": "advice",
                 "original": "", "replacement": proposed, **reason}]
    if _PLACEHOLDER.search(proposed):
        return []

    new = proposed.split()
    matcher = difflib.SequenceMatcher(None, [_skeleton(w) for w in old], [_skeleton(w) for w in new], autojunk=False)
    if matcher.ratio() >= 0.999:
        return []
    groups = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if groups and i1 - groups[-1][1] <= 3 and j1 - groups[-1][3] <= 3:
            groups[-1] = (groups[-1][0], i2, groups[-1][2], j2)
        else:
            groups.append((i1, i2, j1, j2))
    if matcher.ratio() < SIMILAR_ENOUGH or len(groups) > MAX_CHANGES:
        if not 0.3 <= len(proposed) / max(len(clause_text), 1) <= 3:
            return []
        if not whole_ok:            # the lines are spread among the other language's: listed apart
            return [{"edit_id": f"{clause_id}-D1", "clause_id": clause_id, "type": "advice",
                     "original": "", "replacement": proposed, **reason}]
        return [{"edit_id": f"{clause_id}-D1", "clause_id": clause_id, "type": "replace",
                 "original": clause_text.strip(), "replacement": _end_without_stop(proposed, clause_text), **reason}]

    edits = []
    for i1, i2, j1, j2 in groups:
        before = " ".join(old[max(0, i1 - CONTEXT_WORDS):i1])
        after = " ".join(old[i2:i2 + CONTEXT_WORDS])
        original, replacement = " ".join(old[i1:i2]), " ".join(new[j1:j2])
        if original and replacement:
            kind = "replace"
        elif original:
            kind = "delete"
        elif before:
            kind, original = "add", ""
        else:                                   # added before the first word: replace that word
            kind, original, replacement = "replace", old[0], replacement + " " + old[0]
            after = " ".join(old[1:1 + CONTEXT_WORDS])
        if kind == "replace":
            original, replacement = _trim_shared_punctuation(original, replacement)
        # the page's own punctuation after the changed words (or after an addition's anchor) stays
        followed = (original if kind == "replace" else before if kind == "add" else "")[-1:]
        replacement = _end_without_stop(replacement, followed) if kind != "delete" else replacement
        edits.append({"edit_id": f"{clause_id}-D{len(edits) + 1}", "clause_id": clause_id, "type": kind,
                      "original": original if kind != "add" else before, "replacement": replacement,
                      "context_before": "" if kind == "add" else before, "context_after": after, **reason})
    return edits


_STOPS = ".،,؛;:"


def _end_without_stop(text: str, followed_by: str) -> str:
    """No full stop at the end of new wording that the page's own
    punctuation follows (it would show twice)."""
    text = text.strip()
    return text.rstrip(_STOPS).rstrip() if followed_by.strip()[-1:] in _STOPS and text[-1:] in _STOPS else text


def _trim_shared_punctuation(original: str, replacement: str) -> tuple[str, str]:
    """"(15)" -> "(30)" becomes "15" -> "30": the brackets stay as they are."""
    while original and replacement and original[0] == replacement[0] and not original[0].isalnum():
        original, replacement = original[1:], replacement[1:]
    while original and replacement and original[-1] == replacement[-1] and not original[-1].isalnum():
        original, replacement = original[:-1], replacement[:-1]
    return original.strip() or original, replacement.strip() or replacement


def _with_derived_edits(clause_reviews: list, clause_map: Optional[dict]) -> list:
    texts = {str(c.get("clause_id") or ""): str(c.get("full_text") or "")
             for c in (clause_map or {}).get("clauses") or [] if isinstance(c, dict)}
    out = []
    for review in clause_reviews or []:
        if isinstance(review, dict) and not review.get("edits") and texts.get(str(review.get("clause_id") or "")):
            review = dict(review, edits=derive_edits(review, texts[str(review["clause_id"])]))
        if isinstance(review, dict) and review.get("edits"):
            # New wording in the other language than its line is never put in the line: it is listed apart.
            text = texts.get(str(review.get("clause_id") or ""), "")
            review = dict(review, edits=[
                dict(edit, type="advice", original="", language_mismatch=True)
                if language_mismatch(edit, text) else edit for edit in review["edits"]])
        out.append(review)
    return out


DECISIONS = ("accepted", "rejected")


def edit_fingerprint(edit: dict) -> str:
    """What the change says (type, old and new wording). A decision is kept
    for an edit only while this stays the same: a review run again may give
    the same edit_id a different change, which then starts undecided."""
    key = "|".join(str(edit.get(k) or "") for k in ("type", "original", "replacement"))
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def decision_of(edit: dict, decisions: Optional[dict]) -> str:
    """"accepted", "rejected" or "pending" for one edit."""
    entry = (decisions or {}).get(str(edit.get("edit_id") or ""))
    if isinstance(entry, dict) and entry.get("decision") in DECISIONS \
            and entry.get("fingerprint") == edit_fingerprint(edit):
        return entry["decision"]
    return "pending"


def _with_decisions(clause_reviews: list, decisions: Optional[dict], leave_out: tuple) -> list:
    """Each edit with its decision and fingerprint; edits whose decision is
    in leave_out are dropped (e.g. the rejected ones, for the Word file)."""
    out = []
    for review in clause_reviews or []:
        if isinstance(review, dict) and review.get("edits"):
            edits = []
            for edit in review["edits"]:
                if not isinstance(edit, dict):
                    continue
                decision = decision_of(edit, decisions)
                if decision not in leave_out:
                    edits.append(dict(edit, decision=decision, fingerprint=edit_fingerprint(edit)))
            review = dict(review, edits=edits)
        out.append(review)
    return out


def _page_rows(pages: Any, documents: Any) -> tuple[list[dict], dict]:
    names = {str(row.get("case_document_id", "")): str(row.get("original_filename") or row.get("file_name") or "")
             for row in _records(documents)}
    rows = []
    for row in _records(pages):
        page_id = str(row.get("page_id") or row.get("case_document_page_id") or "")
        if page_id:
            rows.append({"page_id": page_id, "document_id": str(row.get("case_document_id") or ""),
                         "page_number": int(float(row.get("page_number") or 0)),
                         "text": repair_ligatures(str(row.get("page_text") or ""))})
    rows.sort(key=lambda r: (r["document_id"], r["page_number"]))
    return rows, names


def _placements(rows: list[dict], clause_reviews: list, clauses: Optional[dict] = None) -> tuple[dict, dict, list]:
    """Where each edit's words are on the pages: (edits by id, page_id ->
    [(start, end, edit_id, kind)], ids of edits not placed). The pages of
    the edit's own clause are searched first. An addition is placed after
    its anchor sentence, which may also carry a change.
    Every edit is placed (only advice is left apart):
      1. its words, exactly (ignoring punctuation and PDF letter damage);
      2. its words, closely (a misquoted word: "وإسدال" for "وسداد");
      3. at the end of its clause (an addition without an anchor; a change
         whose words are not in the text is shown there, marked detached);
      4. at the end of the clause's last page."""
    by_id = {r["page_id"]: r for r in rows}
    clauses = clauses or {}
    edits, placements, unplaced = {}, {r["page_id"]: [] for r in rows}, []
    for review in clause_reviews or []:
        if not isinstance(review, dict):
            continue
        own_pages = [str(x) for x in review.get("source_page_ids") or [] if str(x) in by_id]
        search = own_pages + [r["page_id"] for r in rows if r["page_id"] not in own_pages]
        for edit in review.get("edits") or []:
            if not isinstance(edit, dict) or not edit.get("edit_id"):
                continue
            edit_id = str(edit["edit_id"])
            edits[edit_id] = dict(edit, original=repair_ligatures(str(edit.get("original") or "")),
                                  risk_level=review.get("risk_level", ""),
                                  clause_number=review.get("clause_number", ""),
                                  heading=review.get("heading", ""), page_id="")
            words = edit.get("original") or ""
            kind = "insert" if edit.get("type") == "add" else "mark"
            placed = False
            if words and edit.get("type") != "advice":
                attempts = [edit] + ([dict(edit, original=edit["fallback_original"])] if edit.get("fallback_original") else [])
                for page_id, attempt in [(page_id, attempt) for attempt in attempts for page_id in search]:
                    taken = [] if kind == "insert" else [(a, b) for a, b, _, k in placements[page_id] if k == "mark"]
                    span = _find_in_context(by_id[page_id]["text"], attempt, taken)
                    if span:
                        placements[page_id].append((span[0], span[1], edit_id, kind))
                        edits[edit_id]["page_id"] = page_id
                        placed = True
                        break
            if not placed and edit.get("type") != "advice" and kind == "mark" and words:
                for page_id in search:
                    taken = [(a, b) for a, b, _, k in placements[page_id] if k == "mark"]
                    span = _find_close(by_id[page_id]["text"], words, taken)
                    if span:
                        placements[page_id].append((span[0], span[1], edit_id, "mark"))
                        edits[edit_id]["page_id"] = page_id
                        placed = True
                        break
            if not placed and edit.get("type") != "advice" and search:
                clause = clauses.get(str(review.get("clause_id") or "")) or {}
                clause_words = str(clause.get("full_text") or "").split()
                anchors = [" ".join(clause_words), " ".join(clause_words[-6:]), " ".join(clause_words[-3:]),
                           str(clause.get("heading") or review.get("heading") or "")]
                for anchor, page_id in [(a, p) for a in anchors if a.strip() for p in search]:
                    span = _find(by_id[page_id]["text"], anchor, [])
                    if span:
                        placements[page_id].append((span[0], span[1], edit_id, "insert"))
                        break
                else:
                    page_id = search[0]
                    end = len(by_id[page_id]["text"].rstrip())
                    placements[page_id].append((end, end, edit_id, "insert"))
                edits[edit_id]["page_id"] = page_id
                edits[edit_id]["detached"] = edit.get("type") != "add"
                placed = True
            if not placed:
                unplaced.append(edit_id)
    return edits, placements, unplaced


CLOSE_ENOUGH = 0.75             # a misquoted change is placed where its words are at least this alike


def _find_close(text: str, words: str, taken: list) -> Optional[tuple]:
    """The span of the run of words most like `words` (compared on their
    skeletons), when at least CLOSE_ENOUGH alike."""
    needle = [_skeleton(w) for w in words.split()]
    if len(needle) < 3:
        return None
    tokens = [(m.start(), m.end(), _skeleton(m.group())) for m in re.finditer(r"\S+", text)]
    best, best_span = (0.0, 0), None
    for size in (len(needle), len(needle) + 1, len(needle) - 1):
        for i in range(0, max(0, len(tokens) - size + 1)):
            window = tokens[i:i + size]
            matcher = difflib.SequenceMatcher(None, needle, [t[2] for t in window], autojunk=False)
            # share of the quoted words found, then the quote's own length preferred
            score = (sum(block.size for block in matcher.get_matching_blocks()) / len(needle), -abs(size - len(needle)))
            if score > best:
                span = (window[0][0], window[-1][1])
                if all(span[1] <= a or span[0] >= b for a, b in taken):
                    best, best_span = score, span
    if best[0] < CLOSE_ENOUGH or best_span is None:
        return None
    a, b = best_span
    while b > a and text[b - 1] in _TRIM:
        b -= 1
    return a, b


def _find_in_context(text: str, edit: dict, taken: list) -> Optional[tuple]:
    """The span of the edit's words; with its context words when it has
    them (a short change like one number is then found in its own sentence,
    not wherever the number first appears)."""
    words = edit.get("original") or ""
    before, after = edit.get("context_before") or "", edit.get("context_after") or ""
    if before or after:
        whole = _find(text, " ".join(x for x in (before, words, after) if x), [])
        if whole:
            inner = _find(text[whole[0]:whole[1]], words, [], minimum=1)
            if inner:
                span = (whole[0] + inner[0], whole[0] + inner[1])
                if all(span[1] <= a or span[0] >= b for a, b in taken):
                    return span
    return _find(text, words, taken)


def mark_pages(pages: Any, documents: Any, clause_reviews: list) -> dict:
    rows, names = _page_rows(pages, documents)
    edits, placements, unplaced = _placements(rows, clause_reviews)
    out_pages = []
    for row in rows:
        text, segments, cursor = row["text"], [], 0
        for start, end, edit_id, kind in sorted(placements[row["page_id"]]):
            if kind == "insert":            # the anchor stays as it is; the new words follow it
                if end > cursor:
                    segments.append({"text": text[cursor:end], "edit_id": "", "kind": "text"})
                    cursor = end
                segments.append({"text": "", "edit_id": edit_id, "kind": "insert"})
                continue
            if start > cursor:
                segments.append({"text": text[cursor:start], "edit_id": "", "kind": "text"})
            segments.append({"text": text[start:end], "edit_id": edit_id, "kind": "mark"})
            cursor = end
        if cursor < len(text):
            segments.append({"text": text[cursor:], "edit_id": "", "kind": "text"})
        out_pages.append({"page_id": row["page_id"], "document_name": names.get(row["document_id"], ""),
                          "page_number": row["page_number"], "changes": len(placements[row["page_id"]]),
                          "segments": segments})
    return {"pages": out_pages, "edits": edits, "unplaced": unplaced}


# -----------------------------------------------------------------------------
# The contract as one structured document
# -----------------------------------------------------------------------------
# contract_document(...) ->
#   {"blocks": [block, ...], "edits": {...}, "unplaced": [...], "changes": n}
# block: {"type": "document", "text"}            a file of the package (when several)
#        {"type": "page", "page_number"}         where a page of the original starts
#        {"type": "heading", "level", "runs"}
#        {"type": "paragraph" | "item", "runs"}
#        {"type": "table", "rows": [{"header": bool, "cells": [runs, ...]}]}
# run:   {"text", "kind": "text"} | {"text", "kind": "mark", "edit_id", "last"}
#        | {"text": "", "kind": "insert", "edit_id"}
# A mark's "last" piece is where its new wording is shown.

_HEADING_WORDS = re.compile(
    r"^\s*(#{1,6}\s|المادة|املادة|مادة|البند|بند|الفصل|الباب|الملحق|ملحق|التمهيد|تمهيد|"
    r"article\b|clause\b|section\b|schedule\b|annex\b|appendix\b|preamble\b)", re.IGNORECASE)
_ITEM_START = re.compile(r"^\s*([-•*·▪●]\s+|\(\s*[☒☐✓✔xX]?\s*\)\s*)")
_NUMBERED_START = re.compile(
    r"^\s*(-?\(?[0-9٠-٩]+(\.[0-9٠-٩]+)*\s*[\.\-\):–]|\(?[أ-ي]\)\s|"
    r"(أولاً|ثانياً|ثالثاً|رابعاً|خامساً|سادساً|سابعاً|ثامناً|تاسعاً|عاشراً)\s*[:\-–])")
_TABLE_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{2,}")


def _norm(text: str) -> str:
    clean = "".join(ch for ch in str(text or "") if ch not in _IGNORABLE)
    clean = re.sub(r"^[\s#\-–:.()0-9٠-٩]+", "", clean)
    return re.sub(r"\s+", " ", clean).strip(_TRIM).casefold()


_LABEL = re.compile(r"^\s*(المادة|املادة|مادة|البند|بند|article|clause|section)\s+[^:：\n]{1,25}?\s*[:：]\s*",
                    re.IGNORECASE)


def _split_heading(line: str, heading_words: list) -> Optional[int]:
    """Where the title ends in a line that starts with an article label and
    goes on with the article's text ("المادة العاشرة: حل النزاعات: تتم ...").
    The title is the label, then a known clause heading (from the clause
    map) or the words up to a second colon. None when the line has no
    label or is only a title."""
    match = _LABEL.match(line)
    if not match:
        return None
    rest = line[match.end():]
    words = list(re.finditer(r"\S+", rest))
    if len(words) <= 6 and not re.search(r"[.،,؛;]\s*\S", rest):
        return None                             # the line is only a title
    end = match.end()
    best = 0
    for heading in heading_words:
        n = len(heading)
        if n and len(words) > n and tuple(_skeleton(w.group()) for w in words[:n]) == heading:
            best = max(best, n)
    if best:
        end = match.end() + words[best - 1].end()
    else:
        colon = re.search(r"[:：]", rest[:45])
        if colon:
            end = match.end() + colon.end()
    while end < len(line) and line[end] in " \t:：-–":
        end += 1
    return end if end < len(line.rstrip()) else None


def _is_heading(line: str, headings: set) -> bool:
    text = line.strip()
    if not text or len(text) > 120 or text.startswith("|"):
        return False
    if text.startswith("#"):
        return True
    norm = _norm(text)
    if norm and any(norm == h or (norm.endswith(h) and len(norm) <= len(h) + 30) for h in headings):
        return True
    return bool(_HEADING_WORDS.match(text)) and len(text) <= 90 and not text.rstrip().endswith((".", "،", ","))


def _runs(text: str, start: int, end: int, marks: list) -> list[dict]:
    """The runs of text[start:end]: plain text, marked words, additions."""
    runs, cursor = [], start
    events = []
    for a, b, edit_id, kind in marks:
        if kind == "insert":
            # after the anchor, or after a change that covers the anchor's end
            position = max([b] + [mb for ma, mb, _, mk in marks if mk == "mark" and ma < b < mb])
            if start < position <= end:
                events.append((position, 1, edit_id, "insert", position))
        elif b > start and a < end:
            events.append((max(a, start), 0, edit_id, "mark", min(b, end)))
    for position, _, edit_id, kind, stop in sorted(events):
        if position > cursor:
            runs.append({"text": text[cursor:position], "kind": "text"})
            cursor = position
        if kind == "insert":
            runs.append({"text": "", "kind": "insert", "edit_id": edit_id})
        elif stop > cursor:
            runs.append({"text": text[cursor:stop], "kind": "mark", "edit_id": edit_id, "last": False})
            cursor = stop
    if cursor < end:
        runs.append({"text": text[cursor:end], "kind": "text"})
    return runs


def _table_cells(text: str, line_start: int, line: str) -> list[tuple[int, int]]:
    cells, position = [], 0
    pieces = line.split("|")
    for index, piece in enumerate(pieces):
        piece_start = position
        position += len(piece) + 1
        if (index == 0 or index == len(pieces) - 1) and not piece.strip():
            continue
        lead = len(piece) - len(piece.lstrip())
        cells.append((line_start + piece_start + lead, line_start + piece_start + len(piece.rstrip())))
    return cells


def _page_blocks(text: str, marks: list, headings: set, heading_words: Optional[list] = None) -> list[dict]:
    lines, offset = [], 0
    for line in text.split("\n"):
        lines.append((offset, line))
        offset += len(line) + 1
    blocks, paragraph = [], None

    def close():
        nonlocal paragraph
        if paragraph:
            kind, a, b = paragraph
            runs = _runs(text, a, b, marks)
            if any(r["text"].strip() or r["kind"] == "insert" for r in runs):
                blocks.append({"type": kind, "runs": runs})
        paragraph = None

    index = 0
    while index < len(lines):
        start, line = lines[index]
        stripped = line.strip()
        lead = len(line) - len(line.lstrip())
        if not stripped:
            close()
            index += 1
            continue
        if stripped.startswith("|") and stripped.count("|") >= 2:
            close()
            rows = []
            while index < len(lines) and lines[index][1].strip().startswith("|"):
                row_start, row_line = lines[index]
                if _TABLE_SEPARATOR.match(row_line.strip().strip("|")):
                    if rows:
                        rows[-1]["header"] = True
                else:
                    rows.append({"header": False, "cells": [_runs(text, a, b, marks)
                                                            for a, b in _table_cells(text, row_start, row_line)]})
                index += 1
            width = max((len(r["cells"]) for r in rows), default=0)
            for row in rows:
                row["cells"] += [[] for _ in range(width - len(row["cells"]))]
            if rows:
                blocks.append({"type": "table", "rows": rows})
            continue
        split = _split_heading(line, heading_words or [])
        if split is not None:
            close()
            blocks.append({"type": "heading", "level": 2,
                           "runs": _runs(text, start + lead, start + len(line[:split].rstrip(" \t:：-–")), marks)})
            paragraph = ("paragraph", start + split, start + len(line.rstrip()))
        elif _is_heading(stripped, headings):
            close()
            hashes = len(stripped) - len(stripped.lstrip("#"))
            skip = lead + (hashes + (1 if stripped[hashes:hashes + 1] == " " else 0) if hashes else 0)
            blocks.append({"type": "heading", "level": min(max(hashes, 2), 4) if hashes else 2,
                           "runs": _runs(text, start + skip, start + len(line.rstrip()), marks)})
        elif _ITEM_START.match(stripped):
            close()
            marker = _ITEM_START.match(line).end()
            box = line[:marker].strip()
            paragraph = ("item", start + (lead if box.startswith("(") else marker), start + len(line.rstrip()))
        elif _NUMBERED_START.match(stripped) or paragraph is None:
            close()
            paragraph = ("paragraph", start + lead, start + len(line.rstrip()))
        else:
            paragraph = (paragraph[0], paragraph[1], start + len(line.rstrip()))
        index += 1
    close()
    return blocks


_NOISE = re.compile(r"^\s*((\[picture \d+\]\s*)+|[0-9٠-٩]{1,3}|-\s*[0-9٠-٩]{1,3}\s*-|page \d+( of \d+)?)\s*$",
                    re.IGNORECASE)


def _is_noise(block: dict) -> bool:
    """A reading marker ("[picture 1]") or a bare page number: not contract text."""
    if block["type"] not in {"paragraph", "item"} or any(r["kind"] != "text" for r in block["runs"]):
        return False
    return bool(_NOISE.match("".join(r["text"] for r in block["runs"])))


def _all_runs(block: dict):
    if block["type"] == "table":
        for row in block["rows"]:
            for cell in row["cells"]:
                yield from cell
    else:
        yield from block.get("runs") or []


def edit_placements(pages: Any, documents: Any, clause_reviews: list, clause_map: Optional[dict] = None,
                    decisions: Optional[dict] = None, leave_out: tuple = ()) -> tuple:
    """(page rows, edits by id, page_id -> [(start, end, edit_id, kind)]):
    where every change sits in the page texts, as contract_document places
    it. Used to write the changes into an uploaded Word file."""
    rows, _ = _page_rows(pages, documents)
    clauses = {str(c.get("clause_id") or ""): c for c in (clause_map or {}).get("clauses") or [] if isinstance(c, dict)}
    reviews = _with_decisions(_with_derived_edits(clause_reviews, clause_map), decisions, leave_out)
    edits, placements, _ = _placements(rows, reviews, clauses)
    return rows, edits, placements


def contract_document(pages: Any, documents: Any, clause_reviews: list, clause_map: Optional[dict] = None,
                      decisions: Optional[dict] = None, leave_out: tuple = ()) -> dict:
    """The agreement's extracted text as one document, with each wording
    change in place (see the block format above). decisions: edit_id ->
    {"decision", "fingerprint"} from the attorney; every edit carries its
    "decision" (accepted / rejected / pending); those in leave_out are left out."""
    rows, names = _page_rows(pages, documents)
    clauses = {str(c.get("clause_id") or ""): c for c in (clause_map or {}).get("clauses") or [] if isinstance(c, dict)}
    reviews = _with_decisions(_with_derived_edits(clause_reviews, clause_map), decisions, leave_out)
    edits, placements, unplaced = _placements(rows, reviews, clauses)
    headings = {_norm(c.get("heading")) for c in (clause_map or {}).get("clauses") or []
                if isinstance(c, dict) and len(_norm(c.get("heading"))) >= 3}
    heading_words = [tuple(_skeleton(w) for w in str(c.get("heading") or "").split())
                     for c in (clause_map or {}).get("clauses") or [] if isinstance(c, dict) and c.get("heading")]
    several = len({r["document_id"] for r in rows}) > 1
    blocks, current = [], None
    for row in rows:
        if row["document_id"] != current:           # a new file: its title, no page line
            current = row["document_id"]
            if several:
                blocks.append({"type": "document", "text": names.get(current) or "Document"})
        else:                                       # where the next page of the original starts
            blocks.append({"type": "page", "page_number": row["page_number"], "page_id": row["page_id"]})
        for block in _page_blocks(row["text"], sorted(placements[row["page_id"]]), headings, heading_words):
            if not _is_noise(block):
                block["page_id"] = row["page_id"]   # the contract view draws each page on its own sheet
                blocks.append(block)

    # The contract's own title: its first short line, when it reads as one.
    first = next((b for b in blocks if b["type"] not in {"document", "page"}), None)
    if first and first["type"] == "paragraph":
        line = "".join(r["text"] for r in first["runs"])
        if "\n" not in line.strip() and len(line.strip()) <= 80 and not line.rstrip().endswith((".", "،", ",", ":")):
            first["type"], first["level"] = "heading", 1

    last = {}
    for block in blocks:
        for run in _all_runs(block):
            if run["kind"] == "mark":
                last[run["edit_id"]] = run
    for run in last.values():
        run["last"] = True
    placed = {r["edit_id"] for b in blocks for r in _all_runs(b) if r["kind"] in {"mark", "insert"}}
    unplaced += [edit_id for edit_id in edits if edit_id not in placed and edit_id not in unplaced]
    return {"blocks": blocks, "edits": edits, "unplaced": unplaced, "changes": len(placed),
            "pages": [{"page_id": r["page_id"], "page_number": r["page_number"], "document_id": r["document_id"]}
                      for r in rows]}
