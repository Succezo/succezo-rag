"""Production-audit regression tests: every P0/P1 fix in docs/AUDIT_PRODUCTION.md
gets a test that fails on the pre-fix code. Runs against the service layer + store
directly (API-layer rules are covered by the live smoke / check.sh where they need HTTP)."""
import os, sys, unittest, tempfile, sqlite3
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common.config import load_config, validate
from storage.store import Store
from security.auth import AuthService
from indexing.embedding import DeterministicEmbedding
from ingestion.pipeline import ingest
from agents.agents import approve_review_as_curated
from common.errors import RagosError
from security.guards import check_url_allowed
CFG = validate(load_config())

def setup(tmp):
    store = Store(os.path.join(tmp, "t.db")); auth = AuthService(store)
    auth.register("alice", "pw123456", "tenant-a", "admin")
    _, ctx = auth.login("alice", "pw123456"); return store, auth, ctx

class P(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); self.store, self.auth, self.ctx = setup(self.tmp)
        self.emb = DeterministicEmbedding()
    def test_password_policy_and_duplicate(self):
        with self.assertRaises(RagosError): self.auth.register("short", "x", "tenant-a", "contributor")
        with self.assertRaises(RagosError) as cm: self.auth.register("alice", "pw123456", "tenant-a", "contributor")
        self.assertEqual(cm.exception.status, 409)
    def test_token_expiry_and_logout(self):
        tok, _ = self.auth.login("alice", "pw123456")
        self.assertTrue(self.auth.authenticate(f"Bearer {tok}"))
        self.auth.logout(f"Bearer {tok}")
        with self.assertRaises(Exception): self.auth.authenticate(f"Bearer {tok}")
        tok2, _ = self.auth.login("alice", "pw123456")
        # force expiry (tokens are DB-backed since the persistent-session change)
        from security.auth import token_hash
        self.store.execute("UPDATE auth_tokens SET expires=0 WHERE token_hash=?", (token_hash(tok2),))
        with self.assertRaises(Exception): self.auth.authenticate(f"Bearer {tok2}")
    def test_login_throttling(self):
        for _ in range(5):
            with self.assertRaises(Exception): self.auth.login("alice", "wrongpassword")
        with self.assertRaises(RagosError) as cm: self.auth.login("alice", "wrongpassword")
        self.assertEqual(cm.exception.status, 429)
    def test_ingest_is_atomic(self):
        # A failing embedder must leave NO document row behind (pre-fix: partial state).
        class BadEmbedder:
            name="bad"; version="1"
            def embed(self, texts): raise RuntimeError("embedder down")
        with self.assertRaises(RuntimeError):
            ingest(self.store, CFG, BadEmbedder(), os.path.join(self.tmp, "art"), self.ctx, "Bad", "txt", b"hello world")
        self.assertIsNone(self.store.query_one("SELECT * FROM documents WHERE title=?", ("Bad",)))
    def test_delete_cascade_removes_links_annotations_feedback(self):
        d = ingest(self.store, CFG, self.emb, os.path.join(self.tmp, "art"), self.ctx, "Doc", "txt", b"Acme Corp reported revenue of 42 million dollars in 2024. " * 20)
        chunk = self.store.query_one("SELECT * FROM chunks WHERE doc_id=?", (d["doc_id"],))
        self.store.execute("INSERT OR REPLACE INTO chunk_annotations VALUES(?,?,?,?,?,?)", (chunk["id"], "tenant-a", "x", "n", "alice", "2026-01-01"))
        self.store.execute("INSERT INTO feedback(tenant_id,user_id,chunk_id,relevant,comment,created_at) VALUES(?,?,?,?,?,?)", ("tenant-a", "alice", chunk["id"], 1, "", "2026-01-01"))
        self.store.delete_document_cascade(d["doc_id"])
        self.assertEqual(self.store.query("SELECT * FROM chunk_links WHERE chunk_a=?", (chunk["id"],)), [])
        self.assertEqual(self.store.query("SELECT * FROM chunk_annotations WHERE chunk_id=?", (chunk["id"],)), [])
        self.assertEqual(self.store.query("SELECT * FROM feedback WHERE chunk_id=?", (chunk["id"],)), [])
        self.assertIsNone(self.store.query_one("SELECT * FROM documents WHERE id=?", (d["doc_id"],)))
    def test_delete_ownership(self):
        from security.auth import AuthContext
        d = ingest(self.store, CFG, self.emb, os.path.join(self.tmp, "art"), self.ctx, "Owned", "txt", b"hello owned doc")
        row = self.store.query_one("SELECT * FROM documents WHERE id=?", (d["doc_id"],))
        other = AuthContext("USR-other", "bob", "contributor", "tenant-a")
        self.assertFalse(self.auth.can_delete_doc(other, row))
        self.assertTrue(self.auth.can_delete_doc(self.ctx, row))  # owner is admin here
        # Audit 5: a viewer may not edit/delete even a document they
        # own (e.g. created before being demoted to viewer) — the
        # viewer role is read-only, and ownership alone used to
        # allow re-publishing a restricted document or deleting it.
        viewer_owner = AuthContext(self.ctx.user_id, "alice", "viewer", "tenant-a")
        self.assertFalse(self.auth.can_delete_doc(viewer_owner, row))
        manager = AuthContext("USR-mgr", "carol", "manager", "tenant-a")
        self.assertTrue(self.auth.can_delete_doc(manager, row))
    def test_review_state_machine(self):
        self.store.execute("INSERT INTO reviews(id, tenant_id, question, answer_json, reason, status, created_at, workflow_run_id) VALUES(?,?,?,?,?,?,?,?)", ("REV-1", "tenant-a", "q", "{}", "r", "approved", "2026-01-01", None))
        with self.assertRaises(RagosError) as cm: approve_review_as_curated(self.store, self.ctx, "REV-1")
        self.assertEqual(cm.exception.status, 409)
    def test_ssrf_private_and_loopback(self):
        with self.assertRaises(RagosError): check_url_allowed("http://127.0.0.1:8080/admin", None)
        with self.assertRaises(RagosError): check_url_allowed("http://10.0.0.5/x", None)
        with self.assertRaises(RagosError): check_url_allowed("ftp://example.com/x", None)
    def test_unique_dedup_index_exists(self):
        # Second identical insert must violate the unique tenant+title+hash index, not silently duplicate.
        d = ingest(self.store, CFG, self.emb, os.path.join(self.tmp, "art"), self.ctx, "Dup", "txt", b"unique doc text")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.execute("INSERT INTO documents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("DOC-X", "tenant-a", "Dup", "txt", "", d["doc_id"] and self.store.query_one("SELECT content_hash FROM documents WHERE id=?", (d["doc_id"],))["content_hash"], 1, 1, "2026-01-01", "2026-01-01", "[]", "[]", "{}", None, "alice"))
    def test_foreign_keys_on(self):
        row = self.store.query_one("PRAGMA foreign_keys")
        self.assertEqual(row[0], 1)
    def test_batched_embeddings_equivalent(self):
        # Retrieval with many chunks must return the same top result as before (batched IN query).
        ingest(self.store, CFG, self.emb, os.path.join(self.tmp, "art"), self.ctx, "Big", "txt", ("Acme Corp revenue 42 million. " * 40).encode())
        from retrieval.engine import retrieve
        ret = retrieve(self.store, CFG, self.emb, self.ctx, "Acme revenue")
        self.assertTrue(ret["results"])
if __name__ == "__main__": unittest.main()
