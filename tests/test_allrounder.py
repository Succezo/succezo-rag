"""v1.20 all-rounder: retrieval quality (HyDE/LLM rewrite/MMR/contextual
prefixes/faithfulness), evaluation (RAGAS-style metrics, drift inputs,
semantic cache), knowledge-ops (doc versioning, connectors, late blend,
cost attribution), and performance (gzip, indexes). Every new feature
is gated off by default except additive metadata (faithfulness) and
safe wins (gzip, indexes); the tests pin both the feature and the
no-behaviour-change default."""
import copy
import gzip
import http.client as _hc
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import urllib.error

DOC = "Acme Corp reported revenue of 42 million dollars in 2024. Priya Sharma announced the Nova product launch. Acme Corp acquired Beta Ltd."


def _req_on(base, method, path, body=None, tok=None):
    req = urllib.request.Request(
        f"http://{base[0]}:{base[1]}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json",
                 **({"Authorization": "Bearer " + tok} if tok else {})})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


class _Base(unittest.TestCase):
    def setUp(self):
        from storage.store import Store
        from common.config import load_config, validate
        from indexing.embedding import DeterministicEmbedding
        from security.auth import AuthContext
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        self.store.execute(
            "INSERT INTO users(id, username, pw_hash, salt, role, tenant_id, created_at) VALUES(?,?,?,?,?,?,?)",
            ("u1", "admin1", "x", "s", "admin", "t1", "2026-01-01T00:00:00Z"))
        self.cfg = validate(load_config())
        self.emb = DeterministicEmbedding()
        self.ctx = AuthContext("u1", "admin1", "admin", "t1")
        self.art = tempfile.mkdtemp()

    def _ingest(self, title, text, cfg=None):
        from ingestion.pipeline import ingest
        return ingest(self.store, cfg or self.cfg, self.emb, self.art, self.ctx,
                      title, "txt", text.encode())


class MmrTests(unittest.TestCase):
    def test_mmr_prefers_diverse_second_pick(self):
        from ranking.fusion import mmr_select
        cands = [{"chunk": {"id": f"c{i}", "text_content": ""}, "score": 1.0 - i * 0.1}
                 for i in range(5)]
        vecs = {"c0": [1.0, 0.0], "c1": [0.99, 0.01], "c2": [0.0, 1.0],
                "c3": [0.0, 0.99], "c4": [0.5, 0.5]}
        ids = [c["chunk"]["id"] for c in mmr_select(cands, vecs, 3, lambda_mult=0.5)]
        self.assertEqual(ids[0], "c0")
        self.assertEqual(ids[1], "c2", "a near-duplicate of c0 must not be pick 2")

    def test_mmr_missing_vectors_never_suppress(self):
        from ranking.fusion import mmr_select
        cands = [{"chunk": {"id": "a", "text_content": ""}, "score": 1.0},
                 {"chunk": {"id": "b", "text_content": ""}, "score": 0.9}]
        ids = [c["chunk"]["id"] for c in mmr_select(cands, {}, 2)]
        self.assertEqual(ids, ["a", "b"])


class FaithfulnessTests(unittest.TestCase):
    def test_supported_and_unsupported_sentences(self):
        from generation.faithfulness import check_faithfulness
        r = check_faithfulness(
            "Acme Corp reported revenue of 42 million dollars in 2024. [S1] The moon is made of cheese. [S2]",
            [{"id": "S1", "text": "Acme Corp reported revenue of 42 million dollars in 2024."},
             {"id": "S2", "text": "Priya Sharma announced the Nova product launch."}])
        self.assertEqual(r["score"], 0.5)
        self.assertEqual(r["unsupported"], ["The moon is made of cheese."])

    def test_template_lines_are_not_claims(self):
        from generation.faithfulness import check_faithfulness
        r = check_faithfulness(
            "Based on the authorized sources:\n- Acme Corp reported revenue of 42 million dollars in 2024. [S1]\n\nDerived conclusion: The passages above are the direct evidence; any conclusion beyond them is not asserted.",
            [{"id": "S1", "text": "Acme Corp reported revenue of 42 million dollars in 2024."}])
        self.assertEqual(r["score"], 1.0)


