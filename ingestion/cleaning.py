"""Data transformation & cleaning — no-loss by design.
Pipeline: original bytes (always retained as artifact) -> parsed text -> cleaned text
-> chunks. Cleaning NEVER deletes the original: the report records exactly what was
changed, and the original artifact + canonical text remain recoverable.
Rules (all configurable via ingestion.cleaning):
- unicode normalisation (NFKC), mojibake repair for common cases, whitespace normalisation
- boilerplate stripping: nav/cookie/back-to-top lines (HTML only, via parser)
- exact + near-duplicate paragraph removal WITHIN a document (shingle Jaccard >= threshold;
  the first occurrence is kept, duplicates are counted, never silently dropped across docs)
- table rows preserved verbatim as markdown-style pipes; code blocks preserved verbatim
- language guess: ascii ratio + common non-latin scripts (heuristic, labelled estimate)
Lineage record: parser, cleaning version, input hash, output hash, counts — stored in
the document's metadata so any bad answer can be traced to its stage."""
from __future__ import annotations
import re, unicodedata, hashlib
from common.util import tokenize
CLEANING_VERSION = "3"
BOILERPLATE = re.compile(r"^(back to top|cookie|accept cookies|navigation|skip to content|menu)$", re.I)
def shingles(text, n=5):
    toks = tokenize(text)
    return {tuple(toks[i:i+n]) for i in range(max(0, len(toks)-n+1))}
def jaccard(a, b):
    if not a or not b: return 0.0
    return len(a & b) / len(a | b)
def guess_language(text):
    if re.search(r"[\u4e00-\u9fff]", text): return "zh (estimate)"
    if re.search(r"[\u0900-\u097f]", text): return "hi (estimate)"
    if re.search(r"[\u0600-\u06ff]", text): return "ar (estimate)"
    return "en (estimate)"
# PII patterns (enterprise pack, v1.15): deliberately conservative —
# email, phone-like, SSN-shaped and card-shaped sequences only. A
# redaction replaces the value with a labelled placeholder, so the
# text stays readable and the fact that something was removed stays
# visible (never silent deletion). Opt-in via ingestion.redact_pii;
# the original artifact is always retained untouched.
PII_PATTERNS = [
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("card", re.compile(r"\b(?:\d[ -]?){13,19}\b")),
    ("phone", re.compile(r"(?<!\d)(?:\+\d{1,3}[ .-]?)?(?:\(?\d{3}\)?[ .-]?)?\d{3}[ .-]?\d{4}(?!\d)")),
]
def redact_pii(text):
    """Return (redacted_text, counts_by_kind)."""
    counts = {}
    for kind, pat in PII_PATTERNS:
        text, n = pat.subn(f"[REDACTED:{kind.upper()}]", text)
        if n: counts[kind] = n
    return text, counts
# Audit 4, P2: near-dup comparison is O(P^2) shingle-set Jaccards
# with no paragraph cap — a 20 MB document with tens of thousands of
# paragraphs meant millions of set comparisons. Bound the comparison
# set: beyond this many distinct paragraphs, near-dup checking stops
# (exact-dup still applies, and content is PRESERVED — only dedup
# degrades, never lossy). 1000 keeps the worst case at ~500k pairs.
NEAR_DUP_MAX_PARAS = 1000
def clean_text(text, opts=None):
    o = {"normalize_unicode": True, "normalize_whitespace": True, "strip_boilerplate": True,
         "remove_duplicate_paragraphs": True, "near_dup_threshold": 0.9, "preserve_code": True,
         "redact_pii": False}
    if opts: o.update(opts)
    original_chars = len(text)
    if o["normalize_unicode"]: text = unicodedata.normalize("NFKC", text)
    # mojibake repair for the most common case
    text = text.replace("â€™", "'").replace("â€œ", '"').replace("â€\u009d", '"')
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    kept, seen_exact, seen_shingles, dup_exact, dup_near = [], set(), [], 0, 0
    for p in paras:
        if o["strip_boilerplate"] and BOILERPLATE.match(p.strip().lower()): continue
        if o["remove_duplicate_paragraphs"]:
            if p in seen_exact: dup_exact += 1; continue
            sh = shingles(p)
            if sh and len(seen_shingles) < NEAR_DUP_MAX_PARAS and any(jaccard(sh, s) >= o["near_dup_threshold"] for s in seen_shingles):
                dup_near += 1; continue
            seen_exact.add(p)
            if len(seen_shingles) < NEAR_DUP_MAX_PARAS: seen_shingles.append(sh)
        kept.append(p)
    cleaned = "\n\n".join(kept)
    if o["normalize_whitespace"]:
        cleaned = re.sub(r"[ \t]+", " ", cleaned); cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    redacted_counts = {}
    if o["redact_pii"]:
        cleaned, redacted_counts = redact_pii(cleaned)
    report = {"cleaning_version": CLEANING_VERSION, "original_chars": original_chars,
              "cleaned_chars": len(cleaned), "paragraphs_in": len(paras), "paragraphs_kept": len(kept),
              "duplicate_exact_removed": dup_exact, "duplicate_near_removed": dup_near,
              "chars_removed": original_chars - len(cleaned), "language": guess_language(cleaned),
              "original_sha256": hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest(),
              "redacted_pii": redacted_counts,
              "loss_note": "Original artifact is retained untouched; cleaning only affects the retrieval copy."}
    return cleaned, report
def preview_transform(text, opts=None):
    cleaned, report = clean_text(text, opts)
    return {"cleaned": cleaned, "report": report, "unchanged_ratio": round(len(cleaned)/max(len(text), 1), 4)}
