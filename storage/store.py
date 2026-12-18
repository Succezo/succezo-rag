"""Canonical store. SQLite only (compact deployment). Vector scale-out
adapters (Qdrant, pgvector) live in storage/vector.py and mirror chunk
vectors out of this store; there is no RAGOS_DB_URL handling here.
One canonical owner per data type; embeddings keyed by
(chunk_id, model, version) so incompatible embedding spaces are never mixed."""
from __future__ import annotations
import sqlite3, os, json, struct, threading
import weakref
from common.util import now_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, username TEXT UNIQUE, pw_hash TEXT, salt TEXT, role TEXT, tenant_id TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS tenants(id TEXT PRIMARY KEY, name TEXT, quota_bytes INTEGER, created_at TEXT);
CREATE TABLE IF NOT EXISTS documents(id TEXT PRIMARY KEY, tenant_id TEXT, title TEXT, format TEXT, source_uri TEXT, content_hash TEXT, version INTEGER, size_bytes INTEGER, created_at TEXT, updated_at TEXT, acl_roles TEXT, acl_users TEXT, metadata_json TEXT, kb_id TEXT, owner_id TEXT);
CREATE TABLE IF NOT EXISTS canonical_text(doc_id TEXT PRIMARY KEY, text_content TEXT, FOREIGN KEY(doc_id) REFERENCES documents(id));
CREATE TABLE IF NOT EXISTS chunks(id TEXT PRIMARY KEY, doc_id TEXT, tenant_id TEXT, idx INTEGER, text_content TEXT, section TEXT, page INTEGER, char_start INTEGER, char_end INTEGER, content_hash TEXT, embedding_model TEXT, embedding_version TEXT);
CREATE TABLE IF NOT EXISTS embeddings(chunk_id TEXT, model TEXT, version TEXT, dim INTEGER, vec BLOB, PRIMARY KEY(chunk_id, model, version));
CREATE TABLE IF NOT EXISTS entities(id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, normalized TEXT, type TEXT, aliases_json TEXT, created_at TEXT, UNIQUE(tenant_id, normalized, type));
CREATE TABLE IF NOT EXISTS facts(id TEXT PRIMARY KEY, tenant_id TEXT, subject_id TEXT, predicate TEXT, object_id TEXT, object_text TEXT, confidence REAL, valid_from TEXT, valid_to TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS fact_sources(fact_id TEXT, chunk_id TEXT, PRIMARY KEY(fact_id, chunk_id));
CREATE TABLE IF NOT EXISTS summaries(id TEXT PRIMARY KEY, tenant_id TEXT, scope TEXT, scope_id TEXT, text_content TEXT, source_chunk_ids TEXT, created_at TEXT, valid INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, tenant_id TEXT, user_id TEXT, memory_enabled INTEGER, created_at TEXT);
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, text_content TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS reviews(id TEXT PRIMARY KEY, tenant_id TEXT, question TEXT, answer_json TEXT, reason TEXT, status TEXT, created_at TEXT, workflow_run_id TEXT);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT, user_id TEXT, action TEXT, target TEXT, detail TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS metrics(name TEXT PRIMARY KEY, value REAL, updated_at TEXT);
CREATE TABLE IF NOT EXISTS config_profiles(id TEXT PRIMARY KEY, scope TEXT, scope_id TEXT, config_json TEXT, version INTEGER, updated_at TEXT);
CREATE TABLE IF NOT EXISTS providers(id TEXT PRIMARY KEY, name TEXT, kind TEXT, base_url TEXT, is_local INTEGER, is_remote INTEGER, health TEXT, last_seen TEXT, meta_json TEXT);
CREATE TABLE IF NOT EXISTS models(id TEXT PRIMARY KEY, provider_id TEXT, model_id TEXT, kind TEXT, capabilities_json TEXT, verified INTEGER, last_discovery TEXT, latency_ms REAL, quality REAL, cost_per_1k REAL, context_length INTEGER);
CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, status TEXT, detail TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS feedback(id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT, user_id TEXT, chunk_id TEXT, relevant INTEGER, comment TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS custom_workflows(id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, stages_json TEXT, approval_required INTEGER, created_at TEXT);
CREATE TABLE IF NOT EXISTS workflow_runs(id TEXT PRIMARY KEY, tenant_id TEXT, workflow_id TEXT, question TEXT, status TEXT, result_json TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS kbs(id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, description TEXT, config_json TEXT, status TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS assistants(id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, description TEXT, system_prompt TEXT, kb_ids_json TEXT, config_json TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS indexes(id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, index_type TEXT, kb_id TEXT, description TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS mcp_clients(id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, transport TEXT, command_json TEXT, url TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS chunk_links(chunk_a TEXT, chunk_b TEXT, link_type TEXT, score REAL, PRIMARY KEY(chunk_a, chunk_b, link_type));
CREATE TABLE IF NOT EXISTS agents(id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, description TEXT, tools_json TEXT, config_json TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS curated_answers(id TEXT PRIMARY KEY, tenant_id TEXT, pattern TEXT, answer TEXT, citations_json TEXT, approved_by TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS chunk_annotations(chunk_id TEXT PRIMARY KEY, tenant_id TEXT, label TEXT, note TEXT, user_id TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS access_policies(id TEXT PRIMARY KEY, tenant_id TEXT, subject_type TEXT, subject_id TEXT, scope_type TEXT, scope_id TEXT, window_mode TEXT, date_from TEXT, date_to TEXT, enabled INTEGER DEFAULT 1, created_by TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS retrieval_events(id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT, user_id TEXT, agent_id TEXT, strategy TEXT, profile TEXT, top_k INTEGER, returned_count INTEGER, chunk_ids_json TEXT, latency_ms REAL, cache TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS retrieval_tuning(id TEXT PRIMARY KEY, tenant_id TEXT, before_json TEXT, after_json TEXT, metrics_json TEXT, changes_json TEXT, status TEXT, created_by TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS answer_feedback(id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT, user_id TEXT, question TEXT, answer_text TEXT, rating INTEGER, comment TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS transform_profiles(tenant_id TEXT, name TEXT, version INTEGER, options_json TEXT, created_by TEXT, created_at TEXT, PRIMARY KEY(tenant_id, name, version));
CREATE TABLE IF NOT EXISTS transform_history(doc_id TEXT, version INTEGER, profile_name TEXT, profile_version INTEGER, options_json TEXT, stats_json TEXT, created_by TEXT, created_at TEXT, PRIMARY KEY(doc_id, version));
CREATE TABLE IF NOT EXISTS llm_usage(id TEXT PRIMARY KEY, tenant_id TEXT, user_id TEXT, model TEXT, purpose TEXT, prompt_tokens INTEGER, completion_tokens INTEGER, cost_usd REAL, created_at TEXT, basis TEXT);
CREATE TABLE IF NOT EXISTS semantic_cache(id TEXT PRIMARY KEY, tenant_id TEXT, question TEXT, qvec BLOB, payload_json TEXT, hits INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS chunk_contexts(chunk_id TEXT PRIMARY KEY, context TEXT, model TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS connectors(id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, name TEXT, config_json TEXT, interval_seconds INTEGER DEFAULT 0, enabled INTEGER DEFAULT 1, last_sync_at TEXT, last_state_json TEXT, created_by TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS connector_triggers(connector_id TEXT PRIMARY KEY, token_hash TEXT, cooldown_seconds INTEGER DEFAULT 60, last_triggered_at TEXT);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);
CREATE INDEX IF NOT EXISTS idx_chunks_tenant ON chunks(tenant_id);
CREATE INDEX IF NOT EXISTS idx_facts_tenant ON facts(tenant_id);
CREATE INDEX IF NOT EXISTS idx_documents_tenant ON documents(tenant_id);
CREATE INDEX IF NOT EXISTS idx_documents_kb ON documents(kb_id);
CREATE INDEX IF NOT EXISTS idx_feedback_chunk ON feedback(chunk_id);
CREATE INDEX IF NOT EXISTS idx_chunk_links_a ON chunk_links(chunk_a);
CREATE INDEX IF NOT EXISTS idx_chunk_links_b ON chunk_links(chunk_b);
CREATE INDEX IF NOT EXISTS idx_audit_tenant ON audit(tenant_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_documents_dedup ON documents(tenant_id, title, content_hash);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id);
CREATE INDEX IF NOT EXISTS idx_sessions_tenant_user ON sessions(tenant_id, user_id);
CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_tenant ON jobs(tenant_id);
CREATE INDEX IF NOT EXISTS idx_summaries_scope ON summaries(tenant_id, scope, scope_id, valid);
CREATE INDEX IF NOT EXISTS idx_config_profiles_scope ON config_profiles(scope, scope_id);
CREATE INDEX IF NOT EXISTS idx_models_provider ON models(provider_id);
CREATE INDEX IF NOT EXISTS idx_workflow_runs ON workflow_runs(tenant_id, workflow_id);
CREATE INDEX IF NOT EXISTS idx_fact_sources_chunk ON fact_sources(chunk_id);
CREATE INDEX IF NOT EXISTS idx_entities_tenant_norm ON entities(tenant_id, normalized);
CREATE INDEX IF NOT EXISTS idx_feedback_tenant_chunk ON feedback(tenant_id, chunk_id);
CREATE INDEX IF NOT EXISTS idx_access_policies_subject ON access_policies(tenant_id, subject_type, subject_id);
CREATE INDEX IF NOT EXISTS idx_documents_updated ON documents(tenant_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_retrieval_events_tenant_created ON retrieval_events(tenant_id, created_at);
CREATE INDEX IF NOT EXISTS idx_retrieval_tuning_tenant ON retrieval_tuning(tenant_id, created_at);
CREATE INDEX IF NOT EXISTS idx_facts_subject ON facts(subject_id);
CREATE INDEX IF NOT EXISTS idx_facts_object ON facts(object_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_config_profiles_unique ON config_profiles(scope, scope_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_providers_name ON providers(name);
CREATE UNIQUE INDEX IF NOT EXISTS idx_models_natural ON models(provider_id, model_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_kbs_tenant_name ON kbs(tenant_id, name);
CREATE UNIQUE INDEX IF NOT EXISTS idx_assistants_tenant_name ON assistants(tenant_id, name);
CREATE UNIQUE INDEX IF NOT EXISTS idx_agents_tenant_name ON agents(tenant_id, name);
CREATE UNIQUE INDEX IF NOT EXISTS idx_indexes_tenant_name ON indexes(tenant_id, name);
CREATE UNIQUE INDEX IF NOT EXISTS idx_workflows_tenant_name ON custom_workflows(tenant_id, name);
CREATE UNIQUE INDEX IF NOT EXISTS idx_facts_natural ON facts(tenant_id, subject_id, predicate, object_id);
"""

class Store:
    def close(self):
        """Release the connection once, after any active operation finishes."""
        with self._lock:
            self._close_connection()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __init__(self, path):
        self.path = path; os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._lock = threading.RLock(); self._in_tx = False; self._tx_depth = 0
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._close_connection = weakref.finalize(self, self.conn.close)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA foreign_keys=ON")
            # Audit 3, P2-10: no WAL / busy timeout meant a second process
            # (out-of-process job worker, MCP server) on the same file hit
            # "database is locked" after the 5 s default. WAL + 30 s busy
            # timeout make the documented multi-process deployment work.
            # Hot-copy backup guidance stays stop-first (see DEPLOYMENT.md).
            try: self.conn.execute("PRAGMA journal_mode=WAL")
            except Exception: pass
            try: self.conn.execute("PRAGMA busy_timeout=30000")
            except Exception: pass
            try: self.conn.execute("PRAGMA synchronous=NORMAL")
            except Exception: pass
            # A UNIQUE index in SCHEMA can fail on a pre-existing DB that
            # already holds duplicates (e.g. duplicate facts). That must not
            # brick startup: the dedupe + per-index retry below handles it,
            # and every index is re-attempted there.
            try: self.conn.executescript(SCHEMA)
            except sqlite3.IntegrityError: pass
            # lightweight migrations for DBs created before these columns existed
            for sql in ["ALTER TABLE documents ADD COLUMN kb_id TEXT",
                        "ALTER TABLE documents ADD COLUMN owner_id TEXT",
                        "ALTER TABLE jobs ADD COLUMN user_id TEXT",
                        "ALTER TABLE jobs ADD COLUMN attempts INTEGER DEFAULT 0",
                        "ALTER TABLE jobs ADD COLUMN params TEXT",
                        "ALTER TABLE jobs ADD COLUMN started_at TEXT",
                        "ALTER TABLE jobs ADD COLUMN heartbeat_at TEXT",
                        "ALTER TABLE jobs ADD COLUMN next_run_at TEXT",
                        "ALTER TABLE reviews ADD COLUMN workflow_run_id TEXT",
                        "ALTER TABLE audit ADD COLUMN ip TEXT",
                        "ALTER TABLE audit ADD COLUMN request_id TEXT",
                        "ALTER TABLE users ADD COLUMN disabled INTEGER DEFAULT 0"]:
                try: self.conn.execute(sql)
                except Exception: pass
            # Dedupe before the UNIQUE indexes above (old DBs may hold
            # duplicates from the pre-unique era); keep the earliest row.
            for _tbl, _grp in [("providers", "name"), ("models", "provider_id, model_id"),
                               ("kbs", "tenant_id, name"), ("assistants", "tenant_id, name"),
                               ("agents", "tenant_id, name"), ("indexes", "tenant_id, name"),
                               ("custom_workflows", "tenant_id, name"),
                               ("config_profiles", "scope, scope_id")]:
                try:
                    self.conn.execute(f"DELETE FROM {_tbl} WHERE rowid NOT IN (SELECT MIN(rowid) FROM {_tbl} GROUP BY {_grp})")
                except Exception: pass
            # Facts dedupe for idx_facts_natural: re-point sources at the
            # kept fact, then drop the duplicates (sources survive).
            try:
                _dups = self.conn.execute("SELECT tenant_id, subject_id, predicate, object_id, MIN(rowid) k, GROUP_CONCAT(rowid) allids FROM facts GROUP BY tenant_id, subject_id, predicate, object_id HAVING COUNT(*) > 1").fetchall()
                for _td in _dups:
                    _keep = _td[4]; _all = [int(x) for x in str(_td[5]).split(",") if int(x) != _keep]
                    _keep_id = self.conn.execute("SELECT id FROM facts WHERE rowid=?", (_keep,)).fetchone()
                    _keep_id = _keep_id[0] if _keep_id else None
                    for _did in _all:
                        _dup_id = self.conn.execute("SELECT id FROM facts WHERE rowid=?", (_did,)).fetchone()
                        if _keep_id and _dup_id:
                            try: self.conn.execute("UPDATE OR IGNORE fact_sources SET fact_id=? WHERE fact_id=?", (_keep_id, _dup_id[0]))
                            except Exception: pass
                        try: self.conn.execute("DELETE FROM facts WHERE rowid=?", (_did,))
                        except Exception: pass
            except Exception: pass
            for _idx, _sql in [
                ("idx_messages_session", "CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id)"),
                ("idx_sessions_tenant_user", "CREATE INDEX IF NOT EXISTS idx_sessions_tenant_user ON sessions(tenant_id, user_id)"),
                ("idx_jobs_status_created", "CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs(status, created_at)"),
                ("idx_jobs_tenant", "CREATE INDEX IF NOT EXISTS idx_jobs_tenant ON jobs(tenant_id)"),
                ("idx_summaries_scope", "CREATE INDEX IF NOT EXISTS idx_summaries_scope ON summaries(tenant_id, scope, scope_id, valid)"),
                ("idx_config_profiles_scope", "CREATE INDEX IF NOT EXISTS idx_config_profiles_scope ON config_profiles(scope, scope_id)"),
                ("idx_models_provider", "CREATE INDEX IF NOT EXISTS idx_models_provider ON models(provider_id)"),
                ("idx_workflow_runs", "CREATE INDEX IF NOT EXISTS idx_workflow_runs ON workflow_runs(tenant_id, workflow_id)"),
                ("idx_fact_sources_chunk", "CREATE INDEX IF NOT EXISTS idx_fact_sources_chunk ON fact_sources(chunk_id)"),
                ("idx_entities_tenant_norm", "CREATE INDEX IF NOT EXISTS idx_entities_tenant_norm ON entities(tenant_id, normalized)"),
                ("idx_feedback_tenant_chunk", "CREATE INDEX IF NOT EXISTS idx_feedback_tenant_chunk ON feedback(tenant_id, chunk_id)"),
                ("idx_facts_subject", "CREATE INDEX IF NOT EXISTS idx_facts_subject ON facts(subject_id)"),
                ("idx_facts_object", "CREATE INDEX IF NOT EXISTS idx_facts_object ON facts(object_id)"),
                # v1.20: hot-path indexes. These live here (after the
                # ALTER migrations), NOT in SCHEMA: idx_jobs_pending
                # references next_run_at, which only exists after its
                # migration — putting it in SCHEMA broke fresh DBs.
                ("idx_chunks_doc", "CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id)"),
                ("idx_chunks_tenant", "CREATE INDEX IF NOT EXISTS idx_chunks_tenant ON chunks(tenant_id)"),
                ("idx_documents_tenant", "CREATE INDEX IF NOT EXISTS idx_documents_tenant ON documents(tenant_id)"),
                ("idx_jobs_pending", "CREATE INDEX IF NOT EXISTS idx_jobs_pending ON jobs(status, next_run_at)"),
                ("idx_feedback_tenant", "CREATE INDEX IF NOT EXISTS idx_feedback_tenant ON feedback(tenant_id)"),
                ("idx_llm_usage_tenant", "CREATE INDEX IF NOT EXISTS idx_llm_usage_tenant ON llm_usage(tenant_id, created_at)"),
                ("idx_semantic_cache_tenant", "CREATE INDEX IF NOT EXISTS idx_semantic_cache_tenant ON semantic_cache(tenant_id)"),
                ("idx_access_policies_subject", "CREATE INDEX IF NOT EXISTS idx_access_policies_subject ON access_policies(tenant_id, subject_type, subject_id)"),
                ("idx_documents_updated", "CREATE INDEX IF NOT EXISTS idx_documents_updated ON documents(tenant_id, updated_at)"),
                ("idx_retrieval_events_tenant_created", "CREATE INDEX IF NOT EXISTS idx_retrieval_events_tenant_created ON retrieval_events(tenant_id, created_at)"),
                ("idx_retrieval_tuning_tenant", "CREATE INDEX IF NOT EXISTS idx_retrieval_tuning_tenant ON retrieval_tuning(tenant_id, created_at)"),
                ("idx_config_profiles_unique", "CREATE UNIQUE INDEX IF NOT EXISTS idx_config_profiles_unique ON config_profiles(scope, scope_id)"),
                ("idx_providers_name", "CREATE UNIQUE INDEX IF NOT EXISTS idx_providers_name ON providers(name)"),
                ("idx_models_natural", "CREATE UNIQUE INDEX IF NOT EXISTS idx_models_natural ON models(provider_id, model_id)"),
                ("idx_kbs_tenant_name", "CREATE UNIQUE INDEX IF NOT EXISTS idx_kbs_tenant_name ON kbs(tenant_id, name)"),
                ("idx_assistants_tenant_name", "CREATE UNIQUE INDEX IF NOT EXISTS idx_assistants_tenant_name ON assistants(tenant_id, name)"),
                ("idx_agents_tenant_name", "CREATE UNIQUE INDEX IF NOT EXISTS idx_agents_tenant_name ON agents(tenant_id, name)"),
                ("idx_indexes_tenant_name", "CREATE UNIQUE INDEX IF NOT EXISTS idx_indexes_tenant_name ON indexes(tenant_id, name)"),
                ("idx_workflows_tenant_name", "CREATE UNIQUE INDEX IF NOT EXISTS idx_workflows_tenant_name ON custom_workflows(tenant_id, name)"),
                ("idx_facts_natural", "CREATE UNIQUE INDEX IF NOT EXISTS idx_facts_natural ON facts(tenant_id, subject_id, predicate, object_id)"),
            ]:
                try: self.conn.execute(_sql)
                except Exception as _e:
                    import sys as _sys; _sys.stderr.write(f"store migration: index {_idx} skipped ({_e})\n")
            self.conn.commit()
    def transaction(self):
        """Atomic multi-step operations: commits only on success, rolls back on error.
        Nested execute/query calls inside the block share the same lock (RLock) and
        do not commit early. Root cause fix for partial ingest / partial delete state.
        Audit 3: the outermost level issues BEGIN IMMEDIATE, so a cross-process
        writer cannot slip a row in between this transaction's opening SELECT
        and its first DELETE (the old code only took the write lock at the
        first write). Nesting is a depth counter (old _in_tx boolean went
        False on inner exit while the outer transaction was still open)."""
        from contextlib import contextmanager
        @contextmanager
        def _tx():
            with self._lock:
                _outer = (self._tx_depth == 0)
                if _outer:
                    # Audit 4, P3: a failed BEGIN IMMEDIATE used to be
                    # swallowed, so later statements ran in an implicit
                    # transaction WITHOUT the immediate write lock —
                    # weaker atomicity than the docstring promised, and
                    # exactly the read-modify-write races (quota,
                    # dedup) the lock exists to prevent. Retry once
                    # after a rollback (covers a stale implicit
                    # transaction left by an earlier error); if it
                    # still fails, fail fast instead of proceeding.
                    try: self.conn.execute("BEGIN IMMEDIATE")
                    except Exception:
                        try: self.conn.rollback()
                        except Exception: pass
                        self.conn.execute("BEGIN IMMEDIATE")
                self._tx_depth += 1; self._in_tx = True
                try:
                    yield
                    if _outer: self.conn.commit()
                except Exception:
                    if _outer:
                        try: self.conn.rollback()
                        except Exception: pass
                    raise
                finally:
                    self._tx_depth -= 1; self._in_tx = self._tx_depth > 0
        return _tx()
    def execute(self, sql, params=()):
        with self._lock:
            cur = self.conn.execute(sql, params)
            if not self._in_tx: self.conn.commit()
            return cur
    def query(self, sql, params=()):
        with self._lock: return self.conn.execute(sql, params).fetchall()
    def query_one(self, sql, params=()):
        with self._lock: return self.conn.execute(sql, params).fetchone()
    # --- auth helpers used by security layer ---
    def audit(self, tenant_id, user_id, action, target, detail="", ip="", request_id=""):
        # Audit pass 3: the audit log recorded almost nothing (only deletes)
        # and had no IP/request-id columns. Call sites now log auth + admin
        # + approval + export + backup/restore + MCP events with the
        # request context; old call sites keep working via defaults.
        self.execute("INSERT INTO audit(tenant_id,user_id,action,target,detail,created_at,ip,request_id) VALUES(?,?,?,?,?,?,?,?)",
                     (tenant_id, user_id, action, target, detail, now_iso(), ip, request_id))
    def metric_add(self, name, delta=1.0):
        # Audit 3, P2-7: the old read-then-write lost increments under
        # concurrency (two writers both read 10, both wrote 11). One
        # atomic upsert statement instead.
        self.execute("INSERT INTO metrics(name,value,updated_at) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET value=metrics.value+excluded.value, updated_at=excluded.updated_at", (name, delta, now_iso()))
    def metric_set(self, name, value):
        self.execute("INSERT OR REPLACE INTO metrics(name,value,updated_at) VALUES(?,?,?)", (name, value, now_iso()))
    def metrics_all(self): return {r["name"]: r["value"] for r in self.query("SELECT * FROM metrics")}
    def storage_bytes(self):
        # real on-disk: db file + artifacts dir (passed by caller via artifacts_bytes)
        try: db = os.path.getsize(self.path)
        except OSError: db = 0
        return db
    def delete_document_cascade(self, doc_id):
        """Deletion propagates, atomically: chunks, embeddings, fact provenance, summaries,
        chunk links, annotations and feedback for those chunks. Facts with no remaining
        provenance are deleted; others keep remaining sources."""
        with self.transaction():
            _doc = self.query_one("SELECT tenant_id FROM documents WHERE id=?", (doc_id,))
            _tenant = _doc["tenant_id"] if _doc else None
            chunk_ids = [r["id"] for r in self.query("SELECT id FROM chunks WHERE doc_id=?", (doc_id,))]
            # Batched deletes (was 5 statements per chunk — N+1 on large docs).
            for _i in range(0, len(chunk_ids), 500):
                _batch = chunk_ids[_i:_i+500]; _ph = ",".join("?" * len(_batch))
                self.execute(f"DELETE FROM embeddings WHERE chunk_id IN ({_ph})", tuple(_batch))
                self.execute(f"DELETE FROM fact_sources WHERE chunk_id IN ({_ph})", tuple(_batch))
                self.execute(f"DELETE FROM chunk_links WHERE chunk_a IN ({_ph}) OR chunk_b IN ({_ph})", tuple(_batch) + tuple(_batch))
                self.execute(f"DELETE FROM chunk_annotations WHERE chunk_id IN ({_ph})", tuple(_batch))
                self.execute(f"DELETE FROM feedback WHERE chunk_id IN ({_ph})", tuple(_batch))
            # Tenant-scoped orphan sweep (audit pass 3: the old query
            # deleted orphan facts of ALL tenants on any doc delete).
            if _tenant:
                self.execute("DELETE FROM facts WHERE tenant_id=? AND id NOT IN (SELECT fact_id FROM fact_sources)", (_tenant,))
                # Audit 4, P3: curated answers kept citing deleted
                # chunks (citations_json references chunk/doc ids),
                # so a human-curated answer could keep serving
                # evidence from a deleted document. Drop any curated
                # answer whose citations mention this document or one
                # of its chunks — the ids are random, so a string
                # match on the citations JSON cannot false-positive
                # on prose.
                _dead = {doc_id} | set(chunk_ids)
                for _ca in self.query("SELECT id, citations_json FROM curated_answers WHERE tenant_id=?", (_tenant,)):
                    _cj = _ca["citations_json"] or ""
                    if any(_d in _cj for _d in _dead):
                        self.execute("DELETE FROM curated_answers WHERE id=?", (_ca["id"],))
                # Audit 3, P2-2: entities were never cleaned here (only via
                # a separate cleanup job), so deleted docs left ghost
                # entities in the visualisation forever.
                self.execute("DELETE FROM entities WHERE tenant_id=? AND id NOT IN (SELECT subject_id FROM facts UNION SELECT object_id FROM facts)", (_tenant,))
                # Audit 3, P2-3: a summary citing chunks from docs A and B
                # stayed valid after A was deleted (old rule invalidated
                # only fully-sourced summaries), still exposing A's text.
                # Any intersection with the deleted chunk set invalidates.
                _cset = set(chunk_ids)
                for s in self.query("SELECT id, source_chunk_ids FROM summaries WHERE tenant_id=? AND valid=1", (_tenant,)):
                    try: _ids = json.loads(s["source_chunk_ids"] or "[]")
                    except Exception: _ids = []
                    if _ids and _cset.intersection(_ids):
                        self.execute("UPDATE summaries SET valid=0 WHERE id=?", (s["id"],))
            self.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
            self.execute("DELETE FROM canonical_text WHERE doc_id=?", (doc_id,))
            self.execute("DELETE FROM documents WHERE id=?", (doc_id,))

def pack_vec(vec):
    return struct.pack(f"<{len(vec)}f", *vec)
def unpack_vec(blob):
    n = len(blob)//4; return list(struct.unpack(f"<{n}f", blob))
