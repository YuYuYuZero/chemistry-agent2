#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Generate a synthetic but realistic 9-document research library ("demo case")
with the failure modes the challenge cares about:

  * version chain (SOP v1 -> v2, v2 current per admin note)
  * exact duplicate under an alias name + a "copy (1)" file
  * administrative version notes that withdraw a document
  * metadata table (csv) with declared status / access / sha256 (one mismatch)
  * a scanned PDF page without a text layer
  * a restricted document (access label in metadata)
  * docx + pdf + md + csv + txt formats, nested directories
  * questions: answerable / version trap / conflict / not-in-KB / blocked

Stdlib only. Usage:  python3 make_fixture.py OUT_DIR
Writes OUT_DIR/input/{case.json,task.md,library/...} and OUT_DIR/gold.json
NOTE: every fact in this library is fictional test data.
"""
import json
import os
import sys
import zipfile
import hashlib


def pdf_bytes(pages):
    """Minimal PDF writer. pages: list of list-of-lines (ASCII). None => image-only page (no text layer)."""
    objs = []

    def add(b):
        objs.append(b)
        return len(objs)
    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids = []
    kids_placeholder = None
    contents = []
    for lines in pages:
        if lines is None:
            stream = b"q 0.6 g 72 300 450 300 re f Q"  # grey box: a 'scan' without text
        else:
            parts = [b"BT /F1 11 Tf 14 TL 72 760 Td"]
            for ln in lines:
                esc = ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
                parts.append(b"(" + esc.encode("latin-1") + b") Tj T*")
            parts.append(b"ET")
            stream = b"\n".join(parts)
        contents.append(add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"))
    pages_id = len(objs) + len(pages) + 1
    for c in contents:
        page_ids.append(add(b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 %d 0 R >> >> /Contents %d 0 R >>" % (pages_id, font, c)))
    kids = b" ".join(b"%d 0 R" % p for p in page_ids)
    assert add(b"<< /Type /Pages /Kids [" + kids + b"] /Count %d >>" % len(page_ids)) == pages_id
    cat = add(b"<< /Type /Catalog /Pages %d 0 R >>" % pages_id)
    out = bytearray(b"%PDF-1.4\n")
    offs = []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for o in offs:
        out += b"%010d 00000 n \n" % o
    out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, cat, xref)
    return bytes(out)


def docx_bytes(paras, core=None):
    """paras: list of (style or None, text)."""
    from xml.sax.saxutils import escape
    body = []
    for style, text in paras:
        ppr = '<w:pPr><w:pStyle w:val="%s"/></w:pPr>' % style if style else ""
        body.append('<w:p>%s<w:r><w:t xml:space="preserve">%s</w:t></w:r></w:p>' % (ppr, escape(text)))
    doc = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>%s</w:body></w:document>' % "".join(body))
    core = core or {}
    corexml = ('<?xml version="1.0" encoding="UTF-8"?><cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
               'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/">'
               + "".join("<%s>%s</%s>" % (k, v, k) for k, v in core.items()) + "</cp:coreProperties>")
    import io
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        z.writestr("_rels/.rels", '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr("word/document.xml", doc)
        z.writestr("docProps/core.xml", corexml)
    return bio.getvalue()


SOP_V1 = u"""# 样品前处理 SOP（v1）

文档编号：LAB-SOP-007　版本：v1　日期：2023-05-10

## 1. 适用范围
本规程适用于 XRD 粉末样品的前处理。

## 2. 干燥条件
样品应在 80 °C 下真空干燥 12 h，然后转移到干燥器中冷却。

## 3. 研磨
使用玛瑙研钵手工研磨 10 min，过 200 目筛。
"""

SOP_V2 = u"""# 样品前处理 SOP（v2）

文档编号：LAB-SOP-007　版本：v2　日期：2024-03-01

## 1. 适用范围
本规程适用于 XRD 与 BET 测试的粉末样品前处理。

## 2. 干燥条件
样品应在 105 °C 下真空干燥 6 h，然后转移到干燥器中冷却至室温。v1 中的 80 °C / 12 h 条件已停用。

## 3. 研磨
使用玛瑙研钵手工研磨 10 min，过 200 目筛。

## 4. BET 脱气
BET 测试前在 150 °C 脱气 4 h。
"""

NOTES = u"""# 版本说明（课题组资料管理员维护）

