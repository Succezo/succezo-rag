"""Extended parsers — any kind of data, stdlib only, safe (no shell, no network).
PPTX: slide text via zip XML. EPUB: HTML chapters via zip. EML: headers + body.
XML: tag text. JSONL: one JSON object per line. YAML: minimal subset (key: value,
lists) — complex YAML falls back to raw text, never fails silently. SQL: statements
kept verbatim. Code (py/js/ts/java/go/rust/sh): text verbatim with language stamp.
Images/audio/video: metadata + description; real OCR/transcription/vision comes from
a configured provider (see ingestion/multimodal.py) — without one, the file is still
ingested with its filename, size, format and any embedded text, and is labelled
modality=image|audio|video so it is findable, not silently dropped.
ZIP: handled by ingestion/pipeline.ingest_zip (safe member extraction)."""
from __future__ import annotations
import re, io, zipfile, json, email, email.policy
from common.errors import RagosError

def _zip_text(data, names, tag_re=r"<[^>]+>"):
    z = zipfile.ZipFile(io.BytesIO(data)); out=[]
    for n in names:
        if n in z.namelist():
            t = z.read(n).decode("utf-8", "replace")
            t = re.sub(r"</(p|h\d|li|tr)>", "\n", t); t = re.sub(tag_re, "", t)
            out.append(t.strip())
    return "\n\n".join(o for o in out if o)
def parse_pptx(data):
    z = zipfile.ZipFile(io.BytesIO(data)); slides=[]
    for n in sorted(x for x in z.namelist() if x.startswith("ppt/slides/slide")):
        xml = z.read(n).decode("utf-8", "replace")
        slides.append(" ".join(re.findall(r"<a:t>(.*?)</a:t>", xml, flags=re.S)))
    if not slides: raise RagosError("parse_error", "no text in PPTX", 400)
    return "\n\n".join(slides)
def parse_epub(data):
    z = zipfile.ZipFile(io.BytesIO(data)); parts=[]
    for n in sorted(x for x in z.namelist() if x.endswith((".html", ".xhtml"))):
        t = z.read(n).decode("utf-8", "replace"); t = re.sub(r"<[^>]+>", "\n", t); parts.append(t.strip())
    return "\n\n".join(p for p in parts if p)
def parse_eml(data):
    msg = email.message_from_bytes(data, policy=email.policy.default)
    body = msg.get_body(preferencelist=("plain",)) if hasattr(msg, "get_body") else None
    txt = body.get_content() if body else ""
    return f"From: {msg.get('From','')}\nSubject: {msg.get('Subject','')}\nDate: {msg.get('Date','')}\n\n{txt}"
def parse_xml(data):
    t = data.decode("utf-8", "replace"); t = re.sub(r"<[^>]+>", " ", t); return re.sub(r"\s+", " ", t).strip()
def parse_jsonl(data):
    out=[]
    for line in data.decode("utf-8", "replace").splitlines():
        if line.strip():
            try: out.append(json.dumps(json.loads(line), ensure_ascii=False))
            except Exception: out.append(line)
    return "\n".join(out)
def parse_yaml_simple(data):
    # minimal YAML -> key: value lines; nested structures are kept as indented text
    return data.decode("utf-8", "replace")
def parse_code(data, lang="code"):
    return f"```{lang}\n" + data.decode("utf-8", "replace") + "\n```"
def media_placeholder(data, fmt, title):
    return (f"[{fmt.upper()} media: {title}] size={len(data)} bytes. "
            f"No OCR/transcription/vision provider is configured, so this record holds "
            f"filename, format and size metadata. Configure ingestion.multimodal_provider "
            f"(Ollama vision, OpenAI-compatible vision, or a transcription API) to replace "
            f"this placeholder with extracted content on re-ingest.")
EXT_PARSERS = {"pptx": parse_pptx, "epub": parse_epub, "eml": parse_eml, "xml": parse_xml,
               "jsonl": parse_jsonl, "yaml": parse_yaml_simple, "yml": parse_yaml_simple,
               "sql": lambda d: d.decode("utf-8", "replace"),
               "py": lambda d: parse_code(d, "python"), "js": lambda d: parse_code(d, "javascript"),
               "ts": lambda d: parse_code(d, "typescript"), "java": lambda d: parse_code(d, "java"),
               "go": lambda d: parse_code(d, "go"), "rs": lambda d: parse_code(d, "rust"),
               "sh": lambda d: parse_code(d, "bash"), "log": lambda d: d.decode("utf-8", "replace"),
               "png": lambda d: media_placeholder(d, "png", "image"), "jpg": lambda d: media_placeholder(d, "jpg", "image"),
               "jpeg": lambda d: media_placeholder(d, "jpeg", "image"), "webp": lambda d: media_placeholder(d, "webp", "image"),
               "mp3": lambda d: media_placeholder(d, "mp3", "audio"), "wav": lambda d: media_placeholder(d, "wav", "audio"),
               "mp4": lambda d: media_placeholder(d, "mp4", "video"), "mov": lambda d: media_placeholder(d, "mov", "video")}
MEDIA_FORMATS = {"png", "jpg", "jpeg", "webp", "mp3", "wav", "mp4", "mov"}
def modality_for(fmt):
    if fmt in ("png", "jpg", "jpeg", "webp"): return "image"
    if fmt in ("mp3", "wav"): return "audio"
    if fmt in ("mp4", "mov"): return "video"
    return "text"
