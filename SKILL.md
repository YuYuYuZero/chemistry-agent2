---
name: weekly-skill
description: Source-linked, version-aware question answering over a research file library (科研知识库问答). Use when a task gives a folder/case of research documents (PDF, DOCX, MD, CSV, XLSX, notes, metadata, version notes, aliases/duplicates) and asks questions, inventory, version/duplicate/permission handling, or recovery/index operations, and every claim must point to an exact file + version + page/paragraph, with honest "not in the knowledge base" answers and graded uncertainty. Ships kbqa.py (stdlib Python) that inventories, hashes, detects versions/duplicates/aliases/access limits, indexes paragraphs, searches bilingually, verifies quotes and writes result.json.
---

# Versioned, source-linked research KB QA (kbqa)

**Goal.** Every key claim in the answer lands on a **specific file, version and paragraph/page**, with a verbatim quote that a machine has checked. Superseded, withdrawn, draft or duplicate copies are never passed off as current. When the library has no basis, the answer says so (`NOT_IN_KB`) and names what is missing. Another person can replay the run from the logged commands, hashes and locators.

**Budget discipline.** The run allows 64 model requests and 900 s. Follow the 6 steps below in order. Chain several shell commands in one call. Do NOT `cat` large files: use `show` and `search`. A skeleton `result.json` is written in step 1, so a timeout never leaves nothing.

## 0. Paths

```bash
K=/skills/weekly-skill/scripts/kbqa.py; [ -f "$K" ] || K=$(find / -name kbqa.py -path '*scripts*' 2>/dev/null | head -1)
```
* Input: `/input/case.json` and `task.md` (usually `/input/task.md`). The case lists the library (paths, or inline text).
* Work dir: `/app/work` (KB index in `/app/work/kb/`). Final output: `/app/output` (`result.json` + artifacts).
* **Never modify anything under `/input`.** Repairs and reorganisation go to copies under `/app/output`.

## 1. Read the task and build the KB (1 call)

```bash
cat /input/task.md 2>/dev/null | head -c 6000; echo; python3 $K run --case /input/case.json
```
`run` does the following:

1. Walks every path named in case.json plus the case directory, and also picks up documents embedded inline in case.json.
2. Records per file: format, size, sha256, mtime, mode, readability, extraction status (`ok`, `scanned_no_text`, `permission_denied`, `unreadable_encrypted`, `empty_file`, `broken_symlink`, `unsupported_format`, …), page count and document metadata.
3. Splits text into **paragraph segments with stable IDs**: `F03.12` is file F03, paragraph 12; `F07.p2.3` is page 2, paragraph 3; table rows are `row n`.
4. Groups files into families (D01…) by name stem, text similarity, alias/metadata links and admin notes. Within each family it marks `current`, `superseded`, `withdrawn`, `draft`, `duplicate_of:Fxx`, `standalone` or `reference(admin_note|metadata_table)`, and prints the reasons.
5. Joins metadata tables to files. It flags declared hash/version mismatches, files listed but missing, empty folders, junk/temp files and access labels (restricted, confidential, 受限, 内部, …).
6. Runs one bilingual BM25 search per question, using a glossary expansion and neighbour smoothing. It also runs a **coverage check**: question terms found in no readable text, and relevant files that are unreadable or restricted.
7. Writes `kb_manifest.csv/json`, `SHA256SUMS.txt`, `kb_segments.jsonl`, `evidence_packs.json` and a skeleton `result.json`.

Read the printed summary carefully. It contains the **output_contract fields**, the file table, version families with reasons, duplicates, admin hints, issues, and per-question evidence.
If the summary shows *no questions* or *no contract*, read `/input/case.json` (`python3 -m json.tool /input/case.json | head -c 8000`) and the task text. Questions may live there under another key. Pass any library location not found automatically with `--root PATH`.

## 2. Check the version decisions (0–2 calls)

The automatic status is a **proposal**. Confirm it against the admin/version notes and the metadata rows printed under "families" and "version/admin hints". Admin notes and an explicit metadata `status` field outrank filename words, which outrank dates and mtime.
If a decision is wrong, write `/app/work/overrides.json` and re-run `run` with it:
```json
{"status": {"F05": "superseded"}, "family": {"F09": "D02"}, "version": {"F04": "v2"}}
```
```bash
python3 $K run --case /input/case.json --overrides /app/work/overrides.json
```
To see what changed between versions, use `python3 $K diff F10 F11`. It gives a paragraph-level diff with segment IDs.

