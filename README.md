# kbqa: a versioned, source-linked QA Skill for research knowledge bases

> 带版本和段落引用的科研知识库问答 Skill。每个关键论断都能落到**具体文件、具体版本、具体段落/页码**，并附机器校验过的原文引用；库里没有依据时敢说"没有"并说明缺什么；他人可凭记录原样复跑。

* Skill entry: [`SKILL.md`](SKILL.md) (name `weekly-skill`; the evaluator installs it at `/skills/weekly-skill`)
* Engine: [`scripts/kbqa.py`](scripts/kbqa.py). It is a single file that needs only the Python ≥ 3.8 standard library, with no pip install.
* Version: kbqa 2.0.0 · License: MIT · Maintainer: see `GITHUB_URL.txt` (issues welcome)

## 1. What problem it solves

Plain agents answering over a project folder fail in repeatable ways:

| Failure of a plain agent | What kbqa does instead |
|-|-|
| Quotes a fluent paragraph from an **old/withdrawn/draft** version | Groups files into families and assigns `current / superseded / withdrawn / draft / duplicate_of`, giving the evidence for each decision (admin notes, metadata rows, filenames, version labels, dates). Search down-weights and flags outdated sources. `finalize` warns and downgrades answers that rely on them. |
| Cites a file/paragraph that does not contain the claim | Stable segment IDs (`F07.p1.2`). `finalize` checks every quote **verbatim** (Unicode/whitespace-normalised) against the cited segment. It auto-corrects a wrong ID if the quote exists elsewhere and fails the claim otherwise. |
| Counts the same document twice (aliases, `copy (1)`, `_final`) | sha256 + text-hash + 5-gram Jaccard duplicate detection. The canonical file is cited and aliases are listed. |
| Invents content of scanned / encrypted / permission-denied files | Per-file extraction status. OCR runs only when available and is labelled. **Root-readable files whose mode grants no read permission are treated as restricted.** Access labels from metadata or file headers are flagged, and the content is not used. |
| Answers anyway when the KB has nothing | A coverage check reports question terms absent from all readable text and relevant-but-unusable files. That supports a confident `NOT_IN_KB` / `BLOCKED` with a concrete "missing" statement. |
| Breaks on two-column papers and hyphenated line breaks | Reading-order PDF extraction with a page-level paragraph splitter (`pdftotext` without `-layout`). Quote checks tolerate hyphenation (`precip-\nitate`) and quotes that span two adjacent paragraphs (`exact_dehyphenated`, `exact_span`). |
| Does not know that "the Smith protocol" is `SP-current.md`, or that two differently named files share a `doc_id` | Aliases from case.json/metadata (mapping dicts or `alias` columns) boost the right file in search. Shared `doc_id`/`编号` columns group files into one version family, and declared versions are used when a filename has none. case.json itself is indexed and citable (questions and contract excluded). |
| Gives up when the primary file is corrupt, or silently uses a backup | `recovery_candidate` issues point to a readable backup or duplicate in the same family. A `backup_copy` status is citable with an explicit caveat, and recovery is logged. |
| No audit trail | `kb_manifest.csv/json`, `SHA256SUMS.txt`, `kb_segments.jsonl`, `operations_log.jsonl`, `answers_verified.json`, `report.md`, and `result.json` with a reproduce command. |

## 2. Quick start

```bash
K=/skills/weekly-skill/scripts/kbqa.py
python3 $K run --case /input/case.json            # inventory + versions + index + evidence packs + skeleton result.json
python3 $K search "BET surface area B7" -k 6      # bilingual BM25 (glossary expansion, light stemming), version/alias-aware
python3 $K search "XPS" --by-file                 # which files mention X (ranked file list)
python3 $K show F07.p1.2 --context 1              # exact text + locator
python3 $K diff F10 F11                           # what changed between two versions (paragraph + inline)
python3 $K organize --dest /app/output/library_organized   # optional repaired copy (never touches /input)
python3 $K log --op restore --target x.csv --status failed --detail "no backup"
# write /app/work/answers.json (see templates/answers.template.json), then:
python3 $K finalize --answers /app/work/answers.json
```
Global options: `--work DIR` (default `/app/work`, env `KBQA_WORK`) and `--out DIR` (default `/app/output`, env `KBQA_OUT`). Put them **before** the sub-command. Outside the sandbox, `run --root PATH` indexes any folder without a case.json.

