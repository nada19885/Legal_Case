"""
The Najiz bank options (البنوك والمصارف) and matching text against them.
Location: lib/python/legal_platform/poa_catalogue.py

Used by:
  - poa_parse:   find which Najiz options a POA's البنود line contains, and
                 the values that go with them (account numbers, bank name);
  - poa_request: suggest Najiz options for a request the employee typed.

The catalogue is the poa_option_catalogue dataset (uploaded CSV), so a new
Najiz option is added by editing the CSV, not the code.

Bank names: a named bank counts as ours only when it is our official Arabic
name, letter for letter after normalisation. Abbreviations such as "BSF"
are not accepted; they come back as "unrecognised" for the employee to check.
"""

from __future__ import annotations

import difflib
import re
import threading
import time
from typing import Optional

from .config import POA_FUZZY_MATCH_THRESHOLD, POA_OPTION_CATALOGUE_DATASET
from .storage import read_dataset

HOME_BANK_NAME_AR = "البنك السعودي الفرنسي"

_LOCK = threading.RLock()
_CACHE: dict = {"options": None, "at": 0.0}
_CACHE_SECONDS = 300.0


# -----------------------------------------------------------------------------
# Arabic normalisation (for matching only; displayed text is never changed)
# -----------------------------------------------------------------------------
_DIACRITICS = re.compile(r"[ؐ-ًؚ-ٰٟۖ-ۭـ]")   # tashkeel + tatweel
_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_LETTERS = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي"})
_NOT_WORD = re.compile(r"[^\w\s]")
_SPACES = re.compile(r"\s+")


def normalise(text) -> str:
    value = str(text or "")
    value = _DIACRITICS.sub("", value)
    value = value.translate(_ARABIC_DIGITS).translate(_LETTERS)
    value = _NOT_WORD.sub(" ", value)
    return _SPACES.sub(" ", value).strip().lower()


# -----------------------------------------------------------------------------
# The catalogue
# -----------------------------------------------------------------------------
def load_catalogue(force: bool = False) -> list[dict]:
    """All options in Najiz order: option_id, option_group, parent_id,
    label_ar, label_en, input_type, sort_order, plus `key` (normalised label)."""
    with _LOCK:
        if not force and _CACHE["options"] is not None and time.time() - _CACHE["at"] < _CACHE_SECONDS:
            return list(_CACHE["options"])
    frame = read_dataset(POA_OPTION_CATALOGUE_DATASET)
    options = []
    for row in frame.fillna("").to_dict("records"):
        option = {k: str(row.get(k, "") or "").strip() for k in
                  ("option_id", "option_group", "parent_id", "label_ar", "label_en", "input_type", "child_kind")}
        try:
            option["sort_order"] = int(float(row.get("sort_order") or 0))
        except (TypeError, ValueError):
            option["sort_order"] = 0
        option["key"] = normalise(option["label_ar"])
        if option["option_id"] and option["key"]:
            options.append(option)
    options.sort(key=lambda o: o["sort_order"])
    if not options:
        raise RuntimeError(f"The option catalogue ({POA_OPTION_CATALOGUE_DATASET}) is empty or unreadable.")
    with _LOCK:
        _CACHE.update(options=options, at=time.time())
    return list(options)


def get_option(option_id: str) -> Optional[dict]:
    return next((o for o in load_catalogue() if o["option_id"] == option_id), None)


def children(option_id: str) -> list[dict]:
    return [o for o in load_catalogue() if o["parent_id"] == option_id]


def label(option_id: str, language: str = "ar") -> str:
    option = get_option(option_id) or {}
    return option.get("label_en" if language == "en" else "label_ar", option_id)