class EvalMetricTests(unittest.TestCase):
    def test_context_recall_and_relevancy(self):
        from evals.metrics import context_recall, answer_relevancy
        from indexing.embedding import DeterministicEmbedding
        self.assertEqual(context_recall(["Acme Corp reported revenue of 42 million dollars."], "42 million dollars"), 1.0)
        self.assertEqual(context_recall(["nothing here"], "42 million dollars"), 0.0)
        self.assertIsNone(context_recall(["x"], ""))
        emb = DeterministicEmbedding()
        rel = answer_relevancy("What was Acme revenue?", "Acme Corp reported revenue of 42 million dollars.", emb)
        self.assertIsNotNone(rel)
        self.assertGreater(rel, 0.0)


class ConfigValidationTests(unittest.TestCase):
    def test_bad_new_knobs_fail_at_load(self):
        from common.config import load_config, validate
        for patch in ({"retrieval": {"diversify_mode": "bogus"}},
                      {"retrieval": {"mmr_lambda": 2}},
                      {"advanced": {"late_blend_weight": -0.1}},
                      {"retrieval": {"semantic_cache_threshold": 0}},
                      {"llm_pricing": {"m": {"input_per_1m": -1}}}):
            cfg = load_config()
            for sec, kv in patch.items():
                cfg[sec].update(kv)
            with self.assertRaises(ValueError):
                validate(cfg)


class RetrievalQualityTests(_Base):
    def test_hyde_and_llm_rewrite_fall_back_silently_without_a_model(self):
        from retrieval.quality import hyde_text, llm_rewrite
        from retrieval.engine import retrieve
        self._ingest("D1", DOC)
        cfg = copy.deepcopy(self.cfg)
        cfg["retrieval"]["hyde_enabled"] = True
        cfg["retrieval"]["llm_rewrite_enabled"] = True
        self.assertIsNone(hyde_text(self.store, cfg, "What was Acme revenue?", self.ctx))
        self.assertIsNone(llm_rewrite(self.store, cfg, "What was Acme revenue?", self.ctx))
        # Retrieval with both features on must equal retrieval with them off
        # (no model configured => deterministic path, no error, no drift).
        off = retrieve(self.store, self.cfg, self.emb, self.ctx, "What was Acme revenue?")
        on = retrieve(self.store, cfg, self.emb, self.ctx, "What was Acme revenue?")
        self.assertEqual([r["chunk_id"] for r in off["results"]],
                         [r["chunk_id"] for r in on["results"]])
        self.assertFalse(on["hyde"])
        self.assertFalse(on["llm_rewritten"])

    def test_mmr_mode_retrieves_without_crashing(self):
        from retrieval.engine import retrieve
        self._ingest("D1", DOC)
        cfg = copy.deepcopy(self.cfg)
        cfg["retrieval"]["diversify_mode"] = "mmr"
        res = retrieve(self.store, cfg, self.emb, self.ctx, "Acme revenue")
        self.assertEqual(res["diversify_mode"], "mmr")
        self.assertGreater(len(res["results"]), 0)

    def test_faithfulness_rides_on_every_answer(self):
        from orchestration.pipeline import run_query
        self._ingest("D1", DOC)
        out = run_query(self.store, self.cfg, self.emb, self.ctx, "What was Acme revenue in 2024?")
        self.assertIn("faithfulness", out["answer"])
        self.assertIsNotNone(out["answer"]["faithfulness"]["score"])

    def test_late_blend_changes_vectors_and_records_weight(self):
        from storage.store import unpack_vec
        long_doc = ("\n\n".join(
            (f"Paragraph {i} about Acme Corp and its quarterly business operations in region {i}. " * 12)
            for i in range(6)))
        cfg0 = copy.deepcopy(self.cfg)
        r0 = self._ingest("B0", long_doc, cfg=cfg0)
        self.assertGreater(r0["chunks"], 1, "blend test needs a multi-chunk document")
        v0 = unpack_vec(self.store.query_one(
            "SELECT vec FROM embeddings WHERE chunk_id=(SELECT id FROM chunks WHERE doc_id=? LIMIT 1)",
            (r0["doc_id"],))["vec"])
        cfg1 = copy.deepcopy(self.cfg)
        cfg1["advanced"]["late_blend_weight"] = 0.5
        r1 = self._ingest("B1", long_doc, cfg=cfg1)
        v1 = unpack_vec(self.store.query_one(
            "SELECT vec FROM embeddings WHERE chunk_id=(SELECT id FROM chunks WHERE doc_id=? LIMIT 1)",
            (r1["doc_id"],))["vec"])
        self.assertNotEqual(v0, v1, "blending the document vector must change chunk vectors")
        import json as _j
        meta = _j.loads(self.store.query_one("SELECT metadata_json FROM documents WHERE id=?", (r1["doc_id"],))["metadata_json"])
        self.assertEqual(meta["late_blend_weight"], 0.5)

    def test_contextual_llm_off_writes_no_context_rows(self):
        r = self._ingest("C0", DOC)
        n = self.store.query_one(
            "SELECT COUNT(*) c FROM chunk_contexts WHERE chunk_id IN (SELECT id FROM chunks WHERE doc_id=?)",
            (r["doc_id"],))["c"]
        self.assertEqual(n, 0)