### Minimal example (illustrative output, not a formal case result)

Input: `benchmarks/make_fixture.py demo` generates a 9-document synthetic library plus a metadata table and version notes.
```
$ python3 kbqa.py --work w --out o run --case demo/input/case.json
F10 | library/sop/sop_sample_prep_v1.md | md | ok | D08 | v1 | superseded | -
F11 | library/sop/sop_sample_prep_v2.md | md | ok | D08 | v2 | current | -
F09 | library/sop/SOP_final.md          | md | ok | D08 | v2 | duplicate_of:F11 | -
    F10 superseded: F02.2 says: ... status=superseded; F01.2: superseded by F11
### Q1: 当前有效的 XRD 样品前处理 SOP 规定的干燥温度和时间是多少？
  - F11.6 library/sop/sop_sample_prep_v2.md | 样品应在 105 °C 下真空干燥 6 h ...
### Q5: 本课题组的 TEM 制样规程规定用什么支持膜？
  ?? terms absent from all readable text: TEM, 支持膜(support film|grid|carbon film)
$ python3 kbqa.py --work w --out o diff F10 F11
~ F10.6 -> F11.6 : 样品应在 [-80-]{+105+} °C 下真空干燥 [-12-]{+6+} h ...
$ python3 kbqa.py --work w --out o finalize
- Q1: SUPPORTED (verified 2/2)
- Q3: PARTIAL (verified 1/2)  PROBLEMS: claim not backed by a verified quote: ...
```

## 3. Inputs and outputs

**Input.** `/input/case.json` (any shape). kbqa finds:

* library paths: any string value that resolves to an existing path, plus the case directory;
* inline documents: dicts with a long `content|text|body|markdown` field;
* questions: keys such as `questions|queries|qa|searches|问题`, holding strings or dicts with `question|query|text` and `id|qid`;
* `output_contract`: a dict, a list, a JSON-schema `properties`, or prose with `backticked` names.

`task.md` is read by the agent.

**Output** (`/app/output`):

| file | content |
|-|-|
| `result.json` | `case_id`, every output_contract field (auto-filled by name or provided by the agent), `status` (`completed/partial/failed`, never over-claimed), `answers` (claims → verified citations with locators), `sources`, `uncertainty`, `change_records`, `issues`, `run` (stats, contract-fill map, reproduce command, limits) |
| `report.md` | human-readable answers with locators and warnings, plus inventory and issues |
| `kb_manifest.csv/.json` | the six required dimensions per file: type/format, metadata (declared + document properties), directory, duplicates, version family/status/reasons, permission/access and source; also sha256, size, mtime, extraction status |
| `SHA256SUMS.txt` | `sha256sum -c` compatible |
| `kb_segments.jsonl` | every indexed paragraph with its stable ID, which lets anyone re-locate a citation |
| `answers_verified.json`, `operations_log.jsonl`, `evidence_packs.json` | audit trail |
| `library_organized/` (optional) | `Dxx/current|archive|drafts|restricted|_admin|unclassified/` + `INDEX.json`, each copy sha256-verified |

**Locator format.** `F07 library/reports/bet_report.pdf | ver=v1 | status=current | p.1 | para 2 | L4-6 | sha256:3c762130fef3`.
Segment IDs: `F07.p1.2` = file F07, page 1, paragraph 2. `F11.6` = file F11, paragraph 6 (non-paged formats). Table rows use `row n`; JSON uses `json/<pointer>`; long paragraphs are split into `.1`, `.2`.

## 4. Method (key design decisions)

