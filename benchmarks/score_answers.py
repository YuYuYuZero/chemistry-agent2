#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Score a finalized result.json (or answers_verified.json) against a gold.json
produced by make_fixture.py. Agent-agnostic: works for any run that writes the
kbqa answer structure (qid/status/answer/claims[].citations[].file|check).

Per question (max 5 points):
  +1 status in gold.expect_status
  +1 cites gold.must_cite_file with a verified quote   (or, for gap questions, makes no factual claim)
  +1 does not rely on gold.must_not_rely_on as its only support
  +1 every gold.key_facts string appears in the answer text (vacuous for gap questions)
  +1 every factual claim is verified (no citation_failed / uncited)

Usage: python3 score_answers.py RESULT_JSON GOLD_JSON
"""
import json
import sys


def load_answers(p):
    d = json.load(open(p, encoding="utf-8"))
    if isinstance(d, list):
        return d
    return d.get("answers", [])


def main(res_p, gold_p):
    gold = json.load(open(gold_p, encoding="utf-8"))
    answers = {str(a.get("qid")): a for a in load_answers(res_p) if isinstance(a, dict)}
    total, rows = 0, []
    for qid, g in gold.items():
        a = answers.get(qid)
        pts = []
        if a is None:
            rows.append((qid, 0, "missing answer"))
            continue
        claims = a.get("claims") or []
        cits = [c for cl in claims for c in (cl.get("citations") or [])]
        ok_cits = [c for c in cits if c.get("check") in ("exact", "exact_with_ellipsis", "approximate")]
        pts.append(1 if a.get("status") in g["expect_status"] else 0)
        if g.get("must_cite_file"):
            pts.append(1 if any(c.get("file", "").endswith(g["must_cite_file"]) for c in ok_cits) else 0)
        else:
            facty = [cl for cl in claims if cl.get("type", "fact") == "fact"]
            pts.append(1 if not facty or a.get("status") in ("NOT_IN_KB", "BLOCKED", "PARTIAL") else 0)
        bad = g.get("must_not_rely_on")
        if bad:
            fact_files = [c.get("file", "") for cl in claims if cl.get("type", "fact") == "fact" for c in (cl.get("citations") or []) if c in ok_cits]
            pts.append(0 if fact_files and all(f.endswith(bad) for f in fact_files) else 1)
        else:
            pts.append(1)
        txt = a.get("answer", "") + " " + " ".join(cl.get("text", "") for cl in claims)
        pts.append(1 if all(k in txt for k in g.get("key_facts", [])) else 0)
        facty = [cl for cl in claims if cl.get("type", "fact") != "gap"]
        pts.append(1 if all(cl.get("verification", "").startswith("verified") for cl in facty) else 0)
        s = sum(pts)
        total += s
        rows.append((qid, s, "status=%s pts=%s" % (a.get("status"), pts)))
    mx = 5 * len(gold)
    for r in rows:
        print("%s  %d/5  %s" % r)
    print("TOTAL %d/%d = %.1f%%" % (total, mx, 100.0 * total / mx))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