## 3. Gather evidence per question (batch searches; ≈1 call per 1–3 questions)

```bash
python3 $K show F07.p1.2 F11.6 --context 1      # full text + neighbours + locator
python3 $K search "BET surface area B7" -k 6     # extra queries: use English AND Chinese wording, numbers, IDs
python3 $K search "drying temperature" --current-only
python3 $K show F05                              # all segments of one (small) file
python3 $K search "XPS" --by-file -k 10          # "which documents mention X?" -> ranked file list
```
Rules while reading evidence:
* **Answer from the current version.** If the only evidence is in a superseded, withdrawn or draft file, say so explicitly: status `SUPPORTED_WITH_CAVEAT` or `PARTIAL`, and tell the user what the current version says or that it is silent. Citing old versions is right when the question asks about history or differences; mark such claims `"type": "history"`.
* **Aliases.** Questions may name a document by an alias ("the Smith protocol"). Aliases from case.json and metadata are mapped to files and boost search. case.json itself is indexed as `reference(case_spec)`, minus the questions and contract, so its alias and version notes are citable too.
* **Damaged primary, usable backup.** `recovery_candidate` issues show a readable backup or duplicate. Use it, say so in the answer ("primary X unreadable; value from backup Y, asserted identical by Z"), and log the recovery: `log --op recover --status recovered`. Only call the result `BLOCKED` when no usable copy exists.
* **Duplicates and aliases.** Cite the canonical file. Mention aliases (`also_in_duplicates`) only as extra locators.
* **Conflicts.** When two usable sources disagree (current vs current, report vs meeting draft, metadata vs file content), cite both. Pick the higher-authority source and explain why: an approved report or SOP outranks a draft or meeting note, and a newer version outranks an older one. Use status `CONFLICT` if authority cannot decide.
* **Restricted / unreadable.**
  * Content of a file flagged `ACCESS-RESTRICTED` (by label or metadata) is **not quoted or used** unless the task says the requester has that access. Answer `BLOCKED` and name the file, the restriction and who could release it.
  * Scanned PDFs without a text layer, encrypted files, unsupported formats and permission-denied files are `BLOCKED` for the facts they might hold. Never guess their content from the file name.
* **Not in the KB.** If coverage shows the key terms absent and a few rephrased searches find nothing, answer `NOT_IN_KB`. Write in `missing` what document or field would be needed. A plausible paragraph about a *different* sample, instrument or condition is not evidence.
* Numbers must be copied exactly, with units, and the quote must contain the number.
* **Same-file sweep.** The `run` summary lists `+ same file, check for repeat/mean/correction` lines; read them. Once a value is found, check the rest of that file (`show Fxx` for short files, or `search "<term>" --files Fxx`) for repeats, means, corrections, errata or notes on later pages. Report the value the document itself designates as final, and quote it.

## 4. Requested operations (only if the task asks: repair, reorganise, index, rename, dedupe, restore)

```bash
python3 $K organize --dest /app/output/library_organized   # copies: Dxx/current|archive|drafts|unclassified, skips duplicates, verifies sha256, INDEX.json
python3 $K log --op restore --target "data/x.csv" --status failed --detail "source unreadable: permission_denied"
```
Do custom operations (rename aliases, rebuild a metadata table, fill a catalogue) on copies under `/app/output`. Log **every** operation, skip, failure, conflict and recovery with `kbqa.py log` (status `ok|failed|skipped|conflict|recovered|info`). Never chmod, sudo or bypass permissions. Never fabricate a missing file; record that it is missing.

## 5. Write answers.json and finalize (1–3 calls)

