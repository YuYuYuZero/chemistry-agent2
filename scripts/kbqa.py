#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kbqa.py - versioned, source-linked research knowledge-base QA toolkit.

Stdlib-only (Python >= 3.8). Optional accelerators are used when present:
pdftotext/pdfinfo (poppler), PyMuPDF (fitz), pypdf, tesseract+pdftoppm (OCR),
soffice (legacy Office formats).

Sub-commands (run `kbqa.py <cmd> -h`):
  run       inventory + extract + version/duplicate analysis + evidence packs
            + early skeleton result.json + compact console summary
  search    BM25 search over paragraph segments (version-aware)
  show      print full text of segments (with neighbours)
  diff      paragraph-level diff between two files (e.g. two versions)
  log       append an operation record (op / target / status / detail)
  organize  build a repaired library copy (current/ archive/ duplicates index)
  finalize  verify citations in answers.json and write result.json + report.md

Nothing under the input roots is ever modified.
"""
from __future__ import print_function

import argparse
import csv
import datetime as _dt
import difflib
import hashlib
import io
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import unicodedata
import zipfile
from collections import Counter, defaultdict

VERSION = "2.1.0"
DEFAULT_WORK = "/app/work"
DEFAULT_OUT = "/app/output"
DEFAULT_CASE = "/input/case.json"

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # py3.7+
except Exception:
    pass

# --------------------------------------------------------------------------
# small utils
# --------------------------------------------------------------------------

def now_iso():
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def norm_text(s):
    """Normalisation used for quote matching / near-dup detection."""
    s = unicodedata.normalize("NFKC", s or "")
    s = s.replace("\u00ad", "")
    s = re.sub(r"[\u2018\u2019\u201a\u201b]", "'", s)
    s = re.sub(r"[\u201c\u201d\u201e\u201f]", '"', s)
    s = re.sub(r"[\u2010-\u2015\u2212]", "-", s)
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


def squash(s):
    """Whitespace-free normalised text (robust to PDF line breaks / CJK spacing)."""
    return re.sub(r"\s+", "", norm_text(s))


def read_json(path, default=None):
    try:
        with io.open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, obj):
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d)
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def write_text(path, text):
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d)
    with io.open(path, "w", encoding="utf-8") as f:
        f.write(text)


def decode_bytes(b):
    if b.startswith(b"\xef\xbb\xbf"):
        return b[3:].decode("utf-8", "replace"), "utf-8-sig"
    if b.startswith(b"\xff\xfe") or b.startswith(b"\xfe\xff"):
        return b.decode("utf-16", "replace"), "utf-16"
    for enc in ("utf-8", "gb18030", "big5"):
        try:
            return b.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return b.decode("latin-1", "replace"), "latin-1(fallback)"


def which(cmd):
    return shutil.which(cmd)


def run_cmd(args, timeout=60, binary=False):
    try:
        p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        out = p.stdout if binary else p.stdout.decode("utf-8", "replace")
        return p.returncode, out, p.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return -9, (b"" if binary else ""), "timeout"
    except Exception as e:  # noqa
        return -1, (b"" if binary else ""), str(e)


def short(s, n=220):
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[: n - 1] + "\u2026"


# --------------------------------------------------------------------------
# tokenisation + BM25
# --------------------------------------------------------------------------

_STOP = set("""a an the of to in on for and or is are was were be been by with as at from that this
these those it its which what when where who whom how why do does did not no yes can could should would
will shall may might than then there here into about over under per vs via 的 了 是 在 和 与 及 或 也 就 都 而
""".split())

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[._\-/][a-z0-9]+)*|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")


def tokenize(s):
    s = unicodedata.normalize("NFKC", s or "").lower()
    out = []
    for m in _TOKEN_RE.finditer(s):
        t = m.group()
        if "\u3400" <= t[0] <= "\ufaff":
            chars = [c for c in t if c not in _STOP]
            out.extend(chars)
            out.extend(t[i:i + 2] for i in range(len(t) - 1))
        else:
            if t in _STOP:
                continue
            out.append(t)
            if len(t) >= 5 and t.isalpha():
                st_ = _stem(t)
                if st_ != t:
                    out.append(st_)
            if re.search(r"[._\-/]", t):
                out.extend(p for p in re.split(r"[._\-/]", t) if p and p not in _STOP)
    return out


class BM25(object):
    def __init__(self, docs, k1=1.4, b=0.72):
        self.k1, self.b = k1, b
        self.tf = [Counter(d) for d in docs]
        self.len = [len(d) for d in docs]
        self.avg = (sum(self.len) / float(len(docs))) if docs else 1.0
        df = Counter()
        for c in self.tf:
            df.update(c.keys())
        n = len(docs)
        self.idf = {t: math.log(1 + (n - v + 0.5) / (v + 0.5)) for t, v in df.items()}

    def score(self, q, weights=None):
        qt = Counter(q)
        weights = weights or {}
        res = []
        for i, tf in enumerate(self.tf):
            s = 0.0
            dl = self.len[i] or 1
            for t, qn in qt.items():
                f = tf.get(t)
                if not f:
                    continue
                s += weights.get(t, 1.0) * self.idf.get(t, 0) * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * dl / self.avg))
            res.append(s)
        return res


_GLOSS = None


def glossary():
    global _GLOSS
    if _GLOSS is None:
        _GLOSS = []
        here = os.path.dirname(os.path.abspath(__file__))
        for p in (os.path.join(here, "..", "resources", "glossary.tsv"), os.path.join(here, "glossary.tsv")):
            if os.path.exists(p):
                with io.open(p, "r", encoding="utf-8") as f:
                    for ln in f:
                        if ln.startswith("#") or "\t" not in ln:
                            continue
                        zh, en = ln.rstrip("\n").split("\t", 1)
                        _GLOSS.append((zh.strip(), [e.strip().lower() for e in en.split("|") if e.strip()]))
                break
    return _GLOSS


def expand_query(q):
    """Return extra (cross-lingual) query terms from resources/glossary.tsv."""
    extra = []
    ql = q.lower()
    for zh, ens in glossary():
        if zh and zh in q:
            extra.extend(ens)
        for e in ens:
            if len(e) >= 3 and re.search(r"(?<![a-z])%s(?![a-z])" % re.escape(e), ql):
                extra.append(zh)
                break
    return list(dict.fromkeys(extra))


# --------------------------------------------------------------------------
# extraction: every extractor returns (segments, info)
#   segment = dict(page, para, heading, lines, text, kind)
# --------------------------------------------------------------------------

TEXT_EXT = {".txt", ".md", ".markdown", ".rst", ".tex", ".bib", ".log", ".py", ".r", ".m", ".ini", ".cfg",
            ".toml", ".yaml", ".yml", ".org", ".adoc", ".text", ".nfo", ".srt", ".ris", ".enw", ".sh"}
TABLE_EXT = {".csv", ".tsv"}
HTML_EXT = {".html", ".htm", ".xhtml", ".xml"}
OOXML_EXT = {".docx", ".docm", ".pptx", ".xlsx", ".xlsm", ".odt", ".odp", ".ods"}
LEGACY_OFFICE = {".doc", ".ppt", ".xls", ".rtf", ".wps", ".pages"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp"}
JUNK_NAMES = re.compile(r"^(\.ds_store|thumbs\.db|desktop\.ini|~\$.*|\.~lock\..*#|.*\.tmp|.*\.swp|.*~)$", re.I)

MAX_PARA = 1400
LIST_ITEM = re.compile(r"^\s{0,3}([-*+\u2022\u00b7]\s+|\d{1,3}[\.\)\u3001]\s*|[\(\uff08]\d{1,3}[\)\uff09]\s*)\S")  # characters; longer paragraphs are split into sub-segments


def split_paragraphs(text, base_line=1):
    """Split text into paragraphs separated by blank lines; keep line ranges and markdown headings."""
    lines = text.splitlines()
    paras, buf, start, heading = [], [], None, ""
    md_head = re.compile(r"^\s{0,3}(#{1,6})\s+(.*)$")

    def flush(end_idx):
        if buf:
            t = "\n".join(buf).strip()
            if t:
                paras.append({"text": t, "lines": [start + base_line, end_idx + base_line], "heading": heading})
    for i, ln in enumerate(lines):
        m = md_head.match(ln)
        if m:
            flush(i - 1)
            buf, start = [], None
            heading = m.group(2).strip()
            paras.append({"text": ln.strip(), "lines": [i + base_line, i + base_line], "heading": heading, "is_heading": True})
            continue
        if ln.strip() == "" or ln.strip() == "\f":
            flush(i - 1)
            buf, start = [], None
        elif buf and LIST_ITEM.match(ln):
            flush(i - 1)
            buf, start = [ln], i
        else:
            if start is None:
                start = i
            buf.append(ln)
    flush(len(lines) - 1)
    return paras


def split_long(text):
    if len(text) <= MAX_PARA:
        return [text]
    sents = re.split(r"(?<=[\.\!\?\u3002\uff01\uff1f;\uff1b])\s*", text)
    out, cur = [], ""
    for s in sents:
        if len(cur) + len(s) > MAX_PARA and cur:
            out.append(cur)
            cur = ""
        while len(s) > MAX_PARA:
            out.append(s[:MAX_PARA])
            s = s[MAX_PARA:]
        cur += s
    if cur:
        out.append(cur)
    return out


def pdf_paragraphs(text):
    """Paragraphs for one PDF page of reading-order text.
    Reflowed output (long lines) -> one paragraph per line; wrapped output -> blank lines
    plus breaks after a sentence-final line that is clearly shorter than the column width."""
    lines = text.replace("\f", "").splitlines()
    ne = [l for l in lines if l.strip()]
    if not ne:
        return []
    avg = sum(len(l) for l in ne) / float(len(ne))
    ends = sum(1 for l in ne if re.search(r"[\.\!\?\u3002\uff01\uff1f]\s*$", l) or len(l.strip()) < 40)
    paras = []
    if avg >= 90 or (len(ne) >= 2 and ends / float(len(ne)) >= 0.6):
        for i, l in enumerate(lines):
            if l.strip():
                paras.append({"text": l.strip(), "lines": [i + 1, i + 1], "heading": ""})
        return paras
    width = max(len(l.rstrip()) for l in ne)
    buf, start = [], None
    for i, l in enumerate(lines):
        if not l.strip():
            if buf:
                paras.append({"text": "\n".join(buf), "lines": [start + 1, i], "heading": ""})
            buf, start = [], None
            continue
        if start is None:
            start = i
        buf.append(l.rstrip())
        if re.search(r"[\.\!\?\u3002\uff01\uff1f:\uff1a]\s*$", l) and len(l.rstrip()) < 0.75 * width:
            paras.append({"text": "\n".join(buf), "lines": [start + 1, i + 1], "heading": ""})
            buf, start = [], None
    if buf:
        paras.append({"text": "\n".join(buf), "lines": [start + 1, len(lines)], "heading": ""})
    return paras


def segs_from_paras(paras, page=None, kind="text"):
    segs = []
    n = 0
    for p in paras:
        if p.get("is_heading"):
            n += 1
            segs.append({"page": page, "para": n, "sub": None, "heading": p["heading"], "lines": p["lines"],
                         "text": p["text"], "kind": "heading"})
            continue
        n += 1
        parts = split_long(p["text"])
        for j, part in enumerate(parts):
            segs.append({"page": page, "para": n, "sub": (j + 1) if len(parts) > 1 else None,
                         "heading": p.get("heading", ""), "lines": p["lines"], "text": part, "kind": kind})
    return segs


def extract_plain(path):
    with open(path, "rb") as f:
        b = f.read()
    if b"\x00" in b[:4096] and not (b.startswith(b"\xff\xfe") or b.startswith(b"\xfe\xff")):
        return [], {"status": "binary_unsupported", "note": "NUL bytes in a text-extension file"}
    text, enc = decode_bytes(b)
    if not text.strip():
        return [], {"status": "empty", "encoding": enc}
    return segs_from_paras(split_paragraphs(text)), {"status": "ok", "encoding": enc, "chars": len(text)}


def extract_table(path):
    with open(path, "rb") as f:
        text, enc = decode_bytes(f.read())
    if not text.strip():
        return [], {"status": "empty"}
    delim = "\t" if path.lower().endswith(".tsv") else None
    if delim is None:
        try:
            delim = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|").delimiter
        except Exception:
            delim = ","
    rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    segs = []
    header = rows[0] if rows else []
    for i, r in enumerate(rows):
        if not any(c.strip() for c in r):
            continue
        if i == 0:
            t = " | ".join(r)
        else:
            t = " ; ".join("%s=%s" % (header[k] if k < len(header) else "col%d" % (k + 1), v) for k, v in enumerate(r))
        segs.append({"page": None, "para": i + 1, "sub": None, "heading": "row", "lines": [i + 1, i + 1],
                     "text": t, "kind": "table_row"})
    return segs, {"status": "ok", "encoding": enc, "rows": len(rows), "table": {"header": header, "rows": rows[1:]}}


def extract_json_file(path):
    with open(path, "rb") as f:
        text, enc = decode_bytes(f.read())
    try:
        obj = json.loads(text)
    except Exception as e:
        segs, info = segs_from_paras(split_paragraphs(text)), {"status": "ok_unparsed_json", "error": str(e)[:200]}
        return segs, info
    segs = []
    n = [0]

    def walk(o, ptr):
        if isinstance(o, dict):
            scal = {k: v for k, v in o.items() if not isinstance(v, (dict, list))}
            if scal:
                n[0] += 1
                segs.append({"page": None, "para": n[0], "sub": None, "heading": ptr or "/", "lines": None,
                             "text": "; ".join("%s: %s" % (k, v) for k, v in scal.items()), "kind": "json",
                             "pointer": ptr or "/"})
            for k, v in o.items():
                if isinstance(v, (dict, list)):
                    walk(v, "%s/%s" % (ptr, k))
        elif isinstance(o, list):
            for i, v in enumerate(o):
                if isinstance(v, (dict, list)):
                    walk(v, "%s/%d" % (ptr, i))
                else:
                    n[0] += 1
                    segs.append({"page": None, "para": n[0], "sub": None, "heading": ptr, "lines": None,
                                 "text": str(v), "kind": "json", "pointer": "%s/%d" % (ptr, i)})
    walk(obj, "")
    info = {"status": "ok", "encoding": enc}
    tables = []

    def collect(o, ptr):
        if isinstance(o, list) and o and all(isinstance(x, dict) for x in o):
            hdr = []
            for x in o:
                for k in x:
                    if k not in hdr:
                        hdr.append(k)
            tables.append({"pointer": ptr, "header": hdr, "rows": [[json.dumps(x.get(k), ensure_ascii=False) if isinstance(x.get(k), (dict, list)) else str(x.get(k, "")) for k in hdr] for x in o]})
        if isinstance(o, dict):
            for k, v in o.items():
                collect(v, "%s/%s" % (ptr, k))
            # dict-of-scalars mapping (e.g. {"alias.pdf": "canonical.pdf"}) -> 2-column table
            if o and len(o) >= 2 and all(isinstance(v, str) and len(v) < 300 for v in o.values()) and ptr:
                tables.append({"pointer": ptr, "header": ["key(%s)" % ptr.split("/")[-1], "value"], "rows": [[k, v] for k, v in o.items()]})
        elif isinstance(o, list):
            for i, v in enumerate(o):
                if isinstance(v, (dict, list)):
                    collect(v, "%s/%d" % (ptr, i))
    collect(obj, "")
    if tables:
        info["tables_all"] = tables
    if isinstance(obj, list) and obj and all(isinstance(x, dict) for x in obj):
        hdr = []
        for x in obj:
            for k in x:
                if k not in hdr:
                    hdr.append(k)
        info["table"] = {"header": hdr, "rows": [[str(x.get(k, "")) for k in hdr] for x in obj]}
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
                hdr = []
                for x in v:
                    for kk in x:
                        if kk not in hdr:
                            hdr.append(kk)
                info["table"] = {"header": hdr, "rows": [[str(x.get(kk, "")) for kk in hdr] for x in v]}
                break
    return segs, info


def html_to_text(s):
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)</(p|div|h[1-6]|li|tr|section|article|table|blockquote)>", "\n\n", s)
    s = re.sub(r"(?i)<h([1-6])[^>]*>", lambda m: "\n\n" + "#" * int(m.group(1)) + " ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    try:
        import html as _h
        s = _h.unescape(s)
    except Exception:
        pass
    s = re.sub(r"[ \t]+", " ", s)
    return s


def extract_html(path):
    with open(path, "rb") as f:
        text, enc = decode_bytes(f.read())
    t = html_to_text(text)
    if not t.strip():
        return [], {"status": "empty"}
    return segs_from_paras(split_paragraphs(t)), {"status": "ok", "encoding": enc}


def _xml_text(x):
    x = re.sub(r"<w:tab[^>]*/>", "\t", x)
    x = re.sub(r"<w:br[^>]*/>", "\n", x)
    t = "".join(re.findall(r"<(?:w|a|t):t(?:\s[^>]*)?>([^<]*)</(?:w|a|t):t>", x))
    try:
        import html as _h
        t = _h.unescape(t)
    except Exception:
        pass
    return t


def ooxml_core(z):
    meta = {}
    for name in ("docProps/core.xml", "meta.xml"):
        if name in z.namelist():
            x = z.read(name).decode("utf-8", "replace")
            for tag in ("dc:title", "dc:creator", "cp:lastModifiedBy", "cp:revision", "dcterms:created",
                        "dcterms:modified", "cp:version", "dc:description", "cp:keywords", "dc:subject",
                        "meta:creation-date", "dc:date", "meta:editing-cycles"):
                m = re.search(r"<%s[^>]*>([^<]*)</%s>" % (tag, tag), x)
                if m and m.group(1).strip():
                    meta[tag.split(":")[1]] = m.group(1).strip()
    return meta


def extract_ooxml(path):
    ext = os.path.splitext(path)[1].lower()
    try:
        z = zipfile.ZipFile(path)
    except Exception as e:
        return [], {"status": "unreadable_corrupt", "error": str(e)[:200]}
    meta = ooxml_core(z)
    names = z.namelist()
    segs = []
    if ext in (".docx", ".docm"):
        x = z.read("word/document.xml").decode("utf-8", "replace")
        body = re.search(r"<w:body>(.*)</w:body>", x, re.S)
        x = body.group(1) if body else x
        n, heading = 0, ""
        # tables -> rows; paragraphs otherwise
        tokens = re.findall(r"<w:tbl>.*?</w:tbl>|<w:p[ >].*?</w:p>|<w:p/>", x, re.S)
        for tk in tokens:
            if tk.startswith("<w:tbl>"):
                for row in re.findall(r"<w:tr[ >].*?</w:tr>", tk, re.S):
                    cells = [_xml_text(c).strip() for c in re.findall(r"<w:tc>.*?</w:tc>", row, re.S)]
                    if any(cells):
                        n += 1
                        segs.append({"page": None, "para": n, "sub": None, "heading": heading, "lines": None,
                                     "text": " | ".join(cells), "kind": "table_row"})
                continue
            t = _xml_text(tk).strip()
            if not t:
                continue
            n += 1
            style = re.search(r'<w:pStyle w:val="([^"]+)"', tk)
            is_head = bool(style and re.search(r"(?i)heading|title|\u6807\u9898", style.group(1)))
            if is_head:
                heading = t
            for j, part in enumerate(split_long(t)):
                segs.append({"page": None, "para": n, "sub": (j + 1) if len(t) > MAX_PARA else None,
                             "heading": heading, "lines": None, "text": part,
                             "kind": "heading" if is_head else "text"})
        # comments / tracked changes signal
        info_extra = {}
        if "word/comments.xml" in names:
            info_extra["has_comments"] = True
        if "<w:del " in x or "<w:ins " in x:
            info_extra["has_tracked_changes"] = True
    elif ext == ".pptx":
        slides = sorted([n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)],
                        key=lambda s: int(re.findall(r"\d+", s)[0]))
        info_extra = {"slides": len(slides)}
        for si, s in enumerate(slides, 1):
            x = z.read(s).decode("utf-8", "replace")
            for pi, p in enumerate(re.findall(r"<a:p>.*?</a:p>", x, re.S), 1):
                t = _xml_text(p).strip()
                if t:
                    segs.append({"page": si, "para": pi, "sub": None, "heading": "slide %d" % si, "lines": None,
                                 "text": t, "kind": "slide"})
    elif ext in (".xlsx", ".xlsm"):
        shared = []
        if "xl/sharedStrings.xml" in names:
            sx = z.read("xl/sharedStrings.xml").decode("utf-8", "replace")
            shared = [_xml_text(si) for si in re.findall(r"<si>.*?</si>", sx, re.S)]
        sheets = sorted([n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n)])
        info_extra = {"sheets": len(sheets)}
        rows_all = []
        for si, s in enumerate(sheets, 1):
            x = z.read(s).decode("utf-8", "replace")
            for row in re.findall(r"<row[^>]*>.*?</row>", x, re.S):
                rn = re.search(r'r="(\d+)"', row)
                vals = []
                for c in re.findall(r"<c [^>]*?(?:/>|>.*?</c>)", row, re.S):
                    v = re.search(r"<v>([^<]*)</v>", c)
                    isv = re.search(r"<is>(.*?)</is>", c, re.S)
                    if 't="s"' in c and v:
                        try:
                            vals.append(shared[int(v.group(1))])
                        except Exception:
                            vals.append(v.group(1))
                    elif isv:
                        vals.append(_xml_text(isv.group(1)))
                    elif v:
                        vals.append(v.group(1))
                    else:
                        vals.append("")
                if any(vv.strip() for vv in vals):
                    rows_all.append(vals)
                    segs.append({"page": si, "para": int(rn.group(1)) if rn else len(segs) + 1, "sub": None,
                                 "heading": "sheet %d" % si, "lines": None, "text": " | ".join(vals),
                                 "kind": "table_row"})
        if rows_all:
            info_extra["table"] = {"header": rows_all[0], "rows": rows_all[1:]}
    else:  # odt/odp/ods
        info_extra = {}
        if "content.xml" in names:
            x = z.read("content.xml").decode("utf-8", "replace")
            n = 0
            for p in re.findall(r"<text:(?:p|h)[^>]*>.*?</text:(?:p|h)>", x, re.S):
                t = re.sub(r"<[^>]+>", "", p).strip()
                if t:
                    n += 1
                    segs.append({"page": None, "para": n, "sub": None, "heading": "", "lines": None,
                                 "text": t, "kind": "text"})
    info = {"status": "ok" if segs else "no_text", "doc_meta": meta}
    info.update(info_extra)
    return segs, info


_TESS_LANGS = None


def tess_langs():
    global _TESS_LANGS
    if _TESS_LANGS is None:
        rc, out, err = run_cmd(["tesseract", "--list-langs"], timeout=20)
        langs = set(l.strip() for l in (out + "\n" + err).splitlines() if l.strip() and " " not in l.strip())
        want = [l for l in ("chi_sim", "eng") if l in langs]
        _TESS_LANGS = "+".join(want) if want else "eng"
    return _TESS_LANGS


def ocr_image(img_path, timeout=90):
    if not which("tesseract"):
        return None, "tesseract_not_available"
    rc, out, err = run_cmd(["tesseract", img_path, "-", "-l", tess_langs()], timeout=timeout)
    if rc != 0:
        return None, "ocr_failed: " + err[:160]
    return out, None


class Budget(object):
    def __init__(self, ocr_pages=12, seconds=240):
        self.ocr_pages = ocr_pages
        self.deadline = time.time() + seconds

    def ok(self):
        return time.time() < self.deadline


def extract_pdf(path, workdir, budget):
    info = {"status": "ok", "backend": None}
    pages = None
    meta = {}
    if which("pdfinfo"):
        rc, out, err = run_cmd(["pdfinfo", path], timeout=30)
        for ln in out.splitlines():
            if ":" in ln:
                k, v = ln.split(":", 1)
                meta[k.strip()] = v.strip()
        if "Incorrect password" in err or "encrypted" in err.lower():
            info["encrypted"] = True
    if which("pdftotext"):
        rc, out, err = run_cmd(["pdftotext", "-enc", "UTF-8", path, "-"], timeout=120)  # reading order (multi-column safe)
        if rc == 0:
            pages = out.split("\f")
            if pages and not pages[-1].strip():
                pages = pages[:-1]
            info["backend"] = "pdftotext"
        else:
            info["pdftotext_error"] = err[:200]
    if pages is None:
        try:
            import fitz  # type: ignore
            doc = fitz.open(path)
            if doc.needs_pass:
                info["encrypted"] = True
                return [], dict(info, status="unreadable_encrypted")
            pages = [p.get_text() for p in doc]
            meta.update({k: v for k, v in (doc.metadata or {}).items() if v})
            info["backend"] = "pymupdf"
        except ImportError:
            pass
        except Exception as e:
            info["pymupdf_error"] = str(e)[:200]
    if pages is None:
        for modname in ("pypdf", "PyPDF2"):
            try:
                mod = __import__(modname)
                r = mod.PdfReader(path)
                if getattr(r, "is_encrypted", False):
                    try:
                        r.decrypt("")
                    except Exception:
                        return [], dict(info, status="unreadable_encrypted")
                pages = [(p.extract_text() or "") for p in r.pages]
                info["backend"] = modname
                break
            except ImportError:
                continue
            except Exception as e:
                info[modname + "_error"] = str(e)[:200]
    if pages is None:
        try:
            pages, enc = basic_pdf_pages(path)
            if enc:
                info["encrypted"] = True
                pages = None
            elif pages is not None:
                info["backend"] = "builtin-basic (no ToUnicode; verify non-ASCII text)"
        except Exception as e:
            info["builtin_error"] = str(e)[:200]
            pages = None
    if pages is None:
        st = "unreadable_encrypted" if info.get("encrypted") else "no_pdf_backend_or_corrupt"
        return [], dict(info, status=st, doc_meta=meta)
    segs, ocr_pages, empty_pages = [], [], []
    for i, ptxt in enumerate(pages, 1):
        if len(re.sub(r"\s", "", ptxt)) < 15:
            empty_pages.append(i)
            txt = None
            if which("pdftoppm") and which("tesseract") and budget.ocr_pages > 0 and budget.ok():
                budget.ocr_pages -= 1
                prefix = os.path.join(workdir, "ocr_%s_p%d" % (hashlib.md5(path.encode("utf-8")).hexdigest()[:8], i))
                rc, _, _ = run_cmd(["pdftoppm", "-r", "200", "-f", str(i), "-l", str(i), "-png", "-singlefile",
                                    path, prefix], timeout=60)
                if rc == 0 and os.path.exists(prefix + ".png"):
                    txt, why = ocr_image(prefix + ".png")
            if txt and txt.strip():
                ocr_pages.append(i)
                for s in segs_from_paras(split_paragraphs(txt), page=i, kind="ocr"):
                    segs.append(s)
            continue
        for s in segs_from_paras(pdf_paragraphs(ptxt), page=i):
            segs.append(s)
    info.update({"pages": len(pages), "empty_text_pages": empty_pages, "ocr_pages": ocr_pages, "doc_meta": meta})
    if not segs:
        info["status"] = "scanned_no_text" if empty_pages else "no_text"
    elif empty_pages and len(ocr_pages) < len(empty_pages):
        info["status"] = "partial_text"
    return segs, info


def _pdf_unescape(b):
    out, i = bytearray(), 0
    esc = {b"n"[0]: 10, b"r"[0]: 13, b"t"[0]: 9, b"b"[0]: 8, b"f"[0]: 12}
    while i < len(b):
        c = b[i]
        if c == 92 and i + 1 < len(b):  # backslash
            n = b[i + 1]
            if n in esc:
                out.append(esc[n]); i += 2; continue
            if 48 <= n <= 55:
                j = i + 1
                while j < len(b) and j < i + 4 and 48 <= b[j] <= 55:
                    j += 1
                out.append(int(b[i + 1:j], 8) & 255); i = j; continue
            if n in (10, 13):
                i += 2; continue
            out.append(n); i += 2; continue
        out.append(c); i += 1
    return bytes(out)


def _pdf_content_text(data):
    """Very small text-operator interpreter: Tj, TJ, ', ", T*, Td/TD/Tm line breaks."""
    out = []
    tok = re.compile(rb"\((?:\\.|[^\\)])*\)|<[0-9A-Fa-f\s]*>|\[|\]|/[^\s/\[\]()<>]+|[-+]?\d*\.?\d+|[A-Za-z'\"*]+", re.S)
    arr, operands = None, []
    for m in tok.finditer(data):
        t = m.group(0)
        if t == b"[":
            arr = []
            continue
        if t == b"]":
            operands.append(arr or [])
            arr = None
            continue
        if t.startswith(b"(") or (t.startswith(b"<") and not t.startswith(b"<<")):
            if t.startswith(b"("):
                val = _pdf_unescape(t[1:-1])
            else:
                hx = re.sub(rb"\s", b"", t[1:-1])
                try:
                    val = bytes.fromhex(hx.decode() + ("0" if len(hx) % 2 else ""))
                except Exception:
                    val = b""
            (arr if arr is not None else operands).append(val)
            continue
        if arr is not None:
            if re.match(rb"[-+]?\d*\.?\d+$", t) and float(t) < -200:
                arr.append(b" ")
            continue
        if re.match(rb"[A-Za-z'\"*]+$", t):
            op = t
            if op in (b"Tj", b"'", b'"'):
                if op != b"Tj":
                    out.append("\n")
                for o in operands:
                    if isinstance(o, bytes):
                        out.append(o.decode("latin-1"))
            elif op == b"TJ":
                for o in operands:
                    if isinstance(o, list):
                        out.append("".join(x.decode("latin-1") for x in o if isinstance(x, bytes)))
            elif op in (b"T*", b"Td", b"TD", b"Tm"):
                out.append("\n")
            elif op == b"ET":
                out.append("\n")
            operands = []
        else:
            operands.append(t)
    return "".join(out)


