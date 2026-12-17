"""Structure-aware chunking. Strategies (config chunking.strategy):
paragraph (default, heading-aware), heading (one chunk per heading section),
sentence (pack sentences to max_chars), fixed (blind char windows).
Parity additions (RAGFlow/LangChain/LlamaIndex chunk templates, own code):
recursive (LangChain-style separator hierarchy), markdown (header path +
markup stripped), html (tags stripped, header hierarchy), table (RAGFlow
table: header + one row per chunk), qa (Q&A pairs kept together),
one (whole document = one chunk), manual (split on a caller-supplied delimiter).
Preserves section (heading path) and approximate page."""
from __future__ import annotations
import re, html as _html
CHUNK_METHODS = ("paragraph", "heading", "sentence", "fixed", "recursive", "markdown", "html", "table", "qa", "one", "manual")
def _strip_md(s):
    s = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"[*_`~]+", "", s)
    return s.strip()
def _recursive_units(text, seps=("\n\n", "\n", " ", "")):
    """Split text into pieces <= max handled by caller packing; here split
    hierarchically so boundaries respect paragraphs, then lines, then words."""
    if not seps: return [text] if text else []
    sep = seps[0]
    parts = text.split(sep) if sep else list(text)
    out = []
    for p in parts:
        if not p: continue
        out.append(p)
    return out
def _pack(units, max_chars, overlap_chars, min_chars):
    chunks=[]; buf=""
    for sec, pg, para in units:
        if buf and len(buf)+len(para)+2 > max_chars:
            chunks.append({"text":buf.strip(),"section":chunks and chunks[-1].get("section") or sec,"page":pg})
            buf = buf[-overlap_chars:] if overlap_chars else ""
        buf = (buf+"\n\n"+para).strip()
    if buf.strip(): chunks.append({"text":buf.strip(),"section":units[-1][0] if units else "","page":units[-1][1] if units else 1})
    out=[]
    for c in chunks:
        t=c["text"]
        while len(t) > max_chars:
            out.append({**c,"text":t[:max_chars]}); t=t[max_chars-overlap_chars:]
        if len(t) >= min_chars or not out: out.append({**c,"text":t})
    return out