Write `/app/work/answers.json` with one entry per question (template: `templates/answers.template.json`):
```json
{"case_id": "<from case>",
 "answers": [{
   "qid": "Q1", "question": "<verbatim>",
   "status": "SUPPORTED | SUPPORTED_WITH_CAVEAT | PARTIAL | CONFLICT | NOT_IN_KB | BLOCKED",
   "answer": "<direct answer in the question's language; state version used; no uncited facts>",
   "claims": [{"text": "<one atomic claim>", "type": "fact|history|gap",
               "citations": [{"sid": "F11.6", "quote": "<verbatim substring of that segment, short, includes the key number/term>"}]}],
   "missing": "<what is absent / blocked and what would resolve it; empty only if fully SUPPORTED>",
   "confidence": "high|medium|low"}],
 "contract": {"<output_contract field>": "<value you computed, only for fields not auto-filled>"},
 "limits": "<one line on scope limits>"}
```
```bash
python3 $K finalize --answers /app/work/answers.json
```
**Gap evidence.** For `BLOCKED` / `NOT_IN_KB`, you may cite what *proves* the gap, as claims with `"type": "gap"`: the metadata row with the access label (e.g. `F02.10`, quote `access=restricted (PI only)`), the version note, or the file's own restriction banner. Never quote restricted content itself. Unreadable files have no segments, so name them in `answer`/`missing` by path; their issue is already in `result.json → issues`.
`--work/--out` may be given before or after the sub-command.

`finalize` checks every quote against the cited segment, with whitespace/Unicode-normalised exact matching. It auto-corrects a wrong segment ID when the quote exists elsewhere, attaches full locators (file, sha256, version, version status, page, paragraph, lines), warns on superseded/withdrawn/draft/duplicate/restricted/OCR sources, and downgrades over-claimed statuses. It then writes:
* `result.json`: every output_contract field plus `case_id`, `status`, `answers`, `sources`, `uncertainty`, `change_records`, `issues` and `run` (stats, contract fill map, reproduce command, limits).
* `report.md`, `answers_verified.json` and `operations_log.jsonl`.

**Read its console output.** If it reports `citation_failed`, unknown segments, `PROBLEMS`, `REVIEW (same file …)` (a repeat, mean, correction or erratum you did not cite: `show` it and use the value the document designates as final), unanswered questions or `UNFILLED` contract fields, fix answers.json (use `show` to copy the exact text) and run finalize again. Contract fields are auto-filled by name: inventory/files, versions, duplicates/aliases, metadata, permissions/access, hashes, conflicts, skipped/failures, operations/log/changes, uncertainty, citations/evidence, sources, answers, status. If the contract wants a specific structure or a separate file (e.g. `inventory.csv`, `citations.jsonl`), build it from `/app/output/kb_manifest.json` and `answers_verified.json`. Put it under `"contract"` or write the file, then re-finalize.

## 6. Final self-check (same call as the last finalize)

```bash
python3 -c "import json;r=json.load(open('/app/output/result.json',encoding='utf-8'));print(r['case_id'],r['status'],[ (a['qid'],a['status']) for a in r.get('answers',[]) if isinstance(a,dict)])"; ls -la /app/output
```
* `case_id` is present and every contract field is present.
* No answer states a fact without a verified citation.
* Every non-SUPPORTED answer has `missing` filled.
* `finalize` sets `status` itself. It is `partial` whenever a question is unanswered, BLOCKED or PARTIAL, or a citation failed; `run.status_reasons` says why. Do not hand-edit it to "completed". **Never write "completed" for unfinished work.**

## Status levels (uncertainty grading)

| level | use when |
|-|-|
| SUPPORTED | every key claim has a verified quote from a current/standalone, usable source |
| SUPPORTED_WITH_CAVEAT | supported, but a caveat holds: only a draft, an OCR text or an older version backs it, a minor inconsistency exists, or a metadata mismatch was found |
| PARTIAL | some sub-questions are supported and others are missing/blocked (say which) |
| CONFLICT | usable sources disagree and authority/version cannot settle it (cite both sides) |
| NOT_IN_KB | no readable file covers it (state the missing terms/doc type) |
| BLOCKED | the relevant file exists but is unreadable, scanned without text, encrypted, permission-denied or access-restricted |

## Applicability

* **Fits:** a few to a few hundred files; text-bearing PDF/DOCX/PPTX/XLSX/CSV/MD/TXT/HTML/JSON; Chinese and English.
* **Limited:** scans (OCR runs only if `tesseract` and `pdftoppm` exist, max 12 pages, and the result is marked OCR), legacy .doc/.xls (needs `soffice`), images and figures, and answers that need reasoning across tables. For those, report the limits.
* **Not for:** web or literature search outside the given library; inventing values for unreadable files; editing originals.

See `README.md` for design, the locator format, failure handling and the benchmark (`benchmarks/`).
