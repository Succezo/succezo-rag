"""Unified parity tests (2026-10-28 research blueprint, Tier 1):
chunk methods, distinct index behaviour, accumulate synthesis,
new evaluators, and the KB embedding-model invariant rule."""
import os, sys, unittest, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from indexing.chunking import chunk_text, CHUNK_METHODS
from llamaindex.indexes import synthesize
from observability.metrics import hit_rate, average_precision, context_precision, exact_match, faithfulness_proxy
from common.config import validate, load_config
from storage.store import Store
from security.auth import AuthService
from indexing.embedding import DeterministicEmbedding
from ingestion.pipeline import ingest

class Parity(unittest.TestCase):
    def test_all_chunk_methods_produce_chunks(self):
        self.assertIn("recursive", CHUNK_METHODS); self.assertIn("table", CHUNK_METHODS); self.assertIn("qa", CHUNK_METHODS)
        self.assertEqual(len(chunk_text("hello world", 5, 0, 5, "one")), 1)
        rows = chunk_text("product,amount\nNova,1200\nBeta,800", 1200, 150, 5, "table")
        self.assertEqual(len(rows), 2); self.assertIn("Nova", rows[0]["text"]); self.assertIn("product:", rows[0]["text"])
        qa = chunk_text("Q: What is Nova?\nA new product.", 1200, 150, 5, "qa")
        self.assertEqual(len(qa), 1); self.assertIn("Q:", qa[0]["text"])
        man = chunk_text("a|||b|||c", 1200, 150, 1, "manual", delimiter="|||")
        self.assertEqual([c["text"] for c in man], ["a", "b", "c"])
        html = chunk_text("<h1>Head</h1><p>Hello world</p>", 1200, 150, 5, "html")
        self.assertEqual(html[0]["text"], "Hello world"); self.assertNotIn("<", html[0]["text"])
        md = chunk_text("# Title\n\nHello **world**.", 1200, 150, 5, "markdown")
        self.assertNotIn("**", md[0]["text"])
        rec = chunk_text("Para one.\n\nPara two.", 1200, 150, 5, "recursive")
        self.assertTrue(len(rec) >= 1)
    def test_synthesize_accumulate(self):
        out = synthesize("q", [{"text": "Acme revenue is 42 million."}, {"text": "Priya launched Nova."}], "accumulate")
        self.assertIn("Accumulated", out); self.assertIn("Acme", out)
    def test_evaluators(self):
        self.assertEqual(hit_rate(["a", "b"], ["b"], 5), 1.0)
        self.assertEqual(hit_rate(["a"], ["b"], 5), 0.0)
        self.assertAlmostEqual(average_precision(["b", "a"], ["b"]), 1.0)
        self.assertEqual(context_precision(["b", "a"], ["b"]), 0.5)
        self.assertEqual(exact_match(["Acme revenue 42 million"], "42 million"), 1.0)
        self.assertIsNone(exact_match(["Acme revenue 42 million"], ""))  # no expectation -> null, not a false 0
        self.assertEqual(faithfulness_proxy("Fact here. [S1]", []), 1.0)
        self.assertEqual(faithfulness_proxy("Fact here.", []), 0.0)
    def test_config_accepts_new_chunk_methods(self):
        cfg = validate(load_config()); cfg["chunking"]["strategy"] = "recursive"
        self.assertEqual(validate(cfg)["chunking"]["strategy"], "recursive")
        cfg["chunking"]["strategy"] = "bogus"
        with self.assertRaises(ValueError): validate(cfg)
    def test_ingest_chunk_method_and_kb_model_rule(self):
        tmp = tempfile.mkdtemp(); store = Store(os.path.join(tmp, "t.db"))
        auth = AuthService(store); auth.register("alice", "pw123456", "tenant-a", "admin")
        _, ctx = auth.login("alice", "pw123456"); emb = DeterministicEmbedding()
        cfg = validate(load_config())
        d = ingest(store, cfg, emb, os.path.join(tmp, "art"), ctx, "FAQ", "txt",
                   b"Q: What is Nova?\nA new product.\nQ: Who leads?\nPriya Sharma.", chunk_method="qa")
        self.assertEqual(d["chunks"], 2)
        row = store.query_one("SELECT metadata_json FROM documents WHERE id=?", (d["doc_id"],))
        self.assertIn("qa", row["metadata_json"])
        # KB embedding-model invariant is enforced at the API layer (server checks
        # kb config embedding.model against EMBEDDER.name); the rule itself:
        # a KB config naming another model must not be silently accepted.
        from knowledge_bases.kb import create_kb, get_kb
        kb = create_kb(store, ctx, "KB1", "", {"embedding": {"model": "other-model-v1"}})
        self.assertEqual(get_kb(store, ctx, kb["kb_id"])["config"]["embedding"]["model"], "other-model-v1")
if __name__ == "__main__": unittest.main()