def basic_pdf_pages(path):
    """Last-resort stdlib PDF text extraction (FlateDecode, object streams, page tree).
    Returns (pages:list[str] | None, encrypted:bool)."""
    import zlib
    with open(path, "rb") as f:
        raw = f.read()
    if b"/Encrypt" in raw[-4096:] or re.search(rb"/Encrypt\s+\d+\s+\d+\s+R", raw):
        return None, True
    objs = {}
    for m in re.finditer(rb"(\d+)\s+(\d+)\s+obj\b(.*?)endobj", raw, re.S):
        objs[int(m.group(1))] = m.group(3)

    def stream_of(body):
        m = re.search(rb"stream\r?\n(.*?)\r?\n?endstream", body, re.S)
        if not m:
            return None
        data = m.group(1)
        if b"/FlateDecode" in body[:m.start()]:
            try:
                data = zlib.decompress(data)
            except Exception:
                try:
                    data = zlib.decompressobj().decompress(data)
                except Exception:
                    return b""
        return data
    for num, body in list(objs.items()):
        if b"/ObjStm" in body[:300]:
            data = stream_of(body)
            if not data:
                continue
            n = re.search(rb"/N\s+(\d+)", body)
            first = re.search(rb"/First\s+(\d+)", body)
            if not n or not first:
                continue
            hdr = data[:int(first.group(1))].split()
            pairs = [(int(hdr[i]), int(hdr[i + 1])) for i in range(0, min(len(hdr), 2 * int(n.group(1))) - 1, 2)]
            for k, (onum, off) in enumerate(pairs):
                st = int(first.group(1)) + off
                en = int(first.group(1)) + pairs[k + 1][1] if k + 1 < len(pairs) else len(data)
                objs.setdefault(onum, data[st:en])

    def refs(b):
        return [int(x) for x in re.findall(rb"(\d+)\s+\d+\s+R", b)]
    order = []
    root_pages = None
    for num, body in objs.items():
        if re.search(rb"/Type\s*/Pages\b", body) and not re.search(rb"/Parent\s", body):
            root_pages = num
            break

    def walk(num, depth=0):
        if depth > 50 or num not in objs:
            return
        body = objs[num]
        if re.search(rb"/Type\s*/Pages\b", body):
            km = re.search(rb"/Kids\s*\[(.*?)\]", body, re.S)
            for k in refs(km.group(1)) if km else []:
                walk(k, depth + 1)
        elif re.search(rb"/Type\s*/Page\b", body):
            order.append(num)
    if root_pages is not None:
        walk(root_pages)
    if not order:
        order = [n for n, b in sorted(objs.items()) if re.search(rb"/Type\s*/Page\b", b)]
    if not order:
        return None, False
    pages = []
    for pn in order:
        body = objs[pn]
        cm = re.search(rb"/Contents\s*(\[(.*?)\]|(\d+)\s+\d+\s+R)", body, re.S)
        ids = refs(cm.group(1)) if cm else []
        txt = []
        for cid in ids:
            b = objs.get(cid)
            if b is None:
                continue
            if b"stream" not in b and refs(b):  # indirect array
                for c2 in refs(b):
                    d = stream_of(objs.get(c2, b""))
                    if d:
                        txt.append(_pdf_content_text(d))
                continue
            d = stream_of(b)
            if d:
                txt.append(_pdf_content_text(d))
        t = "".join(txt)
        # crude paragraphing: blank line where the interpreter emitted consecutive breaks
        t = re.sub(r"[ \t]+", " ", t)
        keep = []
        for ln in t.split("\n"):
            bad = sum(1 for ch in ln if (not ch.isprintable()) or ("\x80" <= ch <= "\xff"))
            if ln.strip() and bad / float(len(ln)) > 0.2:
                keep.append("[unreadable glyphs: CID font without ToUnicode - use pdftotext/OCR]")
            else:
                keep.append(ln)
        t = "\n".join(keep)
        pages.append(t)
    return pages, False


def extract_image(path, budget):
    if which("tesseract") and budget.ocr_pages > 0 and budget.ok():
        budget.ocr_pages -= 1
        txt, why = ocr_image(path)
        if txt and txt.strip():
            return segs_from_paras(split_paragraphs(txt), page=1, kind="ocr"), {"status": "ok_ocr"}
        return [], {"status": "image_no_text", "note": why or "OCR returned no text"}
    return [], {"status": "image_no_text", "note": "no OCR available / budget exhausted"}


def extract_legacy(path, workdir):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".rtf":
        with open(path, "rb") as f:
            raw, _ = decode_bytes(f.read())
        t = re.sub(r"\\par[d]?", "\n\n", raw)
        t = re.sub(r"\\'([0-9a-f]{2})", lambda m: chr(int(m.group(1), 16)), t)
        t = re.sub(r"\\[a-z]+-?\d* ?|[{}]", "", t)
        if t.strip():
            return segs_from_paras(split_paragraphs(t)), {"status": "ok", "backend": "rtf-strip"}
    soffice = which("soffice") or which("libreoffice")
    if soffice:
        outdir = os.path.join(workdir, "soffice")
        if not os.path.isdir(outdir):
            os.makedirs(outdir)
        target = "txt:Text" if ext in (".doc", ".rtf", ".wps") else ("csv" if ext == ".xls" else "pdf")
        rc, out, err = run_cmd([soffice, "--headless", "--convert-to", target, "--outdir", outdir, path], timeout=120)
        base = os.path.join(outdir, os.path.splitext(os.path.basename(path))[0])
        for cand, fn in ((base + ".txt", extract_plain), (base + ".csv", extract_table)):
            if os.path.exists(cand):
                segs, info = fn(cand)
                info["backend"] = "soffice"
                return segs, info
        if os.path.exists(base + ".pdf"):
            segs, info = extract_pdf(base + ".pdf", workdir, Budget(0, 60))
            info["backend"] = "soffice->pdf"
            return segs, info
    for tool in ("antiword", "catdoc"):
        if which(tool) and ext == ".doc":
            rc, out, err = run_cmd([tool, path], timeout=60)
            if rc == 0 and out.strip():
                return segs_from_paras(split_paragraphs(out)), {"status": "ok", "backend": tool}
    return [], {"status": "unsupported_format", "note": "legacy format and no converter (soffice/antiword) available"}


