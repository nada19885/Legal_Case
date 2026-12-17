"""
Checks for Word contracts: reading an uploaded .docx into pages, and writing
the review's changes back into that same file as tracked changes.

Run from the repository root:  python test_word_contract.py
"""

import importlib.util
import io
import pathlib
import re
import sys
import types
import zipfile
import xml.etree.ElementTree as ET

ROOT = pathlib.Path(__file__).resolve().parent
sys.modules.setdefault("dataiku", types.ModuleType("dataiku"))
if "legal_platform" not in sys.modules:
    spec = importlib.util.spec_from_file_location("legal_platform", ROOT / "__init__.py",
                                                  submodule_search_locations=[str(ROOT)])
    package = importlib.util.module_from_spec(spec)
    sys.modules["legal_platform"] = package
    spec.loader.exec_module(package)

from legal_platform import docx_reader                                   # noqa: E402
from legal_platform.agreement_markup import edit_placements             # noqa: E402
from legal_platform.agreement_word_export import accept_review_changes, tracked_original_docx  # noqa: E402
from legal_platform.agreement_markup import edit_fingerprint  # noqa: E402

failures = []


def check(label, condition):
    print(("[PASS] " if condition else "[FAIL] ") + label)
    if not condition:
        failures.append(label)


W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
ROOT_TAG = ('<w:document xmlns:wpc="http://schemas.microsoft.com/office/word/2010/wordprocessingCanvas" '
            'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
            f'xmlns:w="{W_NS}" '
            'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml" '
            'xmlns:wp14="http://schemas.microsoft.com/office/word/2010/wordprocessingDrawing" '
            'mc:Ignorable="w14 wp14">')


def p(*runs, rtl=True, extra=""):
    ppr = f"<w:pPr>{'<w:bidi/>' if rtl else ''}{extra}</w:pPr>"
    return f'<w:p w14:paraId="1A2B3C4D">{ppr}{"".join(runs)}</w:p>'


def r(text, bold=False):
    rpr = f"<w:rPr>{'<w:b/>' if bold else ''}<w:rFonts w:cs=\"Traditional Arabic\"/><w:rtl/></w:rPr>"
    return f'<w:r>{rpr}<w:t xml:space="preserve">{text}</w:t></w:r>'


BODY = "".join([
    p(r("عقد تقديم خدمات", bold=True)),
    p(r("المادة الأولى: "), r("يلتزم الطرف الثاني بسداد "), r("الرسوم خلال ثلاثين"), r(" يوماً من تاريخ الفاتورة.")),
    p(r("المادة الثانية: يجوز للطرف الأول إنهاء العقد "),
      '<w:hyperlink r:id="rIdX"><w:r><w:t>دون إشعار مسبق</w:t></w:r></w:hyperlink>', r(".")),
    '<w:tbl><w:tblPr><w:bidiVisual/></w:tblPr><w:tblGrid><w:gridCol w:w="4500"/><w:gridCol w:w="4500"/></w:tblGrid><w:tr><w:tc><w:p><w:r><w:t>البند</w:t></w:r></w:p></w:tc>'
    '<w:tc><w:p><w:r><w:t>المبلغ</w:t></w:r></w:p></w:tc></w:tr>'
    '<w:tr><w:tc><w:p><w:r><w:t>الرسوم الشهرية</w:t></w:r></w:p></w:tc>'
    '<w:tc><w:p><w:r><w:t>5,000 ريال</w:t></w:r></w:p></w:tc></w:tr></w:tbl>',
    p(r("المادة الثالثة: يخضع هذا العقد لأنظمة المملكة العربية السعودية."),
      '<w:r><w:br w:type="page"/></w:r>'),
    p(r("المادة الرابعة: تختص محاكم الرياض بالنظر في أي نزاع.")),
    '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/></w:sectPr>',
])
DOCUMENT = f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n{ROOT_TAG}<w:body>{BODY}</w:body></w:document>'
CONTENT_TYPES = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                 '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                 '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                 '<Default Extension="xml" ContentType="application/xml"/>'
                 '<Override PartName="/word/document.xml" '
                 'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
                 '</Types>')
RELS = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/></Relationships>')
DOC_RELS = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rIdX" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
            'Target="https://example.com" TargetMode="External"/></Relationships>')


def build_docx() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as package:
        package.writestr("[Content_Types].xml", CONTENT_TYPES)
        package.writestr("_rels/.rels", RELS)
        package.writestr("word/document.xml", DOCUMENT)
        package.writestr("word/_rels/document.xml.rels", DOC_RELS)
    return out.getvalue()


DATA = build_docx()

