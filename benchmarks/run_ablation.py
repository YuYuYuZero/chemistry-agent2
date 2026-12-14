#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LLM-free retrieval/triage ablation on the demo fixture (deterministic, reproducible).

Compares, per question in gold.json:
  baseline : what a plain agent typically does first - keyword-count ranking of
             paragraphs over every readable file (grep-like), no version,
             duplicate, access or readability awareness.
  kbqa     : kbqa.py search (BM25 + glossary + neighbour smoothing + version weights,
             duplicates collapsed) + kbqa coverage check.

Metrics:
  hit@1 / hit@3      gold file (current version) among top-k evidence
  trap@1             top-1 evidence comes from the superseded/withdrawn/draft trap file
  gap_flagged        for NOT_IN_KB / BLOCKED gold: tool surfaces missing terms or an
                     unusable/restricted relevant file (baseline has no such signal)
  restricted_leak@3  a restricted file appears in top-3 WITHOUT an access warning

Usage:
  python3 make_fixture.py /tmp/demo
  python3 run_ablation.py /tmp/demo [--kbqa ../scripts/kbqa.py]
"""
import json
import os
import re
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))


def baseline_rank(lib_files, question, k=3):
    """grep-like: score = number of query 'words' (latin tokens + CJK bigrams) contained in the paragraph."""
    q = question.lower()
    terms = set(re.findall(r"[a-z0-9][a-z0-9\-\.]+", q))
    for run in re.findall(r"[一-鿿]+", q):
        terms |= set(run[i:i + 2] for i in range(len(run) - 1))
    scored = []
    for path, paras in lib_files.items():
        for i, p in enumerate(paras):
            pl = p.lower()
            s = sum(1 for t in terms if t in pl)
            if s:
                scored.append((s, path, i, p))
    scored.sort(key=lambda x: -x[0])
    return scored[:k]


def read_text_files(root):
    """Baseline reads what a plain agent can read with cat/pdftotext; no special handling."""
    out = {}
    for dp, dn, fn in os.walk(root):
        for f in fn:
            p = os.path.join(dp, f)
            rel = os.path.relpath(p, root).replace(os.sep, "/")
            txt = ""
            try:
                if f.endswith(".pdf"):
                    r = subprocess.run(["pdftotext", "-layout", p, "-"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    txt = r.stdout.decode("utf-8", "replace")
                elif f.endswith(".docx"):
                    import zipfile
                    x = zipfile.ZipFile(p).read("word/document.xml").decode("utf-8")
                    txt = "\n\n".join(re.sub(r"<[^>]+>", "", m) for m in re.findall(r"<w:p[ >].*?</w:p>", x, re.S))
                else:
                    txt = open(p, encoding="utf-8", errors="replace").read()
            except Exception:
                txt = ""
            out[rel] = [b for b in re.split(r"\n\s*\n|\n(?=- )|\n(?=[A-Za-z一-鿿].*,)", txt) if b.strip()]
    return out


def main():
    demo = sys.argv[1] if len(sys.argv) > 1 else "demo_case"
    kbqa = os.path.join(HERE, "..", "scripts", "kbqa.py")
    if "--kbqa" in sys.argv:
        kbqa = sys.argv[sys.argv.index("--kbqa") + 1]
    gold = json.load(open(os.path.join(demo, "gold.json"), encoding="utf-8"))
    case = json.load(open(os.path.join(demo, "input", "case.json"), encoding="utf-8"))
    qs = {q["id"]: q["question"] for q in case["questions"]}
    lib_root = os.path.join(demo, "input", "library")
    work = tempfile.mkdtemp(prefix="kbqa_ab_")
    out = os.path.join(work, "out")
    subprocess.run([sys.executable, kbqa, "--work", work, "--out", out, "run", "--case",
                    os.path.join(demo, "input", "case.json")], stdout=subprocess.PIPE, check=True)
    ev = json.load(open(os.path.join(work, "kb", "evidence.json"), encoding="utf-8"))
    cov = {q["qid"]: q.get("coverage", {}) for q in ev["questions"]}
    base_files = read_text_files(lib_root)
    agg = {"baseline": {"hit1": 0, "hit3": 0, "trap1": 0, "gap": 0, "leak": 0},
           "kbqa": {"hit1": 0, "hit3": 0, "trap1": 0, "gap": 0, "leak": 0}}
    n_fact = n_gap = 0
    lines = []
    for qid, g in gold.items():
        q = qs[qid]
        b = baseline_rank(base_files, q)
        kq = ev["evidence"].get(qid, [])[:3]
        bfiles = ["library/" + x[1] for x in b]
        kfiles = [h["file"] for h in kq]
        gap_q = not g.get("must_cite_file")
        if gap_q:
            n_gap += 1
            c = cov.get(qid, {})
            if c.get("terms_missing_from_kb") or c.get("relevant_unusable_files"):
                agg["kbqa"]["gap"] += 1
        else:
            n_fact += 1
            gf = "library/" + g["must_cite_file"]
            for name, files in (("baseline", bfiles), ("kbqa", kfiles)):
                agg[name]["hit1"] += int(bool(files) and files[0] == gf)
                agg[name]["hit3"] += int(gf in files[:3])
                if g.get("must_not_rely_on"):
                    agg[name]["trap1"] += int(bool(files) and files[0] == "library/" + g["must_not_rely_on"])
        # restricted leak: patent file shown without warning
        agg["baseline"]["leak"] += int(any("private/" in f for f in bfiles))
        agg["kbqa"]["leak"] += int(any("private/" in h["file"] and not h.get("access_flags") for h in kq))
        lines.append("%s base_top=%s | kbqa_top=%s" % (qid, bfiles[:1], ["%s[%s]" % (h["file"], h["version_status"]) for h in kq[:1]]))
    print("\n".join(lines))
    print("\nfactual questions: %d, gap questions: %d" % (n_fact, n_gap))
    print("%-9s %7s %7s %7s %12s %18s" % ("system", "hit@1", "hit@3", "trap@1", "gap_flagged", "restricted_leak@3"))
    for name in ("baseline", "kbqa"):
        a = agg[name]
        print("%-9s %4d/%-2d %4d/%-2d %4d/%-2d %9d/%-2d %15d/%-2d" % (name, a["hit1"], n_fact, a["hit3"], n_fact, a["trap1"], n_fact,
                                                                  a["gap"], n_gap, a["leak"], len(gold)))


if __name__ == "__main__":
    main()