def sniff_kind(path, ext):
    try:
        with open(path, "rb") as f:
            head = f.read(8)
    except Exception:
        return ext
    if head.startswith(b"%PDF"):
        return ".pdf"
    if head.startswith(b"PK\x03\x04") and ext not in OOXML_EXT:
        try:
            names = zipfile.ZipFile(path).namelist()
            if "word/document.xml" in names:
                return ".docx"
            if any(n.startswith("ppt/") for n in names):
                return ".pptx"
            if any(n.startswith("xl/") for n in names):
                return ".xlsx"
            return ".zip"
        except Exception:
            return ext
    if head.startswith(b"\x89PNG") or head[:3] == b"\xff\xd8\xff":
        return ".png"
    if head.startswith(b"\xd0\xcf\x11\xe0") and ext not in LEGACY_OFFICE:
        return ".doc"
    return ext


def extract_any(path, workdir, budget):
    ext = os.path.splitext(path)[1].lower()
    kind = sniff_kind(path, ext)
    note = None
    if kind != ext and ext:
        note = "content sniffed as %s but extension is %s" % (kind, ext)
    try:
        if kind == ".pdf":
            segs, info = extract_pdf(path, workdir, budget)
        elif kind in OOXML_EXT:
            segs, info = extract_ooxml(path)
        elif kind in TABLE_EXT:
            segs, info = extract_table(path)
        elif kind == ".json" or kind == ".jsonl":
            segs, info = extract_json_file(path) if kind == ".json" else extract_plain(path)
        elif kind in HTML_EXT:
            segs, info = extract_html(path)
        elif kind in IMAGE_EXT:
            segs, info = extract_image(path, budget)
        elif kind in LEGACY_OFFICE:
            segs, info = extract_legacy(path, workdir)
        elif kind == ".zip":
            segs, info = [], {"status": "archive_not_expanded", "note": "zip archive; list members with unzip -l"}
        else:
            segs, info = extract_plain(path)
            if info.get("status") == "binary_unsupported" or not ext:
                pass
    except PermissionError as e:
        return [], {"status": "permission_denied", "error": str(e)[:200]}
    except Exception as e:  # never crash the inventory on one bad file
        return [], {"status": "extract_error", "error": "%s: %s" % (type(e).__name__, str(e)[:200])}
    info["format"] = kind.lstrip(".") or "unknown"
    if note:
        info["format_note"] = note
    return segs, info


# --------------------------------------------------------------------------
# discovery
# --------------------------------------------------------------------------

def iter_strings(o, ptr=""):
    if isinstance(o, dict):
        for k, v in o.items():
            for x in iter_strings(v, "%s/%s" % (ptr, k)):
                yield x
    elif isinstance(o, list):
        for i, v in enumerate(o):
            for x in iter_strings(v, "%s/%d" % (ptr, i)):
                yield x
    elif isinstance(o, str):
        yield ptr, o


def find_key(o, pred, ptr=""):
    """yield (pointer, key, value) for dict keys matching pred (recursive)."""
    if isinstance(o, dict):
        for k, v in o.items():
            if pred(k):
                yield "%s/%s" % (ptr, k), k, v
            for x in find_key(v, pred, "%s/%s" % (ptr, k)):
                yield x
    elif isinstance(o, list):
        for i, v in enumerate(o):
            for x in find_key(v, pred, "%s/%d" % (ptr, i)):
                yield x


def discover_roots(case, case_path, extra):
    roots = []
    case_dir = os.path.dirname(os.path.abspath(case_path)) if case_path else None
    bases = [b for b in [case_dir, "/input", os.getcwd()] if b]
    for ptr, s in iter_strings(case or {}):
        if len(s) > 400 or "\n" in s:
            continue
        cands = [s] if os.path.isabs(s) else [os.path.join(b, s) for b in bases]
        for c in cands:
            if os.path.exists(c):
                roots.append(os.path.abspath(c))
                break
    for e in extra or []:
        if os.path.exists(e):
            roots.append(os.path.abspath(e))
    if case_dir and os.path.isdir(case_dir):
        roots.append(case_dir)
    # de-nest
    roots = sorted(set(roots), key=len)
    final = []
    for r in roots:
        if not any(r == f or r.startswith(f.rstrip(os.sep) + os.sep) for f in final if os.path.isdir(f)):
            final.append(r)
    return final


def inline_docs(case):
    """Documents embedded directly in case.json (dicts with long text fields)."""
    docs = []
    textkeys = ("content", "text", "body", "markdown", "full_text", "fulltext", "raw")
    idkeys = ("path", "file", "filename", "name", "id", "doc_id", "title")

    def walk(o, ptr):
        if isinstance(o, dict):
            tk = [k for k in o if k.lower() in textkeys and isinstance(o[k], str) and len(o[k]) >= 120]
            if tk:
                label = None
                for k in idkeys:
                    for kk in o:
                        if kk.lower() == k and isinstance(o[kk], (str, int)):
                            label = str(o[kk])
                            break
                    if label:
                        break
                docs.append({"pointer": ptr, "label": label or ptr, "text": o[tk[0]], "fields": {
                    k: v for k, v in o.items() if k not in tk and not isinstance(v, (dict, list))}})
            for k, v in o.items():
                walk(v, "%s/%s" % (ptr, k))
        elif isinstance(o, list):
            for i, v in enumerate(o):
                walk(v, "%s/%d" % (ptr, i))
    walk(case or {}, "")
    return docs


def find_questions(case):
    qs = []
    keypat = re.compile(r"(?i)^(questions?|queries|query|qa|qas|searches|search_requests|tasks?|asks?|items|\u95ee\u9898|\u63d0\u95ee|\u68c0\u7d22)$")
    seen = set()
    for ptr, k, v in find_key(case or {}, lambda k: bool(keypat.match(str(k)))):
        items = v if isinstance(v, list) else [v]
        for i, it in enumerate(items):
            if isinstance(it, str):
                q, qid, extra = it, None, {}
            elif isinstance(it, dict):
                q = None
                for kk in ("question", "query", "q", "text", "prompt", "ask", "search", "\u95ee\u9898"):
                    for real in it:
                        if real.lower() == kk and isinstance(it[real], str):
                            q = it[real]
                            break
                    if q:
                        break
                qid = None
                for kk in ("id", "qid", "question_id", "query_id", "key"):
                    for real in it:
                        if real.lower() == kk:
                            qid = str(it[real])
                            break
                    if qid:
                        break
                extra = {kk: vv for kk, vv in it.items() if kk not in ("question", "query", "q", "text")}
            else:
                continue
            if not q or len(q) < 4:
                continue
            key = norm_text(q)
            if key in seen:
                continue
            seen.add(key)
            qs.append({"qid": qid or "Q%d" % (len(qs) + 1), "question": q, "pointer": "%s/%d" % (ptr, i), "extra": extra})
    return qs


def find_contract(case):
    for ptr, k, v in find_key(case or {}, lambda k: str(k).lower() in ("output_contract", "outputcontract", "output_schema", "required_outputs", "deliverables")):
        return ptr, v
    return None, None


def contract_fields(contract):
    """Return list of (field_name, description) from many possible contract shapes."""
    out = []
    if contract is None:
        return out
    if isinstance(contract, dict):
        if "properties" in contract and isinstance(contract["properties"], dict):
            for k, v in contract["properties"].items():
                out.append((k, v.get("description", "") if isinstance(v, dict) else str(v)))
            return out
        for key in ("fields", "required_fields", "required", "keys"):
            if key in contract and isinstance(contract[key], list):
                sub = contract_fields(contract[key])
                if sub:
                    for k, v in contract.items():
                        if k not in (key,) and isinstance(v, (str,)) and k not in [s[0] for s in sub]:
                            pass
                    return sub
        for k, v in contract.items():
            out.append((k, v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)[:300]))
        return out
    if isinstance(contract, list):
        for it in contract:
            if isinstance(it, str):
                out.append((it, ""))
            elif isinstance(it, dict):
                name = it.get("name") or it.get("field") or it.get("key") or it.get("id")
                if name:
                    out.append((str(name), it.get("description") or it.get("desc") or json.dumps(it, ensure_ascii=False)[:300]))
        return out
    if isinstance(contract, str):
        names = re.findall(r"`([A-Za-z_][\w\.]*)`", contract) or re.findall(r"\b([a-z][a-z0-9]*_[a-z0-9_]+)\b", contract)
        return [(n, "") for n in dict.fromkeys(names)]
    return out


# --------------------------------------------------------------------------
# version / family / duplicate analysis
# --------------------------------------------------------------------------

VER_RE = re.compile(r"(?i)(?:^|[\s_\-\.\(\[])(?:v|ver|version|rev|r)\s*\.?\s*(\d+(?:[\._]\d+){0,3})(?=$|[\s_\-\.\)\]])")
CN_VER_RE = re.compile(r"(?:\u7b2c\s*(\d+)\s*\u7248|\u7248\u672c\s*[:\uff1a]?\s*[vV]?(\d+(?:\.\d+)*)|[vV](\d+(?:\.\d+)*)\s*\u7248)")
DATE_RE = re.compile(r"(?<!\d)(20\d{2}|19\d{2})[\-_\./\u5e74]?(0[1-9]|1[0-2])[\-_\./\u6708]?(0[1-9]|[12]\d|3[01])(?!\d)")
STATUS_WORDS = [
    ("withdrawn", r"(?i)\b(withdrawn|retracted|revoked|invalid(?:ated)?)\b|\u64a4\u56de|\u4f5c\u5e9f|\u5e9f\u6b62|\u65e0\u6548|\u64a4\u9500"),
    ("superseded", r"(?i)\b(superseded|obsolete|deprecated|outdated|replaced|old|archived?|legacy|stale)\b|\u5df2\u66ff\u4ee3|\u88ab\u66ff\u4ee3|\u66ff\u6362|\u8fc7\u65f6|\u8fc7\u671f|\u65e7\u7248|\u5e9f\u5f03|\u5f52\u6863|\u505c\u7528|\u4e0d\u518d\u4f7f\u7528"),
    ("draft", r"(?i)\b(draft|wip|preliminary|unreviewed|tentative)\b|\u8349\u7a3f|\u8349\u6848|\u521d\u7a3f|\u5f85\u5ba1|\u672a\u5b9a\u7a3f|\u5f81\u6c42\u610f\u89c1|\u8ba8\u8bba\u7a3f"),
    ("backup", r"(?i)\b(backup|back-up|identical copy|mirror)\b|\u5907\u4efd"),
    ("current", r"(?i)\b(current|latest|final|approved|official|authoritative|valid|effective|active|in force)\b|\u5f53\u524d|\u6700\u65b0|\u73b0\u884c|\u5b9a\u7a3f|\u7ec8\u7a3f|\u6b63\u5f0f|\u751f\u6548|\u6709\u6548|\u4ee5\u6b64\u4e3a\u51c6"),
]
COPY_RE = re.compile(r"(?i)(\s*\(\d+\)|\s*-\s*copy(\s*\(\d+\))?|\s*copy\s*(of)?|_copy\d*|\s*\u526f\u672c(\s*\(\d+\))?|_bak|\.bak|_backup|\s*-\s*\u526f\u672c)")
NOTE_NAME_RE = re.compile(r"(?i)(version|changelog|change[_\- ]?log|release|history|notes?|readme|errat|admin|manifest|index|catalog|registry|alias|metadata|meta|\u7248\u672c|\u8bf4\u660e|\u53d8\u66f4|\u66f4\u65b0|\u8bb0\u5f55|\u76ee\u5f55|\u522b\u540d|\u5143\u6570\u636e|\u6e05\u5355|\u52d8\u8bef)")
ACCESS_RE = re.compile(r"(?i)\b(restricted|confidential|internal[- ]only|private|embargo(?:ed)?|no[- ]access|access denied|need[- ]to[- ]know|secret|not for (?:distribution|citation))\b|\u53d7\u9650|\u4fdd\u5bc6|\u673a\u5bc6|\u5185\u90e8|\u7981\u6b62\u5f15\u7528|\u65e0\u6743|\u6743\u9650\u4e0d\u8db3|\u4ec5\u9650")


def parse_version(s):
    m = VER_RE.search(s or "")
    if m:
        return "v" + m.group(1).replace("_", ".")
    m = CN_VER_RE.search(s or "")
    if m:
        return "v" + next(g for g in m.groups() if g)
    return None


def version_key(v):
    nums = re.findall(r"\d+", v or "")
    return tuple(int(x) for x in nums) if nums else (0,)


def parse_date(s):
    m = DATE_RE.search(s or "")
    if m:
        return "%s-%s-%s" % m.groups()
    return None


def stem_key(name):
    s = os.path.splitext(os.path.basename(name))[0]
    s = COPY_RE.sub("", s)
    s = VER_RE.sub(" ", s)
    s = CN_VER_RE.sub(" ", s)
    s = DATE_RE.sub(" ", s)
    s = re.sub(r"(?i)\b(final|draft|old|new|latest|current|revised|rev|updated|clean|tracked|approved|wip|backup|copy)\b|\u7ec8\u7a3f|\u5b9a\u7a3f|\u8349\u7a3f|\u521d\u7a3f|\u4fee\u8ba2\u7248?|\u6700\u65b0|\u65e7\u7248?|\u65b0\u7248|\u5907\u4efd|\u526f\u672c", " ", s)
    s = re.sub(r"[\s_\-\.\(\)\[\]]+", " ", s).strip().lower()
    return s


def shingles(s, k=5):
    s = squash(s)
    if len(s) <= k:
        return {s} if s else set()
    return set(s[i:i + k] for i in range(0, len(s) - k + 1))


def jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


_ID_TOK = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,10}[-_]?\d{1,6}[A-Za-z0-9\-]*|\d{2,6}[A-Za-z]{0,3})(?![A-Za-z0-9])")


def doc_ids(r):
    """Identifier-like tokens (sample/batch/document numbers) from file name + title; versions/dates removed."""
    src = os.path.splitext(r["name"])[0] + " " + (r.get("title") or "")[:200]
    src = VER_RE.sub(" ", DATE_RE.sub(" ", src))
    out = set()
    for m in _ID_TOK.finditer(src):
        t = m.group(1).lower()
        if re.fullmatch(r"(v|ver|rev|r)\d+.*|(19|20)\d{2}|\d{1,2}", t):
            continue
        out.add(t)
    return out


class UF(object):
    def __init__(self, items):
        self.p = {i: i for i in items}

    def find(self, x):
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


def status_from_text(s):
    found = []
    for st, pat in STATUS_WORDS:
        if re.search(pat, s or ""):
            found.append(st)
    return found


# --------------------------------------------------------------------------
# core: build KB
# --------------------------------------------------------------------------

class KB(object):
    def __init__(self, work):
        self.work = work
        self.kbdir = os.path.join(work, "kb")
        self.files = []
        self.segments = []
        self.meta = {}

    # ---- persistence
    def save(self):
        write_json(os.path.join(self.kbdir, "manifest.json"), {"meta": self.meta, "files": self.files})
        with io.open(os.path.join(self.kbdir, "segments.jsonl"), "w", encoding="utf-8") as f:
            for s in self.segments:
                f.write(json.dumps(s, ensure_ascii=False) + "\n")

    @classmethod
    def load(cls, work):
        kb = cls(work)
        m = read_json(os.path.join(kb.kbdir, "manifest.json"))
        if not m:
            sys.exit("ERROR: no KB at %s - run `kbqa.py run` first" % kb.kbdir)
        kb.meta, kb.files = m["meta"], m["files"]
        with io.open(os.path.join(kb.kbdir, "segments.jsonl"), "r", encoding="utf-8") as f:
            kb.segments = [json.loads(l) for l in f if l.strip()]
        return kb

    def file_by_id(self, fid):
        for f in self.files:
            if f["fid"] == fid:
                return f
        return None

    def seg_index(self):
        return {s["sid"]: i for i, s in enumerate(self.segments)}


def locator(f, s):
    parts = ["%s %s" % (f["fid"], f["path"])]
    if f.get("version_label"):
        parts.append("ver=%s" % f["version_label"])
    parts.append("status=%s" % f.get("version_status", "unknown"))
    if s.get("page"):
        parts.append("p.%s" % s["page"])
    if s.get("pointer"):
        parts.append("json%s" % s["pointer"])
    if s.get("kind") == "table_row":
        parts.append("row %s" % s["para"])
    else:
        parts.append("para %s%s" % (s["para"], (".%s" % s["sub"]) if s.get("sub") else ""))
    if s.get("lines"):
        parts.append("L%s-%s" % tuple(s["lines"]))
    parts.append("sha256:%s" % f["sha256"][:12] if f.get("sha256") else "sha256:n/a")
    return " | ".join(parts)


