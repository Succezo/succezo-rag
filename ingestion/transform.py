"""Professional-grade ETL / transformation stage between ingestion and
the RAG pipeline (v1.18).

The old cleaning step (``ingestion.cleaning.clean_text``, version 3)
is kept byte-for-byte for its existing callers and tests. This module
is the production stage that runs on every ingest instead: the same
no-loss contract (the original artifact is retained untouched; the
transform only affects the retrieval copy), but with a real staged
pipeline, per-stage before/after statistics, retrieval enrichment,
and a transparent quality score.

Stages (each recorded in the report with units in/out and chars
in/out, so the UI can show exactly what changed and where):
  1. normalize  — NFKC unicode, common mojibake repair, line-ending
     normalisation, whitespace collapse (code/table units exempt),
     plus opt-in typographic normalisation (control chars, HTML
     entities/tags, smart quotes/dashes, bullets, line-break
     hyphenation, repeated punctuation, URLs, case, accents).
  2. structure  — code-fence-aware unit splitting (fenced blocks stay
     one verbatim unit when preserve_code), consecutive pipe-table
     rows grouped into one unit (or linearized to sentences when
     table_linearize), heading detection (markdown, setext,
     ALL-CAPS) building the document outline.
  3. split      — paragraphs longer than max_paragraph_chars cut at
     sentence boundaries (off by default).
  4. boilerplate — nav/cookie/back-to-top lines and page markers
     dropped (whole units and lines), plus admin-supplied custom
     regex patterns.
  5. filter     — paragraphs shorter than min_paragraph_chars /
     min_paragraph_words dropped (code/table/heading units exempt;
     defaults are 0, i.e. off); opt-in drops for code blocks,
     tables, and trailing references/bibliography sections.
  6. dedup      — exact-duplicate units dropped; near-duplicate
     paragraphs dropped at shingle Jaccard >= threshold (first
     occurrence kept; comparison capped at NEAR_DUP_MAX_PARAS, and
     content past the cap is preserved, dedup just degrades).
  7. redact     — opt-in PII redaction with labelled placeholders
     (same conservative patterns as cleaning.py; counts reported),
     selectable per kind (email/phone/ssn/card) and per mode
     (redact to a placeholder, or remove entirely).

Enrichment (for better retrieval, computed deterministically — no
model call, so a re-run with the same profile reproduces the same
output byte-for-byte, which is what makes rollback sound):
  - keywords: top-N terms by frequency (stopwords removed, ties
    broken alphabetically, so the list is stable).
  - outline: detected headings with levels, in document order.
  - reading: word/sentence counts, average sentence length.
  - quality: a 0-100 score with a grade and a per-factor breakdown
    (see _quality()). The score describes the retrieval copy, not
    the source: a low score means "this document needed heavy
    repair", never "this document is unimportant".

Versioning: the report carries transform_version ("5") and, when the
caller resolved a named profile, the profile name + version. The
pipeline stores the full report in the document metadata and one row
per transform in transform_history, so any document can be traced to
the exact profile version that produced its chunks, re-run under a
new profile (retransform), or rolled back by re-running a recorded
profile version (deterministic, so rollback reproduces the chunks).
"""
from __future__ import annotations
import hashlib
import html as _html
import re
import unicodedata
from collections import Counter

from common.errors import RagosError
from common.util import TOKEN_RE, STOP
from ingestion.cleaning import (
    BOILERPLATE, NEAR_DUP_MAX_PARAS, PII_PATTERNS, jaccard, shingles,
    guess_language,
)

TRANSFORM_VERSION = "5"