# -----------------------------------------------------------------------------
# What a sub-option means in a request (Step 3)
# -----------------------------------------------------------------------------
# A sub-option (parent_id set) is never a request on its own: it goes with its parent.
#   extension - adds authority on top of the parent; the POA must list it too
#               ("إصدار بطاقات صراف آلي" + "استلامها واستلام الأرقام السرية وإدخالها").
#   qualifier - narrows the parent ("التحويل من الحسابات" + "بالعملة المحلية"). The parent
#               alone in a POA covers every qualifier; with qualifiers it covers only those.
#   scope     - says where (which bank); not an action at all.
# Options that are only scope ("مراجعة", "لدى") are not offered as actions either.
# A `child_kind` column in the CSV overrides these defaults.
QUALIFIER_IDS = {"G10", "G11", "G45"}
SCOPE_IDS = {"G01", "G02", "G03", "G04", "S11"}
TWIN_EXTENSIONS = {"G46": "S05", "S05": "G46"}     # same sub-option under the general / special parent


def child_kind(option_id: str) -> str:
    """'' for a main option, else extension | qualifier | scope."""
    option = get_option(option_id) or {}
    if option_id in SCOPE_IDS:
        return "scope"
    if not option.get("parent_id"):
        return ""
    written = str(option.get("child_kind") or "").strip().lower()
    if written in ("extension", "qualifier", "scope"):
        return written
    return "qualifier" if option_id in QUALIFIER_IDS else "extension"


def is_request_option(option_id: str) -> bool:
    """A main option the employee can request (not a sub-option, not bank scope)."""
    option = get_option(option_id)
    return bool(option) and not option.get("parent_id") and option_id not in SCOPE_IDS


def sub_options(option_id: str) -> list[dict]:
    """The extensions and qualifiers that can go with a main option."""
    return [dict(o, child_kind=child_kind(o["option_id"])) for o in children(option_id)
            if child_kind(o["option_id"]) in ("extension", "qualifier")]


def normalise_choice(option_id: str, extensions=None) -> tuple[str, list[str]]:
    """(main option, its valid sub-options). A sub-option given as the main option is
    moved under its parent; sub-options of another option are dropped."""
    option_id = str(option_id or "").strip()
    wanted = [str(x).strip() for x in (extensions or []) if str(x).strip()]
    option = get_option(option_id)
    if option and option.get("parent_id") and child_kind(option_id) in ("extension", "qualifier"):
        wanted = [option_id] + wanted
        option_id = option["parent_id"]
    allowed = [o["option_id"] for o in sub_options(option_id)]
    return option_id, [x for x in allowed if x in wanted]          # catalogue order, no duplicates


def choice_label(option_id: str, extensions=None, language: str = "ar") -> str:
    """"التحويل من الحسابات — بالعملة المحلية"."""
    parts = [label(option_id, language)] + [label(x, language) for x in (extensions or [])]
    return " — ".join(p for p in parts if p)


# -----------------------------------------------------------------------------
# Values that follow an option ("رقم 1115", "لدى <bank>")
# -----------------------------------------------------------------------------
_NUMBER_AFTER_RAQM = re.compile(r"رقم\s*[:：]?\s*([0-9٠-٩][0-9٠-٩\s-]{0,40}[0-9٠-٩]|[0-9٠-٩])")
_LADAY = re.compile(r"(?:^|\s)لدى\s+(.+)$")


def numbers_after_raqm(text: str) -> list[str]:
    return [re.sub(r"[\s-]", "", m.group(1)).translate(_ARABIC_DIGITS) for m in _NUMBER_AFTER_RAQM.finditer(str(text or ""))]


def bank_after_laday(text: str) -> str:
    match = _LADAY.search(str(text or "").strip())
    return match.group(1).strip(" .،,") if match else ""


