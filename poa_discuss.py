"""
Discussing verdicts with the employee (chat on the verdict screen).
Location: lib/python/legal_platform/poa_discuss.py

The assistant answers from the same ground truth as the verdicts:
  - the verdicts of this verification (outcomes, reasons, quotes),
  - the POA facts and the request,
  - SAMA chunks: the ones the verdicts relied on, plus a fresh SAMA search on
    the question itself.
Each answer cites SAMA; citations are checked like the verdict quotes (the
chunk was given to the model and the quote is really in it). Unverified
citations are removed and the answer says so. The chat explains verdicts; it
never changes them - a new fact means editing the request and re-running.
Messages are stored in poa_messages.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pandas as pd

from . import poa_retrieval
from . import poa_wording
from .config import POA_CHAT_LLM_ID, POA_CHAT_MAX_HISTORY_MESSAGES, POA_MESSAGES_DATASET, POA_SAMA_KB_ID
from .ids import random_id
from .poa_verify import _clean_quote, facts_block, quote_in
from .retrieval import search_knowledge_bank
from .storage import append_rows, read_dataset

MAX_QUESTION_CHARS = 1500
MAX_CONTEXT_CHARS = 10000

SYSTEM_PROMPT = """You assist a Saudi bank employee who is reviewing power-of-attorney (وكالة) verdicts.
You explain the verdicts and answer questions about them.

Rules:
- The SAMA Bank Accounts Rules excerpts given to you are the only rules you may rely on. Do not use any
  other knowledge. Do not state anything as a rule unless it is written in an excerpt you cite.
  If the excerpts do not answer the question, say so plainly and suggest who should decide
  (legal or compliance).
- You cannot change a verdict. If the employee gives a new fact that could change it, tell them to update
  the request (or the confirmed POA details) and run the check again.
- Answer in the language given in `language` (ar = Arabic, en = English), in a few short sentences.
- Cite SAMA for every rule you state in `citations`: the excerpt id and ONE sentence copied exactly
  from it. When you refer to the POA, copy its exact words.
- """ + poa_wording.PROMPT_RULE + """

Return JSON only:
{"answer": "", "citations": [{"sama_chunk_id": "", "sama_quote": ""}], "poa_quotes": []}"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# -----------------------------------------------------------------------------
# History
# -----------------------------------------------------------------------------
def history(verification_id: str) -> list[dict]:
    frame = read_dataset(POA_MESSAGES_DATASET)
    if frame.empty or "verification_id" not in frame.columns:
        return []
    frame = frame[frame["verification_id"].astype(str) == str(verification_id)]
    frame = frame.assign(_n=pd.to_numeric(frame["message_sequence"], errors="coerce")).sort_values("_n")
    rows = frame.drop(columns="_n").fillna("").to_dict("records")
    for row in rows:
        try:
            row["citations"] = json.loads(row.get("citations_json") or "[]")
        except ValueError:
            row["citations"] = []
    return rows


def _save(verification_id: str, user: str, sequence: int, role: str, text: str, language: str,
          citations: list) -> dict:
    row = {
        "message_id": random_id("PMSG"),
        "verification_id": verification_id,
        "message_sequence": sequence,
        "role": role,
        "message_text": text,
        "message_language": language,
        "citations_json": json.dumps(citations, ensure_ascii=False),
        "created_at": utc_now(),
        "created_by": user,
    }
    append_rows(POA_MESSAGES_DATASET, [row])
    return row


# -----------------------------------------------------------------------------
# Context
# -----------------------------------------------------------------------------
def _verdicts_for_model(results: list[dict]) -> list[dict]:
    out = []
    for r in results:
        action = r.get("action") or {}
        out.append({
            "action_number": action.get("index"),
            "action": action.get("action_text_ar") or action.get("action_text_en"),
            "outcome": r.get("outcome"), "refer_to": r.get("refer_to") or None,
            "poa_coverage": (r.get("coverage") or {}).get("status"),
            "reasons": [{"reason_en": x.get("reason_en"), "sama_chunk_id": x.get("sama_chunk_id"),
                         "sama_quote": x.get("sama_quote"), "poa_quote": x.get("poa_quote")}
                        for x in r.get("reasons") or []],
            "missing_facts": r.get("missing_facts") or [],
            "guard_notes": r.get("guard_notes") or [],
        })
    return out


QUERY_PROMPT = """Rewrite the bank employee's question as a short Arabic search query for the SAMA
Bank Accounts Rules (Arabic). Use the terms those rules would use (e.g. final exit = الخروج النهائي,
dormant account = الحساب الراكد, power of attorney = وكالة). Return JSON only: {"query_ar": ""}"""


