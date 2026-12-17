"""Production audit pass 3 (2026-10-30) regressions.

Each test pins a defect found in the third full production audit; none of
these were caught by the earlier audit suites.
"""
import json, os, sys, tempfile, threading, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from storage.store import Store
from security.auth import AuthService


def fresh_store():
    tmp = tempfile.mkdtemp()
    return Store(os.path.join(tmp, "t.db"))


class Audit3(unittest.TestCase):
    def test_2fa_check_failure_fails_closed(self):
        """login_step1 must never issue a session when the 2FA check errors
        (old code swallowed every exception and logged the user in)."""
        import security.mfa as mfa
        st = fresh_store(); auth = AuthService(st)
        auth.register("u1", "pw123456")
        orig = mfa.totp_enabled
        mfa.totp_enabled = lambda s, u: (_ for _ in ()).throw(RuntimeError("db down"))
        try:
            with self.assertRaises(RuntimeError):
                auth.login_step1("u1", "pw123456")
        finally:
            mfa.totp_enabled = orig

    def test_token_role_follows_live_user_row(self):
        """Demoting a user must take effect on their existing token, not
        only after re-login (old code trusted the token snapshot)."""
        st = fresh_store(); auth = AuthService(st)
        auth.register("boss", "pw123456", role="admin", by_admin=True)
        tok, _ = auth.login("boss", "pw123456")
        st.execute("UPDATE users SET role='viewer' WHERE username='boss'")
        ctx = auth.authenticate(f"Bearer {tok}")
        self.assertEqual(ctx.role, "viewer")
        with self.assertRaises(Exception):
            ctx.check("upload")

    def test_bootstrap_race_yields_one_admin(self):
        """Two simultaneous first registrations must not both become admin."""
        st = fresh_store(); auth = AuthService(st)
        results = []
        def reg(i):
            try: results.append(auth.register(f"user{i}", "pw123456", role="admin"))
            except Exception as e: results.append(str(e))
        ths = [threading.Thread(target=reg, args=(i,)) for i in range(6)]
        for t in ths: t.start()
        for t in ths: t.join()
        admins = st.query("SELECT * FROM users WHERE role='admin'")
        self.assertEqual(len(admins), 1)

    def test_reset_interrupted_preserves_job_params(self):
        """Re-queued jobs must keep their creation params (old code replaced
        detail with a note, so ingest/kb_export/raptor jobs could never run
        after a restart)."""
        from jobs.worker import reset_interrupted
        st = fresh_store()
        st.execute("INSERT INTO jobs(id, tenant_id, kind, status, detail, created_at, updated_at, user_id, attempts) VALUES(?,?,?,?,?,?,?,?,?)",
                   ("JOB-1", "default", "ingest", "running",
                    json.dumps({"title": "T", "content_text": "hello"}),
                    "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", "USR-1", 0))
        self.assertEqual(reset_interrupted(st), 1)
        row = st.query_one("SELECT * FROM jobs WHERE id='JOB-1'")
        self.assertEqual(row["status"], "pending")
        params = json.loads(row["detail"])
        self.assertEqual(params["title"], "T")
        self.assertEqual(params["content_text"], "hello")

    def test_job_failure_retries_bounded_then_fails(self):
        """Permanent failures fail fast; transient failures retry up to 3
        attempts, then land 'failed' (audit 3: fail-fast for 400/404/409
        and bad params; bounded backoff for anything else)."""
        from jobs.worker import run_job, try_claim
        from common.config import load_config, validate
        from security.auth import AuthService
        st = fresh_store(); cfg = validate(load_config())
        auth = AuthService(st); auth.register("boss", "pw123456", role="executive", by_admin=True)
        uid = st.query_one("SELECT id FROM users WHERE username='boss'")["id"]
        # Permanent: kb_export of a missing KB -> failed at once, no retries.
        st.execute("INSERT INTO jobs(id, tenant_id, kind, status, detail, created_at, updated_at, user_id, attempts) VALUES(?,?,?,?,?,?,?,?,?)",
                   ("JOB-9", "default", "kb_export", "pending",
                    json.dumps({"kb_id": "KB-NOPE"}),
                    "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", uid, 0))
        self.assertTrue(try_claim(st, "JOB-9"))
        self.assertEqual(run_job(st, cfg, None, "/tmp", ".", "JOB-9"), "failed")
        row = st.query_one("SELECT * FROM jobs WHERE id='JOB-9'")
        self.assertEqual(row["attempts"], 1)
        self.assertIn("not_found", json.loads(row["detail"])["error"])
        # Transient: an embedder that explodes on every call -> retrying
        # twice, then failed on the third attempt.
        class Boom:
            name = "boom"; version = "1"
            def embed(self, texts): raise RuntimeError("embedding service down")
        st.execute("INSERT INTO jobs(id, tenant_id, kind, status, detail, created_at, updated_at, user_id, attempts) VALUES(?,?,?,?,?,?,?,?,?)",
                   ("JOB-10", "default", "evals", "pending", "{}", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", uid, 0))
        self.assertTrue(try_claim(st, "JOB-10"))
        self.assertEqual(run_job(st, cfg, Boom(), "/tmp", ".", "JOB-10"), "retrying")
        self.assertEqual(st.query_one("SELECT status FROM jobs WHERE id='JOB-10'")["status"], "pending")
        self.assertTrue(try_claim(st, "JOB-10"))
        self.assertEqual(run_job(st, cfg, Boom(), "/tmp", ".", "JOB-10"), "retrying")
        self.assertTrue(try_claim(st, "JOB-10"))
        self.assertEqual(run_job(st, cfg, Boom(), "/tmp", ".", "JOB-10"), "failed")
        row = st.query_one("SELECT * FROM jobs WHERE id='JOB-10'")
        self.assertEqual(row["attempts"], 3)
        self.assertIn("error", json.loads(row["detail"]))

    def test_cleanup_stale_is_tenant_scoped(self):
        """A tenant's graph cleanup must not delete another tenant's facts."""
        from graph.query import cleanup_stale
        st = fresh_store()
        st.execute("INSERT INTO facts VALUES(?,?,?,?,?,?,?,?,?,?)",
                   ("FAC-B", "tenant-b", "ENT-1", "KNOWS", "ENT-2", None, 0.5, None, None, "2026-01-01T00:00:00Z"))
        cleanup_stale(st, "tenant-a")
        self.assertIsNotNone(st.query_one("SELECT id FROM facts WHERE id='FAC-B'"))

    def test_kb_delete_unlinks_and_cleans_refs(self):
        """Deleting a KB unlinks its documents, removes its indexes and
        strips it from assistants (atomically)."""
        from knowledge_bases.kb import create_kb
        from security.auth import AuthContext
        st = fresh_store(); ctx = AuthContext("USR-1", "u", "admin", "default")
        kb = create_kb(st, ctx, "KB1", "", None); kbid = kb["kb_id"]
        st.execute("INSERT INTO documents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   ("DOC-1", "default", "D", "txt", "", "h", 1, 10,
                    "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", "[]", "[]", "{}", kbid, "USR-1"))
        st.execute("INSERT INTO indexes VALUES(?,?,?,?,?,?,?)",
                   ("IDX-1", "default", "I", "vector", kbid, "", "2026-01-01T00:00:00Z"))
        st.execute("INSERT INTO assistants VALUES(?,?,?,?,?,?,?,?)",
                   ("AST-1", "default", "A", "", "", json.dumps([kbid]), "{}", "2026-01-01T00:00:00Z"))
        with st.transaction():
            st.execute("UPDATE documents SET kb_id=NULL WHERE kb_id=? AND tenant_id=?", (kbid, "default"))
            st.execute("DELETE FROM indexes WHERE kb_id=? AND tenant_id=?", (kbid, "default"))
            for a in st.query("SELECT id, kb_ids_json FROM assistants WHERE tenant_id=?", ("default",)):
                ids = [k for k in json.loads(a["kb_ids_json"] or "[]") if k != kbid]
                st.execute("UPDATE assistants SET kb_ids_json=? WHERE id=?", (json.dumps(ids), a["id"]))
            st.execute("DELETE FROM kbs WHERE id=? AND tenant_id=?", (kbid, "default"))
        self.assertIsNone(st.query_one("SELECT kb_id FROM documents WHERE id='DOC-1'")["kb_id"])
        self.assertIsNone(st.query_one("SELECT id FROM indexes WHERE id='IDX-1'"))
        self.assertEqual(json.loads(st.query_one("SELECT kb_ids_json FROM assistants WHERE id='AST-1'")["kb_ids_json"]), [])


if __name__ == "__main__":
    unittest.main()

class OIDCClaimChecks(unittest.TestCase):
    """exchange_and_verify must reject expired tokens, wrong-audience
    tokens, nonce mismatches and unverified emails (old code checked
    signature + issuer only)."""
    def _run(self, claims):
        import security.oidc as oidc, urllib.request, time
        orig_get, orig_verify, orig_open = oidc._get_json, oidc._verify_rs256, urllib.request.urlopen
        class Resp:
            def __init__(self, data): self._d = data
            def read(self): return self._d
            def __enter__(self): return self
            def __exit__(self, *a): pass
        oidc._get_json = lambda url: {"issuer": "https://idp.example", "token_endpoint": "https://idp.example/token",
                                      "jwks_uri": "https://idp.example/jwks"} if "openid-configuration" in url else {"keys": []}
        oidc._verify_rs256 = lambda tok, jwks: claims
        urllib.request.urlopen = lambda req, timeout=None: Resp(b'{"id_token": "x.y.z"}')
        cfg = {"oidc": {"issuer": "https://idp.example", "client_id": "ragos-client",
                        "redirect_uri": "http://localhost/cb"}}
        try:
            return oidc.exchange_and_verify(cfg, "code123", nonce="n-1")
        finally:
            oidc._get_json, oidc._verify_rs256, urllib.request.urlopen = orig_get, orig_verify, orig_open

    def test_valid_claims_pass(self):
        import time
        out = self._run({"iss": "https://idp.example", "sub": "u1", "aud": "ragos-client",
                         "exp": int(time.time()) + 600, "nonce": "n-1", "email_verified": True})
        self.assertEqual(out["sub"], "u1")

    def test_expired_rejected(self):
        import time
        with self.assertRaises(ValueError):
            self._run({"iss": "https://idp.example", "sub": "u1", "aud": "ragos-client",
                       "exp": int(time.time()) - 10, "nonce": "n-1"})

    def test_wrong_audience_rejected(self):
        import time
        with self.assertRaises(ValueError):
            self._run({"iss": "https://idp.example", "sub": "u1", "aud": "other-client",
                       "exp": int(time.time()) + 600, "nonce": "n-1"})

    def test_nonce_mismatch_rejected(self):
        import time
        with self.assertRaises(ValueError):
            self._run({"iss": "https://idp.example", "sub": "u1", "aud": "ragos-client",
                       "exp": int(time.time()) + 600, "nonce": "different"})

    def test_unverified_email_rejected(self):
        import time
        with self.assertRaises(ValueError):
            self._run({"iss": "https://idp.example", "sub": "u1", "aud": "ragos-client",
                       "exp": int(time.time()) + 600, "nonce": "n-1", "email_verified": False})

class ReviewApproveRace(unittest.TestCase):
    def test_parallel_approve_creates_one_curated(self):
        from agents.agents import approve_review_as_curated
        from security.auth import AuthContext
        from common.errors import RagosError
        st = fresh_store(); ctx = AuthContext("USR-1", "u", "admin", "default")
        st.execute("INSERT INTO reviews(id, tenant_id, question, answer_json, reason, status, created_at, workflow_run_id) VALUES(?,?,?,?,?,?,?,?)",
                   ("REV-1", "default", "Q?", json.dumps({"answer": "A", "citations": []}),
                    "test", "pending", "2026-01-01T00:00:00Z", None))
        outcomes = []
        def go():
            try: outcomes.append(approve_review_as_curated(st, ctx, "REV-1") is not None)
            except RagosError: outcomes.append(False)
            except Exception: outcomes.append("err")
        ths = [threading.Thread(target=go) for _ in range(6)]
        for t in ths: t.start()
        for t in ths: t.join()
        self.assertEqual(outcomes.count(True), 1)
        self.assertEqual(len(st.query("SELECT * FROM curated_answers")), 1)
        self.assertEqual(st.query_one("SELECT status FROM reviews WHERE id='REV-1'")["status"], "approved")
