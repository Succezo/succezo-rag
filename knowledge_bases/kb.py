"""RAGFlow-style knowledge bases, implemented in our own code.
A KB is a tenant-scoped collection with its own chunking / retrieval / embedding
profile, parser settings and status. Documents belong to at most one KB (kb_id);
retrieval can be scoped to one KB, several KBs (assistants), or the whole tenant.
Assistants are RAGFlow-style chat assistants: system prompt + KB list + config."""
from __future__ import annotations
import json
from common.util import new_id, now_iso
from common.config import deep_merge

def create_kb(store, ctx, name, description="", config=None):
    ctx.check("upload"); kid = new_id("KB")
    store.execute("INSERT INTO kbs VALUES(?,?,?,?,?,?,?)", (kid, ctx.tenant_id, name, description, json.dumps(config or {}), "active", now_iso()))
    store.audit(ctx.tenant_id, ctx.user_id, "kb_create", kid, name)
    return {"kb_id": kid, "name": name, "description": description, "config": config or {}}
def list_kbs(store, ctx):
    # Audit 3, P2-37: the old version ran 2 extra queries per KB (2N+1).
    # One GROUP BY query for both counts.
    out=[]
    counts={r["kb_id"]: dict(r) for r in store.query(
        "SELECT d.kb_id AS kb_id, COUNT(DISTINCT d.id) AS dc, COUNT(c.id) AS cc FROM documents d LEFT JOIN chunks c ON c.doc_id=d.id WHERE d.tenant_id=? AND d.kb_id IS NOT NULL GROUP BY d.kb_id", (ctx.tenant_id,))}
    for r in store.query("SELECT * FROM kbs WHERE tenant_id=?", (ctx.tenant_id,)):
        d=dict(r)
        try: d["config"]=json.loads(d["config_json"] or "{}")
        except Exception: d["config"]={}
        _c=counts.get(d["id"], {})
        d["doc_count"]=_c.get("dc", 0); d["chunk_count"]=_c.get("cc", 0)
        out.append(d)
    return out
def get_kb(store, ctx, kb_id):
    row=store.query_one("SELECT * FROM kbs WHERE id=? AND tenant_id=?", (kb_id, ctx.tenant_id))
    if not row: return None
    d=dict(row)
    try: d["config"]=json.loads(d["config_json"] or "{}")
    except Exception: d["config"]={}
    return d
def kb_config(store, cfg, ctx, kb_id):
    """KB config merged over the effective global/tenant config (KB wins, except security floor)."""
    kb=get_kb(store, ctx, kb_id) if kb_id else None
    if not kb: return cfg
    merged=deep_merge(cfg, kb["config"])
    # security floor preserved
    merged["security"]=cfg["security"]
    return merged
def create_assistant(store, ctx, name, description="", system_prompt="", kb_ids=None, config=None):
    ctx.check("upload"); aid=new_id("AST")
    store.execute("INSERT INTO assistants VALUES(?,?,?,?,?,?,?,?)", (aid, ctx.tenant_id, name, description, system_prompt, json.dumps(kb_ids or []), json.dumps(config or {}), now_iso()))
    return {"assistant_id": aid, "name": name, "kb_ids": kb_ids or []}
def list_assistants(store, ctx):
    out=[]
    for r in store.query("SELECT * FROM assistants WHERE tenant_id=?", (ctx.tenant_id,)):
        d=dict(r); d["kb_ids"]=json.loads(d["kb_ids_json"] or "[]"); d["config"]=json.loads(d["config_json"] or "{}"); out.append(d)
    return out
def get_assistant(store, ctx, aid):
    row=store.query_one("SELECT * FROM assistants WHERE id=? AND tenant_id=?", (aid, ctx.tenant_id))
    if not row: return None
    d=dict(row); d["kb_ids"]=json.loads(d["kb_ids_json"] or "[]"); d["config"]=json.loads(d["config_json"] or "{}"); return d
def export_kb(store, ctx, kb_id):
    """Portable KB export: metadata + canonical texts + chunk texts (no embeddings —
    they are re-derived on import, so incompatible spaces are never imported)."""
    kb=get_kb(store, ctx, kb_id)
    if not kb: return None
    # Audit 3, P1-6: KB export used to return every document in the KB,
    # including documents the caller is ACL-barred from. Filter through
    # the same visibility predicate as document detail/list.
    from security.auth import doc_visible_for as _dv
    docs=[]
    for d in store.query("SELECT * FROM documents WHERE kb_id=? AND tenant_id=?", (kb_id, ctx.tenant_id)):
        if not _dv(ctx, d): continue
        txt=store.query_one("SELECT text_content FROM canonical_text WHERE doc_id=?", (d["id"],))
        _meta = json.loads(d["metadata_json"] or "{}")
        docs.append({"title": d["title"], "format": d["format"], "text": txt["text_content"] if txt else "",
                     "metadata": _meta, "acl_roles": json.loads(d["acl_roles"] or "[]"),
                     "acl_users": json.loads(d["acl_users"] or "[]"),
                     "chunk_method": _meta.get("chunk_method")})
    return {"kb": {"name": kb["name"], "description": kb["description"], "config": kb["config"]}, "documents": docs}