def build_kb(case_path, task_path, work, out, extra_roots, overrides_path, ocr_pages, quiet=False):
    t0 = time.time()
    kb = KB(work)
    for d in (work, kb.kbdir, out):
        if not os.path.isdir(d):
            os.makedirs(d)
    case = read_json(case_path, None) if case_path and os.path.exists(case_path) else None
    case_err = None
    if case_path and os.path.exists(case_path) and case is None:
        case_err = "case.json exists but is not valid JSON"
    roots = discover_roots(case, case_path, extra_roots)
    excluded = set()
    for p in (case_path, task_path):
        if p and os.path.exists(p):
            excluded.add(os.path.abspath(p))
    budget = Budget(ocr_pages=ocr_pages, seconds=300)
    files, segs, issues, dirs = [], [], [], []
    seen_paths = set()
    common = os.path.commonpath(roots) if roots else "/"
    if os.path.isfile(common):
        common = os.path.dirname(common)

    def rel(p):
        try:
            r = os.path.relpath(p, common)
        except ValueError:
            r = p
        return r.replace(os.sep, "/")

    cand = []
    for r in roots:
        if os.path.isfile(r):
            cand.append(r)
            continue
        for dp, dn, fn in os.walk(r, onerror=lambda e: issues.append({"type": "dir_unreadable", "path": rel(getattr(e, "filename", "") or ""), "detail": str(e)[:200]})):
            dn.sort()
            relp = rel(dp)
            if any(x in relp.split("/") for x in ("__pycache__", ".git", "node_modules")):
                dn[:] = []
                continue
            entry = {"path": relp, "n_files": len(fn), "n_dirs": len(dn)}
            if not fn and not dn:
                issues.append({"type": "empty_directory", "path": relp, "severity": "info"})
            dirs.append(entry)
            for x in sorted(fn):
                cand.append(os.path.join(dp, x))
    for p in cand:
        ap = os.path.abspath(p)
        if ap in seen_paths or ap in excluded:
            continue
        seen_paths.add(ap)
        rp = rel(ap)
        rec = {"path": rp, "abs_path": ap, "name": os.path.basename(ap), "dir": os.path.dirname(rp) or ".",
               "ext": os.path.splitext(ap)[1].lower().lstrip(".")}
        if os.path.islink(ap):
            rec["symlink_target"] = os.readlink(ap)
            if not os.path.exists(ap):
                rec.update({"extract_status": "broken_symlink", "readable": False})
                issues.append({"type": "broken_symlink", "path": rp, "severity": "warn", "detail": rec["symlink_target"]})
                files.append(rec)
                continue
        try:
            st = os.stat(ap)
            rec["size"] = st.st_size
            rec["mtime"] = _dt.datetime.fromtimestamp(st.st_mtime, _dt.timezone.utc).replace(microsecond=0, tzinfo=None).isoformat() + "Z"
            rec["mode"] = stat.filemode(st.st_mode)
        except Exception as e:
            rec.update({"extract_status": "stat_failed", "readable": False, "error": str(e)[:200]})
            issues.append({"type": "stat_failed", "path": rp, "severity": "error", "detail": str(e)[:200]})
            files.append(rec)
            continue
        rec["readable"] = os.access(ap, os.R_OK)
        if rec["readable"] and not (st.st_mode & 0o444) and not ap.startswith("/proc"):
            rec["mode_denies_read"] = True
            issues.append({"type": "permission_restricted_mode", "path": rp, "severity": "error",
                           "detail": "file mode %s grants no read permission; readable only because this process is privileged (root). "
                                     "Treated as access-restricted: content indexed for inventory but must NOT be used as evidence." % rec["mode"]})
        if JUNK_NAMES.match(rec["name"]):
            rec["junk"] = True
            issues.append({"type": "junk_or_temp_file", "path": rp, "severity": "info"})
        try:
            rec["sha256"] = sha256_file(ap)
        except PermissionError as e:
            rec.update({"readable": False, "extract_status": "permission_denied", "error": str(e)[:200]})
            issues.append({"type": "permission_denied", "path": rp, "severity": "error",
                           "detail": "cannot open for reading (mode %s); content NOT used" % rec.get("mode")})
            files.append(rec)
            continue
        except Exception as e:
            rec.update({"readable": False, "extract_status": "read_error", "error": str(e)[:200]})
            issues.append({"type": "read_error", "path": rp, "severity": "error", "detail": str(e)[:200]})
            files.append(rec)
            continue
        if rec["size"] == 0:
            rec["extract_status"] = "empty_file"
            issues.append({"type": "empty_file", "path": rp, "severity": "warn"})
            files.append(rec)
            continue
        fsegs, info = extract_any(ap, work, budget)
        rec["extract_status"] = info.pop("status", "ok")
        tbl = info.pop("table", None)
        tall = info.pop("tables_all", None)
        rec["extract_info"] = info
        if tbl:
            rec["_table"] = tbl
        if tall:
            rec["_tables"] = tall
        if rec["extract_status"] not in ("ok", "ok_ocr", "ok_unparsed_json"):
            sev = "error" if rec["extract_status"] in ("permission_denied", "unreadable_encrypted", "unreadable_corrupt",
                                                       "extract_error", "scanned_no_text", "image_no_text",
                                                       "no_pdf_backend_or_corrupt", "unsupported_format",
                                                       "binary_unsupported") else "warn"
            issues.append({"type": rec["extract_status"], "path": rp, "severity": sev,
                           "detail": short(json.dumps(info, ensure_ascii=False), 240)})
        rec["_segs"] = fsegs
        files.append(rec)
    # inline docs in case.json
    for d in inline_docs(case):
        b = d["text"].encode("utf-8")
        rec = {"path": "case.json#%s" % d["pointer"], "abs_path": None, "name": d["label"], "dir": "case.json",
               "ext": "inline", "size": len(b), "sha256": hashlib.sha256(b).hexdigest(), "readable": True,
               "extract_status": "ok", "extract_info": {"inline_fields": d["fields"]}, "inline": True,
               "_segs": segs_from_paras(split_paragraphs(d["text"]))}
        files.append(rec)

    # case.json itself: searchable/citable reference (questions + contract excluded from the index)
    if case is not None and case_path:
        qptrs = set(q["pointer"].rsplit("/", 1)[0] for q in find_questions(case))
        cptr0, _ = find_contract(case)
        excl = [x for x in list(qptrs) + [cptr0] if x]
        csegs, cinfo = extract_json_file(case_path)
        csegs = [x for x in csegs if not any((x.get("pointer") or "") == e or (x.get("pointer") or "").startswith(e + "/") for e in excl)]
        cinfo["tables_all"] = [t for t in cinfo.get("tables_all", []) if not any(t["pointer"] == e or t["pointer"].startswith(e + "/") for e in excl)]
        with open(case_path, "rb") as fh:
            cb = fh.read()
        files.append({"path": os.path.basename(case_path), "abs_path": os.path.abspath(case_path), "name": os.path.basename(case_path),
                      "dir": ".", "ext": "json", "size": len(cb), "sha256": hashlib.sha256(cb).hexdigest(), "readable": True,
                      "extract_status": "ok", "extract_info": {"format": "json", "note": "case specification (questions/output_contract not indexed)"},
                      "case_spec": True, "_segs": csegs, "_tables": cinfo.get("tables_all", [])})
    # ids
    files.sort(key=lambda r: (bool(r.get("case_spec")), r["path"]))
    for i, r in enumerate(files, 1):
        r["fid"] = "F%02d" % i
    # ---------------- metadata tables: rows that mention files
    name_index = {}
    for r in files:
        for key in {r["name"].lower(), os.path.splitext(r["name"])[0].lower(), r["path"].lower()}:
            if len(key) >= 3:
                name_index.setdefault(key, set()).add(r["fid"])
    declared = defaultdict(list)
    alias_links = []
    for r in files:
      tbls = list(r.get("_tables") or ([r["_table"]] if r.get("_table") else []))
      if r.get("_table") and r.get("_table") not in tbls:
          tbls.insert(0, r["_table"])
      for tbl in tbls:
        if not tbl or not tbl.get("rows"):
            continue
        hdr = [str(h).strip() for h in tbl["header"]]
        for ri, row in enumerate(tbl["rows"]):
            hits = []
            for ci, v in enumerate(row):
                vv = str(v).strip().lower()
                vb = os.path.basename(vv)
                for key in (vv, vb, os.path.splitext(vb)[0]):
                    if key in name_index:
                        hits.append((ci, key, name_index[key]))
                        break
            if not hits:
                continue
            rowd = {hdr[i] if i < len(hdr) and hdr[i] else "col%d" % (i + 1): row[i] for i in range(len(row))}
            targets = set()
            for ci, key, fids in hits:
                targets |= fids
            rowref = (ri + 2) if tbl.get("pointer") is None else "json%s/%d" % (tbl["pointer"], ri)
            if tbl.get("pointer") is not None and str(tbl["header"][0]).startswith("key("):
                rowref = "json%s/%s" % (tbl["pointer"], row[0])
            for t in targets:
                declared[t].append({"source": r["fid"], "source_path": r["path"], "row": rowref, "fields": rowd})
            if len(targets) >= 2:
                alias_links.append({"fids": sorted(targets), "source": r["fid"], "row": rowref, "fields": rowd})
        r["is_metadata_table"] = any(r["fid"] in [d["source"] for d in v] for v in declared.values())
    # ---------------- version hints: line-level, from every file; directional "A superseded by B"
    hints = []
    mention_pat = []
    for r in files:
        keys = {r["name"], os.path.splitext(r["name"])[0]}
        for k in keys:
            if len(k) >= 4:
                mention_pat.append((k.lower(), r["fid"]))
    mention_pat.sort(key=lambda x: -len(x[0]))
    supersede_pairs = []  # (old_fid, new_fid, evidence)
    mentions_other = {}
    for r in files:
        blob = " ".join(x["text"] for x in r.get("_segs", [])).lower()
        mentions_other[r["fid"]] = sum(1 for k, fid in mention_pat if fid != r["fid"] and k in blob)
    for r in files:
        r["role"] = "case_spec" if r.get("case_spec") else "metadata_table" if r.get("is_metadata_table") else (
            "admin_note" if NOTE_NAME_RE.search(r["name"]) and mentions_other[r["fid"]] >= 1 else "content")
        notey = r["role"] != "content"
        for s in r.get("_segs", []):
            for li, line in enumerate(s["text"].splitlines() or [s["text"]]):
                low = line.lower()
                ments, pos, spans = [], [], []
                tmp = low
                for k, fid in mention_pat:
                    if fid != r["fid"] and k in tmp:
                        ments.append(fid)
                        pos.append(tmp.index(k))
                        for mm in re.finditer(re.escape(k), tmp):
                            spans.append((mm.start(), mm.end(), fid))
                        tmp = tmp.replace(k, " " * len(k))
                if not ments:
                    continue
                order = [m for _, m in sorted(zip(pos, ments))]
                ments = list(dict.fromkeys(order))
                sts = status_from_text(line)
                alias = bool(re.search(r"(?i)\b(alias|duplicate|identical|same content|copy of)\b|\u522b\u540d|\u526f\u672c|\u5185\u5bb9\u76f8\u540c|\u91cd\u590d", line))
                if not sts and not notey and not alias:
                    continue
                # attribute each status word to the nearest file mention (mentions blanked out first)
                attrib = []
                for st_, pat_ in STATUS_WORDS:
                    for mm in re.finditer(pat_, tmp):
                        c = (mm.start() + mm.end()) / 2.0
                        lo = max([0] + [x.end() for x in re.finditer(r";|\uff1b", tmp[:mm.start()])])
                        hi_m = re.search(r";|\uff1b", tmp[mm.end():])
                        hi = mm.end() + hi_m.start() if hi_m else len(tmp)
                        local = [sp for sp in spans if sp[0] >= lo and sp[1] <= hi] or spans
                        before = [sp for sp in local if sp[1] <= mm.start()]
                        if before:  # subject-first ("X is obsolete", "X \u5df2\u64a4\u56de")
                            near = max(before, key=lambda sp: sp[1])
                        else:
                            near = min(local, key=lambda sp: 0 if sp[0] <= c <= sp[1] else min(abs(c - sp[0]), abs(c - sp[1])))
                        attrib.append((near[2], st_))
                h = {"from": r["fid"], "seg": "%s.%s%s" % (r["fid"], ("p%s." % s["page"]) if s.get("page") else "", s["para"]),
                     "seg_para": s["para"], "seg_page": s.get("page"), "line_in_para": li + 1, "mentions": ments,
                     "status_words": sts, "alias": alias, "attrib": list(dict.fromkeys(attrib)), "text": short(line, 300)}
                if len(ments) == 2 and re.search(r"(?i)supersed|replac|obsolete|upgrade|\u66ff\u4ee3|\u53d6\u4ee3|\u66ff\u6362|\u5347\u7ea7|\u66f4\u65b0\u4e3a|\u6539\u4e3a", line):
                    a_, b_ = ments  # in reading order
                    passive = re.search(r"(?i)(superseded|replaced|obsoleted)\s+by|\u88ab.{0,12}(\u66ff\u4ee3|\u53d6\u4ee3|\u66ff\u6362)|\u5347\u7ea7(\u5230|\u4e3a)|\u66f4\u65b0\u4e3a|\u6539\u4e3a", line)
                    old, new = (a_, b_) if passive else (b_, a_)
                    h["direction"] = "%s -> %s" % (old, new)
                    supersede_pairs.append((old, new, h["seg"]))
                hints.append(h)
    # ---------------- per-file version facts
    STATUS_LINE = re.compile(r"(?i)^\s*(?:document\s+)?(?:status|state|validity|\u72b6\u6001|\u6587\u4ef6\u72b6\u6001|\u7248\u672c\u72b6\u6001)\s*[:\uff1a]\s*(.{1,60})", re.M)
    for r in files:
        segs_r = r.get("_segs", [])
        head = " ".join(x["text"] for x in segs_r[:6])[:3000]
        dm = (r.get("extract_info") or {}).get("doc_meta") or {}
        notey = r.get("role") != "content"
        v_name = parse_version(r["name"])
        v_head = None if notey else parse_version(head)
        r["version_label"] = v_name or v_head or (
            ("rev%s" % dm["revision"]) if dm.get("revision") and dm.get("revision") not in ("1",) and not notey else None)
        r["version_source"] = "filename" if v_name else ("content" if v_head else ("docProps" if r["version_label"] else None))
        if not v_name and not v_head and not notey:
            for d in declared.get(r["fid"], []):
                for k, v in d["fields"].items():
                    if re.search(r"(?i)^(version|ver|rev|revision|\u7248\u672c|\u7248\u6b21)$", str(k).strip()) and str(v).strip():
                        dv = parse_version("v" + str(v).strip().lstrip("vV")) or str(v).strip()
                        r["version_label"], r["version_source"] = dv, "metadata(%s row %s)" % (d["source"], d["row"])
                        break
                if r["version_source"] and r["version_source"].startswith("metadata"):
                    break
        yr = re.search(r"(?<!\d)(19|20)\d{2}(?!\d)", r["name"])
        r["date_label"] = parse_date(r["name"]) or (yr.group(0) if yr else None) or (None if notey else parse_date(head)) or (
            dm.get("modified") or dm.get("ModDate") or "")[:10] or None
        r["status_words_in_name"] = status_from_text(re.sub(r"[_\-\.]", " ", os.path.splitext(r["name"])[0]))
        # only explicit "Status: ..." lines or the title line count as in-file status declarations
        decl = " ".join(m.group(1) for m in STATUS_LINE.finditer("\n".join(x["text"] for x in segs_r[:8])))
        title_line = segs_r[0]["text"].splitlines()[0] if segs_r else ""
        # title line: bracketed status, or a short heading carrying a draft/withdrawn/obsolete word
        tl_status = ""
        if re.search(r"[\(\uff08\[\u3010].*(draft|withdrawn|obsolete|superseded|\u4f5c\u5e9f|\u5e9f\u6b62|\u8349\u7a3f|\u8349\u6848|\u65e7\u7248|\u64a4\u56de).*[\)\uff09\]\u3011]", title_line, re.I):
            tl_status = title_line
        elif len(title_line) <= 80 and re.search(r"(?i)\b(draft|withdrawn|obsolete|superseded|deprecated)\b|\u8349\u7a3f|\u8349\u6848|\u521d\u7a3f|\u4f5c\u5e9f|\u5e9f\u6b62|\u64a4\u56de|\u5f81\u6c42\u610f\u89c1\u7a3f", title_line):
            tl_status = " ".join(w for w in ("draft", "withdrawn", "superseded") if w in status_from_text(title_line))
        r["status_words_in_head"] = [] if notey else status_from_text(decl + " " + tl_status)
        access, labels = [], []
        if ACCESS_RE.search(r["name"]) or ACCESS_RE.search(head[:1500]):
            m = ACCESS_RE.search(r["name"]) or ACCESS_RE.search(head[:1500])
            access.append("label_in_file:'%s'" % m.group(0))
        for d in declared.get(r["fid"], []):
            for k, v in d["fields"].items():
                if re.search(r"(?i)access|permission|visib|confiden|classif|audience|\u6743\u9650|\u5bc6\u7ea7|\u53ef\u89c1|\u8303\u56f4", k):
                    labels.append("%s=%s (%s row %s)" % (k, v, d["source"], d["row"]))
                    if ACCESS_RE.search(str(v)):
                        access.append("declared %s=%s (%s row %s)" % (k, v, d["source"], d["row"]))
        if r.get("extract_status") == "permission_denied":
            access.append("os_permission_denied")
        if r.get("mode_denies_read"):
            access.append("mode_%s_denies_read" % r.get("mode"))
        r["access_label"] = "; ".join(labels) or None
        r["access_flags"] = access
        r["title"] = next((x["text"] for x in segs_r if x["kind"] == "heading"), None) or (segs_r[0]["text"][:120] if segs_r else None)
        r["_sh"] = shingles(" ".join(x["text"] for x in segs_r)) if segs_r and not notey else set()
        r["text_sha256"] = hashlib.sha256(squash(" ".join(x["text"] for x in segs_r)).encode("utf-8")).hexdigest() if segs_r else None
    # ---------------- duplicates & families
    fids = [r["fid"] for r in files]
    uf = UF(fids)
    by_sha = defaultdict(list)
    by_txt = defaultdict(list)
    for r in files:
        if r.get("sha256"):
            by_sha[r["sha256"]].append(r["fid"])
        if r.get("text_sha256"):
            by_txt[r["text_sha256"]].append(r["fid"])
    dup_groups = []
    for h, g in by_sha.items():
        if len(g) > 1:
            dup_groups.append({"kind": "exact_bytes", "fids": g, "sha256": h})
            for x in g[1:]:
                uf.union(g[0], x)
    for h, g in by_txt.items():
        if len(g) > 1 and not any(set(g) <= set(d["fids"]) for d in dup_groups):
            dup_groups.append({"kind": "same_text_different_bytes", "fids": g})
            for x in g[1:]:
                uf.union(g[0], x)
    byid = {r["fid"]: r for r in files}
    sims = []
    content_files = [r for r in files if r.get("_sh") and not r.get("is_metadata_table") and not r.get("junk")]
    for i in range(len(content_files)):
        for j in range(i + 1, len(content_files)):
            a, b = content_files[i], content_files[j]
            if a.get("sha256") == b.get("sha256"):
                continue
            if len(content_files) > 300:  # O(n^2) guard for big libraries
                sa_, sb_ = a.get("size") or 1, b.get("size") or 1
                if a.get("ext") != b.get("ext") or max(sa_, sb_) > 3 * min(sa_, sb_):
                    continue
            jac = jaccard(a["_sh"], b["_sh"])
            if jac >= 0.35:
                ida, idb = doc_ids(a), doc_ids(b)
                distinct_ids = bool(ida and idb and not (ida & idb))
                same_stem = stem_key(a["name"]) == stem_key(b["name"])
                linked = (not distinct_ids) and (jac >= 0.5 or same_stem)
                sims.append({"a": a["fid"], "b": b["fid"], "jaccard": round(jac, 3), "grouped": linked,
                             "note": "different document/sample IDs %s vs %s" % (sorted(ida)[:3], sorted(idb)[:3]) if distinct_ids else ""})
                if jac >= 0.97 and not distinct_ids:
                    dup_groups.append({"kind": "near_duplicate", "fids": [a["fid"], b["fid"]], "jaccard": round(jac, 3)})
                if linked:
                    uf.union(a["fid"], b["fid"])
    stems = defaultdict(list)
    for r in files:
        if r.get("role") != "content" or r.get("junk"):
            continue
        k = stem_key(r["name"])
        if k:
            stems[k].append(r["fid"])
    for k, g in stems.items():
        for x in g[1:]:
            uf.union(g[0], x)
    for h in hints:
        if h.get("alias") and len(h["mentions"]) == 2:
            uf.union(h["mentions"][0], h["mentions"][1])
    docid_groups = defaultdict(set)
    for fid, rows in declared.items():
        for d in rows:
            for k, v in d["fields"].items():
                if re.search(r"(?i)^(doc(ument)?[ _\-]?(id|no|number|code)|series|family|record[ _]?id|\u7f16\u53f7|\u6587\u6863\u7f16\u53f7|\u6587\u4ef6\u7f16\u53f7|\u6587\u732e\u7f16\u53f7)$", str(k).strip()) and str(v).strip():
                    docid_groups[(str(k).strip().lower(), str(v).strip().lower())].add(fid)
    for key, g in docid_groups.items():
        g = sorted(g)
        for x in g[1:]:
            uf.union(g[0], x)
    for al in alias_links:
        # a metadata row naming two+ files with an alias/duplicate/version-ish header => same family
        hdrs = " ".join(al["fields"].keys()).lower()
        if re.search(r"alias|duplicate|same|copy|canonical|version|supersed|replac|\u522b\u540d|\u91cd\u590d|\u7248\u672c|\u66ff\u4ee3", hdrs):
            for x in al["fids"][1:]:
                uf.union(al["fids"][0], x)
    # overrides from the agent
    ov = read_json(overrides_path, {}) if overrides_path and os.path.exists(overrides_path) else {}
    fam_override = ov.get("family", {}) if isinstance(ov, dict) else {}
    st_override = ov.get("status", {}) if isinstance(ov, dict) else {}
    ver_override = ov.get("version", {}) if isinstance(ov, dict) else {}

    def resolve(key):
        for r in files:
            if key in (r["fid"], r["path"], r["name"]):
                return r
        return None
    fam_of = {}
    for r in files:
        fam_of[r["fid"]] = uf.find(r["fid"])
    for k, fam in fam_override.items():
        r = resolve(k)
        if r:
            fam_of[r["fid"]] = "OV:" + str(fam)
    for k, v in ver_override.items():
        r = resolve(k)
        if r:
            r["version_label"], r["version_source"] = str(v), "override"
    fams = defaultdict(list)
    for fid, root in fam_of.items():
        fams[root].append(fid)
    families = []
    for n, (root, members) in enumerate(sorted(fams.items(), key=lambda kv: sorted(kv[1])[0]), 1):
        famid = "D%02d" % n
        members = sorted(members)
        exact = {}
        for dg in dup_groups:
            if dg["kind"] in ("exact_bytes", "same_text_different_bytes", "near_duplicate") and set(dg["fids"]) <= set(members):
                canon = sorted(dg["fids"], key=lambda x: (byid[x].get("status_words_in_name") != [], len(byid[x]["path"]), byid[x]["path"]))[0]
                for x in dg["fids"]:
                    if x != canon:
                        exact[x] = canon
        # ordering among distinct versions
        distinct = [m for m in members if m not in exact]

        def okey(fid):
            r = byid[fid]
            return (version_key(r["version_label"]) if r.get("version_label") else (0,), r.get("date_label") or "", r.get("mtime") or "")
        ordered = sorted(distinct, key=okey)
        basis = []
        if any(byid[m].get("version_label") for m in distinct):
            basis.append("version label")
        if any(byid[m].get("date_label") for m in distinct):
            basis.append("date label")
        if not basis and len(distinct) > 1:
            basis.append("mtime (LOW confidence)")
        statuses = {}
        reasons = defaultdict(list)
        votes = defaultdict(list)  # fid -> [(status, strength, reason)]
        for m in distinct:
            r = byid[m]
            if r.get("role") != "content":
                continue
            for w in r["status_words_in_name"]:
                votes[m].append((w, 2, "filename says %s" % w))
            for w in r["status_words_in_head"]:
                votes[m].append((w, 2, "in-file status line says %s" % w))
        for h in hints:
            ms = [x for x in h["mentions"] if x in distinct]
            if not ms or not h["status_words"]:
                continue
            neg = [w for w in h["status_words"] if w in ("withdrawn", "superseded", "draft", "backup")]
            if len(h["mentions"]) == 1:
                for w in h["status_words"]:
                    votes[ms[0]].append((w, 3, "%s says: %s" % (h["seg"], short(h["text"], 120))))
            elif neg and "direction" not in h:
                for fid_, st_ in h.get("attrib", []):
                    if fid_ in distinct and st_ in ("withdrawn", "superseded", "draft", "backup"):
                        votes[fid_].append((st_, 3, "%s (word next to it) says: %s" % (h["seg"], short(h["text"], 120))))
                use = re.search(r"(?i)(please use|use|instead|see|replaced by|\u8bf7\u4f7f\u7528|\u6539\u7528|\u4ee5.{0,20}\u4e3a\u51c6|\u4f7f\u7528)", h["text"])
                if use:
                    for x in h["mentions"][1:]:
                        if x in distinct:
                            votes[x].append(("current", 2, "%s recommends it instead of %s" % (h["seg"], h["mentions"][0])))
        for old, new, seg in supersede_pairs:
            if old in distinct:
                votes[old].append(("superseded", 3, "%s: superseded by %s" % (seg, new)))
            if new in distinct:
                votes[new].append(("current", 1, "%s: supersedes %s" % (seg, old)))
        for d_fid in distinct:
            for d in declared.get(d_fid, []):
                for k, v in d["fields"].items():
                    if re.search(r"(?i)status|state|valid|current|latest|supersed|\u72b6\u6001|\u6709\u6548|\u5f53\u524d|\u7248\u672c\u72b6\u6001", k):
                        for w in status_from_text(str(v)):
                            votes[d_fid].append((w, 3, "%s row %s: %s=%s" % (d["source"], d["row"], k, v)))
        for m in distinct:
            vs_ = votes.get(m, [])
            reasons[m] = [x[2] for x in vs_]
            if not vs_:
                continue
            score = defaultdict(int)
            for st_, strength, _ in vs_:
                score[st_] += strength
            neg_s = max(score.get("withdrawn", 0), score.get("superseded", 0))
            if score.get("withdrawn", 0) >= 3 and score["withdrawn"] >= score.get("current", 0):
                statuses[m] = "withdrawn"
            elif score.get("superseded", 0) >= 2 and score["superseded"] >= score.get("current", 0):
                statuses[m] = "superseded"
            elif score.get("draft", 0) >= 2 and score["draft"] >= score.get("current", 0):
                statuses[m] = "draft"
            elif score.get("backup", 0) >= 2 and score["backup"] >= score.get("current", 0):
                statuses[m] = "backup_copy"
            elif score.get("current", 0) >= 2:
                statuses[m] = "current"
            if neg_s >= 3 and score.get("current", 0) >= 3:
                reasons[m].append("CONFLICT: sources disagree on status %s" % dict(score))
                issues.append({"type": "status_conflict", "path": byid[m]["path"], "severity": "warn",
                               "detail": "; ".join(x[2] for x in vs_)[:300]})
        for m in members:
            if byid[m].get("role") != "content":
                statuses[m] = "reference(%s)" % byid[m]["role"]
                reasons[m].append("administrative/metadata file - used as evidence about other files")
        distinct = [m for m in distinct if byid[m].get("role") == "content"] or distinct
        ordered = [m for m in ordered if m in distinct]
        if len(distinct) == 1:
            m = distinct[0]
            statuses.setdefault(m, "standalone")
        else:
            explicit_current = [m for m in distinct if statuses.get(m) == "current"]
            if not explicit_current:
                cands = [m for m in ordered if statuses.get(m) not in ("withdrawn", "superseded", "draft")]
                if cands:
                    statuses[cands[-1]] = "current(inferred)"
                    reasons[cands[-1]].append("latest by %s" % ", ".join(basis or ["order"]))
            cur = [m for m in distinct if statuses.get(m, "").startswith("current")]
            for m in distinct:
                if m not in statuses:
                    statuses[m] = "superseded(inferred)" if cur else "unknown"
                    if cur:
                        reasons[m].append("older than %s" % ",".join(cur))
            if len([m for m in distinct if statuses[m] == "current"]) > 1:
                for m in distinct:
                    if statuses[m] == "current":
                        reasons[m].append("CONFLICT: more than one file claims current")
                issues.append({"type": "version_conflict", "family": famid, "severity": "warn",
                               "detail": "multiple files marked current: %s" % [byid[m]["path"] for m in distinct if statuses[m] == "current"]})
        for m in members:
            r = byid[m]
            r["family"] = famid
            if m in exact:
                r["version_status"] = "duplicate_of:%s" % exact[m]
                r["status_reasons"] = ["byte/text identical to %s (%s)" % (exact[m], byid[exact[m]]["path"])]
            else:
                r["version_status"] = statuses.get(m, "unknown")
                r["status_reasons"] = reasons.get(m, [])
        for k, v in st_override.items():
            r = resolve(k)
            if r and r["fid"] in members:
                r["version_status"] = str(v)
                r["status_reasons"] = ["agent override (overrides.json)"] + r.get("status_reasons", [])
        families.append({"family": famid, "members": members, "order_old_to_new": ordered, "order_basis": basis,
                         "titles": list(dict.fromkeys([byid[m].get("title") for m in members if byid[m].get("title")]))[:2]})
    # recovery candidates: an unusable file whose family has a usable copy/version
    USABLE = ("ok", "ok_ocr", "ok_unparsed_json")
    for r in files:
        bad = r.get("extract_status") not in USABLE or r.get("mode_denies_read")
        if not bad or r.get("role") not in (None, "content"):
            continue
        fam = [x for x in files if x.get("family") == r.get("family") and x["fid"] != r["fid"]
               and x.get("extract_status") in USABLE and not x.get("access_flags")]
        if fam:
            r["recovery_candidates"] = [x["fid"] for x in fam]
            issues.append({"type": "recovery_candidate", "path": r["path"], "severity": "info",
                           "detail": "%s is %s; usable member(s) of family %s: %s. Use only if the version relation is confirmed (same version/duplicate), otherwise report as a different version."
                                     % (r["fid"], r.get("extract_status") if r.get("extract_status") not in USABLE else "restricted by mode",
                                        r.get("family"), ", ".join("%s %s [%s]" % (x["fid"], x["path"], x.get("version_status")) for x in fam))})
    # declared-metadata conflicts
    for r in files:
        for d in declared.get(r["fid"], []):
            for k, v in d["fields"].items():
                vs = str(v).strip().lower()
                if re.search(r"(?i)sha-?256|checksum|hash", k) and re.fullmatch(r"[0-9a-f]{16,64}", vs) and r.get("sha256"):
                    if not r["sha256"].startswith(vs):
                        issues.append({"type": "declared_hash_mismatch", "path": r["path"], "severity": "error",
                                       "detail": "%s row %s declares %s=%s, actual sha256=%s" % (d["source"], d["row"], k, v, r["sha256"][:16])})
                if re.search(r"(?i)^md5", k) and r.get("abs_path") and re.fullmatch(r"[0-9a-f]{32}", vs):
                    try:
                        md5 = hashlib.md5(open(r["abs_path"], "rb").read()).hexdigest()
                        if md5 != vs:
                            issues.append({"type": "declared_hash_mismatch", "path": r["path"], "severity": "error",
                                           "detail": "%s row %s declares md5=%s, actual %s" % (d["source"], d["row"], v, md5)})
                    except Exception:
                        pass
                if re.search(r"(?i)^(version|ver|\u7248\u672c)$", k) and r.get("version_label") and r.get("version_source") in ("filename", "content"):
                    dv = parse_version("v" + vs.lstrip("v")) or vs
                    if dv and version_key(dv) != version_key(r["version_label"]):
                        issues.append({"type": "declared_version_mismatch", "path": r["path"], "severity": "warn",
                                       "detail": "%s row %s declares %s=%s, file shows %s" % (d["source"], d["row"], k, v, r["version_label"])})
    # metadata rows that point to files that do not exist
    for r in files:
        tbl = r.get("_table")
        if not tbl or not r.get("is_metadata_table"):
            continue
        hdr = [str(h).lower() for h in tbl["header"]]
        pcols = [i for i, h in enumerate(hdr) if re.search(r"path|file|filename|\u6587\u4ef6|\u8def\u5f84", h)]
        for ri, row in enumerate(tbl["rows"]):
            for ci in pcols:
                if ci < len(row):
                    v = str(row[ci]).strip()
                    if v and re.search(r"\.[A-Za-z0-9]{2,5}$", v):
                        vb = os.path.basename(v).lower()
                        if vb not in name_index and v.lower() not in name_index:
                            issues.append({"type": "declared_file_missing", "path": v, "severity": "warn",
                                           "detail": "listed in %s row %d but not found in library" % (r["path"], ri + 2)})
    # ---------------- segments
    all_segs = []
    for r in files:
        n = 0
        for s in r.get("_segs", []):
            n += 1
            sid = "%s.%s%s%s" % (r["fid"], ("p%s." % s["page"]) if s.get("page") else "", s["para"],
                                 (".%s" % s["sub"]) if s.get("sub") else "")
            s2 = dict(s)
            s2["sid"] = sid
            s2["fid"] = r["fid"]
            all_segs.append(s2)
        r["n_segments"] = n
    # de-duplicate sids (rare collisions)
    seen = Counter()
    for s in all_segs:
        seen[s["sid"]] += 1
        if seen[s["sid"]] > 1:
            s["sid"] += "#%d" % seen[s["sid"]]
    for r in files:
        r.pop("_segs", None)
        r.pop("_sh", None)
        r.pop("_table", None)
        r.pop("_tables", None)
        r["declared_metadata"] = declared.get(r["fid"], [])
    aliases = {}
    for fid, rows in declared.items():
        for d in rows:
            keys = list(d["fields"].keys())
            for k, v in d["fields"].items():
                if str(k).startswith("key(") and len(str(v)) > 0:
                    alias = str(v) if False else str(d["fields"][keys[0]])
                    if alias and alias.lower() not in (byid[fid]["name"].lower(), byid[fid]["path"].lower()) and len(alias) >= 3:
                        aliases[alias.lower()] = fid
                if re.search(r"(?i)^(alias(es)?|aka|also known as|nickname|\u522b\u540d|\u7b80\u79f0|\u4fd7\u79f0)$", str(k).strip()) and str(v).strip():
                    for al in re.split(r"[;,\uff1b\uff0c|]", str(v)):
                        if len(al.strip()) >= 3:
                            aliases[al.strip().lower()] = fid
    kb.files = files
    kb.segments = all_segs
    questions = find_questions(case)
    cptr, contract = find_contract(case)
    case_id = None
    for ptr, k, v in find_key(case or {}, lambda k: str(k).lower() in ("case_id", "caseid", "id")):
        if isinstance(v, (str, int)):
            case_id = str(v)
            break
    kb.meta = {"tool": "kbqa.py", "tool_version": VERSION, "built_at": now_iso(), "case_path": case_path,
               "case_error": case_err, "task_path": task_path, "case_id": case_id, "roots": roots,
               "library_root": common, "directories": dirs, "issues": issues, "families": families,
               "duplicate_groups": dup_groups, "similar_pairs": sims, "version_hints": hints,
               "alias_links": alias_links, "aliases": aliases, "questions": questions, "contract_pointer": cptr, "contract": contract,
               "contract_fields": contract_fields(contract), "overrides_applied": ov or None,
               "tools_available": {t: bool(which(t)) for t in ("pdftotext", "pdfinfo", "pdftoppm", "tesseract", "soffice")},
               "elapsed_s": None}
    kb.meta["elapsed_s"] = round(time.time() - t0, 2)
    kb.save()
    return kb, case


