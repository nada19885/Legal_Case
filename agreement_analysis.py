
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable

from .agreement_retrieval import build_review_units, retrieve_authorities_for_unit
from .context_budget import make_char_chunks, select_with_char_budget
from .agreement_llm import agreement_complete_json
from .arabic_text import use_central_bank_names
from .config import (
    AGREEMENT_CLAUSE_REVIEW_MAX_WORKERS,
    AGREEMENT_SYNTHESIS_MAX_WORKERS,
)

UNIT_REVIEW_PROMPT = """
Review one consolidated agreement clause from the represented party's side.
Use only: the supplied consolidated clause context, attorney instructions, and
supplied knowledge-base authorities. Never use general legal knowledge or outside
law. Commercial/textual findings may come from contract wording. Every legal finding
must cite supplied node_ids. Consider all related clauses, definitions, exceptions,
carve-outs, schedules, and missing dependencies before concluding. If a dependency
is missing, mark the review provisional. Return JSON only:
{
 "clause_id":"", "clause_number":"", "heading":"",
 "risk_level":"low|medium|high|critical",
 "review_status":"final|provisional",
 "commercial_finding_ar":"", "commercial_finding_en":"",
 "legal_finding_ar":"", "legal_finding_en":"",
 "authority_node_ids":[], "support_status":"supported|unsupported|not_legal",
 "weaknesses":[], "affected_related_clause_ids":[], "missing_dependencies":[],
 "recommended_change_ar":"", "recommended_change_en":"",
 "proposed_wording_ar":"", "proposed_wording_en":"",
 "client_question_ar":"", "client_question_en":"",
 "edits":[
  {"type":"replace|delete|add", "original":"", "replacement":"",
   "reason_ar":"", "reason_en":""}
 ]
}
proposed_wording_ar / proposed_wording_en: the whole clause AS IT SHOULD READ,
written as contract text ready to sign (not advice such as "add a sentence",
"it is recommended", "يُستحسن", "يُعدل النص"; no node_ids; no blanks like ___).
The one in the contract's own language is shown inside the contract. Leave
both empty when the clause needs no change.
edits are the exact changes to the clause wording, shown to the attorney as
marks on the agreement pages:
- original: the words to change, copied CHARACTER FOR CHARACTER from the
  supplied clause wording (full_text of the target clause), in the agreement's
  own language. Keep it short: one sentence or the phrase that must change.
  Never paraphrase or translate it.
- replacement: how it should read instead, in the same language as original.
- type replace: original -> replacement. type delete: original is removed
  (replacement empty). type add: replacement is new wording; original is the
  existing sentence it should follow (or empty).
- Only changes that protect the represented party; [] when the clause is fine.
If no supplied authority supports a legal conclusion, say insufficient applicable
authority was retrieved and do not fill the gap from model memory.
Name the regulator only as "البنك المركزي السعودي" (Saudi Central Bank); never write
"سلطة النقد", "مؤسسة النقد" or "Saudi Arabian Monetary Authority".
"""

SYNTHESIS_PROMPT = """
Synthesize clause reviews into a concise package-level contract review. Use only the
supplied clause reviews and package map. Do not add new legal propositions. Deduplicate
repeated risks and recommendations.
Name the regulator only as "البنك المركزي السعودي" (Saudi Central Bank); never write
"سلطة النقد", "مؤسسة النقد" or "Saudi Arabian Monetary Authority".
Return JSON only:
{
 "executive_summary_ar":"", "executive_summary_en":"",
 "critical_points":[], "missing_protections":[], "cross_clause_conflicts":[],
 "clause_reviews":[],
 "negotiation_position":{"non_negotiable":[],"high_priority":[],
 "negotiable":[],"fallback_positions":[],"client_questions":[]},
 "provisional_items":[]
}
"""


