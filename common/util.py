"""Small pure helpers: ids, hashing, tokenization. No external deps."""
from __future__ import annotations
import hashlib, re, secrets, unicodedata, time, uuid

def new_id(prefix): return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"
def sha256_hex(data: bytes) -> str: return hashlib.sha256(data).hexdigest()
def content_hash(text: str) -> str: return sha256_hex(text.encode("utf-8", "ignore"))
def now_iso(): return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
TOKEN_RE = re.compile(r"[a-z0-9]+")
STOP = set("a an the and or of to in on for with is are was were be by at from as it its this that these those".split())
def tokenize(text: str):
    return [t for t in TOKEN_RE.findall((text or "").lower()) if t not in STOP]
def normalize_entity(name: str) -> str:
    n = unicodedata.normalize("NFKD", name or "").strip()
    n = re.sub(r"\s+", " ", n).strip(" .,;:\"'()[]")
    return n
def safe_token(): return secrets.token_hex(32)
def is_safe_relpath(p: str) -> bool:
    return bool(p) and not p.startswith("/") and ".." not in p.split("/") and "\x00" not in p