class VersioningTests(_Base):
    def test_same_title_becomes_a_new_version_and_old_hides(self):
        from retrieval.engine import retrieve
        cfg = copy.deepcopy(self.cfg)
        cfg["ingestion"]["doc_versioning_enabled"] = True
        r1 = self._ingest("Report", "Acme Corp reported revenue of 42 million dollars in 2024.", cfg=cfg)
        r2 = self._ingest("Report", "Acme Corp reported revenue of 99 million dollars in 2025.", cfg=cfg)
        self.assertEqual(r2["version"], 2)
        self.assertEqual(r2["version_of"], r1["doc_id"])
        import json as _j
        old_meta = _j.loads(self.store.query_one("SELECT metadata_json FROM documents WHERE id=?", (r1["doc_id"],))["metadata_json"])
        self.assertEqual(old_meta["superseded_by"], r2["doc_id"])
        res = retrieve(self.store, cfg, self.emb, self.ctx, "Acme revenue")
        doc_ids = {r["doc_id"] for r in res["results"]}
        self.assertIn(r2["doc_id"], doc_ids)
        self.assertNotIn(r1["doc_id"], doc_ids, "superseded version must not retrieve")

    def test_versioning_off_keeps_old_behaviour(self):
        r1 = self._ingest("Report", "Acme Corp reported revenue of 42 million dollars in 2024.")
        r2 = self._ingest("Report", "Acme Corp reported revenue of 99 million dollars in 2025.")
        self.assertNotIn("version_of", r2)
        import json as _j
        old_meta = _j.loads(self.store.query_one("SELECT metadata_json FROM documents WHERE id=?", (r1["doc_id"],))["metadata_json"])
        self.assertNotIn("superseded_by", old_meta)


