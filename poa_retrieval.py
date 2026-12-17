"""
SAMA retrieval for one requested action.
Location: lib/python/legal_platform/poa_retrieval.py

For each action:
  1. up to 3 searches of the SAMA Knowledge Bank (sama_chunks_embedded):
       - the action as written (Arabic, plus the employee's note),
       - the Najiz option's wording (when the action has one),
       - the employee's own typed words (for typed actions);
     plus one search shared by all actions of a verification about operating an
     account through a POA, worded with the counter facts (who authorises whom);
  2. the best hits are kept, and each hit pulls in the other chunks of its SAMA
     section, so a rule is never seen half-way;
  3. the chunks are ordered by relevance and cut to a character budget.

The text sent to the model is chunk_text from the sama_chunks dataset - the
exact SAMA wording - never the embedded search text.
"""

from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from .config import (
    POA_RETRIEVAL_EXPAND_SECTION,
    POA_RETRIEVAL_MAX_CONTEXT_CHARS,
    POA_RETRIEVAL_QUERIES_PER_ACTION,
    POA_RETRIEVAL_TOP_K,
    POA_SAMA_KB_ID,
    SAMA_CHUNKS_DATASET,
)
from .retrieval import search_knowledge_bank
from .storage import read_dataset

_LOCK = threading.RLock()
_CHUNKS: dict = {"by_id": None, "by_section": None, "at": 0.0}
_CHUNK_CACHE_SECONDS = 600.0
SHARED_ALWAYS = 2          # authority hits always given to every action


# -----------------------------------------------------------------------------
# The SAMA chunks (exact text, pages, sections)
# -----------------------------------------------------------------------------
def load_chunks(force: bool = False) -> tuple[dict, dict]:
    with _LOCK:
        if not force and _CHUNKS["by_id"] is not None and time.time() - _CHUNKS["at"] < _CHUNK_CACHE_SECONDS:
            return _CHUNKS["by_id"], _CHUNKS["by_section"]
    frame = read_dataset(SAMA_CHUNKS_DATASET)
    if frame.empty:
        raise RuntimeError(f"{SAMA_CHUNKS_DATASET} is empty or unreadable.")
    by_id, by_section = {}, {}
    for row in frame.fillna("").to_dict("records"):
        chunk = {
            "chunk_id": str(row.get("chunk_id", "")),
            "section_id": str(row.get("section_id", "")),
            "chapter": str(row.get("chapter", "")),
            "section": str(row.get("section", "")),
            "heading_path": str(row.get("heading_path", "")),
            "chunk_index": int(float(row.get("chunk_index") or 0)),
            "item_numbers": str(row.get("item_numbers", "")),
            "start_page": int(float(row.get("start_page") or 0)),
            "end_page": int(float(row.get("end_page") or 0)),
            "chunk_text": str(row.get("chunk_text", "")),
        }
        by_id[chunk["chunk_id"]] = chunk
        by_section.setdefault(chunk["section_id"], []).append(chunk)
    for chunks in by_section.values():
        chunks.sort(key=lambda c: c["chunk_index"])
    with _LOCK:
        _CHUNKS.update(by_id=by_id, by_section=by_section, at=time.time())
    return by_id, by_section


def get_chunk(chunk_id: str) -> Optional[dict]:
    by_id, _ = load_chunks()
    return by_id.get(str(chunk_id))


# -----------------------------------------------------------------------------
# Queries
# -----------------------------------------------------------------------------
# Najiz and SAMA sometimes use different words for the same operation.
SYNONYMS = {
    "قفل": "إغلاق",
    "تنشيط": "تنشيط الحساب الراكد",
    "السحب": "السحب من الحساب صرف",
    "التحويل": "التحويل الحوالات",
    "الإيداع": "الإيداع في الحساب",
}


def _with_synonyms(text: str) -> str:
    extra = [v for k, v in SYNONYMS.items() if k in text and v not in text]
    return " ".join([text] + extra)

def action_queries(action: dict) -> list[str]:
    from . import poa_catalogue as catalogue

    queries = []
    text = " ".join(x for x in [action.get("action_text_ar", ""), action.get("note", "")] if x).strip()
    text = re.sub(r"\s*رقم\s*[\d٠-٩]*", " ", text).strip()     # numbers only add noise to a search
    if text:
        queries.append(text)
    if action.get("option_id"):
        label = re.sub(r"\s*(?:للحساب\s+)?رقم\s*$", "", catalogue.label(action["option_id"], "ar")).strip()
        if label:
            queries.append(_with_synonyms(label))
    typed = str(action.get("typed_text") or "").strip()
    if action.get("source") == "typed" and typed and typed not in queries:
        queries.append(typed[:400])
    if action.get("dormant_account"):
        queries.append("الحساب الراكد تنشيط الحساب الراكد")
    return queries[:max(1, POA_RETRIEVAL_QUERIES_PER_ACTION + (1 if action.get("dormant_account") else 0))]