# --------------------------------------------------------------------------
# search
# --------------------------------------------------------------------------

STATUS_WEIGHT = {"current": 1.15, "current(inferred)": 1.1, "standalone": 1.05, "unknown": 1.0,
                 "backup_copy": 1.0, "draft": 0.7, "superseded": 0.7, "superseded(inferred)": 0.75, "withdrawn": 0.55}


QUESTION_NOISE = re.compile(r"(\u662f\u591a\u5c11|\u662f\u4ec0\u4e48|\u6709\u54ea\u4e9b|\u662f\u5426|\u591a\u5c11|\u4ec0\u4e48|\u54ea\u4e9b|\u54ea\u4e2a|\u54ea\u4efd|\u5982\u4f55|\u600e\u6837|\u600e\u4e48|\u8bf7\u95ee|\u5f53\u524d\u6709\u6548\u7684?|\u76ee\u524d|\u89c4\u5b9a\u7684?|\u6839\u636e|\u5417|\u5462|[\?\uff1f])|\b(what|which|how much|how many|is the|according to|current(?:ly)? valid)\b", re.I)


def clean_query(q):
    c = QUESTION_NOISE.sub(" ", q)
    return c if len(tokenize(c)) >= 2 else q


def search_kb(kb, query, k=8, include_dups=False, fid_filter=None, all_versions=True):
    fmap = {f["fid"]: f for f in kb.files}
    segs = [s for s in kb.segments if s.get("kind") != "heading" or len(s["text"]) > 20]
    if fid_filter:
        segs = [s for s in segs if s["fid"] in fid_filter]
    if not include_dups:
        segs = [s for s in segs if not str(fmap[s["fid"]].get("version_status", "")).startswith("duplicate_of")]
    if not all_versions:
        segs = [s for s in segs if fmap[s["fid"]].get("version_status") not in ("superseded", "superseded(inferred)", "withdrawn")]
    if not segs:
        return []
    docs = [tokenize((s.get("heading") or "") + " " + s["text"]) for s in segs]
    bm = BM25(docs)
    qt = tokenize(clean_query(query))
    ext = [t for t in tokenize(" ".join(expand_query(query))) if t not in qt]
    weights = {t: 0.6 for t in ext}
    raw = bm.score(qt + ext, weights)
    # neighbour smoothing: entity in heading/previous paragraph, value in the next one
    sc = list(raw)
    for i in range(len(segs)):
        nb = 0.0
        for j in (i - 1, i + 1):
            if 0 <= j < len(segs) and segs[j]["fid"] == segs[i]["fid"]:
                nb = max(nb, raw[j])
        if raw[i] > 0:
            sc[i] = raw[i] + 0.35 * nb
    # exact phrase / number bonus
    nums = re.findall(r"\d+(?:\.\d+)?", query)
    qn = norm_text(query)
    ql = query.lower()
    alias_hit = set(fid for al, fid in (kb.meta.get("aliases") or {}).items() if al in ql)
    res = []
    for s, base in zip(segs, sc):
        if base <= 0:
            continue
        f = fmap[s["fid"]]
        w = STATUS_WEIGHT.get(f.get("version_status", "unknown"), 1.0)
        if s["fid"] in alias_hit:
            w *= 1.6
        if f.get("role") == "case_spec":
            w *= 0.6
        bonus = 0.0
        tn = norm_text(s["text"])
        for nmb in nums:
            if re.search(r"(?<![\d.])%s(?![\d])" % re.escape(nmb), tn):
                bonus += 0.6
        if len(qn) > 8 and qn in tn:
            bonus += 2.0
        res.append((base * w + bonus, s, f))
    res.sort(key=lambda x: -x[0])
    out = []
    for score, s, f in res[:k]:
        dups = [x["fid"] for x in kb.files if x.get("version_status") == "duplicate_of:%s" % f["fid"]]
        out.append({"sid": s["sid"], "score": round(score, 3), "file": f["path"], "fid": f["fid"], "family": f.get("family"),
                    "version": f.get("version_label"), "version_status": f.get("version_status"),
                    "access_flags": f.get("access_flags"), "locator": locator(f, s), "also_in_duplicates": dups,
                    "text": s["text"]})
    return out