class SemanticCacheTests(_Base):
    def _payload(self, chunk_id):
        return {"retrieval": {"results": [{"chunk_id": chunk_id, "text": DOC}]}}

    def test_hit_miss_ttl_and_deleted_chunk(self):
        from retrieval.semantic_cache import lookup, store_entry, flush
        r = self._ingest("D1", DOC)
        chunk_id = self.store.query_one("SELECT id FROM chunks WHERE doc_id=?", (r["doc_id"],))["id"]
        cfg = copy.deepcopy(self.cfg)
        cfg["retrieval"]["semantic_cache_threshold"] = 0.95
        cfg["retrieval"]["semantic_cache_ttl_seconds"] = 86400
        store_entry(self.store, cfg, "t1", "What was Acme revenue?", self._payload(chunk_id), embedder=self.emb)
        hit, _v, sim = lookup(self.store, cfg, self.emb, "t1", "What was Acme revenue?")
        self.assertIsNotNone(hit)
        self.assertGreaterEqual(sim, 0.95)
        # A dissimilar question must miss.
        miss, _v2, _s2 = lookup(self.store, cfg, self.emb, "t1", "Quantum chromodynamics lattice gauge theory")
        self.assertIsNone(miss)
        # A deleted cited chunk invalidates the entry.
        self.store.execute("DELETE FROM chunks WHERE id=?", (chunk_id,))
        gone, _v3, _s3 = lookup(self.store, cfg, self.emb, "t1", "What was Acme revenue?")
        self.assertIsNone(gone)
        # Flush empties the tenant cache.
        store_entry(self.store, cfg, "t1", "What was Acme revenue?", self._payload(chunk_id), embedder=self.emb)
        flush(self.store, "t1")
        self.assertEqual(self.store.query_one("SELECT COUNT(*) c FROM semantic_cache WHERE tenant_id='t1'")["c"], 0)


class CostTests(_Base):
    def test_record_and_summary_with_pricing(self):
        from observability.cost import record_llm_cost, usage_summary
        cfg = copy.deepcopy(self.cfg)
        cfg["llm_pricing"] = {"m": {"input_per_1m": 1000, "output_per_1m": 2000}}
        record_llm_cost(self.store, cfg, "t1", "u1", "m", "answer", "x" * 400, "y" * 400)
        out = usage_summary(self.store, "t1", 30)
        self.assertEqual(out["total_cost_usd"], 0.3)
        self.assertEqual(out["by_model"][0]["model"], "m")
        self.assertEqual(out["basis"].split()[0], "estimated")


class ConnectorTests(_Base):
    def _connector(self, path, interval=0):
        from common.util import new_id, now_iso
        cid = new_id("CONN")
        self.store.execute("INSERT INTO connectors VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                           (cid, "t1", "directory", "docs", json.dumps({"path": path}), interval, 1, None, "{}", "u1", now_iso()))
        return cid

    def test_directory_sync_ingest_update_delete(self):
        from connectors.sync import run_connector_sync
        from retrieval.engine import retrieve
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "a.txt"), "w") as f:
            f.write("Acme Corp reported revenue of 42 million dollars in 2024.")
        with open(os.path.join(d, "b.txt"), "w") as f:
            f.write("Priya Sharma announced the Nova product launch.")
        cid = self._connector(d)
        r1 = run_connector_sync(self.store, self.cfg, self.emb, self.art, self.ctx, cid)
        self.assertEqual((r1["ingested"], r1["updated"], r1["deleted"]), (2, 0, 0))
        with open(os.path.join(d, "a.txt"), "w") as f:
            f.write("Acme Corp reported revenue of 99 million dollars in 2025.")
        os.remove(os.path.join(d, "b.txt"))
        r2 = run_connector_sync(self.store, self.cfg, self.emb, self.art, self.ctx, cid)
        self.assertEqual((r2["ingested"], r2["updated"], r2["deleted"]), (0, 1, 1))
        # The deleted file's document must not retrieve; the updated
        # file's old row must be superseded even with versioning OFF.
        res = retrieve(self.store, self.cfg, self.emb, self.ctx, "Nova product launch")
        # min_score is 0.0, so unrelated chunks can surface on hash
        # collisions; the assertion that matters is that no result
        # carries the deleted document's text.
        self.assertFalse(any("Nova" in r["text"] for r in res["results"]),
                         "soft-deleted doc must not retrieve")
        res2 = retrieve(self.store, self.cfg, self.emb, self.ctx, "Acme revenue")
        self.assertTrue(any("99 million" in r["text"] for r in res2["results"]))
        self.assertFalse(any("42 million" in r["text"] for r in res2["results"]))

    def test_recurrence_enqueues_next_run(self):
        from connectors.sync import run_connector_sync
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "a.txt"), "w") as f:
            f.write("hello world")
        cid = self._connector(d, interval=3600)
        r = run_connector_sync(self.store, self.cfg, self.emb, self.art, self.ctx, cid)
        self.assertIn("next_run_at", r)
        job = self.store.query_one("SELECT * FROM jobs WHERE kind='connector_sync' AND status='pending'")
        self.assertIsNotNone(job)
        self.assertEqual(job["next_run_at"], r["next_run_at"])