def authority_query(request: dict) -> str:
    """One search shared by all actions: who may authorise whom to operate an
    account, worded the way the SAMA rules word that situation."""
    from .poa_verify import nationality_group

    principal = nationality_group((request.get("principal") or {}).get("nationality", ""))
    agent = nationality_group((request.get("counter_party") or {}).get("nationality", ""))
    relation = request.get("relationship_ar", "")
    parts = ["تشغيل الحساب البنكي بموجب وكالة شرعية وتفويض الغير"]
    if principal == "saudi" and agent in ("other", "gcc"):
        parts.append("توكيل المواطن السعودي لغير السعودي أو لغير الخليجي بتشغيل حسابه الشخصي")
    elif principal == "other":
        parts.append("الوافد المقيم توكيل أو تفويض الغير بإدارة وتشغيل حسابه الشخصي")
    elif principal == "gcc":
        parts.append("مواطني دول مجلس التعاون لدول الخليج العربية الحسابات البنكية والتفويض")
    if relation:
        parts.append(relation)
    if request.get("principal_final_exit"):
        parts.append("خروج العميل الوافد نهائياً من المملكة")
    return " ".join(parts)


# -----------------------------------------------------------------------------
# Retrieval
# -----------------------------------------------------------------------------
def _search(query: str) -> list[dict]:
    try:
        hits = search_knowledge_bank(query, limit=POA_RETRIEVAL_TOP_K, kb_id=POA_SAMA_KB_ID)
    except Exception as error:
        print(f"[poa retrieval] search failed: {error!r} query={query!r}")
        return []
    out = []
    for hit in hits:
        meta = hit.get("metadata") or {}
        chunk_id = str(meta.get("chunk_id") or "")
        if chunk_id:
            out.append({"chunk_id": chunk_id, "score": float(hit.get("score") or 0.0), "query": query})
    return out


def retrieve_for_action(action: dict, shared_hits: Optional[list[dict]] = None,
                        max_chars: int = POA_RETRIEVAL_MAX_CONTEXT_CHARS) -> dict:
    """{queries, chunks: [chunk + score + reason], context_chars}"""
    by_id, by_section = load_chunks()
    queries = action_queries(action)
    with ThreadPoolExecutor(max_workers=max(1, len(queries))) as pool:
        results = list(pool.map(_search, queries))
    # The top authority hits (operating an account through a POA) are always
    # included first: every action is done through the POA.
    shared = sorted(shared_hits or [], key=lambda h: -h["score"])
    priority = [dict(h, priority=True) for h in shared[:SHARED_ALWAYS]]
    hits = priority + [h for result in results for h in result]

    best: dict[str, dict] = {}
    for hit in hits:
        if hit["chunk_id"] in by_id and hit["score"] > best.get(hit["chunk_id"], {}).get("score", -1):
            best[hit["chunk_id"]] = dict(hit, priority=hit.get("priority") or
                                         best.get(hit["chunk_id"], {}).get("priority", False))

    # Sections ranked by their best hit (authority sections first); inside a
    # section, chunks in reading order.
    section_score: dict[str, float] = {}
    for chunk_id, hit in best.items():
        section_id = by_id[chunk_id]["section_id"]
        rank = hit["score"] + (10.0 if hit.get("priority") else 0.0)
        section_score[section_id] = max(section_score.get(section_id, -1.0), rank)

    selected, used = [], 0
    for section_id in sorted(section_score, key=lambda s: -section_score[s]):
        section = by_section.get(section_id, [])
        hit_indexes = {by_id[c]["chunk_index"] for c in best if by_id[c]["section_id"] == section_id}
        authority = any(best[c].get("priority") for c in best if by_id[c]["section_id"] == section_id)
        if POA_RETRIEVAL_EXPAND_SECTION and authority:
            members = section                       # the POA rules: always the whole section
        elif POA_RETRIEVAL_EXPAND_SECTION:
            # the hit chunks plus their direct neighbours (a rule split across chunks)
            members = [c for c in section if any(abs(c["chunk_index"] - i) <= 1 for i in hit_indexes)]
        else:
            members = [c for c in section if c["chunk_index"] in hit_indexes]
        for chunk in members:
            size = len(chunk["chunk_text"])
            if used + size > max_chars:
                if chunk["chunk_id"] in best:     # a direct hit that does not fit: stop here
                    break
                continue                          # a neighbour that does not fit: skip it
            hit = best.get(chunk["chunk_id"])
            selected.append(dict(chunk, score=round(hit["score"], 4) if hit else None,
                                 reason=("authority" if hit.get("priority") else "hit") if hit else "neighbour"))
            used += size
        if used >= max_chars:
            break
    return {"queries": queries, "chunks": selected, "context_chars": used,
            "hits": sorted(({"chunk_id": h["chunk_id"], "score": round(h["score"], 4), "query": h["query"]}
                            for h in best.values()), key=lambda h: -h["score"])}


def retrieve_for_request(request: dict) -> dict:
    """{action_id: retrieval} for every action, sharing the authority search."""
    shared = _search(authority_query(request))
    actions = request.get("actions") or []
    with ThreadPoolExecutor(max_workers=max(1, min(4, len(actions)))) as pool:
        results = list(pool.map(lambda a: retrieve_for_action(a, shared), actions))
    return {action["action_id"]: result for action, result in zip(actions, results)}


def format_context(chunks: list[dict]) -> str:
    """The SAMA text block given to the model: each chunk with its id and reference."""
    blocks = []
    for chunk in chunks:
        pages = f"{chunk['start_page']}" if chunk["start_page"] == chunk["end_page"] else \
            f"{chunk['start_page']}-{chunk['end_page']}"
        blocks.append(f"[{chunk['chunk_id']}] {chunk['heading_path']} (ص {pages})\n{chunk['chunk_text']}")
    return "\n\n".join(blocks)
