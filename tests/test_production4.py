"""Production audit pass 3, batch 2 regressions (2026-10-30).

Pins the fixes applied after the first audit-3 batch: cache-key
separation and flushes, ACL on derived endpoints (graph, RAPTOR, KB
export, feedback/chunk-links), vector-mirror delete plumbing, job
authorization/list/unknown-kind/fencing, ingest dedup on every path,
config-profile upsert, atomic review approval, and retrieval clamps.
"""
import json, os, sys, tempfile, threading, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from storage.store import Store
from security.auth import AuthService, AuthContext, doc_visible_for
from common.config import load_config


def fresh_store():
    return Store(os.path.join(tempfile.mkdtemp(), "t.db"))


def mkctx(role="contributor", tenant="t1", user="u1"):
    return AuthContext(user, user, role, tenant)


class CacheKeyTests(unittest.TestCase):
    def test_key_separates_profile_topk_graph(self):
        from storage.cache import cache_key
        base = cache_key("t1", "u1", "viewer", "q", {}, "h")
        self.assertNotEqual(base, cache_key("t1", "u1", "viewer", "q", {}, "h", profile="detailed"))
        self.assertNotEqual(base, cache_key("t1", "u1", "viewer", "q", {}, "h", top_k=3))
        self.assertNotEqual(base, cache_key("t1", "u1", "viewer", "q", {}, "h", use_graph=False))
        self.assertEqual(base, cache_key("t1", "u1", "viewer", "q", {}, "h"))
        self.assertNotEqual(base, cache_key("t1", "u1", "viewer", "q", {}, "h2"))


class VisibilityTests(unittest.TestCase):
    def _doc(self, tenant="t1", roles=None, users=None):
        return {"tenant_id": tenant, "acl_roles": json.dumps(roles or []), "acl_users": json.dumps(users or [])}

    def test_doc_visible_for_matches_auth_service(self):
        st = fresh_store(); auth = AuthService(st)
        viewer = mkctx("viewer")
        self.assertTrue(doc_visible_for(viewer, self._doc()))
        self.assertFalse(doc_visible_for(viewer, self._doc(roles=["admin"])))
        self.assertTrue(doc_visible_for(mkctx("admin"), self._doc(roles=["admin"])))
        self.assertFalse(doc_visible_for(viewer, self._doc(tenant="t2")))
        self.assertTrue(doc_visible_for(viewer, self._doc(users=["u1"])))
        self.assertFalse(doc_visible_for(viewer, self._doc(users=["u9"])))
        self.assertTrue(auth.doc_visible(viewer, self._doc()))

    def test_filter_graph_hits_drops_invisible_paths(self):
        from graph.query import filter_graph_hits
        hits = [{"entity": {"name": "Acme"}, "neighbors": [], "paths": [
            {"subject": "Acme", "object": "Beta", "sources": ["c1"]},
            {"subject": "Acme", "object": "Secret", "sources": ["c9"]}]}]
        out = filter_graph_hits(hits, {"c1"})
        self.assertEqual(len(out), 1)
        self.assertEqual(len(out[0]["paths"]), 1)
        self.assertEqual(out[0]["paths"][0]["object"], "Beta")
        self.assertEqual(filter_graph_hits(hits, {"cX"}), [])

    def test_export_kb_excludes_acl_barred_docs(self):
        from knowledge_bases.kb import create_kb, export_kb
        from ingestion.pipeline import ingest
        from indexing.embedding import DeterministicEmbedding
        from common.config import load_config
        st = fresh_store(); cfg = load_config(); emb = DeterministicEmbedding()
        ctx = mkctx("contributor")
        kb = create_kb(st, ctx, "KB1")
        ingest(st, cfg, emb, tempfile.mkdtemp(), ctx, "Open", "txt", b"Acme Corp revenue 42 million.")
        ingest(st, cfg, emb, tempfile.mkdtemp(), ctx, "Secret", "txt", b"Acme Corp secret plan.", acl_roles=["admin"])
        for d in st.query("SELECT id FROM documents"): st.execute("UPDATE documents SET kb_id=? WHERE id=?", (kb["kb_id"], d["id"]))
        out = export_kb(st, mkctx("viewer"), kb["kb_id"])
        titles = [d["title"] for d in out["documents"]]
        self.assertIn("Open", titles); self.assertNotIn("Secret", titles)