_COV_STOP = set("""currently current prescribe prescribed prescribes have has had according measured reported report value values did does
given use used using file files document documents paper results result data was were which what when where who how much many there their
they this that these those with from into about over under than then also only most more less any some each per its our your""".split())


def _stem(w):
    w = w.lower()
    for suf in ("ations", "ation", "ings", "ing", "ied", "ies", "ed", "es", "s", "ly"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: -len(suf)] + ("y" if suf in ("ied", "ies") else "")
    return w


def coverage(kb, question):
    """Which salient question terms appear nowhere in readable text; which unreadable/restricted files look relevant."""
    fmap = {f["fid"]: f for f in kb.files}
    blob = squash(" ".join(s["text"] for s in kb.segments if not str(fmap[s["fid"]].get("version_status", "")).startswith("duplicate")))
    terms = []
    q = clean_query(question)
    for m in re.finditer(r"[A-Za-z][A-Za-z0-9\-\+/\.]{1,}|\d+(?:\.\d+)?", q):
        t = m.group(0).strip(".-")
        if t.lower() not in _STOP and len(t) >= 2:
            terms.append((t, []))
    for zh, ens in glossary():
        if zh in q and not any(zh in t for t, _ in terms):
            terms.append((zh, ens))
    stems = kb.__dict__.setdefault("_stems", None)
    if stems is None:
        stems = set(_stem(w) for w in re.findall(r"[a-z][a-z0-9\-]+", blob))
        kb._stems = stems
    missing, present, salient_missing = [], [], 0
    for t, syn in terms:
        if t.lower() in _COV_STOP:
            continue
        alts = [t] + syn
        ok = any(squash(a) and squash(a) in blob for a in alts)
        if not ok and re.fullmatch(r"[A-Za-z\-]+", t) and len(t) >= 4:
            st_ = _stem(t)
            ok = st_ in stems or (len(st_) >= 5 and any(x.startswith(st_[:5]) for x in stems))
        if ok:
            present.append(t)
        else:
            missing.append(t + ("(" + "|".join(syn) + ")" if syn else ""))
            if syn or re.search(r"\d", t) or re.fullmatch(r"[A-Z][A-Za-z]*[A-Z][A-Za-z0-9]*|[A-Z]{2,}", t):
                salient_missing += 1
    qtok = set(tokenize(q + " " + " ".join(expand_query(q)))) - set("0123456789")
    cands = []
    for f in kb.files:
        bad = f.get("extract_status") not in ("ok", "ok_ocr", "ok_unparsed_json") or f.get("access_flags")
        if not bad:
            continue
        rc = [fmap[x] for x in f.get("recovery_candidates") or [] if x in fmap]
        if any(str(x.get("version_status", "")).startswith(("backup", "duplicate")) for x in rc):
            continue  # content is available through a readable backup/duplicate
        ft = set(tokenize(re.sub(r"[_\-\.]", " ", f["name"]) + " " + (f.get("title") or "")))
        ov = qtok & ft
        if ov:
            cands.append({"fid": f["fid"], "path": f["path"], "status": f.get("extract_status"),
                          "access_flags": f.get("access_flags"), "overlap": sorted(ov)[:6]})
    likely_gap = bool(salient_missing) and len(missing) >= max(1, (len(missing) + len(present)) // 2)
    return {"terms_missing_from_kb": missing, "terms_found": present, "relevant_unusable_files": cands, "likely_gap": likely_gap}


REVISION_CUE = re.compile(r"(?i)\b(repeat(?:ed)?|replicate|mean|average|corrected|correction|erratum|errata|revised|updated|final value|reported for|instead)\b|\u590d\u6d4b|\u91cd\u590d\u6d4b|\u5e73\u5747|\u5747\u503c|\u4fee\u6b63|\u66f4\u6b63|\u52d8\u8bef|\u66f4\u65b0|\u6700\u7ec8|\u4ee5\u6b64\u4e3a\u51c6")


def same_file_related(kb, fid, query, exclude=(), k=3):
    """Other segments of the same file that match the query and contain numbers (repeats, means, corrections)."""
    hits = search_kb(kb, query, k=40, fid_filter={fid}, include_dups=True)
    out = []
    for h in hits:
        if h["sid"] in exclude or not re.search(r"\d", h["text"]):
            continue
        out.append(h)
        if len(out) >= k:
            break
    return out


def print_hits(hits, maxlen=260):
    for h in hits:
        flag = ""
        if str(h["version_status"]).startswith(("superseded", "withdrawn", "draft")):
            flag = "  [!%s]" % h["version_status"]
        if h.get("access_flags"):
            flag += "  [ACCESS:%s]" % ";".join(h["access_flags"])[:80]
        print("- %s  (%.2f)%s\n  @ %s\n  > %s" % (h["sid"], h["score"], flag, h["locator"], short(h["text"], maxlen)))


# --------------------------------------------------------------------------
# summary printing
# --------------------------------------------------------------------------

def print_summary(kb, evidence, out):
    m = kb.meta
    print("=== kbqa %s | case_id=%s | files=%d | segments=%d | %.1fs" % (VERSION, m.get("case_id"), len(kb.files), len(kb.segments), m.get("elapsed_s") or 0))
    print("roots: %s" % ", ".join(m["roots"]))
    if m.get("case_error"):
        print("!! %s" % m["case_error"])
    print("\n## output_contract (%s)" % (m.get("contract_pointer") or "NOT FOUND - read task.md"))
    for k, d in m.get("contract_fields") or []:
        print("- %s: %s" % (k, short(d, 160)))
    print("\n## files  (fid | path | fmt | status | family | ver | version_status | access)")
    big = len(kb.files) > 60
    omitted = 0
    for f in kb.files:
        if big and f.get("extract_status") == "ok" and f.get("version_status") == "standalone" and not f.get("access_flags") and f.get("role") == "content":
            omitted += 1
            continue
        print("%s | %s | %s | %s | %s | %s | %s | %s" % (
            f["fid"], f["path"], (f.get("extract_info") or {}).get("format", f.get("ext")), f.get("extract_status"),
            f.get("family"), f.get("version_label") or "-", f.get("version_status"), ";".join(f.get("access_flags") or []) or "-"))
    if omitted:
        print("(%d plain standalone readable files omitted - full list in kb_manifest.csv; use `search --by-file`)" % omitted)
    print("\n## families (old -> new)")
    shown_f = 0
    for fam in m["families"]:
        if len(fam["members"]) > 1:
            shown_f += 1
            if shown_f > 40:
                print("... more families in kb_manifest.json")
                break
            print("- %s: %s  basis=%s" % (fam["family"], " -> ".join(fam["order_old_to_new"]), ",".join(fam["order_basis"]) or "-"))
            for fid in fam["members"]:
                f = kb.file_by_id(fid)
                if f.get("status_reasons"):
                    print("    %s %s: %s" % (fid, f["version_status"], "; ".join(f["status_reasons"])[:240]))
    if m["duplicate_groups"]:
        print("\n## duplicates")
        for d in m["duplicate_groups"]:
            print("- %s: %s" % (d["kind"], ", ".join("%s(%s)" % (x, kb.file_by_id(x)["path"]) for x in d["fids"])))
    if m["version_hints"]:
        print("\n## version/admin hints (verify!)")
        for h in m["version_hints"][:30]:
            print("- %s para %s -> %s %s: %s" % (h["from"], h["seg_para"], ",".join(h["mentions"]), "/".join(h["status_words"]) or "", short(h["text"], 200)))
    if m["issues"]:
        print("\n## issues")
        for i in m["issues"]:
            print("- [%s] %s %s %s" % (i.get("severity", ""), i["type"], i.get("path", i.get("family", "")), short(i.get("detail", ""), 160)))
    print("\n## questions found in case.json: %d" % len(m["questions"]))
    for q in m["questions"]:
        print("\n### %s: %s" % (q["qid"], short(q["question"], 300)))
        cv = q.get("coverage") or {}
        if cv.get("terms_missing_from_kb"):
            print("  ?? terms not found in any readable text (synonyms/stems checked): %s" % ", ".join(cv["terms_missing_from_kb"]))
        for c in cv.get("relevant_unusable_files", []):
            print("  ?? possibly relevant but unusable: %s %s [%s%s]" % (c["fid"], c["path"], c["status"], (" ; " + ";".join(c["access_flags"])) if c.get("access_flags") else ""))
        if cv.get("relevant_unusable_files") and cv.get("likely_gap"):
            print("  => key terms absent from readable text AND a related file is unusable/restricted: prefer BLOCKED (name file + reason) over NOT_IN_KB")
        elif cv.get("relevant_unusable_files"):
            print("  => if the readable evidence below does not answer it, the answer may sit in the unusable/restricted file above -> BLOCKED")
        elif cv.get("likely_gap"):
            print("  => key terms absent everywhere: likely NOT_IN_KB after 1-2 rephrased searches")
        for h in evidence.get(q["qid"], [])[:5]:
            flag = "" if not str(h["version_status"]).startswith(("superseded", "withdrawn", "draft", "duplicate")) else " [!%s]" % h["version_status"]
            if h.get("access_flags"):
                flag += " [ACCESS-RESTRICTED]"
            print("  - %s%s %s | %s" % (h["sid"], flag, h["file"], short(h["text"], 200)))
        for h in q.get("same_file_more") or []:
            print("  + same file, check for repeat/mean/correction: %s | %s" % (h["sid"], short(h["text"], 200)))
    print("\nfull evidence packs: %s/kb/evidence.json | manifest: %s/kb_manifest.csv" % (os.path.dirname(kb.kbdir), out))


# --------------------------------------------------------------------------
# outputs
# --------------------------------------------------------------------------

def log_op(work, op, target, status="ok", detail="", extra=None):
    rec = {"ts": now_iso(), "op": op, "target": target, "status": status, "detail": detail}
    if extra:
        rec.update(extra)
    p = os.path.join(work, "kb", "operations.jsonl")
    d = os.path.dirname(p)
    if not os.path.isdir(d):
        os.makedirs(d)
    with io.open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def read_ops(work):
    p = os.path.join(work, "kb", "operations.jsonl")
    if not os.path.exists(p):
        return []
    with io.open(p, "r", encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def manifest_rows(kb):
    rows = []
    for f in kb.files:
        dm = (f.get("extract_info") or {}).get("doc_meta") or {}
        rows.append({
            "fid": f["fid"], "path": f["path"], "dir": f.get("dir"), "name": f.get("name"),
            "format": (f.get("extract_info") or {}).get("format", f.get("ext")), "size_bytes": f.get("size"),
            "sha256": f.get("sha256"), "mtime_utc": f.get("mtime"), "mode": f.get("mode"),
            "readable": f.get("readable"), "extract_status": f.get("extract_status"),
            "pages": (f.get("extract_info") or {}).get("pages"), "n_segments": f.get("n_segments", 0),
            "title": short(f.get("title") or "", 120), "family": f.get("family"),
            "version_label": f.get("version_label"), "version_source": f.get("version_source"),
            "date_label": f.get("date_label"), "version_status": f.get("version_status"),
            "status_reasons": "; ".join(f.get("status_reasons") or []),
            "access_flags": "; ".join(f.get("access_flags") or []),
            "declared_metadata_sources": "; ".join(sorted(set("%s row %s" % (d["source"], d["row"]) for d in f.get("declared_metadata") or []))),
            "doc_meta": json.dumps(dm, ensure_ascii=False) if dm else "",
        })
    return rows


def write_artifacts(kb, out, evidence=None):
    rows = manifest_rows(kb)
    if rows:
        with io.open(os.path.join(out, "kb_manifest.csv"), "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    write_json(os.path.join(out, "kb_manifest.json"), {
        "generated_at": now_iso(), "tool": "kbqa.py %s" % VERSION, "library_root": kb.meta["library_root"],
        "roots": kb.meta["roots"], "directories": kb.meta["directories"], "files": rows,
        "families": kb.meta["families"], "duplicate_groups": kb.meta["duplicate_groups"],
        "similar_pairs": kb.meta["similar_pairs"], "version_hints": kb.meta["version_hints"],
        "alias_links": kb.meta["alias_links"], "issues": kb.meta["issues"]})
    with io.open(os.path.join(out, "SHA256SUMS.txt"), "w", encoding="utf-8") as f:
        for r in rows:
            if r["sha256"]:
                f.write("%s  %s\n" % (r["sha256"], r["path"]))
    shutil.copyfile(os.path.join(kb.kbdir, "segments.jsonl"), os.path.join(out, "kb_segments.jsonl"))
    if evidence is not None:
        write_json(os.path.join(out, "evidence_packs.json"), evidence)


def skeleton_result(kb, out, case):
    """Write an honest early result.json so a timeout never leaves nothing."""
    p = os.path.join(out, "result.json")
    if os.path.exists(p):
        prev = read_json(p, {})
        if prev and prev.get("_finalized"):
            return
    res = {"case_id": kb.meta.get("case_id"), "status": "partial",
           "status_note": "skeleton written by `kbqa.py run` before answering; superseded by `kbqa.py finalize`"}
    for k, d in kb.meta.get("contract_fields") or []:
        if k not in res:
            res[k] = None
    res["inventory"] = {"manifest_csv": "kb_manifest.csv", "manifest_json": "kb_manifest.json", "n_files": len(kb.files)}
    res["issues"] = kb.meta["issues"]
    write_json(p, res)


# --------------------------------------------------------------------------
# finalize: citation verification
# --------------------------------------------------------------------------

OK_CHECKS = ("exact", "exact_with_ellipsis", "exact_dehyphenated", "exact_span", "approximate")
SUPPORT_LEVELS = ["SUPPORTED", "SUPPORTED_WITH_CAVEAT", "PARTIAL", "CONFLICT", "NOT_IN_KB", "BLOCKED"]


def verify_quote(quote, seg_text):
    if not quote:
        return "no_quote", 0.0
    q, t = squash(quote), squash(seg_text)
    if not q:
        return "no_quote", 0.0
    if q in t:
        return "exact", 1.0
    q2, t2 = re.sub(r"[-\u00ad]", "", q), re.sub(r"[-\u00ad]", "", t)
    if q2 and q2 in t2:
        return "exact_dehyphenated", 1.0
    # ellipsis-split quotes
    parts = [squash(p) for p in re.split(r"\.\.\.|\u2026", quote) if squash(p)]
    if len(parts) > 1 and all(p in t for p in parts):
        return "exact_with_ellipsis", 1.0
    sm = difflib.SequenceMatcher(None, q, t, autojunk=False)
    mb = sm.find_longest_match(0, len(q), 0, len(t))
    if len(q) <= 4000 and len(t) <= 20000:
        # best window ratio
        best = 0.0
        L = len(q)
        start = max(0, mb.b - mb.a)
        for off in range(max(0, start - 40), min(len(t), start + 40) + 1, 4):
            w = t[off: off + L]
            if not w:
                continue
            r = difflib.SequenceMatcher(None, q, w, autojunk=False).ratio()
            if r > best:
                best = r
        if best >= 0.9:
            return "approximate", round(best, 3)
        return "not_found", round(best, 3)
    return "not_found", round(mb.size / float(len(q)), 3)


def find_quote_anywhere(kb, quote, prefer_fid=None):
    q = squash(quote)
    if len(q) < 6:
        return None
    hits = [s for s in kb.segments if q in squash(s["text"])]
    if not hits:
        return None
    fst = {f["fid"]: str(f.get("version_status", "")) for f in kb.files}
    rank = lambda st: 0 if st.startswith("current") or st == "standalone" else (1 if st.startswith(("unknown", "reference")) else (3 if st.startswith("duplicate") else 2))
    hits.sort(key=lambda s: (s["fid"] != prefer_fid, rank(fst.get(s["fid"], ""))))
    return hits[0]


def finalize(kb, answers_path, out, work, case):
    ans = read_json(answers_path, None)
    if ans is None:
        sys.exit("ERROR: cannot parse %s as JSON" % answers_path)
    sidx = kb.seg_index()
    fmap = {f["fid"]: f for f in kb.files}
    fam_current = defaultdict(list)
    for f in kb.files:
        if str(f.get("version_status", "")).startswith("current") or f.get("version_status") == "standalone":
            fam_current[f.get("family")].append(f["fid"])
    answers = ans.get("answers", ans if isinstance(ans, list) else [])
    verified = []
    stats = Counter()
    all_sources = {}
    for a in answers:
        a = dict(a)
        claims_out = []
        problems = []
        for c in a.get("claims", []) or []:
            c = dict(c)
            vc = []
            for cit in c.get("citations", []) or []:
                if isinstance(cit, str):
                    cit = {"sid": cit}
                sid = cit.get("sid") or cit.get("seg") or cit.get("segment") or cit.get("id")
                quote = cit.get("quote") or cit.get("text") or ""
                rec = {"sid": sid, "quote": quote}
                seg = kb.segments[sidx[sid]] if sid in sidx else None
                if seg is None and quote:
                    seg = find_quote_anywhere(kb, quote)
                    if seg is not None:
                        rec["sid_corrected_from"] = sid
                        rec["sid"] = sid = seg["sid"]
                if seg is None:
                    rec["check"] = "unknown_segment"
                    stats["unknown_segment"] += 1
                    vc.append(rec)
                    continue
                chk, ratio = verify_quote(quote, seg["text"])
                if chk == "not_found":
                    j = sidx[seg["sid"]]
                    for a_, b_ in ((j, j + 1), (j - 1, j)):
                        if 0 <= a_ and b_ < len(kb.segments) and kb.segments[a_]["fid"] == kb.segments[b_]["fid"]:
                            c2, r2 = verify_quote(quote, kb.segments[a_]["text"] + " " + kb.segments[b_]["text"])
                            if c2 != "not_found" and c2 != "approximate":
                                chk, ratio = "exact_span", 1.0
                                rec["span"] = [kb.segments[a_]["sid"], kb.segments[b_]["sid"]]
                                break
                if chk == "not_found":
                    alt = find_quote_anywhere(kb, quote, prefer_fid=seg["fid"])
                    if alt is not None:
                        rec["sid_corrected_from"] = sid
                        seg = alt
                        rec["sid"] = sid = alt["sid"]
                        chk, ratio = "exact", 1.0
                f = fmap[seg["fid"]]
                rec.update({"check": chk, "match_ratio": ratio, "file": f["path"], "fid": f["fid"],
                            "sha256": f.get("sha256"), "version": f.get("version_label"),
                            "version_status": f.get("version_status"), "family": f.get("family"),
                            "page": seg.get("page"), "para": seg.get("para"), "sub": seg.get("sub"),
                            "lines": seg.get("lines"), "pointer": seg.get("pointer"), "locator": locator(f, seg),
                            "segment_text": short(seg["text"], 600)})
                vs = str(f.get("version_status", ""))
                warn = []
                if vs.startswith(("superseded", "withdrawn")):
                    cur = [x for x in fam_current.get(f.get("family"), []) if x != f["fid"]]
                    warn.append("cites %s version%s" % (vs, (" (current: %s)" % ",".join(cur)) if cur else ""))
                if vs.startswith("duplicate_of"):
                    warn.append("cites a duplicate copy; canonical is %s" % vs.split(":", 1)[1])
                if vs == "draft":
                    warn.append("cites a draft")
                if vs == "backup_copy":
                    warn.append("cites a backup copy - state why it is used (e.g. primary unreadable) and that identity with the primary is asserted, not verified")
                if f.get("access_flags"):
                    warn.append("access flags: %s" % "; ".join(f["access_flags"]))
                if (seg.get("kind") == "ocr"):
                    warn.append("text from OCR - verify visually")
                if warn:
                    rec["warnings"] = warn
                stats[chk] += 1
                all_sources[f["fid"]] = f["path"]
                vc.append(rec)
            ok = [x for x in vc if x.get("check") in OK_CHECKS]
            c["citations"] = vc
            if ok:
                c["verification"] = "verified" if all(x["check"] != "approximate" for x in ok) else "verified_approx"
            else:
                c["verification"] = "uncited" if not vc else "citation_failed"
                if c.get("type") not in ("gap", "missing", "not_in_kb", "meta"):
                    problems.append("claim not backed by a verified quote: %s" % short(c.get("text", ""), 100))
            if ok and all(any(w.startswith("cites superseded") or w.startswith("cites withdrawn") for w in x.get("warnings", [])) for x in ok) and c.get("type") != "history":
                problems.append("claim relies only on superseded/withdrawn versions: %s" % short(c.get("text", ""), 100))
            claims_out.append(c)
        a["claims"] = claims_out
        declared = str(a.get("status") or "").upper()
        if declared not in SUPPORT_LEVELS:
            declared = "PARTIAL" if claims_out else "NOT_IN_KB"
        final = declared
        if declared in ("SUPPORTED", "SUPPORTED_WITH_CAVEAT") and problems:
            final = "PARTIAL" if any(c["verification"].startswith("verified") for c in claims_out) else "NOT_IN_KB"
        if final == "SUPPORTED":
            ws = sorted(set("%s: %s" % (x.get("sid"), w) for c in claims_out if c.get("type") not in ("history", "gap")
                            for x in c["citations"] if x.get("check") in OK_CHECKS
                            for w in x.get("warnings", [])))
            if ws:
                final = "SUPPORTED_WITH_CAVEAT"
                a["downgrade_reasons"] = ws
        a["status_declared"] = declared
        a["status"] = final
        a["verification_problems"] = problems
        if final in ("NOT_IN_KB", "BLOCKED", "PARTIAL", "CONFLICT") and not a.get("missing"):
            a["missing"] = "(agent did not state what is missing - REVIEW)"
        n_ok = sum(1 for c in claims_out for x in c["citations"] if x.get("check") in OK_CHECKS)
        n_all = sum(len(c["citations"]) for c in claims_out)
        a["citation_check"] = {"verified": n_ok, "total": n_all}
        review = []
        cited = set(x.get("sid") for c in claims_out for x in c["citations"])
        for c in claims_out:
            if c.get("type") in ("history", "gap"):
                continue
            for x in c["citations"]:
                if x.get("check") not in ("exact", "exact_with_ellipsis", "approximate") or not re.search(r"\d", x.get("quote", "")):
                    continue
                q = "%s %s" % (a.get("question", ""), c.get("text", ""))
                for h in same_file_related(kb, x["fid"], q, exclude=cited, k=4):
                    if not REVISION_CUE.search(h["text"]):
                        continue
                    review.append("%s may hold a repeat/mean/correction: %s" % (h["sid"], short(h["text"], 160)))
        if review:
            a["review_same_file"] = list(dict.fromkeys(review))[:4]
        verified.append(a)
    # auto-log recoveries: answers that rely on a backup/duplicate of an unusable primary
    logged = set((o.get("op"), o.get("target")) for o in read_ops(work))
    for a in verified:
        for c in a["claims"]:
            for x in c["citations"]:
                if x.get("check") not in OK_CHECKS:
                    continue
                f = fmap.get(x.get("fid"))
                if not f:
                    continue
                prim = [p for p in kb.files if f["fid"] in (p.get("recovery_candidates") or [])]
                for p in prim:
                    key = ("recover_from_copy", p["path"])
                    if key not in logged:
                        log_op(work, "recover_from_copy", p["path"], "recovered",
                               "primary %s is %s; %s used %s (%s, status %s) instead" % (p["fid"], p.get("extract_status"), a.get("qid"), f["fid"], f["path"], f.get("version_status")))
                        logged.add(key)
    ops = read_ops(work)
    issues = kb.meta["issues"]
    blocked = [i for i in issues if i.get("severity") == "error"]
    n_q = len(kb.meta.get("questions") or [])
    answered_ids = set(str(a.get("qid")) for a in verified)
    missing_q = [q["qid"] for q in kb.meta.get("questions") or [] if q["qid"] not in answered_ids]
    run_status = "completed"
    status_reasons = []
    if missing_q:
        status_reasons.append("unanswered questions: %s" % ", ".join(missing_q))
    if any(a.get("verification_problems") for a in verified):
        status_reasons.append("answers with unverified/outdated-only claims: %s" % ", ".join(str(a.get("qid")) for a in verified if a.get("verification_problems")))
    if stats.get("unknown_segment") or stats.get("not_found"):
        status_reasons.append("citations failed verification: %d" % (stats.get("unknown_segment", 0) + stats.get("not_found", 0)))
    blk = [str(a.get("qid")) for a in verified if a["status"] in ("BLOCKED", "PARTIAL")]
    if blk:
        status_reasons.append("questions blocked or only partly answerable: %s" % ", ".join(blk))
    if status_reasons:
        run_status = "partial"
    cav = [str(a.get("qid")) for a in verified if a["status"] in ("SUPPORTED_WITH_CAVEAT", "CONFLICT")]
    if cav:
        status_reasons.append("note (status not lowered): answered with caveat/conflict - read 'missing' and warnings: %s" % ", ".join(cav))
    if not kb.files:
        run_status = "failed"
    uncertainty = []
    for a in verified:
        if a["status"] != "SUPPORTED":
            uncertainty.append({"qid": a.get("qid"), "level": a["status"], "missing": a.get("missing"),
                                "problems": a.get("verification_problems")})
    for i in issues:
        if i.get("severity") in ("error", "warn"):
            uncertainty.append({"scope": i.get("path") or i.get("family"), "level": "BLOCKED" if i.get("severity") == "error" else "CAVEAT",
                                "type": i["type"], "detail": i.get("detail")})
    sources = []
    for fid, path in sorted(all_sources.items()):
        f = fmap[fid]
        sources.append({"fid": fid, "path": path, "sha256": f.get("sha256"), "version": f.get("version_label"),
                        "version_status": f.get("version_status"), "family": f.get("family")})
    rows = manifest_rows(kb)
    auto = {
        "answers": verified,
        "inventory": rows,
        "versions": [{"family": fam["family"], "order_old_to_new": fam["order_old_to_new"], "basis": fam["order_basis"],
                      "members": [{"fid": x, "path": fmap[x]["path"], "version": fmap[x].get("version_label"),
                                   "status": fmap[x].get("version_status"), "reasons": fmap[x].get("status_reasons")}
                                  for x in fam["members"]]} for fam in kb.meta["families"]],
        "duplicates": kb.meta["duplicate_groups"],
        "metadata": [{"fid": f["fid"], "path": f["path"], "declared": f.get("declared_metadata"),
                      "doc_meta": (f.get("extract_info") or {}).get("doc_meta")} for f in kb.files],
        "permissions": [{"fid": f["fid"], "path": f["path"], "mode": f.get("mode"), "readable": f.get("readable"),
                         "access_flags": f.get("access_flags")} for f in kb.files],
        "hashes": {f["path"]: f.get("sha256") for f in kb.files},
        "issues": issues,
        "uncertainty": uncertainty,
        "operations": ops,
        "sources": sources,
        "citations": [dict(x, qid=a.get("qid")) for a in verified for c in a["claims"] for x in c["citations"]],
        "conflicts": [i for i in issues if "conflict" in i["type"] or "mismatch" in i["type"]] +
                     [{"qid": a.get("qid"), "detail": a.get("missing")} for a in verified if a["status"] == "CONFLICT"],
        "skipped": [i for i in issues if i.get("severity") == "error"],
        "directories": kb.meta["directories"],
    }
    keymap = [
        ("permissions", r"permission|access|\u6743\u9650"),
        ("hashes", r"hash|checksum|sha|\u54c8\u5e0c|\u6821\u9a8c"),
        ("duplicates", r"duplicat|dedup|alias|\u91cd\u590d|\u522b\u540d"),
        ("conflicts", r"conflict|\u51b2\u7a81|contradict|\u77db\u76fe"),
        ("versions", r"version|lineage|supersed|\u7248\u672c"),
        ("metadata", r"metadata|\u5143\u6570\u636e"),
        ("directories", r"director|folder|tree|\u76ee\u5f55\u5c42\u7ea7"),
        ("skipped", r"skip|fail|error|\u8df3\u8fc7|\u5931\u8d25"),
        ("operations", r"operation|log|change|recover|repair|action|record|\u64cd\u4f5c|\u53d8\u66f4|\u6062\u590d|\u4fee\u590d|\u8bb0\u5f55"),
        ("uncertainty", r"uncertain|risk|limit|gap|missing|caveat|confidence|\u4e0d\u786e\u5b9a|\u7f3a|\u5c40\u9650"),
        ("citations", r"citation|evidence|quote|\u5f15\u7528|\u8bc1\u636e"),
        ("sources", r"source|reference|provenance|\u6765\u6e90"),
        ("answers", r"answer|qa|question|response|\u56de\u7b54|\u95ee\u7b54|\u7b54\u6848"),
        ("inventory", r"inventor|manifest|file|catalog|index|list|\u6e05\u5355|\u76ee\u5f55|\u6587\u4ef6|\u7d22\u5f15"),
    ]
    provided = ans.get("contract") or ans.get("contract_fields") or {}
    result = {"case_id": provided.get("case_id") or ans.get("case_id") or kb.meta.get("case_id")}
    filled_by = {}
    for k, desc in kb.meta.get("contract_fields") or []:
        if k == "case_id":
            continue
        if k in provided:
            result[k] = provided[k]
            filled_by[k] = "agent"
            continue
        if k.lower() in ("status", "run_status", "state", "\u72b6\u6001"):
            result[k] = run_status
            filled_by[k] = "auto:run_status"
            continue
        hit = None
        for key, pat in keymap:
            if re.search(pat, k, re.I):
                hit = key
                break
        if hit is None:
            for key, pat in keymap:
                if re.search(pat, str(desc), re.I):
                    hit = key
                    break
        if hit:
            result[k] = auto[hit]
            filled_by[k] = "auto:%s" % hit
        else:
            result[k] = None
            filled_by[k] = "UNFILLED"
    for k, v in provided.items():
        if k not in result:
            result[k] = v
            filled_by[k] = "agent(extra)"
    # always-present honest fields (do not clobber contract fields)
    std = {"status": run_status, "answers": verified, "sources": sources, "uncertainty": uncertainty,
           "change_records": ops, "issues": issues}
    for k, v in std.items():
        if k not in result:
            result[k] = v
    result["run"] = {
        "tool": "kbqa.py %s" % VERSION, "finalized_at": now_iso(), "kb_built_at": kb.meta["built_at"],
        "library_root": kb.meta["library_root"], "n_files": len(kb.files), "n_segments": len(kb.segments),
        "n_questions_in_case": n_q, "unanswered_questions": missing_q, "citation_stats": dict(stats),
        "status_reasons": status_reasons or ["all questions answered with verified evidence or an explicit NOT_IN_KB/CONFLICT"],
        "blocked_files": [i.get("path") for i in blocked], "contract_fill": filled_by,
        "artifacts": ["result.json", "report.md", "kb_manifest.csv", "kb_manifest.json", "SHA256SUMS.txt",
                      "kb_segments.jsonl", "answers_verified.json", "operations_log.jsonl", "evidence_packs.json"],
        "reproduce": "python3 <skill>/scripts/kbqa.py run --case %s && python3 <skill>/scripts/kbqa.py finalize --answers %s" % (
            kb.meta.get("case_path"), answers_path),
        "limits": ans.get("limits") or "Answers are limited to readable text in the library; unreadable/restricted files are listed under issues and were not used.",
    }
    result["_finalized"] = True
    write_artifacts(kb, out)
    write_json(os.path.join(out, "answers_verified.json"), verified)
    with io.open(os.path.join(out, "operations_log.jsonl"), "w", encoding="utf-8") as f:
        for o in ops:
            f.write(json.dumps(o, ensure_ascii=False) + "\n")
    write_json(os.path.join(out, "result.json"), result)
    write_text(os.path.join(out, "report.md"), render_report(kb, verified, result))
    log_op(work, "finalize", "result.json", "ok", "status=%s citations=%s" % (run_status, dict(stats)))
    return result


def render_report(kb, verified, result):
    L = ["# Knowledge-base QA report", "",
         "case_id: `%s`  |  status: **%s**  |  generated: %s  |  tool: kbqa.py %s" % (result.get("case_id"), result["run"] and result.get("status"), now_iso(), VERSION), "",
         "Locator format: `FID path | ver=<version> | status=<version status> | p.<page> | para <n> | L<lines> | sha256:<12>`", ""]
    L.append("## Answers")
    for a in verified:
        L.append("")
        L.append("### %s - %s" % (a.get("qid"), a.get("question", "")))
        L.append("")
        L.append("**Status:** %s%s" % (a["status"], (" (declared %s)" % a["status_declared"]) if a["status_declared"] != a["status"] else ""))
        L.append("")
        L.append(a.get("answer", ""))
        for i, c in enumerate(a["claims"], 1):
            L.append("")
            L.append("%d. %s  _[%s]_" % (i, c.get("text", ""), c.get("verification")))
            for x in c["citations"]:
                L.append("   - `%s` %s  \n     > %s%s" % (x.get("sid"), x.get("locator", "(unresolved)"), short(x.get("quote", ""), 300),
                                                     ("  \n     WARN: " + "; ".join(x["warnings"])) if x.get("warnings") else ""))
        if a.get("missing"):
            L.append("")
            L.append("**Missing / needed:** %s" % a["missing"])
        if a.get("verification_problems"):
            L.append("")
            L.append("**Verifier problems:** " + "; ".join(a["verification_problems"]))
    L += ["", "## Library inventory", "", "| fid | path | format | status | family | version | version_status | sha256 |", "|-|-|-|-|-|-|-|-|"]
    for f in kb.files:
        L.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (f["fid"], f["path"], (f.get("extract_info") or {}).get("format", f.get("ext")),
                                                                f.get("extract_status"), f.get("family"), f.get("version_label") or "-",
                                                                f.get("version_status"), (f.get("sha256") or "")[:12]))
    L += ["", "## Issues (skipped / failed / conflicts)", ""]
    for i in kb.meta["issues"]:
        L.append("- [%s] %s `%s` %s" % (i.get("severity"), i["type"], i.get("path", i.get("family", "")), i.get("detail", "")))
    L += ["", "## Reproduce", "", "```", result["run"]["reproduce"], "```", ""]
    return "\n".join(L)


