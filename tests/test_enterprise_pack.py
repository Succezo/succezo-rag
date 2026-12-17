"""Enterprise pack regressions (v1.15).

Pins the top-tier capabilities added in this pack:
* API keys: scoped, hashed, expiring, shown once; list never leaks a
  hash or raw key; a scoped key cannot exceed its owner's perms;
  revocation and expiry are enforced at authentication; a disabled
  owner's keys stop working.
* User management: no credential material in listings; cannot
  disable yourself; cannot demote/disable the last active admin;
  disabling revokes sessions and keys.
* Query log + analytics: aggregates (volume, latency, zero-result
  rate, error rate, per-engine counts, top questions, coverage)
  match the logged rows exactly.
* Eval datasets: validation rejects malformed sets; a run over
  ingested docs returns real retrieval metrics and is stored.
* Webhooks: URL/event validation (http only for loopback); delivery
  is HMAC-signed and recorded against a real local HTTP receiver;
  a failing receiver never raises out of dispatch.
* PII redaction: emails, phones, SSNs and card-shaped sequences are
  replaced with labelled placeholders and counted; ordinary text
  (including the standard Acme corpus) is untouched.
* UI contract: the enterprise Admin sections and customization
  controls exist.
"""
import hashlib, hmac, json, os, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from storage.store import Store
from security.auth import AuthContext, AuthService
from common.config import load_config
from indexing.embedding import DeterministicEmbedding
from ingestion.pipeline import ingest as _ing
from ingestion.cleaning import redact_pii, clean_text
from administration.enterprise import (
    create_api_key, list_api_keys, revoke_api_key, authenticate_api_key,
    list_users, update_user, log_query, list_query_log, analytics,
    create_dataset, list_datasets, run_dataset, list_runs, delete_dataset,
    create_webhook, list_webhooks, delete_webhook, list_deliveries, dispatch,
    WEBHOOK_EVENTS)

UI_PATH = os.path.join(os.path.dirname(__file__), "..", "api", "ui.html")


def fresh_store():
    return Store(os.path.join(tempfile.mkdtemp(), "t.db"))


def mkctx(role="admin", tenant="t1", user="u1"):
    return AuthContext(user, user, role, tenant)


def ui_text():
    with open(UI_PATH, encoding="utf-8") as f:
        return f.read()


class ApiKeyTests(unittest.TestCase):
    def setUp(self):
        self.st = fresh_store(); self.ctx = mkctx()
        self.st.execute("INSERT INTO users(id, username, pw_hash, salt, role, tenant_id, created_at) VALUES(?,?,?,?,?,?,?)",
                        ("u1", "u1", "x", "s", "admin", "t1", "2026-01-01T00:00:00Z"))

    def test_create_list_authenticate_revoke(self):
        pub, raw = create_api_key(self.st, self.ctx, "ci", ["query", "read"])
        self.assertTrue(raw.startswith("sk-ragos-"))
        self.assertNotIn("key_hash", json.dumps(pub))
        keys = list_api_keys(self.st, self.ctx)
        self.assertEqual(len(keys), 1)
        self.assertNotIn(raw, json.dumps(keys))
        self.assertNotIn("key_hash", json.dumps(keys))
        got = authenticate_api_key(self.st, raw)
        self.assertEqual(got[:4], ("u1", "u1", "admin", "t1"))
        self.assertEqual(got[4], ["query", "read"])
        # A scoped context cannot do more than its scopes.
        scoped = AuthContext("u1", "u1", "admin", "t1", scopes=["query", "read"])
        self.assertTrue(scoped.can("query"))
        self.assertFalse(scoped.can("upload"))
        revoke_api_key(self.st, self.ctx, pub["id"])
        self.assertIsNone(authenticate_api_key(self.st, raw))

    def test_scope_cannot_exceed_owner(self):
        viewer = mkctx(role="viewer", user="u2")
        with self.assertRaises(ValueError):
            create_api_key(self.st, viewer, "too-big", ["upload"])
        with self.assertRaises(ValueError):
            create_api_key(self.st, viewer, "star", ["*"])
        with self.assertRaises(ValueError):
            create_api_key(self.st, self.ctx, "bad", ["fly"])

    def test_expiry_and_disabled_owner(self):
        pub, raw = create_api_key(self.st, self.ctx, "short", ["query"], expires_days=-1)
        self.assertIsNone(authenticate_api_key(self.st, raw))
        _, raw2 = create_api_key(self.st, self.ctx, "ok", ["query"])
        self.assertIsNotNone(authenticate_api_key(self.st, raw2))
        self.st.execute("UPDATE users SET disabled=1 WHERE id=?", ("u1",))
        self.assertIsNone(authenticate_api_key(self.st, raw2))