def bank_name_status(name: str) -> dict:
    """{"status": "home_bank" | "other" | "unrecognised" | "missing", "name": <as written>}.
    home_bank: the official Arabic name exactly (after normalisation).
    other: a different, clearly Arabic bank name (the POA is for another bank).
    unrecognised: anything else (abbreviations such as "BSF", Latin text,
    truncated names) - the employee has to check it."""
    written = str(name or "").strip()
    if not written:
        return {"status": "missing", "name": ""}
    key = normalise(written)
    if key == normalise(HOME_BANK_NAME_AR):
        return {"status": "home_bank", "name": written}
    arabic_letters = len(re.findall(r"[ء-ي]", written))
    if arabic_letters >= 6 and re.search(r"(بنك|مصرف)", written) and key != normalise(HOME_BANK_NAME_AR):
        close = difflib.SequenceMatcher(None, key, normalise(HOME_BANK_NAME_AR)).ratio()
        return {"status": "unrecognised" if close >= 0.8 else "other", "name": written}
    return {"status": "unrecognised", "name": written}


# -----------------------------------------------------------------------------
# Finding options inside a POA items line
# -----------------------------------------------------------------------------
def split_segments(items_text: str) -> list[str]:
    """Najiz prints the chosen items as one line joined by " - "."""
    parts = re.split(r"\s+[-–—]\s+|\n+", str(items_text or ""))
    return [p.strip(" -–—.،,") for p in parts if p.strip(" -–—.،,")]


def _exact_hits(segment_key: str, options: list[dict]) -> list[tuple[int, int, dict]]:
    """Non-overlapping exact label matches, longest labels first."""
    taken = [False] * len(segment_key)
    hits = []
    for option in sorted(options, key=lambda o: -len(o["key"])):
        start = 0
        while True:
            index = segment_key.find(option["key"], start)
            if index < 0:
                break
            end = index + len(option["key"])
            # whole words only
            left_ok = index == 0 or segment_key[index - 1] == " "
            right_ok = end == len(segment_key) or segment_key[end] == " "
            if left_ok and right_ok and not any(taken[index:end]):
                for i in range(index, end):
                    taken[i] = True
                hits.append((index, end, option))
            start = end
    hits.sort(key=lambda h: h[0])
    return hits


def find_options(items_text: str, group: Optional[str] = None) -> list[dict]:
    """Every catalogue option found in a POA's البنود text, in reading order:
    [{option_id, label_ar, option_group, segment, match: "exact"|"fuzzy",
      score, values: {...}}]. Words that match nothing are returned as
    option_id "" so nothing in the POA is silently dropped."""
    options = [o for o in load_catalogue() if not group or o["option_group"] == group]
    found = []
    for segment in split_segments(items_text):
        key = normalise(segment)
        hits = _exact_hits(key, options)
        # "بنك مصرف الراجحي": "مصرف" right after "بنك" with a name after it is part of
        # the bank's name, not the separate Najiz option "مصرف".
        ordered_hits = sorted(hits, key=lambda h: h[0])
        for i in range(len(ordered_hits) - 1):
            a, b = ordered_hits[i], ordered_hits[i + 1]
            next_start = ordered_hits[i + 2][0] if i + 2 < len(ordered_hits) else len(key)
            if (a[2]["option_id"] == "G02" and b[2]["option_id"] == "G03" and key[a[1]:b[0]].strip() == ""
                    and key[b[1]:next_start].strip()):
                hits = [h for h in hits if h is not b]
                break
        # Text after a bank-name option (بنك / مصرف / لدى) up to the next option
        # is that option's value (the bank's name), not another option.
        spans = [(start, end) for start, end, _ in hits]
        ordered = sorted(hits, key=lambda h: h[0])
        for i, (start, end, option) in enumerate(ordered):
            if option["input_type"] == "bank_name":
                value_end = ordered[i + 1][0] if i + 1 < len(ordered) else len(key)
                spans.append((end, value_end))
        covered = sum(end - start for start, end in spans)
        leftover = key
        for start, end in sorted(spans, key=lambda span: -span[0]):
            leftover = leftover[:start] + " " * (end - start) + leftover[end:]
        leftover = _SPACES.sub(" ", leftover).strip()
        # Values are words, not options: drop numbers and the bank after لدى
        leftover_words = re.sub(r"\b\d+\b", " ", leftover)
        leftover_words = re.sub(r"\bلدي\b.*$", " ", leftover_words)
        leftover_words = _SPACES.sub(" ", leftover_words).strip()

        # Some sub-options share a label (e.g. "استلامها" under cheque books and
        # under certified cheques): pick the one whose parent is in the segment.
        hit_ids = {option["option_id"] for _, _, option in hits}
        hit_labels = [option["label_ar"] for _, _, option in hits]
        for _, _, option in hits:
            if option["parent_id"] and option["parent_id"] not in hit_ids:
                twin = next((o for o in options if o["key"] == option["key"] and o["parent_id"] in hit_ids), None)
                option = twin or option
            found.append(_found(option, segment, "exact", 100, hit_labels))
        if leftover_words and covered < len(key):
            best, score = best_match(leftover_words, options)
            if best and score >= POA_FUZZY_MATCH_THRESHOLD:
                found.append(_found(best, segment, "fuzzy", score))
            elif not hits or len(leftover_words) > 3:
                found.append({"option_id": "", "label_ar": "", "option_group": "", "segment": segment,
                              "match": "none", "score": score, "values": {}})
    return found