def _clean_authority_ids(review: dict, allowed: set[str]) -> None:
    ids = []
    for node_id in review.get("authority_node_ids", []) or []:
        value = str(node_id or "").strip()
        if value in allowed and value not in ids:
            ids.append(value)
    review["authority_node_ids"] = ids
    if review.get("support_status") == "supported" and not ids:
        review["support_status"] = "unsupported"
        review["legal_finding_ar"] = "لم يتم استرجاع سند نظامي كافٍ من قاعدة المعرفة لهذه النتيجة."
        review["legal_finding_en"] = "Insufficient applicable authority was retrieved from the knowledge base for this conclusion."


EDIT_TYPES = ("replace", "delete", "add")


def clean_edits(edits, clause_id: str) -> list[dict]:
    """The usable wording edits of one clause review, each with an id."""
    out = []
    for edit in edits if isinstance(edits, list) else []:
        if not isinstance(edit, dict):
            continue
        kind = str(edit.get("type") or "replace").strip().lower()
        kind = kind if kind in EDIT_TYPES else "replace"
        original = str(edit.get("original") or "").strip()
        replacement = str(edit.get("replacement") or "").strip()
        if (kind in {"replace", "delete"} and not original) or (kind in {"replace", "add"} and not replacement):
            continue
        if kind == "replace" and original == replacement:
            continue
        out.append({
            "edit_id": "{}-E{}".format(clause_id, len(out) + 1),
            "clause_id": clause_id,
            "type": kind,
            "original": original,
            "replacement": "" if kind == "delete" else replacement,
            "reason_ar": str(edit.get("reason_ar") or "").strip(),
            "reason_en": str(edit.get("reason_en") or "").strip(),
        })
    return out


LANGUAGE_FIX_PROMPT = """
Each item is a proposed change to one line of a contract. Its new wording
("replacement") is in the wrong language: it must be in the language of the
contract line it changes ("line"). For each item write the replacement in the
target language ("language": "ar" = Arabic, "en" = English) with exactly the
same legal meaning, in the wording and terms of the line (same defined terms,
party names, numbers and dates). Do not add or drop anything. If the line is
Arabic, write formal contract Arabic; if English, formal contract English.
Return JSON only: {"items":[{"id":"","replacement":""}]}
"""


def match_edit_languages(clause_reviews: list, clause_map: dict | None = None) -> tuple[list, int]:
    """(clause reviews, number of edits rewritten). Edits whose new wording
    is not in the language of the line they change are rewritten in that
    language, in one model call. An edit that still does not match is
    marked language_checked and shown apart (agreement_markup), never in
    its line; it is not sent again."""
    from .agreement_markup import _arabic_share, language_mismatch, text_language  # noqa: PLC0415

    texts = {str(c.get("clause_id") or ""): str(c.get("full_text") or "")
             for c in (clause_map or {}).get("clauses") or [] if isinstance(c, dict)}
    wrong = []
    for review in clause_reviews or []:
        if not isinstance(review, dict):
            continue
        text = texts.get(str(review.get("clause_id") or ""), "")
        for edit in review.get("edits") or []:
            if isinstance(edit, dict) and not edit.get("language_checked") and language_mismatch(edit, text):
                line = str(edit.get("original") or "") or text
                wrong.append((edit, {"id": str(edit.get("edit_id") or len(wrong)), "line": line[:1500],
                                     "replacement": str(edit.get("replacement") or ""),
                                     "language": text_language(line) or ("ar" if _arabic_share(text) >= 0.5 else "en")}))
    if not wrong:
        return clause_reviews, 0
    try:
        answer = agreement_complete_json(LANGUAGE_FIX_PROMPT, {"items": [item for _, item in wrong]},
                                         operation=f"agreement edit language ({len(wrong)})")
        rewritten = {str(item.get("id")): str(item.get("replacement") or "").strip()
                     for item in (answer or {}).get("items") or [] if isinstance(item, dict)}
    except Exception as error:                  # shown apart until the next try
        print(f"[agreement edits] language rewrite failed: {error!r}")
        return clause_reviews, 0
    fixed = 0
    for edit, item in wrong:
        new = rewritten.get(item["id"], "")
        if new and text_language(new) == item["language"]:
            edit["replacement_original_language"] = edit.get("replacement", "")
            edit["replacement"] = new
            fixed += 1
        edit["language_checked"] = True
    return clause_reviews, fixed