# --- reading ---------------------------------------------------------------------------------
check("a Word file is recognised (and a PDF is not)", docx_reader.is_docx(DATA) and not docx_reader.is_docx(b"%PDF-1.7"))
pages = docx_reader.docx_pages(DATA)
check("Word's page break starts a new page", len(pages) == 2 and "المادة الرابعة" in pages[1] and "المادة الرابعة" not in pages[0])
check("words split over several runs are read as one text",
      "يلتزم الطرف الثاني بسداد الرسوم خلال ثلاثين يوماً من تاريخ الفاتورة." in pages[0])
check("a link's words are part of the text", "إنهاء العقد دون إشعار مسبق." in pages[0])
check("a table is read as markdown rows", "| البند | المبلغ |\n|---|---|\n| الرسوم الشهرية | 5,000 ريال |" in pages[0])

# --- upload: the pages stored like a PDF's, with no model reading them ------------------------
from legal_platform import extraction                                     # noqa: E402

STORED, RECORDS = [], {}
extraction.append_rows = lambda dataset, rows: STORED.extend(rows) or len(rows)
extraction.summary_or_fallback = lambda page: {"page_summary": f"summary {page['page_number']}", "document_type": ""}
extraction.save_page_extraction = lambda case_id, page_id, record: RECORDS.__setitem__(page_id, record)
stored = extraction.extract_docx_page_by_page("CASE1", "DOC1", DATA, document_name="contract.docx")
check("an uploaded Word file is stored as page rows (text, route, summary)",
      len(stored) == 2 == len(STORED) and stored[0]["extraction_method"] == "page_pipeline:docx"
      and "المادة الأولى" in stored[0]["page_text"] and stored[1]["page_summary"] == "summary 2"
      and stored[0]["page_id"] != stored[1]["page_id"] and len(RECORDS) == 2)

# --- the review's changes, placed as the contract view places them ---------------------------
rows = [{"page_id": f"P{n}", "case_document_id": "DOC1", "page_number": n, "page_text": text}
        for n, text in enumerate(pages, 1)]
reviews = [
    {"clause_id": "C1", "source_page_ids": ["P1"], "reason_ar": "", "edits": [
        {"edit_id": "C1-E1", "type": "replace", "original": "الرسوم خلال ثلاثين يوماً",
         "replacement": "الرسوم خلال ستين يوماً", "reason_ar": "مهلة سداد أطول للعميل."}]},
    {"clause_id": "C2", "source_page_ids": ["P1"], "edits": [
        {"edit_id": "C2-E1", "type": "replace", "original": "دون إشعار مسبق",
         "replacement": "بعد إشعار كتابي مدته ثلاثون يوماً", "reason_ar": "حماية من الإنهاء المفاجئ."}]},
    {"clause_id": "C3", "source_page_ids": ["P1"], "edits": [
        {"edit_id": "C3-E1", "type": "replace", "original": "5,000 ريال", "replacement": "4,500 ريال",
         "reason_ar": "السعر المتفق عليه."}]},
    {"clause_id": "C4", "source_page_ids": ["P2"], "edits": [
        {"edit_id": "C4-E1", "type": "add", "original": "تختص محاكم الرياض بالنظر في أي نزاع.",
         "replacement": "ويسبق ذلك التفاوض الودي لمدة ثلاثين يوماً.", "reason_ar": "تسوية ودية أولاً."}]},
]
page_rows, edits, placements = edit_placements(rows, [{"case_document_id": "DOC1"}], reviews, {"clauses": []})
check("every change is found in the Word text", all(edits[e]["page_id"] for e in edits))

result = tracked_original_docx(DATA, page_rows, edits, placements, "ar")
with zipfile.ZipFile(io.BytesIO(result)) as package:
    names = package.namelist()
    document = package.read("word/document.xml").decode("utf-8")
    comments = package.read("word/comments.xml").decode("utf-8") if "word/comments.xml" in names else ""
    types_xml = package.read("[Content_Types].xml").decode("utf-8")
    rels_xml = package.read("word/_rels/document.xml.rels").decode("utf-8")

check("the file's own root tag is kept (mc:Ignorable prefixes still declared)",
      ROOT_TAG in document and 'w14:paraId="1A2B3C4D"' in document)
check("the original formatting is kept (fonts, bold, RTL)",
      'w:cs="Traditional Arabic"' in document and ("<w:b />" in document or "<w:b/>" in document))
check("every change is a tracked change with an author",
      document.count("<w:del ") >= 3 and document.count("<w:ins ") == 4 and "BSF contract review (AI)" in document)
check("each change carries its reason as a comment",
      comments.count("<w:comment ") == 4 and "مهلة سداد أطول للعميل." in comments
      and document.count("<w:commentReference") == 4)