def _search_queries(question: str) -> list[str]:
    """The question itself, plus an Arabic rewording when it is not in Arabic
    (the SAMA rules are Arabic, so an English search finds little)."""
    queries = [question]
    arabic_letters = sum(1 for ch in question if "\u0600" <= ch <= "\u06FF")
    if arabic_letters < len(question) * 0.3:
        try:
            from .llm import complete_json
            rewritten = str(complete_json(QUERY_PROMPT, {"question": question}, llm_id=POA_CHAT_LLM_ID,
                                          temperature=0.0, expect_keys=("query_ar",)).get("query_ar") or "").strip()
            if rewritten:
                queries.insert(0, rewritten)
        except Exception as error:
            print(f"[poa discuss] could not reword the question: {error!r}")
    return queries


def _context_chunks(results: list[dict], question: str) -> list[dict]:
    by_id, _ = poa_retrieval.load_chunks()
    chosen, seen = [], set()

    def add(chunk_id):
        if chunk_id in by_id and chunk_id not in seen:
            seen.add(chunk_id)
            chosen.append(by_id[chunk_id])

    for r in results:                                   # what the verdicts relied on
        for reason in r.get("reasons") or []:
            add(reason.get("sama_chunk_id", ""))
    for query in _search_queries(question):            # what the question is about
        try:
            for hit in search_knowledge_bank(query, limit=6, kb_id=POA_SAMA_KB_ID):
                add(str((hit.get("metadata") or {}).get("chunk_id") or ""))
        except Exception as error:
            print(f"[poa discuss] search failed: {error!r}")
    for r in results:                                   # then the rest of what the checks saw
        for chunk_id in r.get("retrieved_chunk_ids") or []:
            add(chunk_id)
    kept, used = [], 0
    for chunk in chosen:
        if used + len(chunk["chunk_text"]) > MAX_CONTEXT_CHARS:
            continue
        kept.append(chunk)
        used += len(chunk["chunk_text"])
    return kept


# -----------------------------------------------------------------------------
# Asking
# -----------------------------------------------------------------------------
def ask(verification_id: str, question: str, user: str, results: list[dict], parsed_poa: dict,
        request: dict, poa_full_text: str, language: str = "ar", save: bool = True) -> dict:
    from .llm import complete_json

    question = str(question or "").strip()[:MAX_QUESTION_CHARS]
    if not question:
        raise ValueError("Write a question first.")
    language = "en" if language == "en" else "ar"
    past = history(verification_id)
    sequence = len(past) + 1
    if save:
        _save(verification_id, user, sequence, "user", question, language, [])

    chunks = _context_chunks(results, question)
    payload = {
        "language": language,
        "question": question,
        "earlier_messages": [{"role": m["role"], "text": m["message_text"]}
                             for m in past[-POA_CHAT_MAX_HISTORY_MESSAGES:]],
        "verdicts": _verdicts_for_model(results),
        "facts": facts_block(parsed_poa, request),
        "poa_text": poa_full_text[:5000],
        "sama_excerpts": poa_retrieval.format_context(chunks),
    }
    try:
        answer = complete_json(SYSTEM_PROMPT, payload, llm_id=POA_CHAT_LLM_ID, temperature=0.1,
                               expect_keys=("answer",))
        text = poa_wording.clean(str(answer.get("answer") or "").strip(), language)
    except Exception as error:
        answer, text = {}, ""
        print(f"[poa discuss] model failed: {error!r}")
    if not text:
        text = ("تعذر الحصول على إجابة الآن، يرجى المحاولة مرة أخرى." if language == "ar"
                else "No answer could be produced right now. Please try again.")

    # Verify citations exactly like verdict quotes
    by_id = {c["chunk_id"]: c for c in chunks}
    citations, removed = [], 0
    for citation in (answer.get("citations") or [])[:5]:
        chunk = by_id.get(str(citation.get("sama_chunk_id") or "").strip())
        quote = _clean_quote(citation.get("sama_quote"))
        if chunk and len(quote) >= 12 and quote_in(quote, chunk["chunk_text"]):
            citations.append({"sama_chunk_id": chunk["chunk_id"], "sama_quote": quote,
                              "reference": chunk["heading_path"], "pages": [chunk["start_page"], chunk["end_page"]]})
        else:
            removed += 1
    poa_quotes = [q for q in (_clean_quote(x) for x in answer.get("poa_quotes") or [])
                  if q and len(q) <= 300 and quote_in(q, poa_full_text)]
    if not citations:
        text += ("\n\n(ملاحظة: لم يتم التحقق من استناد هذه الإجابة إلى نص من قواعد البنك المركزي.)"
                 if language == "ar" else "\n\n(Note: this answer could not be verified against a SAMA rule.)")
    reply = {"answer": text, "citations": citations, "poa_quotes": poa_quotes, "unverified_citations": removed,
             "language": language}
    if save:
        _save(verification_id, user, sequence + 1, "assistant", text, language,
              [dict(c, kind="sama") for c in citations] + [{"kind": "poa", "quote": q} for q in poa_quotes])
    return reply