# Option schema: validate_cleaning_opts rejects unknown keys and
# wrong types with 400 — a typo'd option must never silently become
# a default. New options default to OFF (or to a no-op for plain
# text) so enabling the v1.19 set never changes a v1.18 ingest
# unless an admin opts in. The two exceptions are safe no-ops for
# normal text: control-character stripping and HTML-entity decoding.
_BOOL_KEYS = ("normalize_unicode", "normalize_whitespace", "strip_boilerplate",
              "remove_duplicate_paragraphs", "preserve_code", "redact_pii",
              "group_table_rows", "extract_outline", "remove_control_chars",
              "decode_html_entities", "strip_html_tags", "normalize_quotes",
              "normalize_bullets", "fix_hyphenation", "collapse_repeated_punctuation",
              "strip_urls", "lowercase_text", "strip_accents", "strip_code_blocks",
              "strip_tables", "table_linearize", "strip_heading_markers",
              "remove_reference_section")
_PII_KINDS = ("email", "phone", "ssn", "card")
_QUALITY_WEIGHT_KEYS = ("chars_removed", "duplication", "fragmentation", "redaction", "structure")
DEFAULT_CLEANING_OPTS = {
    "normalize_unicode": True, "normalize_whitespace": True,
    "strip_boilerplate": True, "remove_duplicate_paragraphs": True,
    "near_dup_threshold": 0.9, "preserve_code": True, "redact_pii": False,
    "min_paragraph_chars": 0, "min_paragraph_words": 0,
    "group_table_rows": True, "extract_outline": True, "keyword_count": 10,
    "remove_control_chars": True, "decode_html_entities": True, "strip_html_tags": False,
    "normalize_quotes": False, "normalize_bullets": False, "fix_hyphenation": False,
    "collapse_repeated_punctuation": False, "strip_urls": False, "lowercase_text": False,
    "strip_accents": False, "strip_code_blocks": False, "strip_tables": False,
    "table_linearize": False, "strip_heading_markers": False, "remove_reference_section": False,
    "pii_kinds": ["email", "phone", "ssn", "card"], "pii_mode": "redact",
    "custom_boilerplate_patterns": [], "max_paragraph_chars": 0,
    "outline_max_headings": 50, "keyword_min_length": 3,
    "quality_weights": {"chars_removed": 30, "duplication": 20, "fragmentation": 10,
                        "redaction": 10, "structure": 5},
}

_PAGE_MARKER = re.compile(r"^(page \d+( of \d+)?|continued( on next page)?)$", re.I)
_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_SETEXT = re.compile(r"^(=+|-+)\s*$")
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_cleaning_opts(opts):
    """Validate a caller-supplied cleaning dict; returns a cleaned copy
    with only known keys, or raises RagosError 400."""
    if opts is None:
        return {}
    if not isinstance(opts, dict):
        raise RagosError("validation", "cleaning must be an object", 400)
    out = {}
    for key, value in opts.items():
        if key in _BOOL_KEYS:
            if not isinstance(value, bool):
                raise RagosError("validation", f"cleaning.{key} must be a boolean", 400)
            out[key] = value
        elif key == "near_dup_threshold":
            if not _is_num(value) or not 0 <= value <= 1:
                raise RagosError("validation", "cleaning.near_dup_threshold must be a number 0..1", 400)
            out[key] = float(value)
        elif key in ("min_paragraph_chars", "min_paragraph_words", "max_paragraph_chars"):
            if not _is_int(value) or value < 0:
                raise RagosError("validation", f"cleaning.{key} must be an integer >= 0", 400)
            out[key] = value
        elif key == "keyword_count":
            if not _is_int(value) or not 0 <= value <= 50:
                raise RagosError("validation", "cleaning.keyword_count must be an integer 0..50", 400)
            out[key] = value
        elif key == "keyword_min_length":
            if not _is_int(value) or not 1 <= value <= 20:
                raise RagosError("validation", "cleaning.keyword_min_length must be an integer 1..20", 400)
            out[key] = value
        elif key == "outline_max_headings":
            if not _is_int(value) or not 0 <= value <= 200:
                raise RagosError("validation", "cleaning.outline_max_headings must be an integer 0..200", 400)
            out[key] = value
        elif key == "pii_mode":
            if value not in ("redact", "remove"):
                raise RagosError("validation", "cleaning.pii_mode must be redact or remove", 400)
            out[key] = value
        elif key == "pii_kinds":
            if not isinstance(value, list) or not value or \
                    any(not isinstance(k, str) or k not in _PII_KINDS for k in value):
                raise RagosError("validation", "cleaning.pii_kinds must be a non-empty list of email/phone/ssn/card", 400)
            out[key] = list(dict.fromkeys(value))
        elif key == "custom_boilerplate_patterns":
            if not isinstance(value, list) or len(value) > 50 or \
                    any(not isinstance(p, str) or len(p) > 500 for p in value):
                raise RagosError("validation", "cleaning.custom_boilerplate_patterns must be a list of at most 50 regex strings (each <= 500 chars)", 400)
            for p in value:
                try:
                    re.compile(p)
                except re.error as e:
                    raise RagosError("validation", f"cleaning.custom_boilerplate_patterns: invalid regex {p!r}: {e}", 400)
            out[key] = list(value)
        elif key == "quality_weights":
            if not isinstance(value, dict) or \
                    any(k not in _QUALITY_WEIGHT_KEYS or not _is_num(v) or not 0 <= v <= 100
                        for k, v in value.items()):
                raise RagosError("validation", "cleaning.quality_weights keys must be chars_removed/duplication/fragmentation/redaction/structure with values 0..100", 400)
            out[key] = dict(value)
        else:
            raise RagosError("validation", f"unknown cleaning option: {key}", 400)
    return out