def _bank_value(segment: str, option_label: str, other_labels: list[str]) -> str:
    """The bank name written after بنك / مصرف / لدى, up to the next option in
    the same segment (as written, not normalised)."""
    if option_label == "لدى":
        return bank_after_laday(segment)
    match = re.search(rf"(?:^|\s){re.escape(option_label)}(?=\s|$)", segment)
    if not match:
        return ""
    rest = segment[match.end():]
    cut = len(rest)
    for label_text in other_labels:
        if label_text and label_text != option_label:
            index = rest.find(label_text)
            if index >= 0:
                cut = min(cut, index)
    value = rest[:cut].strip(" -.،,")
    # "مصرف" right after "بنك" is another option, not a name
    return "" if normalise(value) in ("بنك", "مصرف") else value


def _found(option: dict, segment: str, how: str, score: int, hit_labels: Optional[list] = None) -> dict:
    values = {}
    if option["input_type"] in ("account_number", "cheque_number", "portfolio_numbers"):
        values["numbers"] = numbers_after_raqm(segment)
    if option["input_type"] == "bank_name":
        values["bank"] = _bank_value(segment, option["label_ar"], hit_labels or [])
    return {"option_id": option["option_id"], "label_ar": option["label_ar"],
            "option_group": option["option_group"], "segment": segment, "match": how,
            "score": score, "values": values}


# -----------------------------------------------------------------------------
# Fuzzy matching (free text -> options)
# -----------------------------------------------------------------------------
def _score(a: str, b: str) -> int:
    if not a or not b:
        return 0
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    # A request often contains the whole label plus extra words
    contained = 1.0 if (b in a or a in b) else 0.0
    words_a, words_b = set(a.split()), set(b.split())
    overlap = len(words_a & words_b) / max(1, len(words_b))
    return int(round(100 * max(ratio, 0.9 * contained, overlap * 0.95)))


def best_match(text: str, options: Optional[list[dict]] = None) -> tuple[Optional[dict], int]:
    key = normalise(text)
    best, best_score = None, 0
    for option in options or load_catalogue():
        score = _score(key, option["key"])
        if score > best_score:
            best, best_score = option, score
    return best, best_score


def suggest(text: str, limit: int = 3, minimum: int = 60) -> list[dict]:
    """Najiz options closest to free text (for the request step)."""
    key = normalise(text)
    scored = [(_score(key, o["key"]), o) for o in load_catalogue()]
    scored = [(s, o) for s, o in scored if s >= minimum]
    scored.sort(key=lambda pair: (-pair[0], pair[1]["sort_order"]))
    return [{"option_id": o["option_id"], "label_ar": o["label_ar"], "label_en": o["label_en"],
             "input_type": o["input_type"], "score": s} for s, o in scored[:limit]]
