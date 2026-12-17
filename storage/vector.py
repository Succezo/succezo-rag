"""Vector-store adapters (Tier 3 scale-out). Default is the SQLite
embeddings table (brute-force cosine, exact, fine for a compact
deployment). When storage.vector_store is 'qdrant' and
storage.qdrant_url is set, chunks are also upserted to a real Qdrant
collection over HTTP and dense search reads from Qdrant; the Qdrant
points carry tenant_id in the payload and every search filters on it,
so a tenant can never read another tenant's vectors. The Qdrant API key,
if any, comes from RAGOS_QDRANT_API_KEY at call time, never stored.
If Qdrant is configured but unreachable, upsert/search raise — a failed
vector write is never recorded as success. pgvector is fully implemented
(PgVectorClient below); it needs a psycopg driver, deliberately not
bundled, so the default deployment stays stdlib-only. A DSN saved in
config wins over RAGOS_PG_DSN; see storage/database.py for the shared
setup/status helpers, scripts/setup.py for the deploy-time wizard, and
the Admin Database card for changing it after deployment."""
from __future__ import annotations
import json, os, urllib.request, urllib.error

class QdrantClient:
    def __init__(self, base_url, collection):
        self.base_url = base_url.rstrip("/"); self.collection = collection
    def _req(self, method, path, payload=None):
        headers = {"Content-Type": "application/json"}
        key = os.environ.get("RAGOS_QDRANT_API_KEY", "")
        if key: headers["api-key"] = key
        req = urllib.request.Request(self.base_url + path, method=method,
                                     data=json.dumps(payload).encode() if payload is not None else None, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as r: return json.load(r)
    def health(self):
        return self._req("GET", "/")
    def ensure_collection(self, dim):
        try:
            self._req("GET", f"/collections/{self.collection}")
        except urllib.error.HTTPError as e:
            if e.code != 404: raise
            self._req("PUT", f"/collections/{self.collection}", {"vectors_config": {"size": dim, "distance": "Cosine"}})
    def upsert(self, points):
        """points: list of (chunk_id, vector, tenant_id, doc_id)."""
        # Audit 4, P3-14: the old code sent ALL points in one PUT — a
        # very large document could exceed request limits. Batch 500.
        for i in range(0, len(points), 500):
            batch = points[i:i+500]
            self._req("PUT", f"/collections/{self.collection}/points",
                      {"points": [{"id": cid, "vector": vec, "payload": {"tenant_id": tid, "doc_id": did}}
                                  for cid, vec, tid, did in batch]})
    def search(self, vector, tenant_id, limit):
        out = self._req("POST", f"/collections/{self.collection}/points/search",
                        {"vector": vector, "limit": limit,
                         "filter": {"must": [{"key": "tenant_id", "match": {"value": tenant_id}}]},
                         "with_payload": True})
        return [(r["id"], r["score"]) for r in out.get("result", [])]
    def delete_doc(self, doc_id, tenant_id):
        self._req("POST", f"/collections/{self.collection}/points/delete",
                  {"filter": {"must": [{"key": "tenant_id", "match": {"value": tenant_id}},
                                       {"key": "doc_id", "match": {"value": doc_id}}]}})

def vector_store_for(cfg):
    st = cfg.get("storage", {})
    if st.get("vector_store") == "qdrant" and st.get("qdrant_url"):
        return QdrantClient(st["qdrant_url"], st.get("qdrant_collection", "ragos_chunks"))
    if st.get("vector_store") == "pgvector":
        import os as _os
        dsn = (st.get("pg_dsn") or _os.environ.get("RAGOS_PG_DSN", "")).strip()
        if dsn: return PgVectorClient(dsn)
    return None

def delete_mirror_for_doc(cfg, tenant_id, doc_id):
    """Best-effort vector-mirror delete (audit 4, P2): the adapters
    implement delete_doc, but no delete path called it, so deleted
    documents' vectors lingered in Qdrant/pgvector indefinitely.
    Retrieval filters through SQLite authorized chunks, so nothing
    leaked — but the remnant is storage growth, a stale-data/GDPR
    problem, and a leak the moment any consumer reads the vector
    store directly. Failures are logged, never raised: the SQLite
    delete already committed, and failing the response now would lie
    about the document's state (same rule as the S3 delete). Lives
    here (not in api/server.py) so it is unit-testable without
    importing the server module, whose import creates a data dir."""
    try:
        _vs = vector_store_for(cfg)
        if _vs is not None: _vs.delete_doc(doc_id, tenant_id)
    except Exception as _e:
        import sys as _sys; _sys.stderr.write(f"vector mirror delete failed for doc {doc_id}: {_e}\n")

class PgVectorClient:
    """PostgreSQL + pgvector adapter (Tier 3 completion, properly implemented).
    Requires the optional `psycopg` package (pip install "psycopg[binary]")
    and a PostgreSQL server with the pgvector extension — neither is bundled
    and neither is needed for the default SQLite deployment. DSN comes from
    config storage.pg_dsn or RAGOS_PG_DSN at call time (never stored in the
    DB). Same interface as QdrantClient: upsert/search/delete_doc/health,
    with tenant_id filtered on every query."""
    def __init__(self, dsn):
        self.dsn = dsn
    def _connect(self):
        try: import psycopg
        except ImportError: raise RuntimeError("psycopg is not installed: run pip install 'psycopg[binary]' to enable the pgvector backend")
        return psycopg.connect(self.dsn)
    def health(self):
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1"); cur.fetchone()
            cur.execute("SELECT COUNT(*) FROM pg_extension WHERE extname='vector'")
            has_vector = cur.fetchone()[0] > 0
        return {"postgres": "ok", "pgvector_extension": has_vector}
    def ensure_collection(self, dim):
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
            cur.execute(f"CREATE TABLE IF NOT EXISTS ragos_chunks(chunk_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, doc_id TEXT NOT NULL, embedding vector({int(dim)}))")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_ragos_chunks_tenant ON ragos_chunks(tenant_id)")
            conn.commit()
    def upsert(self, points):
        # Audit 4, P3-14: the old code executed once per point (N round
        # trips per document). One multi-row INSERT per 500-point
        # batch instead — same rows, same conflict behaviour.
        # Dedupe within a call (last wins): a multi-row ON CONFLICT DO
        # UPDATE errors if the same key appears twice in one statement,
        # where the old per-point loop tolerated it.
        _seen = {}
        for _p in points: _seen[_p[0]] = _p
        points = list(_seen.values())
        with self._connect() as conn, conn.cursor() as cur:
            for i in range(0, len(points), 500):
                batch = points[i:i+500]
                ph = ",".join("(%s,%s,%s,%s::vector)" for _ in batch)
                params = []
                for cid, vec, tid, did in batch:
                    params += [cid, tid, did, "[" + ",".join(repr(float(x)) for x in vec) + "]"]
                cur.execute(f"INSERT INTO ragos_chunks(chunk_id, tenant_id, doc_id, embedding) VALUES{ph} ON CONFLICT (chunk_id) DO UPDATE SET tenant_id=EXCLUDED.tenant_id, doc_id=EXCLUDED.doc_id, embedding=EXCLUDED.embedding",
                            params)
            conn.commit()
    def search(self, vector, tenant_id, limit):
        lit = "[" + ",".join(repr(float(x)) for x in vector) + "]"
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT chunk_id, 1 - (embedding <=> %s::vector) AS score FROM ragos_chunks WHERE tenant_id=%s ORDER BY embedding <=> %s::vector LIMIT %s",
                        (lit, tenant_id, lit, int(limit)))
            return [(r[0], float(r[1])) for r in cur.fetchall()]
    def delete_doc(self, doc_id, tenant_id):
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM ragos_chunks WHERE doc_id=%s AND tenant_id=%s", (doc_id, tenant_id)); conn.commit()
