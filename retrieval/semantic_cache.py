"""Semantic answer cache (GPTCache-style, tenant-scoped).

A question whose embedding is within threshold of a cached question
returns the cached run_query payload — but only when it is fresh
(TTL) AND every chunk it cites still exists. A cited chunk deleted
(or superseded) since caching invalidates the entry: a cached answer
must never cite a document the user can no longer see. Cache entries
are per-tenant, never shared across tenants, and only answers that
actually retrieved evidence are stored (empty answers are not worth
caching and would mask new documents). TTL bounds staleness for
edits that do not delete chunks; an admin can flush a tenant's cache
at any time.
"""
from __future__ import annotations
import datetime as _dt
import json
from common.util import new_id, now_iso
from ranking.fusion import cosine
from storage.store import pack_vec, unpack_vec


def _age_seconds(created_at):
    try:
        dt = _dt.datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
        return (_dt.datetime.now(_dt.timezone.utc) - dt).total_seconds()
    except Exception:
        return 0


def lookup(store, cfg, embedder, tenant_id, question):
    """Returns (payload_or_None, query_vector, best_similarity).
    payload is the stored run_query output dict (without the cache
    bookkeeping fields); the caller stamps cache=semantic_hit."""
    rc = cfg.get("retrieval", {})
    threshold = rc.get("semantic_cache_threshold", 0.95)
    ttl = rc.get("semantic_cache_ttl_seconds", 86400)
    qvec = embedder.embed([question])[0]
    best, best_sim = None, 0.0
    for r in store.query("SELECT * FROM semantic_cache WHERE tenant_id=?", (tenant_id,)):
        try:
            sim = cosine(qvec, unpack_vec(r["qvec"]))
        except Exception:
            continue
        if sim > best_sim:
            best, best_sim = r, sim
    if best is None or best_sim < threshold:
        return None, qvec, best_sim
    if _age_seconds(best["created_at"]) > ttl:
        return None, qvec, best_sim
    try:
        payload = json.loads(best["payload_json"])
    except Exception:
        return None, qvec, best_sim
    # Cited-chunk liveness check: any cited chunk gone, or its
    # document superseded / connector-deleted since caching, => stale.
    # (Superseded rows still exist in the chunks table, so existence
    # alone is not enough — the same hiding rule as retrieval.)
    chunk_ids = [res.get("chunk_id") for res in
                 (payload.get("retrieval", {}) or {}).get("results", [])]
    if chunk_ids:
        ph = ",".join("?" * len(chunk_ids))
        rows = store.query(
            f"SELECT c.id, d.metadata_json FROM chunks c JOIN documents d ON d.id=c.doc_id"
            f" WHERE c.id IN ({ph})", tuple(chunk_ids))
        by_id = {row["id"]: row for row in rows}
        versioning = cfg.get("ingestion", {}).get("doc_versioning_enabled", False)
        for cid in chunk_ids:
            row = by_id.get(cid)
            if row is None:
                return None, qvec, best_sim
            try:
                meta = json.loads(row["metadata_json"] or "{}")
            except Exception:
                meta = {}
            if meta.get("connector_deleted"):
                return None, qvec, best_sim
            if meta.get("superseded_by") and (versioning or meta.get("connector_id")):
                return None, qvec, best_sim
    payload["_cache_id"] = best["id"]
    return payload, qvec, best_sim


def store_entry(store, cfg, tenant_id, question, payload, qvec=None, embedder=None):
    """Store a run_query payload. Only called for answers with
    retrieved evidence. Caps the tenant's cache at 500 entries
    (oldest evicted) so the table cannot grow unboundedly."""
    try:
        if qvec is None and embedder is not None:
            qvec = embedder.embed([question])[0]
        if qvec is None:
            return
        payload = {k: v for k, v in payload.items() if k not in ("cache", "_cache_id")}
        store.execute(
            "INSERT INTO semantic_cache(id, tenant_id, question, qvec, payload_json, hits, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (new_id("SC"), tenant_id, question, pack_vec(qvec), json.dumps(payload, default=str),
             0, now_iso(), now_iso()))
        store.execute(
            "DELETE FROM semantic_cache WHERE tenant_id=? AND id NOT IN"
            " (SELECT id FROM semantic_cache WHERE tenant_id=? ORDER BY updated_at DESC LIMIT 500)",
            (tenant_id, tenant_id))
    except Exception:
        pass


def bump_hits(store, cache_id):
    try:
        store.execute("UPDATE semantic_cache SET hits=hits+1, updated_at=? WHERE id=?",
                      (now_iso(), cache_id))
    except Exception:
        pass


def flush(store, tenant_id):
    store.execute("DELETE FROM semantic_cache WHERE tenant_id=?", (tenant_id,))
