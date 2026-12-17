"""Tier 2 tests: community reports/global/DRIFT, dual-level, RAPTOR,
postprocessors, self-query, judge gating, memory summarisation, backup."""
import os, sys, unittest, tempfile, json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common.config import validate, load_config
from storage.store import Store
from security.auth import AuthService
from indexing.embedding import DeterministicEmbedding
from ingestion.pipeline import ingest
from graph.reports import generate_community_reports, global_query, drift_query, list_reports
from retrieval.dual import dual_retrieve
from indexing.raptor import build_raptor, raptor_query, list_raptor
from ranking.post import mmr_select, lost_in_the_middle
from retrieval.selfquery import parse_self_query
from observability.judge import _parse_judge
from session.memory import summarize_excess, session_summary
from administration.backup import backup_tenant, restore_tenant

TEXT = (b"Acme Corp reported revenue of 42 million dollars in 2024. "
        b"Priya Sharma announced the Nova product launch. Acme Corp acquired Beta Ltd.")

class Tier2(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp(); self.store = Store(os.path.join(tmp, "t.db"))
        auth = AuthService(self.store); auth.register("alice", "pw123456", "tenant-a", "admin")
        _, self.ctx = auth.login("alice", "pw123456"); self.emb = DeterministicEmbedding()
        self.cfg = validate(load_config()); self.art = os.path.join(tmp, "art")
        self.doc = ingest(self.store, self.cfg, self.emb, self.art, self.ctx, "D1", "txt", TEXT)
    def test_community_reports_and_global(self):
        reps = generate_community_reports(self.store, "tenant-a")
        self.assertTrue(reps); self.assertIn("Acme Corp", reps[0]["text"])
        self.assertEqual(len(list_reports(self.store, "tenant-a")), len(reps))
        g = global_query(self.store, self.cfg, self.emb, self.ctx, "Acme revenue?")
        self.assertEqual(g["mode"], "global"); self.assertTrue(g["reports_used"]); self.assertTrue(g["results"])
        d = drift_query(self.store, self.cfg, self.emb, self.ctx, "Acme revenue?")
        self.assertEqual(d["mode"], "drift"); self.assertTrue(d["primer_reports"])
    def test_dual_modes(self):
        generate_community_reports(self.store, "tenant-a")
        for mode in ("naive", "local", "global", "hybrid", "mix"):
            out = dual_retrieve(self.store, self.cfg, self.emb, self.ctx, "Acme Corp revenue?", mode=mode)
            self.assertEqual(out["mode"], mode); self.assertIn("low_keywords", out); self.assertIn("high_keywords", out)
        self.assertTrue(dual_retrieve(self.store, self.cfg, self.emb, self.ctx, "Acme Corp revenue?", mode="local")["results"])
    def test_raptor(self):
        out = build_raptor(self.store, self.cfg, self.emb, self.ctx, self.doc["doc_id"])
        self.assertTrue(out["clusters"]); self.assertEqual(out["clusters"][0]["method"], "similarity_clustered_not_gmm")
        self.assertTrue(list_raptor(self.store, self.ctx, self.doc["doc_id"]))
        q = raptor_query(self.store, self.cfg, self.emb, self.ctx, "Acme revenue?")
        self.assertEqual(q["mode"], "raptor"); self.assertTrue(q["results"])
    def test_postprocessors_and_selfquery(self):
        from retrieval.engine import retrieve
        res = retrieve(self.store, self.cfg, self.emb, self.ctx, "Acme revenue?", use_graph=False)["results"]
        mmr = mmr_select(self.store, res, lambda_param=0.5)
        self.assertEqual(len(mmr), len(res))
        litm = lost_in_the_middle(res)
        self.assertEqual([r["chunk_id"] for r in litm], [r["chunk_id"] for r in sorted(res, key=lambda x: -x["score"])][0::2] + list(reversed([r["chunk_id"] for r in sorted(res, key=lambda x: -x["score"])][1::2])))
        sq = parse_self_query("What did Acme report in the finance section?")
        self.assertEqual(sq["filters"].get("section"), "finance")
        sq2 = parse_self_query("Acme revenue after 2023 in pdf format?")
        self.assertEqual(sq2["filters"]["date_from"], "2023-01-01T00:00:00Z"); self.assertEqual(sq2["filters"]["format"], "pdf")
    def test_judge_parsing_never_invents(self):
        self.assertEqual(_parse_judge('{"faithfulness": 0.8, "relevancy": 0.9, "correctness": 0.7}'), {"faithfulness": 0.8, "relevancy": 0.9, "correctness": 0.7})
        self.assertIsNone(_parse_judge('{"faithfulness": 2.0}'))
        self.assertIsNone(_parse_judge('no json here'))
    def test_memory_summarisation_and_backup(self):
        self.store.execute("INSERT INTO sessions VALUES(?,?,?,?,?)", ("SES-1", "tenant-a", self.ctx.user_id, 1, "2026-01-01T00:00:00Z"))
        for i in range(12):
            self.store.execute("INSERT INTO messages(session_id,role,text_content,created_at) VALUES(?,?,?,?)", ("SES-1", "user" if i % 2 == 0 else "assistant", f"Message {i} about Acme revenue. Extra detail here.", "2026-01-01T00:00:00Z"))
        s = summarize_excess(self.store, "tenant-a", "SES-1", 5)
        self.assertIsNotNone(s); self.assertIn("Acme", s)
        self.assertEqual(self.store.query_one("SELECT COUNT(*) c FROM messages WHERE session_id=?", ("SES-1",))["c"], 5)
        self.assertEqual(session_summary(self.store, "tenant-a", "SES-1"), s)
        bk = backup_tenant(self.store, "tenant-a")
        self.assertEqual(bk["tenant_id"], "tenant-a"); self.assertTrue(bk["tables"]["documents"])
        store2 = Store(os.path.join(tempfile.mkdtemp(), "t2.db"))
        counts = restore_tenant(store2, "tenant-a", bk)
        self.assertEqual(counts["documents"], len(bk["tables"]["documents"]))
        with self.assertRaises(ValueError): restore_tenant(store2, "tenant-b", bk)
if __name__ == "__main__": unittest.main()