def _is_heading(line):
    """Return (level, title) if the line is a heading, else None.
    Markdown (#), setext handled by the caller (needs the next line),
    ALL-CAPS short lines (a common export/OCR heading shape)."""
    m = _MD_HEADING.match(line)
    if m:
        return len(m.group(1)), m.group(2)
    s = line.strip()
    if 3 <= len(s) <= 80 and any(c.isalpha() for c in s) and s == s.upper() \
            and not _TABLE_ROW.match(s) and not s.endswith((".", ",", ";", ":")):
        return 2, s
    return None


def _split_units(text, o):
    """Split raw text into units. A unit is {text, kind, heading}.
    kind: paragraph | code | table | heading. Fenced code blocks stay
    one verbatim unit (when preserve_code); consecutive pipe-table
    rows group into one unit (when group_table_rows); setext headings
    (a line followed by === or ---) become heading units."""
    lines = text.split("\n")
    units = []
    buf, in_fence = [], False
    i = 0
    while i < len(lines):
        line = lines[i]
        if o["preserve_code"] and line.strip().startswith("```"):
            if in_fence:
                buf.append(line)
                units.append({"text": "\n".join(buf).strip(), "kind": "code", "heading": None})
                buf, in_fence = [], False
            else:
                if buf:
                    units.append({"text": "\n".join(buf).strip(), "kind": "paragraph", "heading": None})
                    buf = []
                buf, in_fence = [line], True
            i += 1
            continue
        if in_fence:
            buf.append(line)
            i += 1
            continue
        if o["group_table_rows"] and _TABLE_ROW.match(line):
            if buf:
                units.append({"text": "\n".join(buf).strip(), "kind": "paragraph", "heading": None})
                buf = []
            tbl = [line]
            i += 1
            while i < len(lines) and _TABLE_ROW.match(lines[i]):
                tbl.append(lines[i])
                i += 1
            units.append({"text": "\n".join(t.strip() for t in tbl), "kind": "table", "heading": None})
            continue
        if not line.strip():
            if buf:
                units.append({"text": "\n".join(buf).strip(), "kind": "paragraph", "heading": None})
                buf = []
            i += 1
            continue
        # Setext heading: this line + an === / --- underline.
        if o["extract_outline"] and i + 1 < len(lines) and _SETEXT.match(lines[i + 1].strip()) \
                and line.strip() and not _TABLE_ROW.match(line):
            if buf:
                units.append({"text": "\n".join(buf).strip(), "kind": "paragraph", "heading": None})
                buf = []
            units.append({"text": line.strip(), "kind": "heading",
                          "heading": (1 if lines[i + 1].strip().startswith("=") else 2, line.strip())})
            i += 2
            continue
        if o["extract_outline"]:
            h = _is_heading(line.strip())
            if h and not buf:
                units.append({"text": line.strip(), "kind": "heading", "heading": h})
                i += 1
                continue
        buf.append(line)
        i += 1
    if buf:
        kind = "code" if in_fence else "paragraph"
        units.append({"text": "\n".join(buf).strip(), "kind": kind, "heading": None})
    return [u for u in units if u["text"]]


