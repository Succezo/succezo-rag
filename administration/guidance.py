"""Guided experience: demo data + in-product help.

Gap this closes: the product was powerful but unguided. A new user
landed on a dashboard with fifteen Ask controls, no sample data, no
next step, and documentation that lived only in the repository. This
module supplies the guided path from basic to advanced:

* **Demo data** — three small, clearly-marked documents (the standard
  Acme corpus) that any user with upload permission can load to try
  asking immediately, and remove again just as easily. Loading is
  idempotent: already-loaded demo documents are reported as reused,
  never duplicated. Demo documents carry ``metadata.demo == True`` so
  removal finds exactly them and nothing else.
* **Help docs** — a whitelist of product documents served to the UI's
  Help viewer. The whitelist is the whole security model: a slug maps
  to one fixed filename, never to a user-supplied path, so no
  traversal is possible. The served docs were checked to contain no
  secrets (only environment-variable names and placeholders).

Both helpers are pure logic; the HTTP routes in api/server.py are thin
wrappers (permission checks + audit), so the behaviour is unit-testable
without a server.
"""
from __future__ import annotations
import json, os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEMO_DOCS = [
    ("Demo: Acme Corp 2024 results",
     "Acme Corp reported revenue of 42 million dollars in 2024. "
     "Growth was driven by the Nova product line and by expansion in London."),
    ("Demo: Nova product launch",
     "Priya Sharma announced the Nova product launch. Nova launched in London. "
     "The London office opened the same quarter."),
    ("Demo: Acme acquires Beta Ltd",
     "Acme Corp acquired Beta Ltd. Beta Ltd hired Priya Sharma to lead "
     "the combined product team."),
]

HELP_DOCS = {
    "brand": ("BRAND_THEME.md", "Brand & theme"),
    "access": ("ACCESS_CONTROL.md", "Access control"),
    "database": ("DATABASE_SETUP.md", "Database setup"),
    "deployment": ("DEPLOYMENT.md", "Deployment & scale-out"),
    "providers": ("PROVIDERS.md", "Providers"),
    "customization": ("CUSTOMIZATION.md", "Customization"),
    "api": ("API.md", "API reference"),
}


def _is_demo(row):
    try:
        meta = json.loads(row.get("metadata_json") or "{}")
    except Exception:
        return False
    return bool(meta.get("demo"))


def load_demo(store, cfg, embedder, artifacts_dir, ctx):
    """Ingest the demo documents. Returns {loaded, reused, documents}.
    Idempotent across calls and across restarts (title + content hash
    dedup in the ingest path also guards against races)."""
    from ingestion.pipeline import ingest as _ing
    loaded, reused, docs = 0, 0, []
    for title, text in DEMO_DOCS:
        res = _ing(store, cfg, embedder, artifacts_dir, ctx, title, "txt",
                   text.encode(), metadata={"demo": True, "demo_set": "getting-started"})
        docs.append({"title": title, "doc_id": res["doc_id"], "reused": res.get("reused", False)})
        if res.get("reused"):
            reused += 1
        else:
            loaded += 1
    return {"loaded": loaded, "reused": reused, "documents": docs}


def unload_demo(store, ctx):
    """Delete every demo document in this tenant (and its chunks,
    embeddings and facts, via the standard cascade). Returns
    {removed, documents}. Never touches non-demo documents."""
    removed, docs = 0, []
    rows = store.query("SELECT id, title, metadata_json FROM documents WHERE tenant_id=?", (ctx.tenant_id,))
    for row in rows:
        if _is_demo(dict(row)):
            store.delete_document_cascade(row["id"])
            removed += 1
            docs.append({"title": row["title"], "doc_id": row["id"]})
    return {"removed": removed, "documents": docs}


def demo_status(store, ctx):
    """How many demo documents this tenant currently has."""
    rows = store.query("SELECT metadata_json FROM documents WHERE tenant_id=?", (ctx.tenant_id,))
    n = sum(1 for r in rows if _is_demo(dict(r)))
    return {"loaded": n, "total": len(DEMO_DOCS)}


def resolve_help(slug):
    """Return (title, markdown text) for a whitelisted help slug.
    Raises ValueError for unknown slugs and FileNotFoundError if the
    shipped doc is missing — both mapped to 404 by the route."""
    entry = HELP_DOCS.get(slug or "")
    if not entry:
        raise ValueError(f"unknown help topic: {slug!r} (choose from: {', '.join(sorted(HELP_DOCS))})")
    path = os.path.join(ROOT, "docs", entry[0])
    if not os.path.exists(path):
        raise FileNotFoundError(f"help document missing: {entry[0]}")
    with open(path, encoding="utf-8") as f:
        return entry[1], f.read()
