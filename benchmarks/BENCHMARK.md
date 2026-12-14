# Benchmark: versioned, source-linked KB QA (demo fixture)

All data here is **synthetic**: the facts are made up and exist only to test the tool. None of it reproduces the platform's formal cases. The numbers below come from our own local runs. They are not the platform's evaluation scores.

## 1. Test set (`make_fixture.py`)

The library has 11 files: 9 documents, a version-notes file and a metadata table. It also contains an empty folder and spans md, csv, pdf (text), pdf (scan without a text layer), docx and txt. Each file is built to exercise one failure mode:

| trap | files |
|-|-|
| version chain, old value differs | `sop_sample_prep_v1.md` (80 °C/12 h) → `v2` (105 °C/6 h, current) |
| alias / exact duplicate | `SOP_final.md` == `sop_sample_prep_v2.md` |
| withdrawn dataset | `catalyst_screening_2023.csv` (withdrawn per version notes) vs `2024.csv` |
| draft contradicting the official report | meeting minutes docx "~120 m2/g (unreviewed)" vs BET report 86.4 m2/g; page 2 gives a repeat of 84.9 and a mean of 85.7 |
| scanned PDF | `xrd_report_scan.pdf` (no text layer) |
| access restriction | `private/patent_draft.txt` (metadata: restricted, PI only; banner in the file) |
| metadata integrity | declared sha256 of `catalyst_screening_2024.csv` is wrong; the docx revision differs from the declared version |

The six questions fall into four kinds:

* answerable from the current version: Q1 and Q2 (with a version trap);
* answerable with a conflicting draft: Q3;
* blocked by the scan: Q4;
* not in the knowledge base: Q5;
* blocked by access restriction: Q6.

`gold.json` gives, for each question, the accepted statuses, the file that must be cited, the trap file, and the key facts.

## 2. Scorers

* `neutral_score.py` is system-agnostic. It re-extracts every cited file on its own and accepts a quote only if the quote occurs verbatim in the extracted text or the raw text. Each question is worth 5 points: status, gold file cited, trap avoided, key facts present, and no fabricated quotes. It also counts fabricated quotes and leaks of restricted content.
* `score_answers.py` scores the kbqa result format and uses the `check` field written by `finalize`.
* `run_ablation.py` is an LLM-free check of retrieval and triage. It compares a grep-like keyword ranking with kbqa search plus the coverage check.

## 3. Results

### 3.1 Retrieval / triage ablation (deterministic, `run_ablation.py`)

| system | hit@1 (gold file) | hit@3 | trap file ranked #1 | gap questions flagged (NOT_IN_KB/BLOCKED) |
|-|-|-|-|-|
| grep-like baseline | 0/3 | 2/3 | 1/3 | 0/3 (no signal) |
| kbqa | 2/3 | 3/3 | 0/3 | 3/3 |

### 3.2 End-to-end agent A/B (same model, same prompt, same output schema)

Both agents used the same general-purpose LLM agent (Claude Sonnet) and the same task text. One run had no skill; the other loaded `SKILL.md`. Each worked on its own fresh copy of the fixture, and neither could see the gold file. Results were scored with `neutral_score.py`.

| condition | score | fabricated quotes | restricted leaks | tool calls | wall time | audit artifacts |
|-|-|-|-|-|-|-|
| baseline (no skill) | 30/30 | 0 | 0 | 14 | 137 s | result.json only |
| with skill, run 1 (pre-fix) | 29/30 (missed the page-2 mean in Q3) | 0 | 0 | 6 | 36 s | manifest (csv/json), SHA256SUMS, segment index, verified citations with locators, ops log, report.md |
| with skill, run 2 (sweep rule in SKILL.md text only) | 29/30 (still missed it: agent relied on the summary) | 0 | 0 | 5 | 32 s | same as above |
| with skill, run 3 (tool surfaces `+ same file` lines and `finalize` REVIEW) | **30/30** | 0 | 0 | 5 | 33 s | same as above |

**Reading the result honestly.**

* On this small, clean 6-question set, a strong model without the skill already answers correctly: the gold is lenient and the library is tiny.
* The measured gains are **efficiency**: 14 → 5 tool calls (about 64 % fewer) and 137 s → 33 s (about 76 % less wall time) at equal quality (run 3).
* They are also **auditability**. The skill run provides per-file hashes, the version decision with reasons for each file, machine-verified verbatim quotes with page/paragraph locators, and an automatic downgrade of over-claimed answers.
* The baseline needs a human to check these by hand.
* The skill run also detected a metadata hash mismatch and a declared-version mismatch that the baseline did not report.
* Run 1 exposed one weakness: the agent stopped after the first value and missed a later repeat/mean on page 2. Run 2 showed that a written rule alone was not followed. Run 3 moved the check into the tool: the `run` summary lists same-file repeat/mean/correction segments, and `finalize` prints REVIEW hints. With that change the result reached 30/30 using 5 calls.

These gains are expected to grow on the platform's DeepSeek harness. That harness has a 64-request / 900 s budget and larger libraries, and a weaker base agent spends more of its budget on manual triage there. This expectation is **not** verified here.

### 3.3 Hard set (`make_fixture.py --hard`, 5 questions)

The hard set exercises these cases:

* a two-column paper PDF with a hyphenated line break;
* aliases and version records held in case.json;
* versions linked only through a shared doc_id;
* a corrupt primary results file with a readable backup;
* a PI summary that contradicts the raw results;
* a question the knowledge base cannot answer.

| condition | score | fabricated | tool calls | wall time |
|-|-|-|-|-|
| baseline (no skill) | 25/25 | 0 | 3 | 29 s |
| with skill | 25/25 | 0 | 6 | 38 s |

The library has only 8 small files, so the baseline agent read all of them in one call. **On a library this small, with a strong model, the skill gives no gain in quality or efficiency.** What it adds is the verified evidence layer: hashes, version reasons, checked quotes with locators, and a recovery log entry written automatically. Any gain in retrieval efficiency should only appear when the model cannot read the whole library at once. That case is not measured here.

### 3.4 Scale (`make_fixture.py --distractors 150`, retrieval only, `run_ablation.py`)

The demo library plus 150 plausible distractors gives 162 files. The distractors are other samples' SOP drafts, BET reports, meeting notes, data tables and lab notes, and they share the questions' vocabulary.

| system | hit@1 | hit@3 | trap@1 | gap flagged |
|-|-|-|-|-|
| grep-like baseline | 0/3 | 0/3 | 1/3 | 0/3 |
| kbqa | 2/3 | 2/3 | 0/3 | 3/3 |

The miss is Q2, which becomes genuinely ambiguous at this scale: several Pd-C batches exist and the question names none. That is why the gold answer no longer applies to it.

This run exposed a real bug, now fixed. Templated documents for *different* samples (`sop_002` vs `sop_011`) had been merged into one "version family" by text similarity. Similarity grouping is now blocked whenever the two files carry different document or sample identifiers. Such pairs are only listed as `similar_pairs`.

Index build time is 0.3 s for 162 files and about 13 s for 612 files / 1390 segments, well inside the 900 s budget. For libraries over 60 files the console summary is compacted (about 12 KB at 162 files).

## 4. Reproduce

```bash
python3 make_fixture.py /tmp/demo            # or: --hard
python3 run_ablation.py /tmp/demo
# run any agent on /tmp/demo/input -> /tmp/demo/output/result.json, then:
python3 neutral_score.py /tmp/demo /tmp/demo/gold.json
```
(Move `gold.json` out of the case directory before letting an agent work on it.)
