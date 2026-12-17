"""
Evidence for a verdict: where each quote sits in SAMA and in the POA, so the
screen can show the full rule with the quoted sentence highlighted, and the
POA page with the quoted wording highlighted.
Location: lib/python/legal_platform/poa_evidence.py

Quotes were already verified by poa_verify (same letters after normalisation).
Here they are located in the original text, so the highlight covers the exact
characters as they are written (with diacritics, original digits, etc.).
"""

from __future__ import annotations

import re
from typing import Optional

from . import poa_catalogue as catalogue
from . import poa_retrieval

_SENTENCE_END = re.compile(r"[.!؟?؛;]\s|\n")


# -----------------------------------------------------------------------------
# Locating a normalised quote in the original text
# -----------------------------------------------------------------------------
def _normalised_with_map(text: str) -> tuple[str, list[int]]:
    """The normalised text and, for each of its characters, the index of the
    original character it came from."""
    out, index_map = [], []
    previous_space = True
    for i, char in enumerate(text):
        piece = catalogue.normalise(char)
        if not piece:
            # removed (diacritic) or punctuation/space -> a single space
            if catalogue._DIACRITICS.match(char):
                continue
            if not previous_space:
                out.append(" ")
                index_map.append(i)
                previous_space = True
            continue
        for p in piece:
            out.append(p)
            index_map.append(i)
        previous_space = False
    return "".join(out), index_map


def locate(quote: str, text: str) -> Optional[tuple[int, int]]:
    """(start, end) of the quote in the original text, or None."""
    target = catalogue.normalise(quote)
    if not target:
        return None
    normalised, index_map = _normalised_with_map(str(text or ""))
    position = normalised.find(target)
    if position < 0:
        return None
    start = index_map[position]
    end = index_map[position + len(target) - 1] + 1
    return start, end


def _sentence_around(text: str, span: tuple[int, int]) -> tuple[int, int]:
    """Widen a span to the sentence (or line) it belongs to."""
    start, end = span
    previous = [m.end() for m in _SENTENCE_END.finditer(text, 0, start)]
    sentence_start = previous[-1] if previous else 0
    following = _SENTENCE_END.search(text, end)
    sentence_end = following.start() + 1 if following else len(text)
    return sentence_start, min(sentence_end, len(text))


# -----------------------------------------------------------------------------
# SAMA and POA evidence
# -----------------------------------------------------------------------------
def sama_evidence(reason: dict) -> Optional[dict]:
    chunk = poa_retrieval.get_chunk(reason.get("sama_chunk_id", ""))
    if not chunk or not reason.get("sama_quote"):
        return None
    text = chunk["chunk_text"]
    span = locate(reason["sama_quote"], text)
    if not span:
        return None
    sentence = _sentence_around(text, span)
    pages = (f"{chunk['start_page']}" if chunk["start_page"] == chunk["end_page"]
             else f"{chunk['start_page']}–{chunk['end_page']}")
    return {
        "chunk_id": chunk["chunk_id"],
        "reference": chunk["heading_path"],
        "rule_numbers": chunk["item_numbers"],
        "pages": [chunk["start_page"], chunk["end_page"]],
        "pages_label": pages,
        "text": text,                                  # the full chunk, as written in SAMA
        "highlight": {"start": span[0], "end": span[1]},
        "sentence": {"start": sentence[0], "end": sentence[1]},
        "quote_as_written": text[span[0]:span[1]],
    }


def poa_evidence(quote: str, pages: list[dict]) -> Optional[dict]:
    if not quote:
        return None
    for page in pages:
        text = str(page.get("page_text") or "")
        span = locate(quote, text)
        if span:
            line_start = text.rfind("\n", 0, span[0]) + 1
            line_end = text.find("\n", span[1])
            line_end = len(text) if line_end < 0 else line_end
            return {
                "page_id": page.get("page_id", ""),
                "page_number": int(float(page.get("page_number") or 0)),
                "line": text[line_start:line_end].strip(),
                "highlight_in_line": {"start": span[0] - line_start, "end": span[1] - line_start},
                "quote_as_written": text[span[0]:span[1]],
            }
    return None


def attach_evidence(result: dict, pages: list[dict]) -> dict:
    """The verdict with an `evidence` entry on every reason, plus the POA line
    that covers the action (from the coverage check)."""
    enriched = dict(result)
    reasons = []
    for reason in result.get("reasons") or []:
        reasons.append(dict(reason, evidence={"sama": sama_evidence(reason),
                                              "poa": poa_evidence(reason.get("poa_quote", ""), pages)}))
    enriched["reasons"] = reasons
    coverage_quote = (result.get("coverage") or {}).get("poa_quote", "")
    enriched["coverage_evidence"] = poa_evidence(coverage_quote, pages)
    return enriched
