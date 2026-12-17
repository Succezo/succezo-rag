"""Transform ETL stage (v1.18): staged cleaning, enrichment, quality,
versioned profiles, per-document history, retransform + rollback."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request


def _req_on(base, method, path, body=None, token=None):
    req = urllib.request.Request(
        f"http://{base[0]}:{base[1]}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json",
                 **({"Authorization": "Bearer " + token} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


DOC = """# Quarterly Report

Acme Corp reported revenue of 42 million dollars in 2024.

Acme Corp reported revenue of 42 million dollars in 2024.

| product | price |
| Nova | 199 |

Cookie
back to top

```python
print("hello")
```

x
"""


class TransformEngineTests(unittest.TestCase):
    def test_stages_preserve_structure_and_drop_noise(self):
        from ingestion.transform import transform_document
        cleaned, rep = transform_document(DOC)
        self.assertIn("# Quarterly Report", cleaned)
        self.assertIn('print("hello")', cleaned)
        self.assertIn("| Nova | 199 |", cleaned)
        self.assertNotIn("Cookie", cleaned)
        self.assertNotIn("back to top", cleaned)
        self.assertEqual(cleaned.count("42 million dollars"), 1, "exact duplicate paragraph removed")
        self.assertEqual(rep["duplicate_exact_removed"], 1)
        self.assertEqual(rep["paragraphs_in"], 7)
        self.assertEqual(rep["paragraphs_kept"], 5)
        self.assertEqual([s["name"] for s in rep["stages"]],
                         ["normalize", "structure", "split", "boilerplate", "filter", "dedup", "redact"])
        self.assertEqual(rep["enrichment"]["outline"], [{"level": 1, "title": "Quarterly Report"}])
        self.assertIn("acme", rep["enrichment"]["keywords"])
        self.assertIn("nova", rep["enrichment"]["keywords"])
        self.assertTrue(0 <= rep["quality"]["score"] <= 100)
        self.assertIn(rep["quality"]["grade"], "ABCD")
        self.assertTrue(rep["quality"]["factors"], "quality must explain itself")
        # Legacy keys preserved for existing consumers.
        for key in ("cleaning_version", "original_chars", "cleaned_chars", "paragraphs_in",
                    "paragraphs_kept", "duplicate_exact_removed", "language", "original_sha256",
                    "redacted_pii", "loss_note"):
            self.assertIn(key, rep)

    def test_short_filter_exempts_code_and_tables(self):
        from ingestion.transform import transform_document
        _, rep = transform_document(DOC, {"min_paragraph_chars": 20, "min_paragraph_words": 4})
        self.assertEqual(rep["short_removed"], 1, "only the one-word paragraph 'x' is short")
        self.assertIn('print("hello")', rep["options"] and transform_document(DOC, {"min_paragraph_chars": 20})[0])

    def test_pii_redaction_counts(self):
        from ingestion.transform import transform_document
        _, rep = transform_document("Contact bob@example.com or call 555-123-4567.", {"redact_pii": True})
        self.assertEqual(rep["redacted_pii"].get("email"), 1)
        self.assertIn("[REDACTED:EMAIL]", transform_document(
            "Contact bob@example.com.", {"redact_pii": True})[0])

    def test_keywords_deterministic_and_stopword_free(self):
        from ingestion.transform import transform_document
        _, r1 = transform_document(DOC)
        _, r2 = transform_document(DOC)
        self.assertEqual(r1["enrichment"]["keywords"], r2["enrichment"]["keywords"])
        self.assertNotIn("the", r1["enrichment"]["keywords"])

    def test_validation_rejects_unknown_and_mistyped_options(self):
        from ingestion.transform import validate_cleaning_opts
        from common.errors import RagosError
        for bad in ({"bogus_key": True}, {"near_dup_threshold": 1.5},
                    {"near_dup_threshold": True}, {"min_paragraph_chars": -1},
                    {"keyword_count": 99}, {"strip_boilerplate": "yes"}, "not-a-dict"):
            with self.assertRaises(RagosError, msg=str(bad)):
                validate_cleaning_opts(bad)
        self.assertEqual(validate_cleaning_opts({"near_dup_threshold": 0.8})["near_dup_threshold"], 0.8)

    def test_preview_shape_keeps_legacy_keys(self):
        from ingestion.transform import preview
        out = preview("hello\n\nhello", {"remove_duplicate_paragraphs": True})
        for key in ("cleaned", "report", "unchanged_ratio", "before", "after",
                    "quality", "enrichment", "stages"):
            self.assertIn(key, out)
        self.assertEqual(out["after"]["paragraphs"], 1)


class TransformProfileTests(unittest.TestCase):
    def setUp(self):
        from storage.store import Store
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))

    def test_seed_version_rollback_and_tenant_isolation(self):
        from ingestion.transform_profiles import (
            list_profiles, get_profile, create_profile, profile_versions, rollback_profile)
        from common.errors import RagosError
        names = [p["name"] for p in list_profiles(self.store, "t1", "u1")]
        self.assertEqual(names, ["balanced", "minimal", "strict"])
        v2 = create_profile(self.store, "t1", "balanced", {"min_paragraph_chars": 30}, "u1")
        self.assertEqual(v2["version"], 2)
        self.assertEqual(v2["options"]["min_paragraph_chars"], 30)
        self.assertEqual([v["version"] for v in profile_versions(self.store, "t1", "balanced")], [2, 1])
        rb = rollback_profile(self.store, "t1", "balanced", 1, "u1")
        self.assertEqual(rb["version"], 3)
        self.assertEqual(rb["options"]["min_paragraph_chars"], 0, "rollback copies v1 options")
        self.assertEqual(get_profile(self.store, "t1", "balanced")["version"], 3)
        # Other tenants are unaffected and get their own seeds.
        self.assertEqual(get_profile(self.store, "t2", "balanced", "u1")["version"], 1)
        with self.assertRaises(RagosError):
            profile_versions(self.store, "t1", "nope")
        with self.assertRaises(RagosError):
            create_profile(self.store, "t1", "bad name!", {}, "u1")


class TransformPipelineTests(unittest.TestCase):
    """Ingest -> history v1 -> retransform v2 -> rollback v3, plus the
    user-content guard, all through the real pipeline (no HTTP)."""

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

    def _ingest(self, title, text, transform=None):
        from ingestion.pipeline import ingest
        return ingest(self.store, self.cfg, self.emb, self.art, self.ctx,
                      title, "txt", text.encode(), transform=transform)

    def test_ingest_records_history_and_retransform_rolls_back(self):
        from ingestion.pipeline import retransform
        from ingestion.transform_profiles import doc_history
        res = self._ingest("T1", DOC, transform={"profile": {"name": "balanced", "version": 1},
                                                 "options": {"min_paragraph_chars": 0}})
        self.assertEqual(res["transform"]["profile"], {"name": "balanced", "version": 1})
        self.assertIn("quality", res["transform"])
        doc = self.store.query_one("SELECT * FROM documents WHERE id=?", (res["doc_id"],))
        self.assertEqual(json.loads(doc["metadata_json"])["transform_version"], 1)
        self.assertEqual(len(doc_history(self.store, "t1", res["doc_id"])), 1)
        first_text = self.store.query_one(
            "SELECT text_content FROM canonical_text WHERE doc_id=?", (res["doc_id"],))["text_content"]
        # Retransform under strict (drops nothing new here, but the
        # version + history must advance and the text must survive).
        r2 = retransform(self.store, self.cfg, self.emb, self.art, self.ctx, res["doc_id"],
                         {"profile": {"name": "strict", "version": 1},
                          "options": {"min_paragraph_chars": 20, "min_paragraph_words": 4}})
        self.assertEqual(r2["transform_version"], 2)
        self.assertEqual(r2["previous_version"], 1)
        self.assertEqual(r2["source"], "artifact", "retransform reads the retained original")
        self.assertEqual(len(doc_history(self.store, "t1", res["doc_id"])), 2)
        # Roll back to v1 by re-running its recorded options: the
        # canonical text must reproduce exactly (deterministic engine).
        hist = doc_history(self.store, "t1", res["doc_id"])
        v1 = [h for h in hist if h["version"] == 1][0]
        r3 = retransform(self.store, self.cfg, self.emb, self.art, self.ctx, res["doc_id"],
                         {"profile": {"name": v1["profile_name"], "version": v1["profile_version"]},
                          "options": v1["options"]})
        self.assertEqual(r3["transform_version"], 3, "rollback appends, never rewrites")
        now_text = self.store.query_one(
            "SELECT text_content FROM canonical_text WHERE doc_id=?", (res["doc_id"],))["text_content"]
        self.assertEqual(now_text, first_text)
        self.assertEqual(len(doc_history(self.store, "t1", res["doc_id"])), 3)

    def test_retransform_refuses_when_user_content_bound(self):
        from ingestion.pipeline import retransform
        from common.errors import RagosError
        res = self._ingest("T2", "Acme Corp reported revenue of 42 million dollars in 2024.")
        chunk = self.store.query_one("SELECT id FROM chunks WHERE doc_id=?", (res["doc_id"],))
        self.store.execute(
            "INSERT INTO feedback(tenant_id, user_id, chunk_id, relevant, comment, created_at) VALUES(?,?,?,?,?,?)",
            ("t1", "u1", chunk["id"], 1, "useful", "2026-01-01T00:00:00Z"))
        with self.assertRaises(RagosError) as cm:
            retransform(self.store, self.cfg, self.emb, self.art, self.ctx, res["doc_id"],
                        {"profile": None, "options": {}})
        self.assertEqual(cm.exception.status, 409)
        self.assertIn("feedback=1", cm.exception.message)


class TransformHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import http.client as _hc
        cls.port = 8913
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
        cls.req = staticmethod(lambda m, p, b=None, t=None, token=None: _req_on(cls.base, m, p, b, token or t))
        cls.req("POST", "/api/v1/auth/register",
                {"username": "admin1", "password": "Password123", "role": "admin"})
        _, login = cls.req("POST", "/api/v1/auth/login",
                           {"username": "admin1", "password": "Password123"})
        cls.token = login["token"]

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=10)
        except Exception:
            cls.proc.kill()

    def test_profiles_crud_versions_rollback(self):
        s, r = self.req("GET", "/api/v1/transform/profiles", token=self.token)
        self.assertEqual(s, 200)
        self.assertEqual([p["name"] for p in r["profiles"]], ["balanced", "minimal", "strict"])
        s, r = self.req("POST", "/api/v1/transform/profiles/create",
                        {"name": "contracts", "base": "strict", "options": {"min_paragraph_chars": 40}},
                        self.token)
        self.assertEqual(s, 201)
        self.assertEqual(r["version"], 1)
        self.assertEqual(r["options"]["min_paragraph_chars"], 40)
        s, r = self.req("POST", "/api/v1/transform/profiles/create",
                        {"name": "contracts", "base": "balanced", "options": {}},
                        self.token)
        self.assertEqual(r["version"], 2)
        s, r = self.req("GET", "/api/v1/transform/profiles/contracts/versions", token=self.token)
        self.assertEqual([v["version"] for v in r["versions"]], [2, 1])
        s, r = self.req("POST", "/api/v1/transform/profiles/contracts/rollback",
                        {"version": 1}, self.token)
        self.assertEqual(r["version"], 3)
        self.assertEqual(r["options"]["min_paragraph_chars"], 40)
        self.assertEqual(self.req("POST", "/api/v1/transform/profiles/contracts/rollback",
                                  {"version": 99}, self.token)[0], 404)
        self.assertEqual(self.req("POST", "/api/v1/transform/profiles/create",
                                  {"name": "bad name!", "options": {}}, self.token)[0], 400)

    def test_ingest_preview_transform_and_retransform(self):
        s, r = self.req("POST", "/api/v1/transform/preview",
                        {"text": DOC, "transform_profile": "strict"}, self.token)
        self.assertEqual(s, 200)
        self.assertEqual(r["before"]["paragraphs"], 7)
        self.assertEqual(r["after"]["paragraphs"], 4)
        self.assertIn("quality", r)
        self.assertEqual([x["name"] for x in r["stages"]],
                         ["normalize", "structure", "split", "boilerplate", "filter", "dedup", "redact"])
        self.assertEqual(self.req("POST", "/api/v1/transform/preview",
                                  {"text": "x", "transform_profile": "nope"}, self.token)[0], 404)
        self.assertEqual(self.req("POST", "/api/v1/transform/preview",
                                  {"text": "x", "cleaning": {"bogus": 1}}, self.token)[0], 400)
        s, doc = self.req("POST", "/api/v1/documents",
                          {"title": "TFDoc", "format": "txt", "content_text": DOC,
                           "transform_profile": "strict"}, self.token)
        self.assertEqual(s, 201)
        self.assertEqual(doc["transform"]["profile"]["name"], "strict")
        self.assertEqual(doc["transform"]["before"]["paragraphs"], 7)
        s, tr = self.req("GET", f"/api/v1/documents/{doc['doc_id']}/transform", token=self.token)
        self.assertEqual(s, 200)
        self.assertEqual(tr["transform_version"], 1)
        self.assertEqual(len(tr["history"]), 1)
        self.assertEqual(tr["report"]["profile"]["name"], "strict")
        s, r2 = self.req("POST", f"/api/v1/documents/{doc['doc_id']}/retransform",
                         {"transform_profile": "minimal"}, self.token)
        self.assertEqual(s, 200)
        self.assertEqual(r2["transform_version"], 2)
        self.assertEqual(r2["source"], "artifact")
        s, tr = self.req("GET", f"/api/v1/documents/{doc['doc_id']}/transform", token=self.token)
        self.assertEqual(len(tr["history"]), 2)
        s, r3 = self.req("POST", f"/api/v1/documents/{doc['doc_id']}/transform/rollback",
                         {"version": 1}, self.token)
        self.assertEqual(s, 200)
        self.assertEqual(r3["transform_version"], 3)
        # Guard: feedback bound to a chunk blocks retransform. Filter
        # query results to THIS document: another test's job doc
        # carries the same sentence and could otherwise win top rank.
        s, q = self.req("POST", "/api/v1/query",
                        {"question": "What is Acme Corp revenue?"}, self.token)
        mine = [r for r in q["retrieval"]["results"] if r["doc_id"] == doc["doc_id"]]
        self.assertTrue(mine, "query must return this document's chunks")
        cid = mine[0]["chunk_id"]
        s, _ = self.req("POST", "/api/v1/feedback",
                        {"chunk_id": cid, "relevant": True}, self.token)
        self.assertEqual(s, 200)
        s, err = self.req("POST", f"/api/v1/documents/{doc['doc_id']}/retransform",
                          {"transform_profile": "balanced"}, self.token)
        self.assertEqual(s, 409)
        self.assertIn("feedback", err["message"])

    def test_ingest_job_with_transform_profile(self):
        s, job = self.req("POST", "/api/v1/jobs",
                          {"kind": "ingest", "params": {"title": "JobDoc",
                                                       "content_text": "Acme Corp reported revenue of 42 million dollars in 2024.",
                                                       "transform_profile": "strict"}}, self.token)
        self.assertEqual(s, 201)
        jid = job["job_id"]
        for _ in range(50):
            s, lst = self.req("GET", "/api/v1/jobs", token=self.token)
            row = [j for j in lst["jobs"] if j["id"] == jid]
            if row and row[0]["status"] == "done":
                break
            time.sleep(0.2)
        self.assertTrue(row and row[0]["status"] == "done", row)
        detail = json.loads(row[0]["detail"])
        self.assertEqual(detail["result"]["transform"]["profile"]["name"], "strict")
        self.assertEqual(self.req("POST", "/api/v1/jobs",
                                  {"kind": "ingest", "params": {"title": "Bad",
                                                              "content_text": "x",
                                                              "transform_profile": "nope"}},
                                  self.token)[0], 404)


class OptionsEngineTests(unittest.TestCase):
    """v1.19 option set: typographic normalisation, structural
    options, custom patterns, PII selection, quality weights."""

    def test_normalize_bundle(self):
        from ingestion.transform import transform_document
        t = ("Visit https://example.com/page for d\u00e9tails.\n"
             "\u2022 First point\n\u2022 Second point\n"
             "The informa-\ntion is caf\u00e9 quality.\n"
             "\u201cQuoted\u201d text!!! And a\x00control\x07char. Caf\u00e9 &amp; tea <b>bold</b>.")
        c, _ = transform_document(t, {"normalize_quotes": True, "normalize_bullets": True,
                                      "fix_hyphenation": True, "strip_urls": True, "strip_accents": True,
                                      "collapse_repeated_punctuation": True, "strip_html_tags": True})
        self.assertNotIn("https://", c)
        self.assertIn("information", c)
        self.assertIn('"Quoted" text!', c)
        self.assertIn("- First point", c)
        self.assertIn("cafe", c)
        self.assertNotIn("!!!", c)
        self.assertNotIn("<b>", c)
        self.assertNotIn("&amp;", c)

    def test_table_linearize_and_strip(self):
        from ingestion.transform import transform_document
        t = "| name | price |\n|---|---|\n| Nova | 199 |\n| Pico | 99 |"
        c, _ = transform_document(t, {"table_linearize": True})
        self.assertIn("name: Nova; price: 199", c)
        c2, _ = transform_document(t, {"strip_tables": True})
        self.assertNotIn("Nova", c2)

    def test_max_paragraph_split(self):
        from ingestion.transform import transform_document
        long = " ".join("Sentence number %d is here." % i for i in range(20))
        _, rep = transform_document(long, {"max_paragraph_chars": 100})
        split = [s for s in rep["stages"] if s["name"] == "split"][0]
        self.assertGreater(split["units_out"], split["units_in"])
        self.assertGreater(rep["after"]["paragraphs"], 1)

    def test_custom_patterns_heading_and_case(self):
        from ingestion.transform import transform_document
        t = "CONFIDENTIAL HEADER\n\nReal content here.\n\nMore content."
        c, _ = transform_document(t, {"custom_boilerplate_patterns": ["confidential"]})
        self.assertNotIn("CONFIDENTIAL", c)
        self.assertIn("Real content", c)

    def test_pii_kinds_and_mode(self):
        from ingestion.transform import transform_document
        t = "Reach bob@example.com or SSN 123-45-6789."
        c, rep = transform_document(t, {"redact_pii": True, "pii_kinds": ["email"], "pii_mode": "remove"})
        self.assertNotIn("bob@example.com", c)
        self.assertIn("123-45-6789", c)
        c2, _ = transform_document(t, {"redact_pii": True})
        self.assertIn("[REDACTED:EMAIL]", c2)
        self.assertIn("[REDACTED:SSN]", c2)

    def test_strip_code_heading_markers_and_refs(self):
        from ingestion.transform import transform_document
        t = "# Title\n\nText.\n\n```python\nx = 1\n```\n\n# References\n\nOld paper citation."
        c, _ = transform_document(t, {"strip_code_blocks": True, "strip_heading_markers": True,
                                      "remove_reference_section": True})
        self.assertTrue(c.startswith("Title"))
        self.assertNotIn("x = 1", c)
        self.assertNotIn("Old paper", c)
        # A References heading in the first half is NOT dropped.
        t2 = "# References\n\nCitation one.\n\nBody one.\n\nBody two.\n\nBody three."
        c2, _ = transform_document(t2, {"remove_reference_section": True})
        self.assertIn("Citation one", c2)

    def test_quality_weights_and_keyword_min_length(self):
        from ingestion.transform import transform_document
        # A headed doc earns the structure bonus, so changing its
        # weight must move the score (default 5 -> capped 100 vs 95).
        _, r1 = transform_document("# Title\n\nText here.", {"quality_weights": {"structure": 50}})
        _, r2 = transform_document("# Title\n\nText here.", {})
        self.assertEqual(r1["quality"]["score"], 100)
        self.assertEqual(r2["quality"]["score"], 95)
        _, r3 = transform_document("The quick brown fox jumps over the lazy dog",
                                   {"keyword_min_length": 5})
        self.assertTrue(all(len(k) >= 5 for k in r3["enrichment"]["keywords"]))
        _, r4 = transform_document("# One\n\nText.\n\n# Two\n\nText.",
                                   {"outline_max_headings": 1})
        self.assertEqual(len(r4["enrichment"]["outline"]), 1)

    def test_new_option_validation(self):
        from ingestion.transform import validate_cleaning_opts
        from common.errors import RagosError
        for bad in ({"pii_mode": "mask"}, {"pii_kinds": ["ssn", "nope"]}, {"pii_kinds": []},
                    {"custom_boilerplate_patterns": ["[unclosed"]},
                    {"custom_boilerplate_patterns": ["x"] * 51},
                    {"quality_weights": {"nope": 5}}, {"keyword_min_length": 0},
                    {"outline_max_headings": 201}, {"max_paragraph_chars": -1},
                    {"strip_urls": "yes"}):
            with self.assertRaises(RagosError, msg=str(bad)):
                validate_cleaning_opts(bad)


class OptionsHttpTests(unittest.TestCase):
    """v1.19: profile with the new options + tenant cleaning defaults."""

    @classmethod
    def setUpClass(cls):
        cls.base = ("127.0.0.1", 8914)
        cls.req = staticmethod(lambda m, p, b=None, t=None, token=None: _req_on(cls.base, m, p, b, token or t))
        import tempfile, os, subprocess, sys, time
        cls.tmp = tempfile.mkdtemp(prefix="tf19-", dir="/var/tmp")
        cls.proc = subprocess.Popen(
            [sys.executable, "-m", "api.server"],
            env={**os.environ, "RAGOS_DATA": cls.tmp, "RAGOS_PORT": "8914"},
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            try:
                s, _ = cls.req("GET", "/api/v1/health")
                if s == 200:
                    break
            except Exception:
                time.sleep(0.2)
        cls.req("POST", "/api/v1/auth/register",
                {"username": "admin2", "password": "Password123", "role": "admin"})
        _, login = cls.req("POST", "/api/v1/auth/login",
                           {"username": "admin2", "password": "Password123"})
        cls.token = login["token"]

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()

    def test_profile_with_new_options(self):
        s, r = self.req("POST", "/api/v1/transform/profiles/create", {
            "name": "webcopy", "options": {"strip_urls": True, "normalize_quotes": True,
                                            "custom_boilerplate_patterns": ["INTERNAL ONLY"]}},
            token=self.token)
        self.assertEqual(s, 201, r)
        s, doc = self.req("POST", "/api/v1/documents", {
            "title": "WebCopy", "format": "txt",
            "content_text": "INTERNAL ONLY\n\nSee https://example.com/x and \u201cquoted\u201d text.",
            "transform_profile": "webcopy"}, token=self.token)
        self.assertEqual(s, 201, doc)
        text = self._doc_text(doc["doc_id"])
        self.assertNotIn("INTERNAL ONLY", text)
        self.assertNotIn("https://", text)
        self.assertIn('"quoted"', text)

    def _doc_text(self, doc_id):
        s, d = self.req("GET", f"/api/v1/documents/{doc_id}", token=self.token)
        self.assertEqual(s, 200, d)
        return d["text"]

    def test_tenant_defaults_apply_without_profile(self):
        s, r = self.req("POST", "/api/v1/admin/config",
                        {"scope": "tenant", "config": {"cleaning": {"strip_urls": True}}},
                        token=self.token)
        self.assertEqual(s, 200, r)
        s, doc = self.req("POST", "/api/v1/documents", {
            "title": "DefaultsDoc", "format": "txt",
            "content_text": "See https://example.com/y for details."}, token=self.token)
        self.assertEqual(s, 201, doc)
        self.assertNotIn("https://", self._doc_text(doc["doc_id"]))


if __name__ == "__main__":
    unittest.main()