class UserMgmtTests(unittest.TestCase):
    def setUp(self):
        self.st = fresh_store(); self.admin = mkctx()
        for uid, role in (("u1", "admin"), ("u2", "admin"), ("u3", "viewer")):
            self.st.execute("INSERT INTO users(id, username, pw_hash, salt, role, tenant_id, created_at) VALUES(?,?,?,?,?,?,?)",
                            (uid, uid, "x", "s", role, "t1", "2026-01-01T00:00:00Z"))

    def test_list_hides_credentials(self):
        users = list_users(self.st, self.admin)
        self.assertEqual(len(users), 3)
        self.assertNotIn("pw_hash", json.dumps(users))
        self.assertNotIn("salt", json.dumps(users))

    def test_register_still_works_with_disabled_column(self):
        # Regression (v1.15): adding users.disabled broke the column-less
        # INSERT in AuthService.register. Registration must keep working
        # and the new account must start enabled.
        st = fresh_store()
        uid = AuthService(st).register("newbie", "pw123456", "t1", "viewer")
        row = st.query_one("SELECT disabled FROM users WHERE id=?", (uid,))
        self.assertEqual(row["disabled"], 0)

    def test_cannot_change_self_or_last_admin(self):
        with self.assertRaises(ValueError):
            update_user(self.st, self.admin, "u1", disabled=True)
        with self.assertRaises(ValueError):
            update_user(self.st, self.admin, "u1", role="viewer")
        # Demoting one of two admins is fine (u1 remains).
        update_user(self.st, self.admin, "u2", role="viewer")
        # Now u1 is the only admin. The guard itself (not the self-rule)
        # must block demoting them: call with a non-self context, since
        # the route layer — not this function — enforces admin-ness.
        bystander = AuthContext("u9", "u9", "contributor", "t1")
        with self.assertRaises(ValueError):
            update_user(self.st, bystander, "u1", role="viewer")
        with self.assertRaises(ValueError):
            update_user(self.st, bystander, "u1", disabled=True)

    def test_disabled_account_cannot_sign_in(self):
        # Regression (v1.15, caught live): the disabled check lived only
        # in token validation, so a disabled account could still sign
        # in and receive a token. Both sign-in paths must refuse.
        auth = AuthService(self.st)
        auth.register("dave", "pw123456", "t1", "viewer")
        self.st.execute("UPDATE users SET disabled=1 WHERE username=?", ("dave",))
        with self.assertRaises(Exception):
            auth.login("dave", "pw123456")
        with self.assertRaises(Exception):
            auth.login_step1("dave", "pw123456")

    def test_disable_revokes_sessions_and_keys(self):
        AuthService(self.st)  # creates the auth_tokens table
        self.st.execute("INSERT INTO auth_tokens(token_hash, user_id, username, role, tenant_id, expires) VALUES(?,?,?,?,?,?)",
                        ("h", "u3", "u3", "viewer", "t1", 9999999999))
        create_api_key(self.st, AuthContext("u3", "u3", "viewer", "t1"), "k", ["query"])
        update_user(self.st, self.admin, "u3", disabled=True)
        self.assertEqual(self.st.query_one("SELECT COUNT(*) c FROM auth_tokens WHERE user_id=?", ("u3",))["c"], 0)
        self.assertEqual(self.st.query_one("SELECT COUNT(*) c FROM api_keys WHERE user_id=? AND revoked=0", ("u3",))["c"], 0)


class ObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.st = fresh_store(); self.ctx = mkctx()

    def test_log_and_analytics_match(self):
        log_query(self.st, "t1", "u1", "What revenue did Acme report?", None, 5, 3, 0.6, 120.0, "ok")
        log_query(self.st, "t1", "u1", "What revenue did Acme report?", None, 5, 3, 0.6, 80.0, "ok")
        log_query(self.st, "t1", "u2", "Nothing here?", None, 0, 0, None, 50.0, "ok")
        log_query(self.st, "t1", "u2", "Boom?", None, 0, 0, None, 10.0, "error")
        a = analytics(self.st, self.ctx, 30)
        self.assertEqual(a["queries"], 4)
        self.assertEqual(a["avg_latency_ms"], 65.0)
        self.assertEqual(a["zero_result_rate"], round(1 / 3, 4))
        self.assertEqual(a["error_rate"], 0.25)
        self.assertEqual(a["avg_citation_coverage"], 0.6)
        self.assertEqual(a["top_questions"]["What revenue did Acme report?"], 2)
        rows = list_query_log(self.st, self.ctx, limit=2)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["question"], "Boom?")


class EvalTests(unittest.TestCase):
    def test_dataset_validation_and_run(self):
        st = fresh_store(); cfg = load_config(); emb = DeterministicEmbedding()
        ctx = mkctx(role="contributor")
        art = tempfile.mkdtemp()
        _ing(st, cfg, emb, art, ctx, "Acme results", "txt",
             b"Acme Corp reported revenue of 42 million dollars in 2024.")
        with self.assertRaises(ValueError):
            create_dataset(st, ctx, "bad", [{"must_contain": ["x"]}])
        with self.assertRaises(ValueError):
            create_dataset(st, ctx, "bad", [])
        ds = create_dataset(st, ctx, "acme", [{"question": "What revenue did Acme report in 2024?",
                                                "must_contain": ["42 million"]}])
        self.assertEqual(len(list_datasets(st, ctx)), 1)
        run = run_dataset(st, cfg, emb, ctx, ds["id"])
        self.assertEqual(run["status"], "done")
        self.assertEqual(run["n"], 1)
        self.assertIn("hit_rate@5", run["summary"])
        self.assertEqual(run["summary"]["hit_rate@5"], 1.0)
        self.assertEqual(len(list_runs(st, ctx)), 1)
        delete_dataset(st, ctx, ds["id"])
        self.assertEqual(list_datasets(st, ctx), [])


class WebhookTests(unittest.TestCase):
    def test_validation(self):
        st = fresh_store(); ctx = mkctx()
        with self.assertRaises(ValueError):
            create_webhook(st, ctx, "http://example.com/hook", ["document_ingested"])
        with self.assertRaises(ValueError):
            create_webhook(st, ctx, "https://example.com/hook", ["nope"])
        with self.assertRaises(ValueError):
            create_webhook(st, ctx, "not-a-url", ["document_ingested"])
        pub, sec = create_webhook(st, ctx, "http://127.0.0.1:9/hook", ["document_ingested"])
        self.assertTrue(sec)
        listed = list_webhooks(st, ctx)
        self.assertEqual(listed[0]["secret_set"], True)
        self.assertNotIn(sec, json.dumps(listed))
        delete_webhook(st, ctx, pub["id"])
        self.assertEqual(list_webhooks(st, ctx), [])

    def test_signed_delivery_to_real_receiver(self):
        received = {}

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                received["body"] = body
                received["sig"] = self.headers.get("X-Succezo-Signature")
                received["event"] = self.headers.get("X-Succezo-Event")
                self.send_response(200); self.end_headers()
            def log_message(self, *a): pass

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            st = fresh_store(); ctx = mkctx()
            pub, sec = create_webhook(st, ctx, f"http://127.0.0.1:{srv.server_port}/hook",
                                      ["document_ingested"])
            dispatch(st, "t1", "document_ingested", {"doc_id": "DOC-1"})
            for _ in range(100):
                if received.get("body"):
                    break
                import time as _t; _t.sleep(0.05)
            self.assertTrue(received.get("body"), "no delivery arrived")
            self.assertEqual(received["event"], "document_ingested")
            expect = "sha256=" + hmac.new(sec.encode(), received["body"], hashlib.sha256).hexdigest()
            self.assertEqual(received["sig"], expect)
            d = list_deliveries(st, ctx)
            self.assertEqual(len(d), 1)
            self.assertEqual(d[0]["status"], "ok")
            self.assertEqual(d[0]["http_status"], 200)
            # A failing receiver never raises out of dispatch.
            pub2, _ = create_webhook(st, ctx, "http://127.0.0.1:9/dead", ["job_completed"])
            dispatch(st, "t1", "job_completed", {"job_id": "JOB-1"})  # must not raise
        finally:
            srv.shutdown()
            srv.server_close()

    def test_events_known(self):
        self.assertEqual(WEBHOOK_EVENTS,
                         {"document_ingested", "job_completed", "eval_completed", "tuning_applied"})


