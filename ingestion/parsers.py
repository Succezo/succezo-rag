"""Parsers for TXT/MD/HTML/JSON/CSV/PDF/DOCX/XLSX. Stdlib only, no shell, no network.
PDF: extracts Tj/TJ text from decompressed streams (best-effort; scanned PDFs need OCR
adapter, which is a documented extension point, not a silent failure)."""
from __future__ import annotations
import re, io, csv, json, zipfile, zlib, html as htmlmod
from common.errors import RagosError

def parse_txt(data: bytes): return data.decode("utf-8", "replace")
def parse_md(data: bytes): return parse_txt(data)
def parse_html(data: bytes):
    t = parse_txt(data); t = re.sub(r"<script.*?</script>", "", t, flags=re.S|re.I); t = re.sub(r"<style.*?</style>", "", t, flags=re.S|re.I)
    t = re.sub(r"<[^>]+>", "\n", t); return htmlmod.unescape(t)
def parse_json(data: bytes):
    # Audit 4, P3: malformed JSON raised JSONDecodeError (a ValueError
    # subclass) straight to the generic 500, and walk() recursed with
    # no depth limit (json.loads itself raises RecursionError on deep
    # nesting — also a 500). Both are client errors: 400.
    try: obj = json.loads(data.decode("utf-8", "replace"))
    except (ValueError, RecursionError) as _e: raise RagosError("parse_error", f"invalid JSON: {_e}", 400)
    def walk(o, depth=0):
        if depth > 100: raise RagosError("parse_error", "JSON nesting too deep (max 100)", 400)
        if isinstance(o, dict): return "\n".join(f"{k}: {walk(v, depth + 1)}" for k,v in o.items())
        if isinstance(o, list): return "\n".join(walk(v, depth + 1) for v in o)
        return str(o)
    return walk(obj)
def parse_csv(data: bytes):
    rows = list(csv.reader(io.StringIO(data.decode("utf-8", "replace"))))
    return "\n".join(" | ".join(r) for r in rows)
# Audit 4, P2: docx/xlsx are ZIP containers, but parse() caps only
# the COMPRESSED input (50 MB) — a member's decompressed XML was read
# with no cap at all, so a 25 MB upload could expand far beyond the
# upload limit in memory. Cap every member read (declared size first,
# then actual bytes streamed) and the total across members, at the
# same 50 MB budget parse() already uses for input size.
_PARSE_XML_BUDGET = 50_000_000
def _read_xml_capped(z, name, budget):
    try: info = z.getinfo(name)
    except KeyError as _e: raise RagosError("parse_error", f"missing archive member: {name}", 400)
    if info.file_size > budget: raise RagosError("too_large", f"archive member {name} exceeds parser budget", 413)
    out = bytearray(); remaining = budget
    with z.open(info) as _f:
        while True:
            _chunk = _f.read(65536)
            if not _chunk: break
            out += _chunk; remaining -= len(_chunk)
            if remaining < 0: raise RagosError("too_large", f"archive member {name} exceeds parser budget", 413)
    return bytes(out), budget - remaining
def _docx_xml(data):
    z = zipfile.ZipFile(io.BytesIO(data)); xml, _used = _read_xml_capped(z, "word/document.xml", _PARSE_XML_BUDGET)
    xml = xml.decode("utf-8","replace")
    xml = re.sub(r"</w:p>", "\n", xml); return re.sub(r"<[^>]+>", "", xml)
def parse_docx(data: bytes):
    try: return _docx_xml(data)
    except RagosError: raise
    except Exception as e: raise RagosError("parse_error", f"docx parse failed: {e}", 400)
def _xlsx(data):
    z = zipfile.ZipFile(io.BytesIO(data))
    shared=[]; _budget = _PARSE_XML_BUDGET
    if "xl/sharedStrings.xml" in z.namelist():
        sx, _used = _read_xml_capped(z, "xl/sharedStrings.xml", _budget); _budget -= _used
        sx = sx.decode("utf-8","replace")
        shared = re.findall(r"<t[^>]*>(.*?)</t>", sx, flags=re.S)
    out=[]
    for name in sorted(n for n in z.namelist() if n.startswith("xl/worksheets/")):
        xml, _used = _read_xml_capped(z, name, _budget); _budget -= _used
        xml = xml.decode("utf-8","replace")
        for row in re.findall(r"<row[^>]*>(.*?)</row>", xml, flags=re.S):
            cells=[]
            for c in re.findall(r"<c[^>]*?(?:\s+t=\"s\")?[^>]*>(.*?)</c>", row, flags=re.S):
                v = re.search(r"<v>(\d+)</v>", c)
                cells.append(shared[int(v.group(1))] if v and int(v.group(1)) < len(shared) else re.sub(r"<[^>]+>","",c))
            out.append(" | ".join(cells))
    return "\n".join(out)
def parse_xlsx(data: bytes):
    try: return _xlsx(data)
    except RagosError: raise
    except Exception as e: raise RagosError("parse_error", f"xlsx parse failed: {e}", 400)
def parse_pdf(data: bytes):
    texts=[]
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", data, flags=re.S):
        raw=m.group(1)
        try: raw=zlib.decompress(raw)
        except Exception: pass
        parts=[]
        for tj in re.finditer(rb"\((?:[^()\\]|\\.)*\)\s*Tj", raw):
            s=tj.group(0); s=re.sub(rb"\)\s*Tj$","",s)[1:]
            parts.append(s.decode("utf-8","replace").replace("\\(","(").replace("\\)",")"))
        for tj in re.finditer(rb"\[(.*?)\]\s*TJ", raw, flags=re.S):
            for s in re.findall(rb"\((?:[^()\\]|\\.)*\)", tj.group(1)):
                parts.append(s[1:-1].decode("utf-8","replace"))
        if parts: texts.append(" ".join(parts))
    if not texts: raise RagosError("parse_error","no extractable text in PDF (scanned PDF requires OCR adapter)",400)
    return "\n".join(texts)

PARSERS = {"txt":parse_txt,"md":parse_md,"markdown":parse_md,"html":parse_html,"htm":parse_html,
           "json":parse_json,"csv":parse_csv,"pdf":parse_pdf,"docx":parse_docx,"xlsx":parse_xlsx}
def parse(fmt: str, data: bytes) -> str:
    from ingestion.parsers_ext import EXT_PARSERS
    fn = PARSERS.get((fmt or "txt").lower()) or EXT_PARSERS.get((fmt or "txt").lower())
    if not fn: raise RagosError("unsupported_format", f"unsupported format: {fmt}", 400)
    if len(data) > 50_000_000: raise RagosError("too_large","document exceeds parser limit",413)
    text = fn(data)
    # normalize whitespace, keep headings/sections
    text = re.sub(r"[ \t]+"," ",text); text = re.sub(r"\n{3,}","\n\n",text).strip()
    if not text: raise RagosError("empty_document","no text extracted",400)
    return text