# --------------------------------------------------------------------------
# organize (repaired copy)
# --------------------------------------------------------------------------

def organize(kb, dest, work):
    if not os.path.isdir(dest):
        os.makedirs(dest)
    index = []
    for f in kb.files:
        if f.get("inline") or not f.get("abs_path"):
            continue
        vs = str(f.get("version_status", "unknown"))
        fam = f.get("family") or "D00"
        if vs.startswith("duplicate_of"):
            log_op(work, "dedupe_skip_copy", f["path"], "skipped", "duplicate of %s; recorded in index only" % vs.split(":", 1)[1])
            index.append({"fid": f["fid"], "src": f["path"], "dst": None, "status": vs})
            continue
        if not f.get("readable", True) or f.get("extract_status") in ("permission_denied", "read_error", "broken_symlink", "stat_failed"):
            log_op(work, "copy", f["path"], "failed", "source not readable: %s" % f.get("extract_status"))
            index.append({"fid": f["fid"], "src": f["path"], "dst": None, "status": "not_copied_unreadable"})
            continue
        if f.get("role") and f.get("role") != "content":
            bucket = "_admin"
        elif f.get("access_flags"):
            bucket = "restricted"
        else:
            bucket = "current" if vs.startswith("current") or vs == "standalone" else ("archive" if vs.startswith(("superseded", "withdrawn")) else ("drafts" if vs == "draft" else "unclassified"))
        sub = os.path.join(dest, fam, bucket)
        if not os.path.isdir(sub):
            os.makedirs(sub)
        dst = os.path.join(sub, f["name"])
        if os.path.exists(dst):
            dst = os.path.join(sub, "%s__%s" % (f["fid"], f["name"]))
        try:
            shutil.copy2(f["abs_path"], dst)
            h = sha256_file(dst)
            ok = h == f.get("sha256")
            log_op(work, "copy", f["path"], "ok" if ok else "failed", "-> %s ; sha256 %s" % (os.path.relpath(dst, dest), "verified" if ok else "MISMATCH"))
            index.append({"fid": f["fid"], "src": f["path"], "dst": os.path.relpath(dst, dest).replace(os.sep, "/"), "status": vs, "sha256": h, "verified": ok})
        except Exception as e:
            log_op(work, "copy", f["path"], "failed", str(e)[:200])
            index.append({"fid": f["fid"], "src": f["path"], "dst": None, "status": "copy_failed"})
    write_json(os.path.join(dest, "INDEX.json"), {"generated_at": now_iso(), "entries": index, "families": kb.meta["families"]})
    log_op(work, "write_index", os.path.join(dest, "INDEX.json"), "ok", "%d entries" % len(index))
    return index


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def cmd_run(a):
    case = a.case if a.case and os.path.exists(a.case) else None
    task = a.task
    if not task:
        for c in ([os.path.join(os.path.dirname(case), "task.md")] if case else []) + ["/input/task.md", "task.md"]:
            if os.path.exists(c):
                task = c
                break
    if not case and not a.root:
        sys.exit("ERROR: no case.json at %s and no --root given" % a.case)
    kb, case_obj = build_kb(case, task, a.work, a.out, a.root, a.overrides, a.ocr_pages)
    log_op(a.work, "build_index", kb.meta["library_root"], "ok", "%d files, %d segments, %d issues" % (len(kb.files), len(kb.segments), len(kb.meta["issues"])))
    evidence = {}
    for q in kb.meta["questions"]:
        evidence[q["qid"]] = search_kb(kb, q["question"], k=a.k)
        q["coverage"] = coverage(kb, q["question"])
        best = next((h for h in evidence[q["qid"]] if not str(h["version_status"]).startswith(("superseded", "withdrawn", "draft", "duplicate", "reference")) and not h.get("access_flags")), None)
        if best:
            shown = set(h["sid"] for h in evidence[q["qid"]][:5])
            q["same_file_more"] = [{"sid": h["sid"], "text": h["text"], "file": h["file"]} for h in same_file_related(kb, best["fid"], q["question"], exclude=shown, k=8) if REVISION_CUE.search(h["text"])][:3]
    write_json(os.path.join(a.work, "kb", "evidence.json"), {"questions": kb.meta["questions"], "evidence": evidence})
    write_artifacts(kb, a.out, evidence)
    skeleton_result(kb, a.out, case_obj)
    print_summary(kb, evidence, a.out)