def _words(text):
    return len(text.split())


_BULLET_LEAD = re.compile(r"^\s*[•◦▪–—]\s+")
_ASTERISK_BULLET = re.compile(r"^\s*\*\s+")
_HTML_TAG = re.compile(r"</?[A-Za-z][^>]{0,500}>")
_URL = re.compile(r"https?://\S+|www\.\S+")
_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+")
_REF_HEADINGS = {"references", "bibliography", "works cited", "reference"}


def _strip_accents(text):
    decomposed = unicodedata.normalize("NFKD", text)
    return unicodedata.normalize("NFC", "".join(c for c in decomposed
                                                if unicodedata.category(c) != "Mn"))


def _redact_selected(text, kinds, mode):
    """PII handling with kind selection + mode. mode=redact replaces
    with a labelled placeholder (readable, visibly removed);
    mode=remove deletes the value entirely. Returns (text, counts,
    matched_chars) — matched_chars is the length of the original
    values, which is the honest redaction measure in both modes (a
    placeholder can be longer than the value it replaces)."""
    counts = {}
    matched_chars = 0
    for kind, pat in PII_PATTERNS:
        if kind not in kinds:
            continue
        matched_chars += sum(len(m.group(0)) for m in pat.finditer(text))
        if mode == "remove":
            text, n = pat.subn("", text)
        else:
            text, n = pat.subn(f"[REDACTED:{kind.upper()}]", text)
        if n:
            counts[kind] = n
    return text, counts, matched_chars


def _linearize_table(unit_text):
    """Pipe table -> one 'header: value; header: value' line per data
    row. Rows are split on pipes; the separator row (---) is skipped;
    short rows are padded so columns always line up with headers."""
    rows = []
    for line in unit_text.split("\n"):
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if cells and all(set(c) <= set("-: ") and c for c in cells):
            continue  # separator row
        rows.append(cells)
    if len(rows) < 2:
        return unit_text
    headers = rows[0]
    out = []
    for row in rows[1:]:
        row = (row + [""] * len(headers))[:len(headers)]
        out.append("; ".join(f"{h}: {v}" for h, v in zip(headers, row) if h))
    return "\n".join(out) if out else unit_text


def _split_long(unit_text, max_chars):
    """Split a paragraph at sentence boundaries into pieces of at
    most max_chars. A single over-long sentence stays whole (never
    cut mid-sentence)."""
    sentences = [s for s in _SENT_SPLIT.split(unit_text) if s.strip()]
    if len(sentences) <= 1:
        return [unit_text]
    pieces, buf = [], ""
    for s in sentences:
        if buf and len(buf) + 1 + len(s) > max_chars:
            pieces.append(buf)
            buf = s
        else:
            buf = f"{buf} {s}".strip() if buf else s
    if buf:
        pieces.append(buf)
    return pieces