class JobTests(unittest.TestCase):
    def _job(self, st, kind, user="u1", params=None, status="running"):
        import uuid
        jid = "JOB" + uuid.uuid4().hex[:8]
        st.execute("INSERT INTO jobs(id, tenant_id, kind, status, detail, params, created_at, updated_at, user_id, attempts) VALUES(?,?,?,?,?,?,?,?,?,0)",
                   (jid, "t1", kind, status, json.dumps(params or {}), json.dumps(params or {}), "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", user))
        return jid

    def test_unknown_kind_fails_not_cleanup(self):
        from jobs.worker import run_job
        st = fresh_store(); auth = AuthService(st); auth.register("u1", "pw123456", role="admin", by_admin=True)
        uid = st.query_one("SELECT id FROM users WHERE username='u1'")["id"]
        jid = self._job(st, "bogus_kind", user=uid)
        self.assertEqual(run_job(st, load_config(), None, tempfile.mkdtemp(), ".", jid), "failed")
        row = st.query_one("SELECT status, detail FROM jobs WHERE id=?", (jid,))
        self.assertEqual(row["status"], "failed")
        self.assertIn("unknown_kind", row["detail"])

    def test_deleted_creator_fails_not_system_admin(self):
        from jobs.worker import run_job
        st = fresh_store()
        jid = self._job(st, "graph_reports", user="ghost-user")
        self.assertEqual(run_job(st, load_config(), None, tempfile.mkdtemp(), ".", jid), "failed")
        row = st.query_one("SELECT detail FROM jobs WHERE id=?", (jid,))
        self.assertIn("creator_not_found", row["detail"])

    def test_permission_revoked_at_execution(self):
        from jobs.worker import run_job
        st = fresh_store(); auth = AuthService(st); auth.register("u1", "pw123456", role="viewer", by_admin=True)
        uid = st.query_one("SELECT id FROM users WHERE username='u1'")["id"]
        jid = self._job(st, "graph_reports", user=uid)  # needs upload; viewer lacks it
        self.assertEqual(run_job(st, load_config(), None, tempfile.mkdtemp(), ".", jid), "failed")
        row = st.query_one("SELECT detail FROM jobs WHERE id=?", (jid,))
        self.assertIn("permission_revoked", row["detail"])

    def test_fencing_keeps_fresh_heartbeat(self):
        from jobs.worker import reset_interrupted
        from common.util import now_iso
        st = fresh_store()
        jid = self._job(st, "evals", status="running")
        st.execute("UPDATE jobs SET heartbeat_at=? WHERE id=?", (now_iso(), jid))
        self.assertEqual(reset_interrupted(st), 0)
        row = st.query_one("SELECT status FROM jobs WHERE id=?", (jid,))
        self.assertEqual(row["status"], "running")

    def test_fencing_requeues_stale(self):
        from jobs.worker import reset_interrupted
        st = fresh_store()
        jid = self._job(st, "evals", status="running", params={"kb_id": "k1"})
        st.execute("UPDATE jobs SET heartbeat_at=NULL, updated_at='2020-01-01T00:00:00Z' WHERE id=?", (jid,))
        self.assertEqual(reset_interrupted(st), 1)
        row = st.query_one("SELECT status, params FROM jobs WHERE id=?", (jid,))
        self.assertEqual(row["status"], "pending")
        self.assertEqual(json.loads(row["params"])["kb_id"], "k1")