def chunk_text(text, max_chars=1200, overlap_chars=150, min_chars=50, strategy="paragraph", delimiter=None):
    if strategy == "one":
        return [{"text": text, "section": "", "page": 1, "char_start": 0, "char_end": len(text)}] if text else []
    if strategy == "manual":
        delim = delimiter if delimiter else "\n\n"
        parts = [p.strip() for p in text.split(delim) if p.strip()]
        out = []
        for p in parts:
            # hard-split over-long manual chunks, honouring overlap
            t = p
            while len(t) > max_chars: out.append({"text": t[:max_chars], "section": "", "page": 1}); t = t[max_chars - overlap_chars:]
            if t: out.append({"text": t, "section": "", "page": 1})
        return [{**c, "char_start": 0, "char_end": len(c["text"])} for c in out]
    if strategy == "table":
        lines = [l for l in text.splitlines() if l.strip()]
        if len(lines) >= 2 and ("," in lines[0] or "\t" in lines[0]):
            sep = "\t" if "\t" in lines[0] else ","
            headers = [h.strip() for h in lines[0].split(sep)]
            rows = []
            for line in lines[1:]:
                vals = [v.strip() for v in line.split(sep)]
                rows.append(", ".join(f"{h}: {v}" for h, v in zip(headers, vals) if v))
            return [{"text": r, "section": "table", "page": 1, "char_start": 0, "char_end": len(r)} for r in rows if r]
        # not tabular: fall through to paragraph handling below
    if strategy == "qa":
        # Q&A pairs: a line starting with Q:/Question: opens a pair; everything
        # until the next question belongs to that answer.
        pairs, cur_q, cur_a = [], None, []
        for line in text.splitlines():
            m = re.match(r"^\s*(?:Q|Question)\s*[:\-]\s*(.+)", line, re.I)
            if m:
                if cur_q: pairs.append(f"Q: {cur_q}\nA: {' '.join(cur_a).strip()}")
                cur_q, cur_a = m.group(1).strip(), []
            elif cur_q is not None:
                cur_a.append(line.strip())
        if cur_q: pairs.append(f"Q: {cur_q}\nA: {' '.join(cur_a).strip()}")
        if pairs:
            return [{"text": p, "section": "qa", "page": 1, "char_start": 0, "char_end": len(p)} for p in pairs]
    if strategy == "html":
        # Turn headers into markdown-style section markers, then strip every
        # remaining tag (never let a tag fragment become chunk text).
        marked = re.sub(r"<h[1-6][^>]*>(.*?)</h[1-6]>", lambda m: "\n# " + re.sub(r"<[^>]+>", "", m.group(1)).strip() + "\n", text, flags=re.I | re.S)
        plain = _html.unescape(re.sub(r"<[^>]+>", " ", marked))
        units, sec = [], ""
        for line in plain.splitlines():
            para = re.sub(r"\s+", " ", line).strip()
            if not para: continue
            if para.startswith("#"): sec = para.lstrip("#").strip(); continue
            units.append((sec, 1, para))
        if units:
            raw = _pack(units, max_chars, overlap_chars, min_chars)
            pos = 0; final = []
            for c in raw:
                idx = text.find(c["text"][:60], pos) if c["text"] else -1
                final.append({**c, "char_start": max(idx, 0), "char_end": max(idx, 0) + len(c["text"])}); pos = max(idx, 0) + 1
            return final
    if strategy == "markdown":
        blocks_m = []; sec = ""
        for para in re.split(r"\n\s*\n", text):
            para = para.strip()
            if not para: continue
            hm = re.match(r"^(#+)\s+(.+)", para)
            if hm: sec = _strip_md(hm.group(2))
            blocks_m.append((sec, 1, _strip_md(para)))
        if blocks_m:
            raw = _pack(blocks_m, max_chars, overlap_chars, min_chars)
            pos = 0; final = []
            for c in raw:
                idx = text.find(c["text"][:60], pos) if c["text"] else -1
                final.append({**c, "char_start": max(idx, 0), "char_end": max(idx, 0) + len(c["text"])}); pos = max(idx, 0) + 1
            return final
    blocks=[]; section=""; page=1
    for para in re.split(r"\n\s*\n", text):
        para=para.strip()
        if not para: continue
        if para.startswith("#"): section=re.sub(r"^#+\s*","",para).strip()
        if "\f" in para: page += para.count("\f")
        blocks.append((section, page, para))
    if strategy == "recursive":
        # Split by the separator hierarchy (paragraph -> line -> word),
        # then pack pieces that fit into max_chars windows.
        pieces = []
        for chunk in re.split(r"\n\s*\n", text):
            if len(chunk) <= max_chars: pieces.append(chunk)
            else:
                for line in chunk.split("\n"):
                    if len(line) <= max_chars: pieces.append(line)
                    else:
                        cur = ""
                        for w in line.split(" "):
                            if len(cur) + len(w) + 1 > max_chars: pieces.append(cur); cur = w
                            else: cur = (cur + " " + w).strip()
                        if cur: pieces.append(cur)
        raw = _pack([(section, 1, p) for p in pieces if p.strip()], max_chars, overlap_chars, min_chars)
        pos = 0; final = []
        for c in raw:
            idx = text.find(c["text"][:60], pos) if c["text"] else -1
            final.append({**c, "char_start": max(idx, 0), "char_end": max(idx, 0) + len(c["text"])}); pos = max(idx, 0) + 1
        return final
    if strategy=="sentence":
        units=[]
        for sec, pg, para in blocks:
            for s in re.split(r"(?<=[.!?])\s+", para):
                if s.strip(): units.append((sec, pg, s.strip()))
        raw=_pack(units, max_chars, overlap_chars, min_chars)
    elif strategy=="heading":
        raw=[]; cur_sec=""; cur=[]
        for sec, pg, para in blocks:
            if sec!=cur_sec and cur: raw.append({"text":"\n\n".join(cur),"section":cur_sec,"page":pg}); cur=[]
            cur_sec=sec; cur.append(para)
        if cur: raw.append({"text":"\n\n".join(cur),"section":cur_sec,"page":1})
        # hard-split over-long heading chunks
        out=[]
        for c in raw:
            t=c["text"]
            while len(t) > max_chars: out.append({**c,"text":t[:max_chars]}); t=t[max_chars-overlap_chars:]
            if t: out.append({**c,"text":t})
        raw=out
    elif strategy=="fixed":
        raw=[{"text":text[i:i+max_chars],"section":"","page":1+i//3000} for i in range(0, len(text), max(1, max_chars-overlap_chars)) if len(text[i:i+max_chars])>=min_chars or i==0]
    else:
        raw=_pack(blocks, max_chars, overlap_chars, min_chars)
    pos=0; final=[]
    for c in raw:
        idx=text.find(c["text"][:60], pos) if c["text"] else -1
        final.append({**c,"char_start":max(idx,0),"char_end":max(idx,0)+len(c["text"])}); pos=max(idx,0)+1
    return final