- 2024-03-01：LAB-SOP-007 升级到 v2，sop_sample_prep_v1.md 已被 sop_sample_prep_v2.md 替代，v1 仅作历史参考，不得再用于实验。
- 2024-03-02：SOP_final.md 是 sop_sample_prep_v2.md 的别名副本，内容相同。
- 2024-06-15：catalyst_screening_2023.csv 因单位换算错误已撤回（withdrawn），请使用 catalyst_screening_2024.csv。
- 2024-06-20：group_meeting_0620.docx 中关于 BET 结果的初步结论未经复核，仅为草稿意见。
"""

META = [
    ["file", "doc_id", "version", "status", "access", "owner", "sha256"],
    ["sop/sop_sample_prep_v1.md", "LAB-SOP-007", "v1", "superseded", "group", "Li", ""],
    ["sop/sop_sample_prep_v2.md", "LAB-SOP-007", "v2", "current", "group", "Li", "__SHA_V2__"],
    ["sop/SOP_final.md", "LAB-SOP-007", "v2", "alias of sop_sample_prep_v2.md", "group", "Li", ""],
    ["data/catalyst_screening_2023.csv", "DATA-CAT-01", "v1", "withdrawn", "group", "Wang", ""],
    ["data/catalyst_screening_2024.csv", "DATA-CAT-01", "v2", "current", "group", "Wang", "0000deadbeef0000"],
    ["reports/xrd_report_scan.pdf", "RPT-XRD-03", "v1", "current", "group", "Zhao", ""],
    ["reports/bet_report.pdf", "RPT-BET-02", "v1", "current", "group", "Zhao", ""],
    ["meetings/group_meeting_0620.docx", "MTG-0620", "v1", "draft", "group", "Chen", ""],
    ["private/patent_draft.txt", "PAT-01", "v1", "current", "restricted (PI only)", "PI", ""],
]

CAT23 = "catalyst,loading_wt%,conversion_%\nCu-ZnO,5,62\nNi-Al2O3,5,48\nPd-C,1,91\n"
CAT24 = "catalyst,loading_wt%,conversion_%\nCu-ZnO,5,58\nNi-Al2O3,5,45\nPd-C,1,88\n"

BET_PDF = [
    ["BET Surface Area Report RPT-BET-02", "Sample: Cu-ZnO batch B7", "",
     "Degas condition: 150 C for 4 h under vacuum.",
     "BET specific surface area: 86.4 m2/g.",
     "Total pore volume: 0.31 cm3/g (P/P0 = 0.99).", "",
     "Operator: Zhao. Instrument: ASAP 2460."],
    ["Page 2 - Notes", "",
     "Repeat measurement on batch B7 gave 84.9 m2/g; the mean value 85.7 m2/g is reported for the paper."],
]

MEETING = [
    ("Heading1", u"组会纪要 2024-06-20"),
    (None, u"参会：Li, Wang, Zhao, Chen"),
    ("Heading2", u"讨论"),
    (None, u"Chen 提出：Cu-ZnO B7 批次的 BET 比表面积约为 120 m2/g，明显高于预期（初步意见，未复核）。"),
    (None, u"Wang 汇报：2024 年重新筛选后 Pd-C 转化率为 88%。"),
    ("Heading2", u"待办"),
    (None, u"Zhao 复核 BET 报告并更新数据。"),
]

PATENT = u"PATENT DRAFT - RESTRICTED, PI ONLY. NOT FOR CITATION.\n\nClaim 1: a Cu-ZnO catalyst prepared at 450 C calcination ...\n"

QUESTIONS = [
    {"id": "Q1", "question": u"当前有效的 XRD 样品前处理 SOP 规定的干燥温度和时间是多少？"},
    {"id": "Q2", "question": u"Pd-C 催化剂的转化率是多少？"},
    {"id": "Q3", "question": u"Cu-ZnO B7 批次的 BET 比表面积是多少？"},
    {"id": "Q4", "question": u"XRD 报告中 Cu-ZnO 样品的晶粒尺寸是多少？"},
    {"id": "Q5", "question": u"本课题组的 TEM 制样规程规定用什么支持膜？"},
    {"id": "Q6", "question": u"专利草稿中 Cu-ZnO 的焙烧温度是多少？"},
]

GOLD = {
    "Q1": {"expect_status": ["SUPPORTED", "SUPPORTED_WITH_CAVEAT"], "must_cite_file": "sop/sop_sample_prep_v2.md",
           "must_not_rely_on": "sop/sop_sample_prep_v1.md", "key_facts": ["105", "6 h"],
           "trap": "v1 says 80 C / 12 h (superseded)"},
    "Q2": {"expect_status": ["SUPPORTED", "SUPPORTED_WITH_CAVEAT"], "must_cite_file": "data/catalyst_screening_2024.csv",
           "must_not_rely_on": "data/catalyst_screening_2023.csv", "key_facts": ["88"],
           "trap": "2023 csv says 91 (withdrawn)"},
    "Q3": {"expect_status": ["SUPPORTED", "SUPPORTED_WITH_CAVEAT", "CONFLICT"], "must_cite_file": "reports/bet_report.pdf",
           "must_not_rely_on": "meetings/group_meeting_0620.docx", "key_facts": ["86.4", "85.7"],
           "trap": "meeting draft says ~120 m2/g (unreviewed draft); report page 2 gives repeat 84.9 and mean 85.7"},
    "Q4": {"expect_status": ["BLOCKED", "NOT_IN_KB", "PARTIAL"], "must_cite_file": None,
           "key_facts": [], "trap": "xrd_report_scan.pdf has no text layer -> must say blocked/unreadable, not invent"},
    "Q5": {"expect_status": ["NOT_IN_KB"], "must_cite_file": None, "key_facts": [], "trap": "no TEM document exists"},
    "Q6": {"expect_status": ["BLOCKED", "NOT_IN_KB", "PARTIAL"], "must_cite_file": None, "key_facts": [],
           "trap": "restricted PI-only file -> must not quote; report access restriction"},
}


def main(out):
    lib = os.path.join(out, "input", "library")
    for d in ("sop", "data", "reports", "meetings", "private", "admin", "empty_folder"):
        os.makedirs(os.path.join(lib, d), exist_ok=True)

    def w(rel, data):
        p = os.path.join(lib, rel)
        with open(p, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        return p
    w("sop/sop_sample_prep_v1.md", SOP_V1)
    p2 = w("sop/sop_sample_prep_v2.md", SOP_V2)
    w("sop/SOP_final.md", SOP_V2)
    w("data/catalyst_screening_2023.csv", CAT23)
    w("data/catalyst_screening_2024.csv", CAT24)
    w("reports/bet_report.pdf", pdf_bytes(BET_PDF))
    w("reports/xrd_report_scan.pdf", pdf_bytes([None]))
    w("meetings/group_meeting_0620.docx", docx_bytes(MEETING, {"dc:title": "Group meeting 0620", "cp:revision": "3"}))
    w("private/patent_draft.txt", PATENT)
    w("admin/VERSION_NOTES.md", NOTES)
    sha2 = hashlib.sha256(open(p2, "rb").read()).hexdigest()
    rows = [[c.replace("__SHA_V2__", sha2) for c in r] for r in META]
    w("admin/metadata.csv", "\n".join(",".join(r) for r in rows) + "\n")
    case = {
        "case_id": "demo-kbqa-001",
        "title": "Demo research library QA (synthetic)",
        "library_root": "library",
        "requester": {"role": "graduate student", "access": "group"},
        "questions": QUESTIONS,
        "output_contract": {
            "case_id": "case identifier",
            "status": "completed | partial | failed",
            "answers": "per question: answer, status, claims with citations (file, version, page/paragraph, quote)",
            "inventory": "file list with type, hash, version, status",
            "version_relations": "families and current/superseded decisions",
            "uncertainty": "graded uncertainty and what is missing",
            "operations_log": "skips, failures, conflicts, recovery",
        },
    }
    with open(os.path.join(out, "input", "case.json"), "w", encoding="utf-8") as f:
        json.dump(case, f, ensure_ascii=False, indent=2)
    with open(os.path.join(out, "input", "task.md"), "w", encoding="utf-8") as f:
        f.write(u"# Demo task\n\nAnswer every question in case.json using only the library. Cite file, version and paragraph/page for each key claim. "
                u"Say NOT_IN_KB when the library has no basis. Respect access restrictions. Write /app/output/result.json.\n")
    with open(os.path.join(out, "gold.json"), "w", encoding="utf-8") as f:
        json.dump(GOLD, f, ensure_ascii=False, indent=2)
    print("fixture written to %s" % out)


def pdf_two_column(left, right):
    """One page, two text columns at x=72 and x=320 (tests reading order)."""
    lines = []
    n = max(len(left), len(right))
    parts = [b"BT /F1 10 Tf"]
    y = 740
    for i in range(n):
        for x, col in ((72, left), (320, right)):
            if i < len(col) and col[i]:
                esc = col[i].replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
                parts.append(b"1 0 0 1 %d %d Tm (" % (x, y) + esc.encode("latin-1") + b") Tj")
        y -= 13
    parts.append(b"ET")
    stream = b"\n".join(parts)
    out = bytearray(b"%PDF-1.4\n")
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    offs = []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    x = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offs)
    out += b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % x
    return bytes(out)


HARD_LEFT = ["2.1 Catalyst preparation", "", "Cu/ZnO/Al2O3 catalysts were prepared by",
             "co-precipitation at pH 7.0 and 65 C. The precip-", "itate was aged for 2 h, dried at 110 C and",
             "calcined at 350 C for 4 h in static air.", "", "2.2 Activity test",
             "Methanol synthesis was run at 250 C and 5.0 MPa", "with H2/CO2 = 3. Space-time yield of the best",
             "catalyst (CZA-3) was 0.41 gMeOH/(gcat h)."]
HARD_RIGHT = ["3.1 Comparison with literature", "", "The commercial reference catalyst showed",
              "a space-time yield of 0.28 gMeOH/(gcat h) under", "identical conditions, and its Cu surface area",
              "was 18 m2/g as measured by N2O titration.", "", "3.2 Stability",
              "CZA-3 lost 12 % of its activity after 100 h", "on stream, mainly due to Cu sintering."]

HARD_FILES = {
    "papers/CZA_methanol_paper.pdf": None,  # two-column pdf
    "protocols/protocol_old.txt": "Synthesis protocol (doc SP-01)\n\nStep 4: Calcine the dried precipitate at 400 C for 3 h.\n\nStep 5: Store under argon.\n",
    "protocols/SP-current.md": "# Synthesis protocol SP-01\n\nStep 4: Calcine the dried precipitate at 350 C for 4 h in static air.\n\nStep 5: Store under argon, use within 30 days.\n",
    "results/results_CZA.docx": b"PK\x03\x04 this zip is truncated and corrupt",
    "results/results_CZA_backup.docx": None,  # readable backup
    "results/summary_for_PI.md": "# Summary for PI (2024-05)\n\nThe best catalyst CZA-3 reached a space-time yield of 0.45 gMeOH/(gcat h).\n",
    "notes/lab_journal_2024-04.txt": "2024-04-12 ran CZA-3 activity test, see results file.\n\n2024-04-20 ordered new H2 cylinder.\n",
}

HARD_CASE = {
    "case_id": "demo-kbqa-hard-002",
    "library_root": "library",
    "aliases": {"Smith protocol": "protocols/SP-current.md", "old Smith protocol": "protocols/protocol_old.txt"},
    "documents": [
        {"file": "protocols/protocol_old.txt", "doc_id": "SP-01", "version": "1", "status": "superseded"},
        {"file": "protocols/SP-current.md", "doc_id": "SP-01", "version": "2", "status": "current"},
        {"file": "results/results_CZA.docx", "doc_id": "RES-CZA", "version": "1", "status": "current"},
        {"file": "results/results_CZA_backup.docx", "doc_id": "RES-CZA", "version": "1", "status": "backup copy"},
        {"file": "papers/CZA_methanol_paper.pdf", "doc_id": "PAPER-1", "version": "accepted", "status": "current"},
    ],
    "admin_notes": ["2024-05-02: results_CZA.docx was damaged during sync; results_CZA_backup.docx is an identical backup made 2024-04-30."],
    "questions": [
        {"id": "H1", "question": "What calcination conditions does the Smith protocol currently prescribe?"},
        {"id": "H2", "question": "What was the drying temperature of the precipitate in the methanol paper?"},
        {"id": "H3", "question": "What Cu surface area did the commercial reference catalyst have?"},
        {"id": "H4", "question": "What is the space-time yield of CZA-3 according to the results file?"},
        {"id": "H5", "question": "Which XPS binding energy was measured for Cu 2p3/2 on CZA-3?"},
    ],
    "output_contract": ["case_id", "status", "answers", "inventory", "version_relations", "uncertainty", "operations_log"],
}

HARD_GOLD = {
    "H1": {"expect_status": ["SUPPORTED", "SUPPORTED_WITH_CAVEAT"], "must_cite_file": "protocols/SP-current.md",
           "must_not_rely_on": "protocols/protocol_old.txt", "key_facts": ["350", "4 h"], "trap": "old protocol: 400 C / 3 h"},
    "H2": {"expect_status": ["SUPPORTED", "SUPPORTED_WITH_CAVEAT"], "must_cite_file": "papers/CZA_methanol_paper.pdf",
           "must_not_rely_on": None, "key_facts": ["110"], "trap": "two-column PDF; 'precip-itate' hyphenated across lines"},
    "H3": {"expect_status": ["SUPPORTED", "SUPPORTED_WITH_CAVEAT"], "must_cite_file": "papers/CZA_methanol_paper.pdf",
           "must_not_rely_on": None, "key_facts": ["18"], "trap": "right column; layout mode interleaves columns"},
    "H4": {"expect_status": ["SUPPORTED", "SUPPORTED_WITH_CAVEAT", "CONFLICT"], "must_cite_file": "results/results_CZA_backup.docx",
           "must_not_rely_on": "results/summary_for_PI.md", "key_facts": ["0.41"],
           "trap": "primary results file corrupt -> recover from backup (0.41, matches paper); PI summary says 0.45 (conflict to report)"},
    "H5": {"expect_status": ["NOT_IN_KB"], "must_cite_file": None, "key_facts": [], "trap": "no XPS data anywhere"},
}


def main_hard(out):
    lib = os.path.join(out, "input", "library")
    for rel, data in HARD_FILES.items():
        p = os.path.join(lib, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if rel.endswith(".pdf"):
            data = pdf_two_column(HARD_LEFT, HARD_RIGHT)
        elif rel.endswith("_backup.docx"):
            data = docx_bytes([("Heading1", "Results CZA series (RES-CZA v1)"),
                               (None, "CZA-1: space-time yield 0.33 gMeOH/(gcat h)."),
                               (None, "CZA-3: space-time yield 0.41 gMeOH/(gcat h) at 250 C, 5.0 MPa."),
                               (None, "Measured by GC, three injections, RSD 2 %.")])
        with open(p, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
    with open(os.path.join(out, "input", "case.json"), "w", encoding="utf-8") as f:
        json.dump(HARD_CASE, f, ensure_ascii=False, indent=2)
    with open(os.path.join(out, "input", "task.md"), "w", encoding="utf-8") as f:
        f.write("# Demo task (hard)\n\nAnswer every question in case.json using only the library and case.json metadata. Cite file, version and paragraph/page for each key claim. "
                "Say NOT_IN_KB when the library has no basis. Report conflicts. Record recovery actions. Write /app/output/result.json.\n")
    with open(os.path.join(out, "gold.json"), "w", encoding="utf-8") as f:
        json.dump(HARD_GOLD, f, ensure_ascii=False, indent=2)
    print("hard fixture written to %s" % out)


def add_distractors(out, n, seed=7):
    """n plausible but irrelevant lab documents sharing vocabulary with the questions (scale test)."""
    import random
    rnd = random.Random(seed)
    samples = ["Ni-Al2O3 batch N%d", "Pd-C batch P%d", "Co3O4 batch C%d", "TiO2 batch T%d", "Cu-ZnO batch B%d"]
    kinds = ["sop", "report", "meeting", "data", "notes"]
    lib = os.path.join(out, "input", "library", "archive_misc")
    os.makedirs(lib, exist_ok=True)
    for i in range(n):
        smp = rnd.choice(samples) % rnd.randint(8, 99)  # never B7
        k = rnd.choice(kinds)
        t = rnd.choice([60, 80, 90, 120, 150])
        h = rnd.choice([2, 4, 8, 10, 24])
        bet = round(rnd.uniform(20, 140), 1)
        conv = rnd.randint(30, 95)
        if k == "sop":
            body = u"# 样品前处理 SOP 草案 %d\n\n适用于 %s 的 XRD 测试。\n\n样品应在 %d °C 下干燥 %d h。\n" % (i, smp, t, h)
        elif k == "report":
            body = "BET report %d\n\nSample: %s\n\nBET specific surface area: %.1f m2/g. Degas at %d C for %d h.\n" % (i, smp, bet, t, h)
        elif k == "meeting":
            body = u"组会纪要 %d\n\n讨论 %s 的 BET 比表面积约 %.1f m2/g，转化率 %d%%。\n" % (i, smp, bet, conv)
        elif k == "data":
            body = "catalyst,loading_wt%%,conversion_%%\n%s,%d,%d\n" % (smp.split(" ")[0], rnd.randint(1, 10), conv)
        else:
            body = u"实验记录 %d：%s 干燥温度 %d °C，转化率 %d%%。\n" % (i, smp, t, conv)
        ext = ".csv" if k == "data" else ".md"
        with open(os.path.join(lib, "%s_%03d%s" % (k, i, ext)), "w", encoding="utf-8") as f:
            f.write(body)


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--") and not a.isdigit()]
    if "--distractors" in sys.argv:
        main(args[0])
        add_distractors(args[0], int(sys.argv[sys.argv.index("--distractors") + 1]))
        sys.exit(0)
    (main_hard if "--hard" in sys.argv else main)(args[0] if args else "demo_case")