class PiiTests(unittest.TestCase):
    def test_redact_counts_and_placeholders(self):
        text, counts = redact_pii("Contact jane@example.com or 555-123-4567, SSN 123-45-6789, card 4111 1111 1111 1111.")
        self.assertEqual(counts, {"email": 1, "phone": 1, "ssn": 1, "card": 1})
        self.assertIn("[REDACTED:EMAIL]", text)
        self.assertIn("[REDACTED:PHONE]", text)
        self.assertIn("[REDACTED:SSN]", text)
        self.assertIn("[REDACTED:CARD]", text)
        self.assertNotIn("jane@example.com", text)

    def test_ordinary_text_untouched(self):
        corpus = "Acme Corp reported revenue of 42 million dollars in 2024. Priya Sharma announced the Nova product launch."
        cleaned, report = clean_text(corpus, {"redact_pii": True})
        self.assertEqual(report["redacted_pii"], {})
        self.assertIn("42 million", cleaned)

    def test_cleaning_reports_redactions(self):
        _, report = clean_text("Email me at bob@example.com please.", {"redact_pii": True})
        self.assertEqual(report["redacted_pii"], {"email": 1})


class EnterpriseUiTests(unittest.TestCase):
    def test_admin_sections_present(self):
        html = ui_text()
        for frag in ('id="userOut"', 'id="keyOut"', 'id="analyticsOut"', 'id="qlogOut"',
                     'id="evalOut"', 'id="whOut"', 'id="c_redact"', 'id="astprompt"',
                     'id="dashAnalytics"', 'Grounding:', 'userUpdate', 'keyCreate',
                     'analyticsLoad', 'evalCreate', 'whCreate', '/api/v1/admin/users',
                     '/api/v1/admin/api-keys', '/api/v1/admin/query-log',
                     '/api/v1/admin/analytics', '/api/v1/admin/eval-datasets',
                     '/api/v1/admin/webhooks'):
            self.assertIn(frag, html)

    def test_flow_polish_present(self):
        # v1.16 flow polish: copy buttons, filters, eval builder,
        # webhook checkboxes, preview PII toggle, per-evidence
        # feedback, onboarding completion, library shortcut.
        html = ui_text()
        for frag in ('copyApiKey', 'copyWhSecret', 'id="qlogStatus"',
                     'id="qlogUser"', 'id="evalQ"', 'id="evalMC"',
                     'id="evalQList"', 'evalAddQ', 'name="whEv"',
                     'id="pvRedact"', 'fbChunk', 'All steps complete',
                     'View in Library', 'lastApiKey', 'lastWhSecret'):
            self.assertIn(frag, html)
        # Both ingest paths (text and file) offer the library shortcut.
        self.assertEqual(html.count('View in Library'), 2)


if __name__ == "__main__":
    unittest.main()