def _quality(before, after, dup_rate, redacted_chars, outline_len, avg_words_para, weights):
    """Transparent 0-100 score for the retrieval copy, with factors.
    Penalties: chars removed (repair burden), duplication rate,
    very short paragraphs (fragmented text), heavy redaction.
    Bonus: a detected outline (structured document). Weights come
    from quality_weights so an admin can tune what the score means;
    the shipped defaults reproduce the v1.18 formula."""
    w = {**DEFAULT_CLEANING_OPTS["quality_weights"], **(weights or {})}
    factors = []
    score = 100.0
    if before["chars"]:
        removed_frac = max(0, before["chars"] - after["chars"]) / before["chars"]
        delta = -round(w["chars_removed"] * removed_frac, 1)
        if delta:
            score += delta
            factors.append({"factor": "chars_removed", "delta": delta,
                            "detail": f"{round(removed_frac * 100, 1)}% of characters removed by cleaning"})
    delta = -round(w["duplication"] * dup_rate, 1)
    if delta:
        score += delta
        factors.append({"factor": "duplication", "delta": delta,
                        "detail": f"{round(dup_rate * 100, 1)}% of input paragraphs were duplicates"})
    if after["paragraphs"] and avg_words_para < 8:
        score -= w["fragmentation"]
        factors.append({"factor": "fragmentation", "delta": -w["fragmentation"],
                        "detail": f"average paragraph is {round(avg_words_para, 1)} words"})
    if after["chars"] and redacted_chars:
        delta = -round(min(w["redaction"], redacted_chars / after["chars"] * 100), 1)
        if delta:
            score += delta
            factors.append({"factor": "redaction", "delta": delta,
                            "detail": f"{redacted_chars} characters redacted as PII"})
    if outline_len:
        score += w["structure"]
        factors.append({"factor": "structure", "delta": w["structure"],
                        "detail": f"{outline_len} headings detected"})
    score = round(max(0, min(100, score)), 1)
    grade = "A" if score >= 90 else "B" if score >= 75 else "C" if score >= 60 else "D"
    return {"score": score, "grade": grade, "factors": factors}


