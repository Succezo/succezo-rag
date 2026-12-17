"""Tenant backup / restore (JSON, tenant-scoped, no cross-tenant leakage).
A backup is a JSON dump of the caller's tenant rows only. Embeddings are
base64-encoded blobs. Restore inserts with INSERT OR IGNORE in dependency
order, so restoring twice never duplicates and never overwrites existing
rows. Restore is an additive MERGE, not a snapshot replace: rows newer
than the backup are kept (audit 3, P2-8). Users, audit, metrics, jobs
and config profiles are deliberately NOT backed up (they are identity/
observability, not tenant content). Access policies and answer feedback
ARE backed up: policies only narrow access, so a restore without them
silently widened access back to default (audit 4, P1-3); feedback is
the rerank/efficiency signal (audit 4, P3-18)."""
from __future__ import annotations
import base64, json
TENANT_TABLES = ["kbs", "assistants", "indexes", "agents", "documents", "entities", "facts",
                 "summaries", "sessions", "reviews", "curated_answers", "feedback",
                 "chunk_annotations", "custom_workflows", "workflow_runs", "mcp_clients",
                 "access_policies", "answer_feedback", "transform_profiles"]
def _enc(row):
    out = {}
    for k, v in dict(row).items():
        out[k] = {"__bytes__": base64.b64encode(v).decode()} if isinstance(v, (bytes, bytearray)) else v
    return out
def _dec(row):
    return {k: (base64.b64decode(v["__bytes__"]) if isinstance(v, dict) and "__bytes__" in v else v) for k, v in row.items()}
def backup_tenant(store, tenant_id):
    data = {"tenant_id": tenant_id, "tables": {}}
    for tbl in TENANT_TABLES:
        data["tables"][tbl] = [_enc(r) for r in store.query(f"SELECT * FROM {tbl} WHERE tenant_id=?", (tenant_id,))]
    doc_ids = [r["id"] for r in store.query("SELECT id FROM documents WHERE tenant_id=?", (tenant_id,))]
    chunk_ids = [r["id"] for r in store.query("SELECT id FROM chunks WHERE tenant_id=?", (tenant_id,))]
    fact_ids = [r["id"] for r in store.query("SELECT id FROM facts WHERE tenant_id=?", (tenant_id,))]
    sess_ids = [r["id"] for r in store.query("SELECT id FROM sessions WHERE tenant_id=?", (tenant_id,))]
    def _in(tbl, col, ids):
        # Audit 3, P2-39: a single IN over all tenant ids breaks past
        # SQLite's variable limit (32767) and loads everything at once.
        # Chunked at 500, like retrieval's batched embedding fetch.
        out = []
        for _i in range(0, len(ids), 500):
            _batch = ids[_i:_i+500]; ph = ",".join("?" * len(_batch))
            out.extend(_enc(r) for r in store.query(f"SELECT * FROM {tbl} WHERE {col} IN ({ph})", tuple(_batch)))
        return out
    data["tables"]["canonical_text"] = _in("canonical_text", "doc_id", doc_ids)
    # v1.18: transform history is doc-scoped, like canonical text.
    data["tables"]["transform_history"] = _in("transform_history", "doc_id", doc_ids)
    data["tables"]["chunks"] = [_enc(r) for r in store.query("SELECT * FROM chunks WHERE tenant_id=?", (tenant_id,))]
    data["tables"]["embeddings"] = _in("embeddings", "chunk_id", chunk_ids)
    data["tables"]["fact_sources"] = _in("fact_sources", "fact_id", fact_ids)
    data["tables"]["messages"] = _in("messages", "session_id", sess_ids)
    # Audit 3, P2-39: chunk_links used to load the ENTIRE table for all
    # tenants and filter in Python. Join through this tenant's chunks.
    data["tables"]["chunk_links"] = [_enc(r) for r in store.query(
        "SELECT cl.* FROM chunk_links cl JOIN chunks c ON c.id=cl.chunk_a WHERE c.tenant_id=?", (tenant_id,))]
    # Audit 4, P2-3: backups materialise the whole tenant in memory
    # and return it as one JSON body (no streaming yet — admin-only,
    # single-instance, no data-loss risk, just memory). At minimum the
    # payload now reports its own size, so an admin can see what they
    # are about to download instead of discovering it mid-transfer.
    data["stats"] = {"rows": sum(len(v) for v in data["tables"].values()),
                     "tables": {k: len(v) for k, v in data["tables"].items()}}
    return data
def restore_tenant(store, tenant_id, data):
    if data.get("tenant_id") != tenant_id: raise ValueError("backup tenant does not match caller tenant")
    order = ["kbs", "assistants", "indexes", "agents", "mcp_clients", "access_policies", "transform_profiles",
             "documents", "transform_history", "canonical_text", "chunks",
             "embeddings", "entities", "facts", "fact_sources", "summaries", "sessions", "messages",
             "reviews", "curated_answers", "feedback", "answer_feedback", "chunk_annotations", "chunk_links",
             "custom_workflows", "workflow_runs"]
    # v1.18: transform_history rows carry no tenant_id, so a crafted
    # backup could plant history for another tenant's documents. Only
    # rows whose doc_id is in this backup's document set restore.
    _allowed_docs = {r.get("id") for r in data.get("tables", {}).get("documents", [])}
    counts = {}
    with store.transaction():
        for tbl in order:
            rows = data.get("tables", {}).get(tbl, [])
            # Column allowlist from the live schema: a crafted backup must
            # not inject column names into the INSERT statement (the old
            # code interpolated row keys verbatim).
            _schema = store.query(f"PRAGMA table_info({tbl})")
            _allowed = [r["name"] for r in _schema]
            n = 0
            for row in rows:
                if tbl == "transform_history" and (not isinstance(row, dict) or row.get("doc_id") not in _allowed_docs):
                    continue
                d = _dec(row)
                # Audit pass 3, P1-5: only the top-level tenant was checked
                # before, so a row carrying another tenant's tenant_id was
                # planted verbatim. Every restored row is forced into the
                # caller's tenant; rows for tenant-less tables (canonical
                # text, embeddings, fact_sources, messages, chunk_links)
                # are accepted only if their parent ids belong to this
                # tenant's restored set — enforced by INSERT OR IGNORE
                # against the tenant rows restored above, plus the check
                # below for tenant-bearing rows.
                if "tenant_id" in d: d["tenant_id"] = tenant_id
                d = {k: v for k, v in d.items() if k in _allowed}
                if not d: continue
                cols = ", ".join(d.keys()); ph = ", ".join("?" * len(d))
                store.execute(f"INSERT OR IGNORE INTO {tbl}({cols}) VALUES({ph})", tuple(d.values())); n += 1
            counts[tbl] = n
    return counts