class EvalRunTests(_Base):
    def test_run_evals_reports_answer_metrics(self):
        from observability.metrics import run_evals
        self._ingest("D1", DOC)
        out = run_evals(self.store, self.cfg, self.emb, self.ctx,
                        [{"question": "What was Acme revenue in 2024?",
                          "must_contain": ["42 million dollars"], "expected": "42 million dollars"}])
        self.assertIn("faithfulness", out["aggregate"])
        self.assertIn("answer_relevancy", out["aggregate"])
        self.assertIn("context_recall", out["aggregate"])
        self.assertEqual(out["per_question"][0]["context_recall"], 1.0)


class UiPresenceTests(unittest.TestCase):
    def test_v120_admin_card_present(self):
        html = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "api", "ui.html"), encoding="utf-8").read()
        for needle in ("rqCard", "rq_hyde", "rq_rewrite", "rq_diversify", "rq_semcache",
                       "rq_versioning", "rq_late", "rq_faith", "rqSave", "rqLoad", "rqFlushCache"):
            self.assertIn(needle, html)


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = 8931
        cls.tmp = tempfile.mkdtemp()
        env = dict(os.environ, RAGOS_DATA=cls.tmp, RAGOS_PORT=str(cls.port))
        cls.proc = subprocess.Popen(
            [sys.executable, "-m", "api.server"],
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.base = ("127.0.0.1", cls.port)
        for _ in range(50):
            try:
                conn = _hc.HTTPConnection(*cls.base, timeout=5)
                conn.request("GET", "/api/v1/health"); r = conn.getresponse(); r.read(); conn.close()
                if r.status == 200:
                    break
            except OSError:
                time.sleep(0.2)
        cls.req = staticmethod(lambda m, p, b=None, t=None, tok=None: _req_on(cls.base, m, p, b, tok or t))
        cls.req("POST", "/api/v1/auth/register",
                {"username": "admin1", "password": "Password123", "role": "admin"})
        _, login = cls.req("POST", "/api/v1/auth/login",
                           {"username": "admin1", "password": "Password123"})
        cls.token = login["token"]

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()

    def test_gzip_and_connector_and_version_and_usage_routes(self):
        # Ingest a long document first, then gzip-check its detail
        # endpoint (the list endpoint is too small to trigger gzip).
        long_doc = "\n\n".join(f"Paragraph {i} about Acme Corp and its quarterly business operations." for i in range(40))
        s, big = self.req("POST", "/api/v1/documents",
                          {"title": "Long", "format": "txt", "content_text": long_doc}, t=self.token)
        self.assertIn(s, (200, 201))
        conn = _hc.HTTPConnection(*self.base, timeout=10)
        conn.request("GET", f"/api/v1/documents/{big['doc_id']}", headers={"Authorization": "Bearer " + self.token,
                                                                          "Accept-Encoding": "gzip"})
        resp = conn.getresponse(); raw = resp.read(); conn.close()
        self.assertEqual(resp.getheader("Content-Encoding"), "gzip")
        detail = json.loads(gzip.decompress(raw))
        self.assertIn("Paragraph 0", detail.get("text", ""))
        # Without Accept-Encoding the same endpoint stays identity.
        conn = _hc.HTTPConnection(*self.base, timeout=10)
        conn.request("GET", f"/api/v1/documents/{big['doc_id']}", headers={"Authorization": "Bearer " + self.token})
        resp = conn.getresponse(); raw2 = resp.read(); conn.close()
        self.assertIsNone(resp.getheader("Content-Encoding"))
        # Ingest, then query twice with the semantic cache on: the
        # second answer must be a semantic hit.
        s, doc = self.req("POST", "/api/v1/documents",
                          {"title": "Report", "format": "txt", "content_text": DOC}, t=self.token)
        self.assertIn(s, (200, 201))
        s, _ = self.req("POST", "/api/v1/admin/config",
                        {"scope": "tenant", "config": {"retrieval": {"semantic_cache_enabled": True}}}, t=self.token)
        self.assertEqual(s, 200)
        s, q1 = self.req("POST", "/api/v1/query", {"question": "What was Acme revenue in 2024?"}, t=self.token)
        self.assertEqual(s, 200)
        self.assertEqual(q1.get("cache"), "semantic_miss")
        self.assertIn("faithfulness", q1["answer"])
        s, q2 = self.req("POST", "/api/v1/query", {"question": "What was Acme revenue in 2024?"}, t=self.token)
        self.assertEqual(q2.get("cache"), "semantic_hit")
        # Connector CRUD + sync job.
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "a.txt"), "w") as f:
            f.write("Acme Corp reported revenue of 42 million dollars in 2024.")
        s, conn = self.req("POST", "/api/v1/connectors",
                           {"kind": "directory", "name": "docs", "config": {"path": d}}, t=self.token)
        self.assertEqual(s, 201)
        s, lst = self.req("GET", "/api/v1/connectors", t=self.token)
        self.assertEqual(len(lst["connectors"]), 1)
        s, sync = self.req("POST", f"/api/v1/connectors/{conn['connector_id']}/sync", {}, t=self.token)
        self.assertEqual(s, 201)
        # Poll the job list to done (the server runs its own worker loop).
        job = None
        for _ in range(50):
            s, lst = self.req("GET", "/api/v1/jobs", t=self.token)
            job = next((j for j in lst["jobs"] if j["id"] == sync["job_id"]), None)
            if job and job.get("status") in ("done", "failed"):
                break
            time.sleep(0.2)
        self.assertIsNotNone(job)
        self.assertEqual(job.get("status"), "done", job)
        # Versioning: enable, re-ingest the same title, list versions.
        s, _ = self.req("POST", "/api/v1/admin/config",
                        {"scope": "tenant", "config": {"ingestion": {"doc_versioning_enabled": True}}}, t=self.token)
        self.assertEqual(s, 200)
        s, doc2 = self.req("POST", "/api/v1/documents",
                           {"title": "Report", "format": "txt", "content_text": "Acme Corp reported revenue of 99 million dollars in 2025."}, t=self.token)
        self.assertEqual(doc2.get("version"), 2)
        s, vers = self.req("GET", f"/api/v1/documents/{doc['doc_id']}/versions", t=self.token)
        self.assertEqual(s, 200)
        self.assertEqual(len(vers["versions"]), 2)
        # Usage + drift endpoints answer (drift needs 2 eval runs, so
        # it reports the need rather than erroring).
        s, usage = self.req("GET", "/api/v1/admin/usage", t=self.token)
        self.assertEqual(s, 200)
        self.assertIn("total_cost_usd", usage)
        s, drift = self.req("GET", "/api/v1/evals/drift", t=self.token)
        self.assertEqual(s, 200)
        self.assertIn("drift", drift)
        # Flush + connector delete.
        s, fl = self.req("POST", "/api/v1/cache/semantic/flush", {}, t=self.token)
        self.assertEqual(s, 200)
        s, dl = self.req("DELETE", f"/api/v1/connectors/{conn['connector_id']}", t=self.token)
        self.assertEqual(s, 200)


if __name__ == "__main__":
    unittest.main()