check("the comments part is registered in the package",
      "/word/comments.xml" in types_xml and "comments.xml" in rels_xml and "rIdX" in rels_xml)
check("the link is kept", 'r:id="rIdX"' in document)


def text_of(xml: str, accept: bool) -> str:
    root = ET.fromstring(xml)
    w = "{%s}" % W_NS
    parents = {c: p for p in root.iter() for c in p}
    drop, keep = (w + "del", w + "ins") if accept else (w + "ins", w + "del")
    for element in list(root.iter(drop)):
        parents[element].remove(element)
    out = []
    for paragraph in root.iter(w + "p"):
        line = "".join((t.text or "") for t in paragraph.iter() if t.tag in (w + "t", w + "delText"))
        if line.strip():
            out.append(line)
    return "\n".join(out)


accepted, rejected = text_of(document, True), text_of(document, False)
check("accepting all changes gives the reviewed wording",
      "الرسوم خلال ستين يوماً من تاريخ الفاتورة." in accepted
      and "إنهاء العقد بعد إشعار كتابي مدته ثلاثون يوماً." in accepted
      and "4,500 ريال" in accepted and "5,000" not in accepted
      and "نزاع. ويسبق ذلك التفاوض الودي لمدة ثلاثين يوماً." in accepted)
original_text = text_of(DOCUMENT.split("\n", 1)[1], True)
check("rejecting all changes gives back the original wording exactly", rejected == original_text)

# --- the attorney's decisions -------------------------------------------------------------------
by_id = {e["edit_id"]: e for r in reviews for e in r["edits"]}
decisions = {"C1-E1": {"decision": "accepted", "fingerprint": edit_fingerprint(by_id["C1-E1"])},
             "C2-E1": {"decision": "rejected", "fingerprint": edit_fingerprint(by_id["C2-E1"])},
             # a decision made on a different wording of C3-E1 (the review was run again): ignored
             "C3-E1": {"decision": "rejected", "fingerprint": "0000000000000000"}}
_, decided, _ = edit_placements(rows, [{"case_document_id": "DOC1"}], reviews, {"clauses": []}, decisions=decisions)
check("each edit carries its decision",
      [decided[e]["decision"] for e in ("C1-E1", "C2-E1", "C3-E1", "C4-E1")] == ["accepted", "rejected", "pending", "pending"])

tracked_rows, tracked_edits, tracked_places = edit_placements(
    rows, [{"case_document_id": "DOC1"}], reviews, {"clauses": []}, decisions=decisions, leave_out=("rejected",))
tracked = tracked_original_docx(DATA, tracked_rows, tracked_edits, tracked_places, "ar")
with zipfile.ZipFile(io.BytesIO(tracked)) as package:
    tracked_xml = package.read("word/document.xml").decode("utf-8")
check("the tracked file leaves the rejected change out (its words stay as they were)",
      "C2-E1" not in tracked_edits and text_of(tracked_xml, True).count("دون إشعار مسبق") == 1
      and tracked_xml.count("<w:ins ") == 3)

clean_rows, clean_edits, clean_places = edit_placements(
    rows, [{"case_document_id": "DOC1"}], reviews, {"clauses": []}, decisions=decisions, leave_out=("rejected", "pending"))
clean = accept_review_changes(tracked_original_docx(DATA, clean_rows, clean_edits, clean_places, "ar"))
with zipfile.ZipFile(io.BytesIO(clean)) as package:
    clean_xml = package.read("word/document.xml").decode("utf-8")
    clean_names = package.namelist()
    clean_comments = package.read("word/comments.xml").decode("utf-8") if "word/comments.xml" in clean_names else ""
clean_text = text_of(clean_xml, True)
check("the clean copy has the accepted change applied, untracked",
      "الرسوم خلال ستين يوماً من تاريخ الفاتورة." in clean_text
      and "<w:ins " not in clean_xml and "<w:del " not in clean_xml)
check("the clean copy keeps the undecided and rejected wording as it was",
      "دون إشعار مسبق" in clean_text and "5,000 ريال" in clean_text and "ويسبق ذلك" not in clean_text)
check("the clean copy has none of the review's comments",
      "commentReference" not in clean_xml and "BSF contract review" not in clean_comments)
check("the clean copy keeps the file's formatting", 'w:cs="Traditional Arabic"' in clean_xml and ROOT_TAG in clean_xml)
if "--keep" in sys.argv:
    (ROOT / "test_output_contract_clean.docx").write_bytes(clean)

out_path = ROOT / "test_output_contract_review.docx"
if "--keep" in sys.argv:
    out_path.write_bytes(result)
    print(f"written {out_path}")

print()
if failures:
    print(f"{len(failures)} check(s) failed: {failures}")
    raise SystemExit(1)
print("All checks passed.")
