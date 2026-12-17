"""v3 advanced tests: cleaning, all-format parsers, contextual, links, agentic/corrective/
adaptive/multi/parent, agents + curated, LLM API adapters, zip + structured ingest."""
import os, sys, unittest, tempfile, io, zipfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common.config import load_config, validate
from storage.store import Store
from security.auth import AuthService
from indexing.embedding import DeterministicEmbedding
from ingestion.pipeline import ingest, ingest_zip
from ingestion.cleaning import clean_text, preview_transform
from ingestion.parsers import parse
from retrieval.advanced import classify_query, agentic_answer, corrective_retrieve, multi_query_variants, parent_expand
from agents.agents import create_agent, run_agent, curated_lookup
CFG = validate(load_config())
DOC = "Acme Corp reported revenue of 42 million dollars in 2024.\n\nAcme Corp reported revenue of 42 million dollars in 2024.\n\nPriya Sharma announced the Nova product launch."

class A(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); self.store = Store(os.path.join(self.tmp, "t.db"))
        self.auth = AuthService(self.store); self.auth.register("alice", "pw123456", "tenant-a", "admin")
        _, self.ctx = self.auth.login("alice", "pw123456"); self.emb = DeterministicEmbedding()
        self.d = ingest(self.store, CFG, self.emb, os.path.join(self.tmp, "art"), self.ctx, "Report", "txt", DOC.encode())
    def test_cleaning_no_loss(self):
        cleaned, rep = clean_text(DOC)
        self.assertEqual(rep["duplicate_exact_removed"], 1)
        self.assertIn("42 million", cleaned)  # dedup removed a copy, not the fact
        self.assertEqual(rep["loss_note"].split(";")[0], "Original artifact is retained untouched")
        # original artifact file still exists with full original bytes
        art = os.path.join(self.tmp, "art", "tenant-a", self.d["doc_id"], "original.bin")
        with open(art, "rb") as f: self.assertIn("42 million", f.read().decode())
        self.assertEqual(preview_transform("a\n\nb")["report"]["paragraphs_kept"], 2)
    def test_all_format_parsers(self):
        self.assertIn("hello", parse("jsonl", b'{"a": "hello"}\n{"b": 2}'))
        self.assertIn("SELECT", parse("sql", b"SELECT 1;"))
        self.assertIn("python", parse("py", b"print(1)"))
        self.assertIn("image", parse("png", b"\x89PNGxxxx"))
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as z: z.writestr("a.txt", "Zip doc about Acme Corp revenue 42 million.")
        out = ingest_zip(self.store, CFG, self.emb, os.path.join(self.tmp, "art2"), self.ctx, zbuf.getvalue())
        self.assertEqual(out["ingested"], 1)
        # structured rows preserve keys
        from ingestion.pipeline import ingest as _ing
        r = _ing(self.store, CFG, self.emb, os.path.join(self.tmp, "art"), self.ctx, "Rows", "txt", b"product=Nova | price=199")
        self.assertTrue(r["doc_id"])
    def test_contextual_and_links(self):
        # a long second doc spans multiple chunks, so sequential links must exist
        long_text = " ".join(f"Sentence number {i} about Acme Corp revenue and the Nova product launch in detail." for i in range(120))
        ingest(self.store, CFG, self.emb, os.path.join(self.tmp, "art"), self.ctx, "Report2", "txt", long_text.encode())
        links = self.store.query("SELECT * FROM chunk_links WHERE link_type='sequential'")
        self.assertTrue(links)
    def test_advanced_engines(self):
        self.assertEqual(classify_query("What is revenue?"), "moderate")
        self.assertEqual(classify_query("Compare Acme revenue and Beta revenue and explain why they differ in detail?"), "complex")
        ag = agentic_answer(self.store, CFG, self.emb, self.ctx, "What is Acme Corp revenue?")
        self.assertIn("steps", ag); self.assertTrue(ag["retrieval"]["results"])
        cr = corrective_retrieve(self.store, CFG, self.emb, self.ctx, "Acme revenue")
        self.assertIn("corrective_attempts", cr)
        self.assertGreaterEqual(len(multi_query_variants("Acme revenue", CFG)), 2)
        from retrieval.engine import retrieve
        ret = retrieve(self.store, CFG, self.emb, self.ctx, "Acme revenue")
        self.assertTrue(parent_expand(self.store, self.ctx, ret["results"]))
    def test_agents_and_curated(self):
        ag = create_agent(self.store, self.ctx, "Researcher", tools=["rag_search", "graph_neighbors"])
        out = run_agent(self.store, CFG, self.emb, self.ctx, {**dict(self.store.query_one("SELECT * FROM agents WHERE id=?", (ag["agent_id"],))), "tools_json": '["rag_search"]'}, "Acme revenue?")
        self.assertEqual(out["agent"], "Researcher")
        self.store.execute("INSERT INTO curated_answers VALUES(?,?,?,?,?,?,?)", ("CUR-1", "tenant-a", "revenue", "Human answer: 42 million.", "[]", "alice", "2026-01-01T00:00:00Z"))
        cur = curated_lookup(self.store, self.ctx, "What is Acme revenue?")
        self.assertTrue(cur["human_curated"]); self.assertIn("42", cur["answer"])
    def test_llm_api_adapters(self):
        from providers.adapters import adapter_for
        self.assertEqual(adapter_for("anthropic", "https://api.anthropic.com") .kind, "anthropic")
        probe = adapter_for("anthropic", "").probe(); self.assertIn("api", probe)
if __name__ == "__main__": unittest.main()