1. **Deterministic pre-processing, LLM judgement only where needed.** Inventory, hashing, extraction, version and duplicate inference, retrieval and quote verification are code. The model reads a compact summary and decides the answers. This fits the 64-request / 900 s budget: a typical case takes about 8–15 requests.
2. **Paragraph segmentation.** Segments follow page/paragraph boundaries; markdown list items and headings get their own segments, and table rows become `header=value` segments. Overlong paragraphs are split at sentence boundaries, so quotes stay short and locators stay precise.
3. **Version inference by weighted votes.** In multi-file lines, each status word is attributed to the nearest file mention in the same clause, preferring the subject (the mention before the word). Evidence strengths:
   * admin-note lines with direction parsing (`A 已被 B 替代`, `X superseded by Y`, `请使用 B`) and explicit metadata `status` columns: strength 3;
   * filename words (`final/draft/old/终稿/草稿`) and explicit in-file `Status:` lines: strength 2;
   * version labels (`v2`, `rev3`, `第2版`), dates and mtime: ordering only.
   Contradictory strong evidence raises a `status_conflict` issue instead of silently picking one. The agent can override with `overrides.json`, and the override is recorded.
4. **Retrieval.** BM25 over CJK uni/bi-grams + Latin tokens with light stemming (dried/drying, calcined/calcination). Question boilerplate (是多少, 什么, which…) is removed. A zh↔en glossary (`resources/glossary.tsv`, chemistry/materials/lab-management terms) expands queries across languages. **Neighbour smoothing** helps when the entity sits in one paragraph and the value in the next. Version-status weights apply (current 1.15 … withdrawn 0.55), and duplicates are collapsed.
5. **Evidence gate.** A claim counts only if the quote is a verbatim substring of the cited segment (`exact` / `exact_with_ellipsis`; `approximate` ≥ 0.9 is shown as such). `finalize` downgrades `SUPPORTED` to `SUPPORTED_WITH_CAVEAT`, `PARTIAL` or `NOT_IN_KB` when citations fail or rely only on superseded, withdrawn or duplicate sources.
6. **Honest failure.** Every skipped, failed or blocked file is an `issue` with a severity, and every operation is logged. `status=partial` whenever anything is incomplete.

## 5. Exceptions handled

Empty directory, empty file, broken symlink, permission denied (`os.access`) **and** a privileged-reader case (mode `000` read as root), encrypted PDF, scanned PDF/no text layer (OCR if `tesseract`+`pdftoppm`, max 12 pages, labelled), corrupt Office zip, legacy `.doc/.xls/.rtf` (via `soffice`/`antiword` if present), wrong extension (content sniffing), unknown encodings (utf-8/gb18030/big5/utf-16 fallback), junk/temp files (`~$x.docx`, `.DS_Store`), declared hash/version mismatches, metadata rows naming missing files, and multiple files claiming "current". A built-in PDF text extractor (FlateDecode, object streams, page tree) is used when no PDF library exists; it marks CID-font glyph garbage as unreadable instead of indexing it.

## 6. Applicability and limits

* **Fits:** project folders from a few to a few hundred files; PDF (text layer), DOCX, PPTX, XLSX, CSV/TSV, MD/TXT, HTML, JSON; Chinese + English.
* **Limited:** scanned documents without OCR tools; figures and images; reasoning across many tables; very large libraries (BM25 is in-memory, about 10⁵ segments is fine).
* **Not for:** external literature search; inferring the content of unreadable files; modifying originals.
* **Self-check:**
  * `python3 kbqa.py run --root <folder>` must list every file;
  * `sha256sum -c SHA256SUMS.txt` (run from the library root) must pass;
  * every `result.json → answers[].claims[].citations[].check` should be `exact`.

## 7. Repository layout

```
SKILL.md                      skill entry (frontmatter name/description + 6-step workflow)
scripts/kbqa.py               engine (stdlib only)
resources/glossary.tsv        zh<->en query expansion (editable)
templates/answers.template.json
benchmarks/make_fixture.py    synthetic 9-document library + gold.json (reusable test set)
benchmarks/score_answers.py   scorer for kbqa-format results
benchmarks/neutral_score.py   system-agnostic scorer (re-verifies every quote against original files)
benchmarks/run_ablation.py    LLM-free retrieval/triage ablation: grep-like baseline vs kbqa
benchmarks/BENCHMARK.md       protocol + results
SUBMISSION.md                 challenge write-up
```

## 8. Dependencies

* Python ≥ 3.8 (tested on 3.10 and 3.14), standard library only.
* Optional, auto-detected:
  * `pdftotext`/`pdfinfo` (poppler) or PyMuPDF/pypdf for better PDF text;
  * `tesseract` + `pdftoppm` for OCR;
  * `soffice` for legacy Office formats.
* No network access is needed.