def transform_document(text, opts=None, profile=None):
    """Run the staged transform. Returns (cleaned_text, report).
    opts: cleaning options (validated; unknown keys raise 400).
    profile: {"name": str, "version": int} or None, recorded verbatim
    in the report so the output is traceable to its profile version."""
    o = dict(DEFAULT_CLEANING_OPTS)
    o.update(validate_cleaning_opts(opts))
    original = text or ""
    original_chars = len(original)
    orig_sha = hashlib.sha256(original.encode("utf-8", "ignore")).hexdigest()
    stages = []

    # 1. normalize (order matters: case/accent folding first, so
    # heading detection below sees the folded text — which means
    # lowercase_text disables ALL-CAPS heading detection; markdown
    # and setext headings still work).
    t = original
    if o["normalize_unicode"]:
        t = unicodedata.normalize("NFKC", t)
    t = t.replace("â€™", "'").replace("â€œ", '"').replace("â€\u009d", '"')
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    if o["remove_control_chars"]:
        t = "".join(c for c in t if c in ("\n", "\t") or unicodedata.category(c) not in ("Cc", "Cf"))
    if o["decode_html_entities"]:
        t = _html.unescape(t)
    if o["strip_html_tags"]:
        t = _HTML_TAG.sub("", t)
    if o["lowercase_text"]:
        t = t.lower()
    if o["strip_accents"]:
        t = _strip_accents(t)
    if o["normalize_quotes"]:
        for _a, _b in (("\u2018", "'"), ("\u2019", "'"), ("\u201c", '"'), ("\u201d", '"'),
                       ("\u2013", "-"), ("\u2014", "-"), ("\u2026", "..."), ("\u00a0", " ")):
            t = t.replace(_a, _b)
    if o["normalize_bullets"]:
        t = "\n".join(_BULLET_LEAD.sub("- ", _ASTERISK_BULLET.sub("- ", ln)) for ln in t.split("\n"))
    if o["fix_hyphenation"]:
        # Dehyphenation drops the line-break hyphen. Known limit: a
        # true compound hyphen that happens to fall on a line break
        # ("well-\nknown") loses its hyphen too; the option is off
        # by default for exactly this reason.
        t = re.sub(r"(\w)-\n(\w)", r"\1\2", t)
    if o["collapse_repeated_punctuation"]:
        t = re.sub(r"([!?])\1+", r"\1", t)
    if o["strip_urls"]:
        t = _URL.sub("", t)
    stages.append({"name": "normalize", "units_in": None, "units_out": None,
                   "removed": 0, "chars_in": original_chars, "chars_out": len(t)})

    # 2. structure (+ post-steps: heading-marker stripping, table
    # linearization, outline cap).
    units = _split_units(t, o)
    if o["strip_heading_markers"]:
        for u in units:
            if u["kind"] == "heading" and u["heading"] and u["text"].startswith("#"):
                u["text"] = u["heading"][1]
    _lin = 0
    if o["table_linearize"]:
        for u in units:
            if u["kind"] == "table":
                u["text"] = _linearize_table(u["text"])
                u["kind"] = "paragraph"
                _lin += 1
    units_in = len(units)
    outline = [u["heading"] for u in units if u["kind"] == "heading" and u["heading"]][:o["outline_max_headings"]]
    stages.append({"name": "structure", "units_in": units_in, "units_out": units_in,
                   "removed": 0, "chars_in": len(t),
                   "chars_out": sum(len(u["text"]) for u in units),
                   "note": " ".join(x for x in (
                       f"{len(outline)} headings detected" if outline else "",
                       f"tables_linearized={_lin}" if _lin else "") if x)})

    # 3. split (long paragraphs at sentence boundaries).
    split_units, split_count = [], 0
    if o["max_paragraph_chars"]:
        for u in units:
            if u["kind"] == "paragraph" and len(u["text"]) > o["max_paragraph_chars"]:
                pieces = _split_long(u["text"], o["max_paragraph_chars"])
                split_units.extend({"text": p, "kind": "paragraph", "heading": None} for p in pieces)
                split_count += len(pieces) - 1
            else:
                split_units.append(u)
        units = split_units
    stages.append({"name": "split", "units_in": units_in, "units_out": len(units),
                   "removed": 0, "chars_in": sum(len(u["text"]) for u in units),
                   "chars_out": sum(len(u["text"]) for u in units),
                   "note": f"split_into={split_count} extra units" if split_count else ""})
    # "Before" counts (report + dup rate) mean units entering the
    # cleaning stages, i.e. post-structure and post-split; the split
    # stage itself records the growth above.
    units_in = len(units)

    # 4. boilerplate: whole-unit drops, plus line-level stripping
    # inside paragraph units (exports often run nav/cookie lines
    # together without blank lines, so a whole-unit match alone
    # would miss them). Built-in patterns apply to paragraphs only
    # (a heading that happens to read "MENU" is content, not chrome).
    # Admin-supplied custom patterns are explicit intent, so they
    # apply to headings too (a "CONFIDENTIAL" header line is exactly
    # what an admin pattern means). Custom patterns match
    # case-insensitively and are compiled once here (validated at
    # option-validation time, so a bad regex can never reach this).
    _custom = [re.compile(p, re.IGNORECASE) for p in o["custom_boilerplate_patterns"]]

    def _is_boilerplate(s):
        s = s.strip().lower()
        if o["strip_boilerplate"] and (BOILERPLATE.match(s) or _PAGE_MARKER.match(s)):
            return True
        return any(p.search(s) for p in _custom)
    kept = []
    bp_removed = 0
    bp_lines = 0
    for u in units:
        if u["kind"] == "heading" and _custom and any(p.search(u["text"]) for p in _custom):
            bp_removed += 1
            continue
        if u["kind"] == "paragraph" and (o["strip_boilerplate"] or _custom):
            if _is_boilerplate(u["text"]):
                bp_removed += 1
                continue
            lines = [ln for ln in u["text"].split("\n") if not _is_boilerplate(ln)]
            bp_lines += len(u["text"].split("\n")) - len(lines)
            if not lines:
                bp_removed += 1
                continue
            if len(lines) != len(u["text"].split("\n")):
                u = {**u, "text": "\n".join(lines)}
        kept.append(u)
    stages.append({"name": "boilerplate", "units_in": len(units), "units_out": len(kept),
                   "removed": bp_removed, "chars_in": sum(len(u["text"]) for u in units),
                   "chars_out": sum(len(u["text"]) for u in kept),
                   "note": f"lines_stripped={bp_lines}" if bp_lines else ""})
    units = kept

    # 5. filter (short paragraphs; code/table/heading exempt; opt-in
    # drops for code blocks, tables, and trailing reference sections).
    kept = []
    short_removed = 0
    ref_at = None
    if o["remove_reference_section"]:
        for _i, u in enumerate(units):
            if u["kind"] == "heading" and u["heading"] and \
                    u["heading"][1].strip().lower() in _REF_HEADINGS and \
                    _i >= len(units) * 0.5:
                ref_at = _i
                break
    for _i, u in enumerate(units):
        if ref_at is not None and _i >= ref_at:
            short_removed += 1
            continue
        if u["kind"] == "code" and o["strip_code_blocks"]:
            short_removed += 1
            continue
        if u["kind"] == "table" and o["strip_tables"]:
            short_removed += 1
            continue
        if u["kind"] == "paragraph" and (
                len(u["text"]) < o["min_paragraph_chars"] or _words(u["text"]) < o["min_paragraph_words"]):
            short_removed += 1
            continue
        kept.append(u)
    stages.append({"name": "filter", "units_in": len(units), "units_out": len(kept),
                   "removed": short_removed, "chars_in": sum(len(u["text"]) for u in units),
                   "chars_out": sum(len(u["text"]) for u in kept),
                   "note": f"references_dropped_from={ref_at}" if ref_at is not None else ""})
    units = kept

    # 6. dedup (exact for all units; near-dup for paragraphs only)
    kept, seen_exact, seen_shingles = [], set(), []
    dup_exact = dup_near = 0
    for u in units:
        if o["remove_duplicate_paragraphs"]:
            if u["text"] in seen_exact:
                dup_exact += 1
                continue
            if u["kind"] == "paragraph":
                sh = shingles(u["text"])
                if sh and len(seen_shingles) < NEAR_DUP_MAX_PARAS and \
                        any(jaccard(sh, s) >= o["near_dup_threshold"] for s in seen_shingles):
                    dup_near += 1
                    continue
                if len(seen_shingles) < NEAR_DUP_MAX_PARAS:
                    seen_shingles.append(sh)
            seen_exact.add(u["text"])
        kept.append(u)
    stages.append({"name": "dedup", "units_in": len(units), "units_out": len(kept),
                   "removed": dup_exact + dup_near, "chars_in": sum(len(u["text"]) for u in units),
                   "chars_out": sum(len(u["text"]) for u in kept),
                   "note": f"exact={dup_exact} near={dup_near}"})
    units = kept

    # Join (whitespace normalisation inside non-code/table units only).
    def _norm_unit(u):
        if u["kind"] in ("code", "table"):
            return u["text"]
        txt = re.sub(r"[ \t]+", " ", u["text"]) if o["normalize_whitespace"] else u["text"]
        return txt.strip()
    cleaned = "\n\n".join(_norm_unit(u) for u in units)
    if o["normalize_whitespace"]:
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

    # 7. redact (kind selection + mode).
    redacted_counts = {}
    redacted_chars = 0
    if o["redact_pii"]:
        cleaned, redacted_counts, redacted_chars = _redact_selected(
            cleaned, o["pii_kinds"], o["pii_mode"])
        if o["pii_mode"] == "remove":
            # Removal leaves double-space gaps (the join already
            # normalised whitespace before this stage); collapse them.
            cleaned = re.sub(r"[ \t]+", " ", cleaned)
    stages.append({"name": "redact", "units_in": len(units), "units_out": len(units),
                   "removed": sum(redacted_counts.values()), "chars_in": len(cleaned) + redacted_chars,
                   "chars_out": len(cleaned), "note": f"redacted={redacted_counts}" if redacted_counts else ""})

    # Enrichment
    toks = [t for t in TOKEN_RE.findall(cleaned.lower()) if t not in STOP and len(t) >= o["keyword_min_length"]]
    _counts = Counter(toks)
    keywords = sorted(_counts, key=lambda w: (-_counts[w], w))[:o["keyword_count"]]
    sentences = [s for s in re.split(r"[.!?]+", cleaned) if s.strip()]
    words = _words(cleaned)
    avg_words_para = (words / len(units)) if units else 0
    dup_rate = (dup_exact + dup_near) / max(1, units_in)
    quality = _quality({"chars": original_chars}, {"chars": len(cleaned), "paragraphs": len(units)},
                       dup_rate, redacted_chars, len(outline), avg_words_para, o["quality_weights"])

    before = {"chars": original_chars, "words": _words(original), "paragraphs": units_in}
    after = {"chars": len(cleaned), "words": words, "paragraphs": len(units)}
    report = {
        # Legacy cleaning.py keys, kept so existing consumers (document
        # metadata, lineage, tests) keep working unchanged.
        "cleaning_version": TRANSFORM_VERSION, "transform_version": TRANSFORM_VERSION,
        "original_chars": original_chars, "cleaned_chars": len(cleaned),
        "paragraphs_in": units_in, "paragraphs_kept": len(units),
        "duplicate_exact_removed": dup_exact, "duplicate_near_removed": dup_near,
        "chars_removed": original_chars - len(cleaned), "language": guess_language(cleaned),
        "original_sha256": orig_sha,
        "cleaned_sha256": hashlib.sha256(cleaned.encode("utf-8", "ignore")).hexdigest(),
        "redacted_pii": redacted_counts,
        "loss_note": "Original artifact is retained untouched; transformation only affects the retrieval copy.",
        # New in v1.18.
        "stages": stages, "before": before, "after": after,
        "boilerplate_removed": bp_removed, "boilerplate_lines_stripped": bp_lines,
        "short_removed": short_removed,
        "profile": {"name": profile["name"], "version": profile["version"]} if profile else None,
        "options": o,
        "enrichment": {
            "keywords": keywords,
            "outline": [{"level": lvl, "title": title} for lvl, title in outline],
            "reading": {"words": words, "sentences": len(sentences),
                        "avg_sentence_words": round(words / max(1, len(sentences)), 1),
                        "avg_paragraph_words": round(avg_words_para, 1)},
        },
        "quality": quality,
    }
    return cleaned, report


def compact_report(report):
    """The small block returned in ingest/retransform responses and
    rendered by the UI. The full report lives in document metadata."""
    return {
        "profile": report.get("profile"),
        "quality": report["quality"],
        "before": report["before"], "after": report["after"],
        "removed": {"boilerplate": report["boilerplate_removed"],
                    "short": report["short_removed"],
                    "duplicate_exact": report["duplicate_exact_removed"],
                    "duplicate_near": report["duplicate_near_removed"]},
        "redacted_pii": report["redacted_pii"],
        "keywords": report["enrichment"]["keywords"],
        "outline": report["enrichment"]["outline"][:10],
        "stages": [{k: s[k] for k in ("name", "units_in", "units_out", "removed")} for s in report["stages"]],
    }


def preview(text, opts=None, profile=None):
    """Preview without committing: same engine as ingest, plus the
    cleaned text and the unchanged ratio the old preview returned."""
    cleaned, report = transform_document(text, opts, profile)
    return {"cleaned": cleaned, "report": report,
            "unchanged_ratio": round(len(cleaned) / max(len(text or ""), 1), 4),
            "before": report["before"], "after": report["after"],
            "quality": report["quality"], "enrichment": report["enrichment"],
            "stages": report["stages"]}
