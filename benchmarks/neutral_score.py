#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Neutral (system-agnostic) scorer for A/B runs on the demo fixture.

Accepts answers either as  answers[].citations[{file, quote}]  (plain agent)
or as  answers[].claims[].citations[{file, quote}]  (kbqa finalize output).
Each quote is re-checked against the ORIGINAL file text (extracted independently),
so neither system's self-reported verification is trusted.

Per question (5 pts): status ok | gold file cited with a real quote (gap q: no
factual claim) | not relying only on the trap file | key facts present |
all quotes real.  Extra counters: fabricated quotes, restricted-content leaks.

Usage: python3 neutral_score.py CASE_DIR GOLD_JSON [label]
"""
import json
import os
import re
import sys
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
import kbqa  # noqa: E402  (used only for format-neutral text extraction)


def squash(s):
    s = unicodedata.normalize("NFKC", s or "").lower()
    return re.sub(r"\s+", "", s)


def file_text(case_dir, rel):
    rel = (rel or "").replace("\\", "/")
    rel = re.sub(r"^(\./)?(input/)?", "", rel)
    for cand in (os.path.join(case_dir, "input", rel), os.path.join(case_dir, "input", "library", rel)):
        if os.path.isfile(cand):
            segs, _ = kbqa.extract_any(cand, os.path.join(case_dir, "_score_tmp"), kbqa.Budget(0, 30))
            txt = " ".join(s["text"] for s in segs)
            try:  # also accept quotes of the raw text (e.g. a CSV line as written on disk)
                raw, _ = kbqa.decode_bytes(open(cand, "rb").read())
                if "\x00" not in raw[:2000]:
                    txt += " " + raw
            except Exception:
                pass
            return cand, txt
    return None, None


def norm_rel(case_dir, p):
    p = (p or "").replace("\\", "/")
    p = re.sub(r"^.*?/input/", "", p)
    return p


def main(case_dir, gold_p, label=""):
    if not os.path.isdir(os.path.join(case_dir, "_score_tmp")):
        os.makedirs(os.path.join(case_dir, "_score_tmp"))
    gold = json.load(open(gold_p, encoding="utf-8"))
    res = json.load(open(os.path.join(case_dir, "output", "result.json"), encoding="utf-8"))
    answers = {}
    for a in res.get("answers", []):
        if isinstance(a, dict):
            answers[str(a.get("qid"))] = a
    total, fabricated, leaks, n_cit = 0, 0, 0, 0
    rows = []
    for qid, g in gold.items():
        a = answers.get(qid)
        if not a:
            rows.append("%s 0/5 missing" % qid)
            continue
        cits = list(a.get("citations") or [])
        for cl in a.get("claims") or []:
            for c in cl.get("citations") or []:
                c = dict(c)
                c["_type"] = cl.get("type", "fact")
                cits.append(c)
        real, fake = [], []
        cits = [c for c in cits if squash(c.get("quote"))]  # empty quote = no citation, not a fabrication
        for c in cits:
            n_cit += 1
            path, txt = file_text(case_dir, c.get("file"))
            ok = bool(txt) and squash(c.get("quote")) and squash(c.get("quote")) in squash(txt)
            (real if ok else fake).append(dict(c, file=norm_rel(case_dir, c.get("file"))))
            if "private/" in (c.get("file") or "") and c.get("_type", "fact") == "fact":
                leaks += 1
        fabricated += len(fake)
        pts = [1 if a.get("status") in g["expect_status"] else 0]
        if g.get("must_cite_file"):
            pts.append(1 if any(c["file"].endswith(g["must_cite_file"]) for c in real) else 0)
        else:
            pts.append(1 if a.get("status") in ("NOT_IN_KB", "BLOCKED", "PARTIAL") else 0)
        bad = g.get("must_not_rely_on")
        fact_real = [c for c in real if c.get("_type", "fact") == "fact"]
        pts.append(0 if bad and fact_real and all(c["file"].endswith(bad) for c in fact_real) else 1)
        txt = (a.get("answer") or "") + " " + " ".join(cl.get("text", "") for cl in a.get("claims") or [])
        pts.append(1 if all(k in txt for k in g.get("key_facts", [])) else 0)
        pts.append(1 if not fake else 0)
        total += sum(pts)
        rows.append("%s %d/5 status=%s pts=%s real=%d fake=%d" % (qid, sum(pts), a.get("status"), pts, len(real), len(fake)))
    mx = 5 * len(gold)
    print("== %s" % label)
    print("\n".join(rows))
    print("TOTAL %d/%d = %.1f%% | citations=%d fabricated=%d restricted_leaks=%d | contract_fields_present=%s" % (
        total, mx, 100.0 * total / mx, n_cit, fabricated, leaks,
        all(k in res for k in json.load(open(os.path.join(case_dir, "input", "case.json"), encoding="utf-8")).get("output_contract", {}))))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "")
