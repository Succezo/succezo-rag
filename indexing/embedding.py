"""Embedding providers. Default is a deterministic hash embedding (no download, no GPU)
so the compact deployment works offline and tests are reproducible. It is NOT claimed
to equal a neural model — the registry records provider/model/version, and Ollama /
OpenAI-compatible adapters are available when a real model is configured. Never mix
spaces: store/query always keyed by (model, version)."""
from __future__ import annotations
import hashlib, math, json, urllib.request
from common.util import tokenize

class DeterministicEmbedding:
    name="deterministic-hash-v1"; version="1"; dim=384; precision="fp32"
    def embed(self, texts):
        import struct
        out=[]
        for text in texts:
            vec=[0.0]*self.dim
            for tok in tokenize(text):
                h=int(hashlib.sha256(tok.encode()).hexdigest()[:8],16)
                vec[h % self.dim] += 1.0
                vec[(h//7) % self.dim] += 0.3
            n=math.sqrt(sum(v*v for v in vec)) or 1.0
            vec=[v/n for v in vec]
            if self.precision=="fp16":  # true float16 quantisation, re-normalised
                vec=[struct.unpack("<e", struct.pack("<e", v))[0] for v in vec]
                nn=math.sqrt(sum(v*v for v in vec)) or 1.0; vec=[v/nn for v in vec]
            out.append(vec)
        return out

class HttpEmbedding:
    """Ollama (/api/embed) or OpenAI-compatible (/v1/embeddings) adapter."""
    def __init__(self, base_url, model, kind="ollama"):
        self.base_url=base_url.rstrip("/"); self.model=model; self.kind=kind; self.name=model; self.version="http-1"; self.dim=None
    def embed(self, texts):
        if self.kind=="ollama":
            req=urllib.request.Request(self.base_url+"/api/embed", data=json.dumps({"model":self.model,"input":texts}).encode(), headers={"Content-Type":"application/json"})
            with urllib.request.urlopen(req, timeout=30) as r: data=json.load(r)
            vecs=data["embeddings"]
        else:
            import os as _os
            _h = {"Content-Type": "application/json"}
            _key = _os.environ.get("RAGOS_EMBEDDING_API_KEY", "")
            if _key: _h["Authorization"] = f"Bearer {_key}"
            req=urllib.request.Request(self.base_url+"/v1/embeddings", data=json.dumps({"model":self.model,"input":texts}).encode(), headers=_h)
            with urllib.request.urlopen(req, timeout=30) as r: data=json.load(r)
            vecs=[d["embedding"] for d in data["data"]]
        self.dim=len(vecs[0]); return vecs

def get_embedder(cfg):
    """Tier 3: when embedding.provider is 'ollama' or 'openai_compat' and a
    base_url is set, return the real HTTP embedder; otherwise the
    deterministic hash embedder. The HTTP embedder's dimension is learned
    from the provider on first embed() call, and mixed spaces are still
    never combined: every stored embedding is keyed by (model, version)."""
    emb = cfg.get("embedding", {})
    provider = (emb.get("provider") or "").strip()
    base_url = (emb.get("base_url") or emb.get("ollama_base_url") or emb.get("openai_base_url") or "").strip()
    if provider in ("ollama", "openai_compat") and base_url:
        return HttpEmbedding(base_url, emb.get("model", ""), kind="ollama" if provider == "ollama" else "openai_compat")
    e=DeterministicEmbedding(); e.dim=cfg["embedding"]["dim"]; e.precision=cfg["embedding"].get("precision","fp32")
    e.name=cfg["embedding"].get("model","deterministic-hash-v1"); e.version=cfg["embedding"].get("version","1")
    return e