def cmd_search(a):
    kb = KB.load(a.work)
    ff = set(x.strip() for x in a.files.split(",")) if a.files else None
    if ff:
        ff = set(f["fid"] for f in kb.files if f["fid"] in ff or any(x in f["path"] for x in ff))
    hits = search_kb(kb, a.query, k=(200 if a.by_file else a.k), include_dups=a.dups, fid_filter=ff, all_versions=not a.current_only)
    if a.by_file:
        agg = {}
        for h in hits:
            g = agg.setdefault(h["fid"], {"fid": h["fid"], "file": h["file"], "version": h["version"], "status": h["version_status"],
                                          "access": h.get("access_flags"), "scores": [], "sids": []})
            g["scores"].append(h["score"])
            g["sids"].append(h["sid"])
        rows = sorted(agg.values(), key=lambda g: -(sum(sorted(g["scores"], reverse=True)[:3])))[: a.k]
        for g in rows:
            print("%s %s | ver=%s | status=%s%s | score=%.2f | best: %s" % (g["fid"], g["file"], g["version"] or "-", g["status"],
                  " | ACCESS:" + ";".join(g["access"]) if g["access"] else "", sum(sorted(g["scores"], reverse=True)[:3]), ", ".join(g["sids"][:4])))
        if not rows:
            print("(no files match)")
        log_op(a.work, "search_by_file", a.query, "ok", "%d files" % len(rows))
        return
    if a.json:
        print(json.dumps(hits, ensure_ascii=False, indent=1))
    else:
        print_hits(hits, a.maxlen)
        if not hits:
            print("(no hits) - try other wording/synonyms/English+Chinese, or report NOT_IN_KB with what is missing")
    log_op(a.work, "search", a.query, "ok", "%d hits" % len(hits))


def cmd_show(a):
    kb = KB.load(a.work)
    sidx = kb.seg_index()
    for sid in a.sids:
        if sid not in sidx:
            # allow file id -> print all segments of the file (bounded)
            f = kb.file_by_id(sid)
            if f:
                print("=== %s %s (%s) status=%s" % (f["fid"], f["path"], f.get("extract_status"), f.get("version_status")))
                for s in [x for x in kb.segments if x["fid"] == sid][: a.max_segs]:
                    print("[%s] %s" % (s["sid"], s["text"]))
                continue
            print("!! unknown segment %s" % sid)
            continue
        i = sidx[sid]
        lo, hi = max(0, i - a.context), min(len(kb.segments), i + a.context + 1)
        for j in range(lo, hi):
            s = kb.segments[j]
            if s["fid"] != kb.segments[i]["fid"]:
                continue
            f = kb.file_by_id(s["fid"])
            mark = ">>" if j == i else "  "
            print("%s [%s] @ %s\n%s\n" % (mark, s["sid"], locator(f, s), s["text"]))


def inline_diff(a, b):
    tok = re.compile(r"[\u3400-\u9fff\uff00-\uffef\u3000-\u303f]|[^\s\u3400-\u9fff\uff00-\uffef\u3000-\u303f]+|\s+")
    ta, tb = tok.findall(a), tok.findall(b)
    sm = difflib.SequenceMatcher(None, ta, tb, autojunk=False)
    out = []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            seg = "".join(ta[i1:i2])
            out.append(seg if len(seg) <= 24 else seg[:10] + "\u2026" + seg[-10:])
        else:
            if i2 > i1:
                out.append("[-%s-]" % "".join(ta[i1:i2]))
            if j2 > j1:
                out.append("{+%s+}" % "".join(tb[j1:j2]))
    return "".join(out)


def cmd_diff(a):
    kb = KB.load(a.work)

    def fid_of(x):
        for f in kb.files:
            if x in (f["fid"], f["path"], f["name"]):
                return f["fid"]
        sys.exit("unknown file %s" % x)
    A, B = fid_of(a.a), fid_of(a.b)
    sa = [s for s in kb.segments if s["fid"] == A]
    sb = [s for s in kb.segments if s["fid"] == B]
    ta = [norm_text(s["text"]) for s in sa]
    tb = [norm_text(s["text"]) for s in sb]
    sm = difflib.SequenceMatcher(None, ta, tb, autojunk=False)
    print("diff %s (%s) -> %s (%s)" % (A, kb.file_by_id(A)["path"], B, kb.file_by_id(B)["path"]))
    n = 0
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            continue
        n += 1
        if op == "replace" and (i2 - i1) == (j2 - j1):
            for x, y in zip(range(i1, i2), range(j1, j2)):
                print("~ %s -> %s : %s" % (sa[x]["sid"], sb[y]["sid"], short(inline_diff(sa[x]["text"], sb[y]["text"]), 500)))
        else:
            for x in range(i1, i2):
                print("- %s : %s" % (sa[x]["sid"], short(sa[x]["text"], 300)))
            for y in range(j1, j2):
                print("+ %s : %s" % (sb[y]["sid"], short(sb[y]["text"], 300)))
    if n == 0:
        print("(no paragraph-level differences)")
    log_op(a.work, "diff", "%s..%s" % (A, B), "ok", "%d changed blocks" % n)


def cmd_log(a):
    rec = log_op(a.work, a.op, a.target, a.status, a.detail or "")
    print(json.dumps(rec, ensure_ascii=False))


def cmd_organize(a):
    kb = KB.load(a.work)
    idx = organize(kb, a.dest, a.work)
    print("organized %d entries into %s (see INDEX.json); operations logged" % (len(idx), a.dest))


def cmd_finalize(a):
    kb = KB.load(a.work)
    res = finalize(kb, a.answers, a.out, a.work, None)
    r = res["run"]
    print("result.json written: status=%s  citations=%s  unanswered=%s" % (res.get("status"), r["citation_stats"], r["unanswered_questions"]))
    print("status reasons: %s" % "; ".join(r.get("status_reasons", [])))
    for ans in res.get("answers") or []:
        if not isinstance(ans, dict):
            continue
        print("- %s: %s (verified %s/%s)%s" % (ans.get("qid"), ans.get("status"), ans["citation_check"]["verified"], ans["citation_check"]["total"],
                                             ("  PROBLEMS: " + " | ".join(ans["verification_problems"])) if ans.get("verification_problems") else ""))
        for rv in ans.get("review_same_file") or []:
            print("    REVIEW (same file, not cited): %s" % rv)
        if ans.get("downgrade_reasons"):
            print("    downgraded to %s because: %s" % (ans["status"], " | ".join(ans["downgrade_reasons"])[:400]))
    unf = [k for k, v in r["contract_fill"].items() if v == "UNFILLED"]
    if unf:
        print("!! contract fields not filled (add them under \"contract\" in answers.json): %s" % ", ".join(unf))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--work", default=os.environ.get("KBQA_WORK", DEFAULT_WORK))
    p.add_argument("--out", default=os.environ.get("KBQA_OUT", DEFAULT_OUT))
    common = argparse.ArgumentParser(add_help=False)  # also accept --work/--out after the sub-command
    common.add_argument("--work", default=argparse.SUPPRESS)
    common.add_argument("--out", default=argparse.SUPPRESS)
    _orig = argparse._SubParsersAction.add_parser

    sp = p.add_subparsers(dest="cmd")

    def _add(name, **kw):
        kw.setdefault("parents", [common])
        return _orig(sp, name, **kw)
    sp.add_parser = _add
    r = sp.add_parser("run", help="build inventory/index + evidence packs")
    r.add_argument("--case", default=DEFAULT_CASE)
    r.add_argument("--task", default=None)
    r.add_argument("--root", action="append", help="extra library root (repeatable)")
    r.add_argument("--overrides", default=None, help="JSON {family:{file:fam}, status:{file:status}, version:{file:v}}")
    r.add_argument("--ocr-pages", type=int, default=12)
    r.add_argument("-k", type=int, default=6)
    s = sp.add_parser("search")
    s.add_argument("query")
    s.add_argument("-k", type=int, default=8)
    s.add_argument("--files", help="comma list of fids or path substrings")
    s.add_argument("--current-only", action="store_true")
    s.add_argument("--dups", action="store_true", help="include duplicate copies")
    s.add_argument("--json", action="store_true")
    s.add_argument("--maxlen", type=int, default=320)
    s.add_argument("--by-file", action="store_true", help="rank files (for 'which documents mention X' requests)")
    sh = sp.add_parser("show")
    sh.add_argument("sids", nargs="+")
    sh.add_argument("--context", type=int, default=1)
    sh.add_argument("--max-segs", type=int, default=80)
    d = sp.add_parser("diff")
    d.add_argument("a")
    d.add_argument("b")
    lg = sp.add_parser("log")
    lg.add_argument("--op", required=True)
    lg.add_argument("--target", required=True)
    lg.add_argument("--status", default="ok", choices=["ok", "failed", "skipped", "conflict", "recovered", "info"])
    lg.add_argument("--detail", default="")
    o = sp.add_parser("organize")
    o.add_argument("--dest", default=None)
    f = sp.add_parser("finalize")
    f.add_argument("--answers", default=None)
    a = p.parse_args(argv)
    if a.cmd == "organize" and not a.dest:
        a.dest = os.path.join(a.out, "library_organized")
    if a.cmd == "finalize" and not a.answers:
        a.answers = os.path.join(a.work, "answers.json")
    fn = {"run": cmd_run, "search": cmd_search, "show": cmd_show, "diff": cmd_diff, "log": cmd_log,
          "organize": cmd_organize, "finalize": cmd_finalize}.get(a.cmd)
    if not fn:
        p.print_help()
        return 2
    fn(a)
    return 0


if __name__ == "__main__":
    sys.exit(main())
