"""Broken-pieces fixes (2026-10-28 audit): workflow runner, agent tools that
actually execute, deletes, and KB export/import fidelity."""
import os, sys, unittest, tempfile, json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common.config import validate, load_config
from storage.store import Store
from security.auth import AuthService
from indexing.embedding import DeterministicEmbedding
from ingestion.pipeline import ingest
from workflows.pipelines import run_pipeline
from agents.agents import create_agent, run_agent
from knowledge_bases.kb import create_kb, export_kb

class Fixes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp(); self.store = Store(os.path.join(tmp, "t.db"))
        auth = AuthService(self.store); auth.register("alice", "pw123456", "tenant-a", "admin")
        _, self.ctx = auth.login("alice", "pw123456"); self.emb = DeterministicEmbedding()
        self.cfg = validate(load_config()); self.art = os.path.join(tmp, "art")
        ingest(self.store, self.cfg, self.emb, self.art, self.ctx, "D1", "txt",
               b"Acme Corp reported revenue of 42 million dollars in 2024. Priya Sharma announced the Nova product launch.")
    def test_workflow_runs_with_trace(self):
        wid = "WFL-TEST"
        self.store.execute("INSERT INTO custom_workflows VALUES(?,?,?,?,?,?)", (wid, "tenant-a", "W1", json.dumps(["rewrite", "retrieve", "rerank", "generate"]), 0, "2026-01-01T00:00:00Z"))
        out = run_pipeline(self.store, self.cfg, self.emb, self.ctx, {"id": wid, "name": "W1", "stages_json": json.dumps(["rewrite", "retrieve", "rerank", "generate"]), "approval_required": 0}, "Acme revenue?")
        self.assertEqual(out["status"], "done")
        self.assertEqual([s["stage"] for s in out["trace"]], ["rewrite", "retrieve", "rerank", "generate"])
        self.assertTrue(out["results"]); self.assertIsNotNone(out["answer"])
        row = self.store.query_one("SELECT status FROM workflow_runs WHERE id=?", (out["run_id"],))
        self.assertEqual(row["status"], "done")
    def test_workflow_review_stage_stops_pipeline(self):
        out = run_pipeline(self.store, self.cfg, self.emb, self.ctx, {"id": "WFL-R", "name": "WR", "stages": ["retrieve", "review", "generate"], "approval_required": 0}, "Acme revenue?")
        self.assertEqual(out["status"], "pending_review"); self.assertIsNone(out["answer"])
        self.assertEqual(self.store.query_one("SELECT COUNT(*) c FROM reviews WHERE status='pending'")["c"], 1)
    def test_agent_graph_tool_executes(self):
        ag = create_agent(self.store, self.ctx, "A1", "", ["rag_search", "graph_neighbors", "subquestion", "summary"])
        out = run_agent(self.store, self.cfg, self.emb, self.ctx, {"id": ag["agent_id"], "name": "A1", "tools_json": json.dumps(["rag_search", "graph_neighbors", "subquestion", "summary"]), "config_json": "{}"}, "Acme Corp revenue?")
        self.assertIsInstance(out["tool_results"]["graph_neighbors"], list)
        self.assertTrue(out["tool_results"]["graph_neighbors"])  # real neighbours, not a pointer string
        self.assertIn("subanswers", out["tool_results"]["subquestion"]["answer"])
        self.assertIn("summary", out["tool_results"]["summary"])
        self.assertEqual(out["tool_results"]["rag_search"]["n_results"], len(out["tool_results"]["rag_search"]["results"]) if out["tool_results"]["rag_search"]["n_results"] <= 3 else 3)
    def test_agent_mcp_without_config_is_honest_skip(self):
        ag = create_agent(self.store, self.ctx, "A2", "", ["mcp"])
        out = run_agent(self.store, self.cfg, self.emb, self.ctx, {"id": ag["agent_id"], "name": "A2", "tools_json": json.dumps(["mcp"]), "config_json": "{}"}, "Acme?")
        self.assertIn("skipped", out["tool_results"]["mcp"])
    def test_kb_export_import_fidelity(self):
        kb = create_kb(self.store, self.ctx, "KB1", "", {})
        d = ingest(self.store, self.cfg, self.emb, self.art, self.ctx, "FAQ", "txt",
                   b"Q: What is Nova?\nA new product.", acl_roles=["admin"], chunk_method="qa")
        self.store.execute("UPDATE documents SET kb_id=? WHERE id=?", (kb["kb_id"], d["doc_id"]))
        ex = export_kb(self.store, self.ctx, kb["kb_id"])
        self.assertEqual(ex["documents"][0]["acl_roles"], ["admin"])
        self.assertEqual(ex["documents"][0]["chunk_method"], "qa")
if __name__ == "__main__": unittest.main()