def review_large_agreement(
    clause_map: dict,
    confirmed_profile: dict,
    instructions: str = "",
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> tuple[dict, list[dict]]:
    units = build_review_units(clause_map)
    if not units:
        raise ValueError("The consolidated agreement map contains no reviewable clauses.")

    def review_one(index: int, unit: dict) -> tuple[int, dict, list[dict]]:
        authorities = retrieve_authorities_for_unit(unit, confirmed_profile)
        context = {
            "confirmed_profile": confirmed_profile,
            "attorney_instructions": instructions,
            "clause_context": unit,
            "knowledge_base_authorities": select_with_char_budget(
                authorities, max_chars=29400
            ),
        }
        clause_id = str(unit.get("target_clause", {}).get("clause_id", ""))
        review = agreement_complete_json(
            UNIT_REVIEW_PROMPT,
            context,
            operation=f"agreement clause review {clause_id or index}",
        )
        review = use_central_bank_names(review)
        allowed = {str(x.get("node_id", "") or "") for x in authorities}
        _clean_authority_ids(review, allowed)
        clause = unit.get("target_clause", {}) or {}
        review["source_page_ids"] = list(clause.get("source_page_ids", []) or [])
        review["edits"] = clean_edits(review.get("edits"), clause_id or str(index))
        review["_order"] = index
        return index, review, authorities

    reviews: list[dict] = []
    all_authorities: dict[str, dict] = {}
    workers = max(1, min(int(AGREEMENT_CLAUSE_REVIEW_MAX_WORKERS or 1), len(units)))
    completed = 0
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(review_one, index, unit): (index, unit) for index, unit in enumerate(units, start=1)}
        for future in as_completed(futures):
            index, review, authorities = future.result()
            reviews.append(review)
            for node in authorities:
                node_id = str(node.get("node_id", "") or "").strip()
                if node_id:
                    all_authorities[node_id] = node
            completed += 1
            if progress_callback:
                progress_callback(completed, len(units), str(review.get("clause_id", "")))

    reviews.sort(key=lambda item: int(item.pop("_order", 0) or 0))

    review_groups = make_char_chunks(reviews, target_chars=25200, hard_limit_chars=32200)

    def synthesize_group(index: int, group: list[dict]) -> tuple[int, dict]:
        partial = agreement_complete_json(
            SYNTHESIS_PROMPT,
            {
                "package_map": {"package_summary": clause_map.get("package_summary", "")},
                # The wording edits are shown on the pages; the summary does not need them.
                "clause_reviews": [{k: v for k, v in item.items() if k not in {"edits", "source_page_ids"}}
                                   for item in group],
            },
            operation=f"agreement review synthesis group {index}",
        )
        return index, partial

    partials: list[tuple[int, dict]] = []
    synth_workers = max(1, min(int(AGREEMENT_SYNTHESIS_MAX_WORKERS or 1), len(review_groups)))
    with ThreadPoolExecutor(max_workers=synth_workers) as executor:
        futures = {executor.submit(synthesize_group, index, group): index for index, group in enumerate(review_groups, start=1)}
        for future in as_completed(futures):
            partials.append(future.result())
    partials.sort(key=lambda item: item[0])
    compact_partials = [item[1] for item in partials]

    # The final request uses partial summaries only. Sending all clause reviews again
    # caused oversized/truncated JSON responses in large packages.
    final = agreement_complete_json(
        SYNTHESIS_PROMPT,
        {
            "package_map": {
                "contract_overview": clause_map.get("contract_overview", {}),
                "package_summary": clause_map.get("package_summary", ""),
                "missing_dependencies": clause_map.get("missing_dependencies", []),
                "cross_document_conflicts": clause_map.get("cross_document_conflicts", []),
            },
            "partial_summaries": compact_partials,
            "instruction": "Merge the partial summaries. Do not repeat every clause review.",
        },
        operation="final agreement review synthesis",
    )
    final = use_central_bank_names(final)
    # New wording in the other language than its line is rewritten in the line's language.
    final["clause_reviews"], _ = match_edit_languages(reviews, clause_map)
    return final, list(all_authorities.values())