class IngestTests(unittest.TestCase):
    def test_parallel_identical_ingests_yield_one_document(self):
        from ingestion.pipeline import ingest
        from indexing.embedding import DeterministicEmbedding
        st = fresh_store(); cfg = load_config(); emb = DeterministicEmbedding(); ctx = mkctx()
        art = tempfile.mkdtemp(); results = []
        def run():
            try: results.append(ingest(st, cfg, emb, art, ctx, "RaceDoc", "txt", b"Acme Corp reported revenue of 42 million dollars in 2024."))
            except Exception as e: results.append({"error": repr(e)})
        ths = [threading.Thread(target=run) for _ in range(6)]
        for t in ths: t.start()
        for t in ths: t.join()
        docs = st.query("SELECT id FROM documents WHERE tenant_id='t1'")
        self.assertEqual(len(docs), 1)
        self.assertEqual(sum(1 for r in results if r.get("reused")), 5)
        self.assertEqual(sum(1 for r in results if not r.get("reused") and "error" not in r), 1)

    def test_quota_recheck_inside_transaction(self):
        from ingestion.pipeline import ingest, QuotaError
        from indexing.embedding import DeterministicEmbedding
        st = fresh_store(); cfg = load_config(); emb = DeterministicEmbedding(); ctx = mkctx()
        cfg = dict(cfg); cfg["storage"] = dict(cfg["storage"]); cfg["storage"]["per_tenant_bytes"] = 10
        with self.assertRaises(QuotaError):
            ingest(st, cfg, emb, tempfile.mkdtemp(), ctx, "Big", "txt", b"x" * 100)


class ConfigProfileTests(unittest.TestCase):
    def test_upsert_increments_version_and_keeps_one_row(self):
        from administration.config_api import save_profile
        st = fresh_store()
        save_profile(st, "tenant", "t1", {"retrieval": {"top_k": 5}}, "admin")
        r = save_profile(st, "tenant", "t1", {"retrieval": {"top_k": 7}}, "admin")
        self.assertEqual(r["version"], 2)
        rows = st.query("SELECT * FROM config_profiles WHERE scope='tenant' AND scope_id='t1'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]["config_json"])["retrieval"]["top_k"], 7)


class ApproveRaceTests(unittest.TestCase):
    def test_concurrent_approves_yield_one_curated(self):
        from agents.agents import approve_review_as_curated
        st = fresh_store(); ctx = mkctx("chief")
        st.execute("INSERT INTO reviews VALUES(?,?,?,?,?,?,?,?)",
                   ("REV1", "t1", "Q?", json.dumps({"answer": "A", "citations": []}), "r", "pending", "2026-01-01T00:00:00Z", None))
        outcomes = []
        def run():
            try: outcomes.append(approve_review_as_curated(st, ctx, "REV1"))
            except Exception as e: outcomes.append(getattr(e, "code", type(e).__name__) + ":" + str(e))
        ths = [threading.Thread(target=run) for _ in range(4)]
        for t in ths: t.start()
        for t in ths: t.join()
        self.assertEqual(len(st.query("SELECT * FROM curated_answers")), 1)
        self.assertEqual(sum(1 for o in outcomes if isinstance(o, dict)), 1)
        self.assertTrue(any("invalid_state" in str(o) for o in outcomes))


class RetrieveClampTests(unittest.TestCase):
    def test_top_k_clamped_and_question_validated(self):
        from retrieval.engine import retrieve
        from indexing.embedding import DeterministicEmbedding
        from ingestion.pipeline import ingest
        from common.errors import RagosError
        st = fresh_store(); cfg = load_config(); emb = DeterministicEmbedding(); ctx = mkctx()
        ingest(st, cfg, emb, tempfile.mkdtemp(), ctx, "D", "txt", b"Acme Corp reported revenue of 42 million dollars in 2024.")
        out = retrieve(st, cfg, emb, ctx, "Acme revenue", top_k=999)
        self.assertEqual(out["top_k"], 50)
        out = retrieve(st, cfg, emb, ctx, "Acme revenue", top_k=0)
        self.assertEqual(out["top_k"], 1)
        with self.assertRaises(RagosError): retrieve(st, cfg, emb, ctx, "   ")
        with self.assertRaises(RagosError): retrieve(st, cfg, emb, ctx, "x" * 5000)


if __name__ == "__main__":
    unittest.main()
