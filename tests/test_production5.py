"""Production audit pass 4 regressions (2026-10-31).

Live-HTTP tests: these pin server-level behaviour that in-process unit
tests cannot see (the request pipeline, observability pre-steps, and
HTTP status mapping). The server runs as a subprocess against an
isolated RAGOS_DATA directory, exactly as scripts/check.sh does.
"""
import http.client, json, os, subprocess, sys, tempfile, time, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PORT = 8905
BASE = ("127.0.0.1", PORT)


def _req(method, path, body=None, token=None):
    conn = http.client.HTTPConnection(*BASE, timeout=15)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    conn.request(method, path, json.dumps(body) if body is not None else None, headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    try:
        return resp.status, json.loads(raw or b"{}")
    except ValueError:
        return resp.status, {"raw": raw[:200].decode("utf-8", "replace")}


class Audit4HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        env = dict(os.environ, RAGOS_DATA=cls.tmp, RAGOS_PORT=str(PORT))
        cls.proc = subprocess.Popen(
            [sys.executable, "-m", "api.server"], cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            try:
                status, _ = _req("GET", "/api/v1/health")
                if status == 200:
                    break
            except OSError:
                time.sleep(0.2)
        else:
            raise RuntimeError("audit-4 test server did not come up")
        _req("POST", "/api/v1/auth/register",
             {"username": "admin1", "password": "Password123", "role": "admin"})
        _, login = _req("POST", "/api/v1/auth/login",
                        {"username": "admin1", "password": "Password123"})
        cls.token = login["token"]

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.proc.kill()

    def test_nonstring_question_returns_400_not_500(self):
        # Audit 4: the query-observability pre-step sliced b["question"]
        # before validation, so a numeric question crashed with a 500.
        # The route's own validation must win with a 400.
        status, body = _req("POST", "/api/v1/query", {"question": 123}, self.token)
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "validation")

    def test_empty_question_returns_400(self):
        status, body = _req("POST", "/api/v1/query", {"question": "   "}, self.token)
        self.assertEqual(status, 400)

    def test_valid_query_still_works(self):
        _req("POST", "/api/v1/documents",
             {"title": "Acme", "format": "txt",
              "content_text": "Acme Corp reported revenue of 42 million dollars in 2024."},
             self.token)
        status, body = _req("POST", "/api/v1/query",
                            {"question": "What revenue did Acme report in 2024?"}, self.token)
        self.assertEqual(status, 200)
        self.assertIn("answer", body)


if __name__ == "__main__":
    unittest.main()


class Audit4PasswordTypeTests(unittest.TestCase):
    """Non-string passwords must be 400/401, never a 500 (audit 4)."""
    def setUp(self):
        import tempfile
        from storage.store import Store
        from security.auth import AuthService
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        self.auth = AuthService(self.store)
        self.auth.register("alice", "Password123", "t1", "admin")

    def test_register_nonstring_password(self):
        from common.errors import RagosError
        with self.assertRaises(RagosError):
            self.auth.register("bob", 12345678, "t1", "contributor")

    def test_login_nonstring_password(self):
        from common.errors import AuthError
        with self.assertRaises(AuthError):
            self.auth.login("alice", 12345678)

    def test_login_step1_nonstring_password(self):
        from common.errors import AuthError
        with self.assertRaises(AuthError):
            self.auth.login_step1("alice", 12345678)

    def test_change_password_nonstring_new(self):
        from common.errors import RagosError
        with self.assertRaises(RagosError):
            self.auth.change_password("alice", "Password123", 12345678)

    def test_admin_reset_nonstring_new(self):
        from common.errors import RagosError
        with self.assertRaises(RagosError):
            self.auth.admin_reset_password("alice", 12345678)


class Audit4TenantRegistrationTests(unittest.TestCase):
    """F1/F2 live-HTTP: tenant membership is a privileged grant."""
    @classmethod
    def setUpClass(cls):
        # Reuse the Audit4HttpTests server (same class-level server is
        # per-class, so start our own on a different port).
        import http.client as _hc
        cls.port = 8906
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
        # staticmethod: a plain lambda stored on the class would bind
        # as a method and shift every argument by one.
        cls.req = staticmethod(lambda m, p, b=None, t=None: _req_on(cls.base, m, p, b, t))
        cls.req("POST", "/api/v1/auth/register",
                {"username": "root", "password": "Password123", "role": "admin"})
        _, login = cls.req("POST", "/api/v1/auth/login",
                           {"username": "root", "password": "Password123"})
        cls.root_token = login["token"]

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.proc.kill()

    def test_unauthenticated_cannot_join_existing_tenant(self):
        status, _ = self.req("POST", "/api/v1/auth/register",
                             {"username": "sneak", "password": "Password123",
                              "tenant_id": "default"})
        self.assertEqual(status, 403)

    def test_unauthenticated_can_found_new_tenant(self):
        status, body = self.req("POST", "/api/v1/auth/register",
                                {"username": "founder", "password": "Password123",
                                 "tenant_id": "tenant-fresh-xyz"})
        self.assertEqual(status, 200)
        _, login = self.req("POST", "/api/v1/auth/login",
                            {"username": "founder", "password": "Password123"})
        self.assertEqual(login["tenant_id"], "tenant-fresh-xyz")
        self.assertEqual(login["role"], "contributor")

    def test_admin_register_is_forced_to_own_tenant(self):
        status, _ = self.req("POST", "/api/v1/auth/register",
                             {"username": "crossadmin", "password": "Password123",
                              "role": "admin", "tenant_id": "tenant-fresh-xyz"},
                             self.root_token)
        self.assertEqual(status, 200)
        _, login = self.req("POST", "/api/v1/auth/login",
                            {"username": "crossadmin", "password": "Password123"})
        # Not tenant-fresh-xyz: forced into the caller's tenant.
        self.assertEqual(login["tenant_id"], "default")

    def test_contributor_cannot_register(self):
        self.req("POST", "/api/v1/admin/users",
                 {"username": "contrib1", "password": "Password123", "role": "contributor"},
                 self.root_token)
        _, login = self.req("POST", "/api/v1/auth/login",
                            {"username": "contrib1", "password": "Password123"})
        status, _ = self.req("POST", "/api/v1/auth/register",
                             {"username": "other", "password": "Password123"},
                             login["token"])
        self.assertEqual(status, 403)

    def test_viewer_ingest_url_fails_fast(self):
        self.req("POST", "/api/v1/admin/users",
                 {"username": "view1", "password": "Password123", "role": "viewer"},
                 self.root_token)
        _, login = self.req("POST", "/api/v1/auth/login",
                            {"username": "view1", "password": "Password123"})
        status, body = self.req("POST", "/api/v1/ingest/url",
                                {"url": "http://example.com/doc.txt", "title": "v"},
                                login["token"])
        self.assertEqual(status, 403)

    def test_viewer_judge_is_forbidden(self):
        _, login = self.req("POST", "/api/v1/auth/login",
                            {"username": "view1", "password": "Password123"})
        status, _ = self.req("POST", "/api/v1/evals/judge",
                             {"question": "q?", "answer": "a"}, login["token"])
        self.assertEqual(status, 403)

    def test_logout_with_api_key_revokes_it(self):
        status, key = self.req("POST", "/api/v1/admin/api-keys",
                               {"name": "logoutkey", "scopes": ["query", "read"]},
                               self.root_token)
        self.assertEqual(status, 201)
        raw = key["key"]
        status, body = self.req("POST", "/api/v1/auth/logout", {}, raw)
        self.assertEqual(status, 200)
        self.assertEqual(body.get("credential_revoked"), "api_key")
        status, _ = self.req("GET", "/api/v1/documents", None, raw)
        self.assertEqual(status, 401)


def _req_on(base, method, path, body=None, token=None):
    conn = http.client.HTTPConnection(*base, timeout=15)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    conn.request(method, path, json.dumps(body) if body is not None else None, headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    try:
        return resp.status, json.loads(raw or b"{}")
    except ValueError:
        return resp.status, {"raw": raw[:200].decode("utf-8", "replace")}


class Audit4GraphAclTests(unittest.TestCase):
    """F5 unit tests: graph surfaces filter through visible chunks."""
    def setUp(self):
        from storage.store import Store
        from security.auth import AuthContext
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        self.viewer = AuthContext("u-view", "u-view", "viewer", "t1")
        self.admin = AuthContext("u-admin", "u-admin", "admin", "t1")
        s = self.store
        # Doc D1: admin-only. Doc D2: open.
        s.execute("INSERT INTO documents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  ("D1", "t1", "Secret", "txt", "", "h1", 1, 10, "2026-01-01T00:00:00Z",
                   "2026-01-01T00:00:00Z", '["admin"]', "[]", "{}", None, None))
        s.execute("INSERT INTO documents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  ("D2", "t1", "Open", "txt", "", "h2", 1, 10, "2026-01-01T00:00:00Z",
                   "2026-01-01T00:00:00Z", "[]", "[]", "{}", None, None))
        s.execute("INSERT INTO chunks VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                  ("C1", "D1", "t1", 0, "secret text", "", None, 0, 11, "h1", "", ""))
        s.execute("INSERT INTO chunks VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                  ("C2", "D2", "t1", 0, "open text", "", None, 0, 9, "h2", "", ""))
        s.execute("INSERT INTO entities VALUES(?,?,?,?,?,?,?)",
                  ("E1", "t1", "SecretCorp", "secretcorp", "org", "[]", "2026-01-01T00:00:00Z"))
        s.execute("INSERT INTO entities VALUES(?,?,?,?,?,?,?)",
                  ("E2", "t1", "Hidden LLC", "hidden llc", "org", "[]", "2026-01-01T00:00:00Z"))
        s.execute("INSERT INTO entities VALUES(?,?,?,?,?,?,?)",
                  ("E3", "t1", "OpenCorp", "opencorp", "org", "[]", "2026-01-01T00:00:00Z"))
        s.execute("INSERT INTO facts VALUES(?,?,?,?,?,?,?,?,?,?)",
                  ("F1", "t1", "E1", "owns", "E2", "", 0.9, None, None, "2026-01-01T00:00:00Z"))
        s.execute("INSERT INTO facts VALUES(?,?,?,?,?,?,?,?,?,?)",
                  ("F2", "t1", "E3", "owns", "E3", "", 0.9, None, None, "2026-01-01T00:00:00Z"))
        s.execute("INSERT INTO fact_sources VALUES(?,?)", ("F1", "C1"))
        s.execute("INSERT INTO fact_sources VALUES(?,?)", ("F2", "C2"))
        s.execute("INSERT INTO summaries VALUES(?,?,?,?,?,?,?,?)",
                  ("S1", "t1", "community", "g1", "SecretCorp owns Hidden LLC.",
                   '["C1"]', "2026-01-01T00:00:00Z", 1))
        s.execute("INSERT INTO summaries VALUES(?,?,?,?,?,?,?,?)",
                  ("S2", "t1", "community", "g2", "OpenCorp owns OpenCorp.",
                   '["C2"]', "2026-01-01T00:00:00Z", 1))

    def test_visible_graph_excludes_acl_barred(self):
        from graph.query import visible_graph
        ents, facts = visible_graph(self.store, self.viewer)
        self.assertEqual(facts, {"F2"})
        self.assertEqual(ents, {"E3"})

    def test_visible_reports_excludes_acl_barred(self):
        from graph.reports import list_reports, visible_reports
        out = visible_reports(self.store, self.viewer, list_reports(self.store, "t1"))
        self.assertEqual([r["report_id"] for r in out], ["S2"])

    def test_communities_filtered_to_visible(self):
        from graph.query import communities, visible_graph
        ents, _ = visible_graph(self.store, self.viewer)
        groups = communities(self.store, "t1", "components", entity_ids=ents)
        flat = [n for g in groups for n in g]
        self.assertNotIn("SecretCorp", flat)
        self.assertNotIn("Hidden LLC", flat)


class Audit4PolicyFailClosedTests(unittest.TestCase):
    def test_applicable_propagates_lookup_error(self):
        from access.policy import _applicable
        from security.auth import AuthContext
        import sqlite3
        class Broken:
            def query(self, *a, **k):
                raise sqlite3.OperationalError("disk I/O error")
        ctx = AuthContext("u", "u", "viewer", "t1")
        with self.assertRaises(RuntimeError):
            _applicable(Broken(), "t1", ctx, None)

    def test_deny_all_sentinel_yields_no_chunks(self):
        from retrieval.engine import authorized_chunks
        from security.auth import AuthContext
        from storage.store import Store
        store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        ctx = AuthContext("u", "u", "viewer", "t1")
        ctx.access = {"kb_ids": [], "date_from": None, "date_to": None,
                      "policies": [], "restricted": True, "error": "policy_lookup_failed"}
        chunks, docs = authorized_chunks(store, ctx)
        self.assertEqual(chunks, [])
        self.assertEqual(docs, {})


class Audit4LastAdminRaceTests(unittest.TestCase):
    def test_concurrent_mutual_demotes_never_strand_tenant(self):
        import threading
        from storage.store import Store
        from security.auth import AuthService, AuthContext
        from administration.enterprise import update_user
        store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        auth = AuthService(store)
        auth.register("adminA", "Password123", "t1", "admin")
        # by_admin=True is required: without it the second admin
        # self-registration is downgraded to contributor (bootstrap
        # rule), which made the race test vacuous — the "demote"
        # then skipped the admin guard entirely.
        auth.register("adminB", "Password123", "t1", "admin", by_admin=True)
        assert store.query_one("SELECT role FROM users WHERE username=?", ("adminB",))["role"] == "admin"
        row_a = store.query_one("SELECT id FROM users WHERE username=?", ("adminA",))
        row_b = store.query_one("SELECT id FROM users WHERE username=?", ("adminB",))
        ctx_a = AuthContext(row_a["id"], "adminA", "admin", "t1")
        ctx_b = AuthContext(row_b["id"], "adminB", "admin", "t1")
        errors = []
        def demote(ctx, target):
            try:
                update_user(store, ctx, target, role="viewer")
            except Exception as e:
                errors.append(e)
        # Deterministic race window: delay AFTER every last-admin
        # COUNT read, so both threads read "1 other admin" before either
        # updates. Without the transaction both demotes then succeed
        # (0 admins left); with it, the second thread serializes after
        # the first commit, re-reads 0 others, and is refused. (A sleep
        # BEFORE the read does not work: the first thread wakes first
        # and its update lands before the second thread reads.)
        import time as _time
        _orig_q = store.query_one
        def _slow_q(sql, params=()):
            _r = _orig_q(sql, params)
            if "COUNT(*) c FROM users" in sql:
                _time.sleep(0.3)
            return _r
        store.query_one = _slow_q
        try:
            t1 = threading.Thread(target=demote, args=(ctx_a, row_b["id"]))
            t2 = threading.Thread(target=demote, args=(ctx_b, row_a["id"]))
            t1.start(); t2.start(); t1.join(); t2.join()
        finally:
            store.query_one = _orig_q
        remaining = store.query_one(
            "SELECT COUNT(*) c FROM users WHERE tenant_id='t1' AND role='admin' AND (disabled IS NULL OR disabled=0)")["c"]
        self.assertEqual(remaining, 1)


class Audit4MiscTests(unittest.TestCase):
    def test_webhook_private_url_blocked_loopback_allowed(self):
        from storage.store import Store
        from security.auth import AuthContext
        from administration.enterprise import create_webhook
        store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        ctx = AuthContext("u", "u", "admin", "t1")
        with self.assertRaises(ValueError):
            create_webhook(store, ctx, "https://10.0.0.5/hook", ["document_ingested"])
        with self.assertRaises(ValueError):
            create_webhook(store, ctx, "https://169.254.169.254/latest/meta-data/", ["document_ingested"])
        pub, _ = create_webhook(store, ctx, "http://127.0.0.1:8931/hook", ["document_ingested"])
        self.assertTrue(pub["secret_set"])

    def test_global_admin_gate(self):
        import os
        from api.server import _require_global_admin
        from security.auth import AuthContext
        from common.errors import RagosError
        ctx_a = AuthContext("u", "u", "admin", "tenant-a")
        ctx_b = AuthContext("u", "u", "admin", "tenant-b")
        old = os.environ.get("RAGOS_GLOBAL_ADMIN_TENANT")
        try:
            os.environ["RAGOS_GLOBAL_ADMIN_TENANT"] = "tenant-a"
            _require_global_admin(ctx_a)
            with self.assertRaises(RagosError):
                _require_global_admin(ctx_b)
        finally:
            if old is None:
                os.environ.pop("RAGOS_GLOBAL_ADMIN_TENANT", None)
            else:
                os.environ["RAGOS_GLOBAL_ADMIN_TENANT"] = old
        # Unset: any admin may do global writes (single-tenant default).
        _require_global_admin(ctx_b)

    def test_api_key_expiry_clamped(self):
        from storage.store import Store
        from security.auth import AuthContext
        from administration.enterprise import create_api_key, list_api_keys
        store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        ctx = AuthContext("u", "u", "admin", "t1")
        pub, _ = create_api_key(store, ctx, "neg", ["query"], expires_days=-5)
        row = store.query_one("SELECT expires_at FROM api_keys WHERE id=?", (pub["id"],))
        self.assertIsNotNone(row["expires_at"])
        pub2, _ = create_api_key(store, ctx, "huge", ["query"], expires_days=10 ** 9)
        row2 = store.query_one("SELECT expires_at FROM api_keys WHERE id=?", (pub2["id"],))
        import datetime
        exp = datetime.datetime.strptime(row2["expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
        self.assertLess((exp - datetime.datetime.now(datetime.timezone.utc)).days, 3651)


class Audit4ProxyAndWebhookDispatchTests(unittest.TestCase):
    def test_client_ip_trusts_xff_only_from_trusted_proxy(self):
        import os
        from api.server import H
        h = H.__new__(H)
        h.client_address = ("10.0.0.1", 1234)
        h.headers = {"X-Forwarded-For": "1.2.3.4, 10.0.0.1"}
        old = os.environ.get("RAGOS_TRUSTED_PROXIES")
        try:
            os.environ.pop("RAGOS_TRUSTED_PROXIES", None)
            self.assertEqual(h._client_ip(), "10.0.0.1")
            os.environ["RAGOS_TRUSTED_PROXIES"] = "10.0.0.1"
            self.assertEqual(h._client_ip(), "1.2.3.4")
            os.environ["RAGOS_TRUSTED_PROXIES"] = "9.9.9.9"
            self.assertEqual(h._client_ip(), "10.0.0.1")
        finally:
            if old is None:
                os.environ.pop("RAGOS_TRUSTED_PROXIES", None)
            else:
                os.environ["RAGOS_TRUSTED_PROXIES"] = old

    def test_dispatch_blocks_preexisting_private_webhook(self):
        from storage.store import Store
        from administration.enterprise import ensure_tables, _deliver_one
        store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        ensure_tables(store)
        # A subscription created before the audit-4 creation check
        # (inserted directly, bypassing create_webhook's validation).
        store.execute("INSERT INTO webhooks VALUES(?,?,?,?,?,?,?,?)",
                      ("WH-OLD", "t1", "https://10.1.2.3/hook", '["document_ingested"]',
                       "s3cr3t", 1, "u1", "2026-01-01T00:00:00Z"))
        hook = dict(store.query_one("SELECT * FROM webhooks WHERE id=?", ("WH-OLD",)))
        _deliver_one(store, hook, "document_ingested", {"doc_id": "D1"})
        row = store.query_one("SELECT status FROM webhook_deliveries WHERE webhook_id=?", ("WH-OLD",))
        self.assertEqual(row["status"], "blocked")


class Audit4BackupPolicyTests(unittest.TestCase):
    def test_backup_and_restore_preserve_policies_and_feedback(self):
        from storage.store import Store
        from administration.backup import backup_tenant, restore_tenant
        src = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        src.execute("INSERT INTO access_policies VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("POL-1", "t1", "user", "u1", "all", None, "last_6_months",
                     None, None, 1, "admin", "2026-01-01T00:00:00Z"))
        src.execute("INSERT INTO answer_feedback VALUES(?,?,?,?,?,?,?,?)",
                    (1, "t1", "u1", "q?", "a.", 1, "good", "2026-01-01T00:00:00Z"))
        data = backup_tenant(src, "t1")
        self.assertEqual(len(data["tables"]["access_policies"]), 1)
        self.assertEqual(len(data["tables"]["answer_feedback"]), 1)
        dst = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        restore_tenant(dst, "t1", data)
        pol = dst.query_one("SELECT * FROM access_policies WHERE id=?", ("POL-1",))
        self.assertIsNotNone(pol)
        self.assertEqual(pol["window_mode"], "last_6_months")
        fb = dst.query_one("SELECT * FROM answer_feedback WHERE tenant_id=?", ("t1",))
        self.assertIsNotNone(fb)
        self.assertEqual(fb["rating"], 1)


class Audit4RedisReuseTests(unittest.TestCase):
    def test_ping_setex_get_reuse_one_connection(self):
        import socket, threading
        from storage.cache import RedisClient
        # Minimal RESP server: stays open across commands, counts accepts.
        srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0)); srv.listen(5)
        port = srv.getsockname()[1]
        accepted = []
        stop = threading.Event()
        store = {}

        def read_cmd(f):
            line = f.readline()
            if not line: return None
            n = int(line[1:]); args = []
            for _ in range(n):
                ln = f.readline(); ln2 = int(ln[1:])
                args.append(f.read(ln2).decode()); f.read(2)
            return args

        def serve():
            while not stop.is_set():
                try: conn, _ = srv.accept()
                except OSError: break
                accepted.append(conn)
                def handle(c=conn):
                    f = c.makefile("rwb")
                    try:
                        while True:
                            args = read_cmd(f)
                            if args is None: break
                            cmd = args[0].upper()
                            if cmd == "PING": f.write(b"+PONG\r\n")
                            elif cmd == "SETEX": store[args[1]] = args[3]; f.write(b"+OK\r\n")
                            elif cmd == "GET":
                                v = store.get(args[1])
                                f.write(b"$-1\r\n" if v is None else f"${len(v)}\r\n{v}\r\n".encode())
                            elif cmd == "DEL": f.write(b":1\r\n")
                            else: f.write(b"-ERR unknown\r\n")
                            f.flush()
                    except (OSError, ValueError): pass
                    finally:
                        try: c.close()
                        except OSError: pass
                threading.Thread(target=handle, daemon=True).start()
        threading.Thread(target=serve, daemon=True).start()
        try:
            rc = RedisClient("127.0.0.1", port)
            self.assertTrue(rc.ping())
            rc.setex("k", 60, {"a": 1})
            self.assertEqual(rc.get("k"), {"a": 1})
            self.assertEqual(len(accepted), 1, "get/setex/ping must reuse one connection")
        finally:
            stop.set(); srv.close()


class Audit4ConfigSaveRaceTests(unittest.TestCase):
    def test_concurrent_saves_do_not_drop_patches(self):
        import threading
        from storage.store import Store
        from administration.config_api import save_profile
        store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        barrier = threading.Barrier(2)
        def save(patch):
            barrier.wait(timeout=5)
            save_profile(store, "tenant", "t1", patch, "admin")
        t1 = threading.Thread(target=save, args=({"retrieval": {"top_k": 7}},))
        t2 = threading.Thread(target=save, args=({"retrieval": {"strategy": "lexical"}},))
        t1.start(); t2.start(); t1.join(timeout=10); t2.join(timeout=10)
        self.assertFalse(t1.is_alive() or t2.is_alive())
        row = store.query_one("SELECT config_json FROM config_profiles WHERE scope='tenant' AND scope_id='t1'")
        import json as _json
        merged = _json.loads(row["config_json"])
        # Both patches survive: the second saver merged from the
        # first saver's committed row instead of from version N.
        self.assertEqual(merged["retrieval"]["top_k"], 7)
        self.assertEqual(merged["retrieval"]["strategy"], "lexical")


class Audit4ApiSliceHttpTests(unittest.TestCase):
    """Auditor-2 slice, live HTTP: type validation, job rules, error
    shapes, stream logging, delete-permission order (audit 4)."""
    @classmethod
    def setUpClass(cls):
        import http.client as _hc
        cls.port = 8911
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
        cls.req = staticmethod(lambda m, p, b=None, t=None: _req_on(cls.base, m, p, b, t))
        cls.req("POST", "/api/v1/auth/register",
                {"username": "admin1", "password": "Password123", "role": "admin"})
        _, login = cls.req("POST", "/api/v1/auth/login",
                           {"username": "admin1", "password": "Password123"})
        cls.token = login["token"]
        cls.req("POST", "/api/v1/admin/users",
                {"username": "viewer1", "password": "Password123", "role": "viewer"}, cls.token)
        _, vlogin = cls.req("POST", "/api/v1/auth/login",
                            {"username": "viewer1", "password": "Password123"})
        cls.viewer = vlogin["token"]
        _, kb = cls.req("POST", "/api/v1/kbs", {"name": "KB1"}, cls.token)
        cls.kb_id = kb["kb_id"]
        _, doc = cls.req("POST", "/api/v1/documents",
                         {"title": "SliceDoc", "format": "txt",
                          "content_text": "Acme Corp reported revenue of 42 million dollars in 2024."},
                         cls.token)
        cls.doc_id = doc["doc_id"]

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.proc.kill()

    def test_document_type_validation(self):
        for body in ({"title": 123, "content_text": "x"},
                     {"title": "T", "format": 123, "content_text": "x"},
                     {"title": "T", "content_text": 123},
                     {"title": "T", "content_text": "x", "metadata": "nope"},
                     {"title": "T", "content_text": "x", "acl_roles": 123}):
            status, resp = self.req("POST", "/api/v1/documents", body, self.token)
            self.assertEqual(status, 400, (body, resp))

    def test_structured_and_url_type_validation(self):
        status, _ = self.req("POST", "/api/v1/ingest/structured",
                             {"title": "S", "rows": [{"a": 1}, "notadict"]}, self.token)
        self.assertEqual(status, 400)
        status, _ = self.req("POST", "/api/v1/ingest/url", {"url": 123}, self.token)
        self.assertEqual(status, 400)

    def test_admin_config_and_lists_type_validation(self):
        status, _ = self.req("POST", "/api/v1/admin/config",
                             {"scope": "tenant", "config": "nope"}, self.token)
        self.assertEqual(status, 400)
        for path in ("/api/v1/admin/query-log?limit=abc",
                     "/api/v1/admin/analytics?window_days=abc",
                     "/api/v1/admin/eval-runs?limit=abc",
                     "/api/v1/admin/webhook-deliveries?limit=abc"):
            status, resp = self.req("GET", path, None, self.token)
            self.assertEqual(status, 400, (path, resp))

    def test_neo4j_hops_validation_without_backend(self):
        # Validation precedes the client call, so this holds even with
        # no Neo4j mirror configured (previously the int() crash only
        # surfaced with one configured).
        for hops in ("abc", 99, 0):
            status, _ = self.req("POST", "/api/v1/graph/neo4j/neighbours",
                                 {"name": "Acme", "hops": hops}, self.token)
            self.assertEqual(status, 400, hops)

    def test_unknown_engine_and_mmr_lambda(self):
        status, resp = self.req("POST", "/api/v1/query",
                                {"question": "What revenue?", "engine": "bogus"}, self.token)
        self.assertEqual(status, 400, resp)
        status, _ = self.req("POST", "/api/v1/query",
                             {"question": "What revenue?", "postprocessor": "mmr",
                              "mmr_lambda": "abc"}, self.token)
        self.assertEqual(status, 400)
        status, _ = self.req("POST", "/api/v1/query",
                             {"question": "What revenue?", "preset": ["x"]}, self.token)
        self.assertEqual(status, 400)
        status, _ = self.req("POST", "/api/v1/query",
                             {"question": "What revenue?", "preset": 123}, self.token)
        self.assertEqual(status, 400)

    def test_put_empty_title_and_unsupported_put_malformed(self):
        status, _ = self.req("PUT", f"/api/v1/documents/{self.doc_id}",
                             {"title": ""}, self.token)
        self.assertEqual(status, 400)
        # Unsupported PUT path with malformed JSON must be 405 (guard
        # before body parsing), not 400.
        import http.client as _hc
        conn = _hc.HTTPConnection(*self.base, timeout=15)
        conn.request("PUT", "/api/v1/documents", body=b"{bad json",
                     headers={"Content-Type": "application/json",
                              "Authorization": "Bearer " + self.token})
        resp = conn.getresponse(); resp.read(); conn.close()
        self.assertEqual(resp.status, 405)

    def test_patch_flat_error_shape(self):
        import http.client as _hc
        conn = _hc.HTTPConnection(*self.base, timeout=15)
        conn.request("PATCH", "/api/v1/documents", body=b"{}",
                     headers={"Content-Type": "application/json",
                              "Authorization": "Bearer " + self.token})
        resp = conn.getresponse(); raw = resp.read(); conn.close()
        body = json.loads(raw or b"{}")
        self.assertEqual(resp.status, 405)
        self.assertIsInstance(body.get("error"), str)
        self.assertEqual(body["error"], "method_not_allowed")

    def test_jobs_params_stripped_and_create_validation(self):
        status, _ = self.req("POST", "/api/v1/jobs",
                             {"kind": "ingest", "params": {"title": "BadKB", "content_text": "x",
                                                          "kb_id": "NOPE"}}, self.token)
        self.assertEqual(status, 404, _)
        status, _ = self.req("POST", "/api/v1/jobs",
                             {"kind": "raptor", "params": {"doc_id": "NOPE"}}, self.token)
        self.assertEqual(status, 404)
        status, _ = self.req("POST", "/api/v1/jobs",
                             {"kind": "retrieval_tune",
                              "params": {"window_days": -1}}, self.token)
        self.assertEqual(status, 400)
        _, job = self.req("POST", "/api/v1/jobs",
                          {"kind": "ingest", "params": {"title": "StripMe",
                                                        "content_text": "secret-content-123"}},
                          self.token)
        time.sleep(1)
        _, listing = self.req("GET", "/api/v1/jobs", None, self.token)
        row = [j for j in listing["jobs"] if j["id"] == job["job_id"]]
        self.assertEqual(len(row), 1)
        self.assertNotIn("secret-content-123", row[0].get("params", ""))
        self.assertNotIn("secret-content-123", row[0].get("detail", ""))

    def test_cancel_running_job(self):
        _, job = self.req("POST", "/api/v1/jobs",
                          {"kind": "kb_export", "params": {"kb_id": self.kb_id}}, self.token)
        # Drive the job to 'running' directly (no API can do that) to
        # exercise the force-cancel path.
        import sqlite3
        db = sqlite3.connect(os.path.join(self.tmp, "ragos.db"))
        db.execute("UPDATE jobs SET status='running' WHERE id=?", (job["job_id"],))
        db.commit(); db.close()
        status, body = self.req("POST", f"/api/v1/jobs/{job['job_id']}/cancel",
                                {}, self.token)
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("was_running"))
        status, _ = self.req("GET", f"/api/v1/jobs/{job['job_id']}/result",
                             None, self.token)
        self.assertEqual(status, 409)

    def test_delete_permission_before_existence(self):
        status, _ = self.req("DELETE", "/api/v1/kbs/DOESNOTEXIST", None, self.viewer)
        self.assertEqual(status, 403)
        status, _ = self.req("DELETE", "/api/v1/kbs/DOESNOTEXIST", None, self.token)
        self.assertEqual(status, 404)

    def test_workflow_and_curated_delete(self):
        _, wf = self.req("POST", "/api/v1/workflows", {"name": "W1"}, self.token)
        status, _ = self.req("DELETE", f"/api/v1/workflows/{wf['workflow_id']}",
                             None, self.token)
        self.assertEqual(status, 200)
        _, listing = self.req("GET", "/api/v1/workflows", None, self.token)
        self.assertNotIn(wf["workflow_id"], [w["id"] for w in listing["workflows"]])
        self.req("POST", "/api/v1/curated", {"pattern": "delme", "answer": "gone"},
                 self.token)
        _, cur = self.req("GET", "/api/v1/curated", None, self.token)
        cid = [c["id"] for c in cur["curated"] if c["pattern"] == "delme"][0]
        status, _ = self.req("DELETE", f"/api/v1/curated/{cid}", None, self.token)
        self.assertEqual(status, 200)
        _, cur2 = self.req("GET", "/api/v1/curated", None, self.token)
        self.assertNotIn(cid, [c["id"] for c in cur2["curated"]])

    def test_doc_get_suffix_404(self):
        status, _ = self.req("GET", f"/api/v1/documents/{self.doc_id}/extra",
                             None, self.token)
        self.assertEqual(status, 404)
        status, _ = self.req("GET", f"/api/v1/documents/{self.doc_id}",
                             None, self.token)
        self.assertEqual(status, 200)

    def test_session_and_feedback_caps(self):
        _, ses = self.req("POST", "/api/v1/sessions", {}, self.token)
        sid = ses["session_id"]
        status, _ = self.req("POST", f"/api/v1/sessions/{sid}/messages",
                             {"role": "user", "text": 123}, self.token)
        self.assertEqual(status, 400)
        status, _ = self.req("POST", f"/api/v1/sessions/{sid}/messages",
                             {"role": "user", "text": "x" * 1_000_001}, self.token)
        self.assertEqual(status, 400)
        status, _ = self.req("POST", "/api/v1/answers/feedback",
                             {"rating": 5, "comment": "x" * 100_001}, self.token)
        self.assertEqual(status, 400)

    def test_restore_malformed(self):
        status, _ = self.req("POST", "/api/v1/admin/restore",
                             {"backup": "notadict"}, self.token)
        self.assertEqual(status, 400)
        status, _ = self.req("POST", "/api/v1/admin/restore",
                             {"backup": {}}, self.token)
        self.assertEqual(status, 403)

    def test_stream_is_logged(self):
        import socket
        q = "Streamed question about Acme revenue?"
        body = json.dumps({"question": q}).encode()
        s = socket.create_connection(self.base, timeout=5)
        req = (f"POST /api/v1/query/stream HTTP/1.1\r\nHost: 127.0.0.1\r\n"
               f"Content-Type: application/json\r\nAuthorization: Bearer {self.token}\r\n"
               f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body
        s.sendall(req)
        buf = b""
        try:
            while b'"done"' not in buf:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        finally:
            s.close()
        self.assertIn(b'"done"', buf)
        _, log = self.req("GET", "/api/v1/admin/query-log?limit=50", None, self.token)
        self.assertTrue(any(e.get("question") == q for e in log["entries"]),
                        "streamed query must appear in the query log")


class Audit4IngestLockTests(unittest.TestCase):
    """P1: embedding must not hold the global store lock. A slow
    embedder in one thread must not block a plain store query."""
    def test_query_not_blocked_by_embedding(self):
        import threading, time as _time
        from storage.store import Store
        from common.config import load_config, validate
        from security.auth import AuthContext
        from ingestion.pipeline import ingest
        store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        cfg = validate(load_config())
        ctx = AuthContext("u1", "alice", "admin", "t1")

        class SlowEmbedder:
            name = "slow"; version = "1"
            def embed(self, texts):
                _time.sleep(2.0)
                return [[0.1] * 384 for _ in texts]

        text = ("Acme Corp reported revenue of 42 million dollars in 2024. " * 20).encode()
        result = {}

        def _ing():
            result["out"] = ingest(store, cfg, SlowEmbedder(), tempfile.mkdtemp(),
                                   ctx, "SlowDoc", "txt", text)

        th = threading.Thread(target=_ing); th.start()
        _time.sleep(0.3)
        t0 = _time.time()
        row = store.query_one("SELECT COUNT(*) c FROM documents")
        elapsed = _time.time() - t0
        self.assertTrue(th.is_alive(), "ingest must still be embedding")
        self.assertLess(elapsed, 1.5, "store query blocked behind embedding")
        self.assertEqual(row["c"], 0, "document must not commit before embedding finishes")
        th.join(timeout=10)
        self.assertFalse(th.is_alive())
        self.assertTrue(result["out"]["doc_id"])
        self.assertEqual(store.query_one("SELECT COUNT(*) c FROM documents")["c"], 1)


class Audit4JobTimeoutTests(unittest.TestCase):
    """P1: a job wedged past max_job_seconds is failed (guarded), and
    its late completion cannot overwrite the verdict."""
    def test_timeout_fails_and_late_completion_dropped(self):
        import time as _time
        import graph.query as _gq
        from storage.store import Store
        from common.config import load_config, validate
        from jobs.worker import try_claim, run_job
        from indexing.embedding import DeterministicEmbedding
        store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        store.execute("INSERT INTO users(id, username, pw_hash, salt, role, tenant_id, created_at) VALUES(?,?,?,?,?,?,?)",
                      ("u1", "admin1", "x", "s", "admin", "t1", "2026-01-01T00:00:00Z"))
        store.execute("INSERT INTO jobs(id, tenant_id, kind, status, detail, params, created_at, updated_at, user_id, attempts) VALUES(?,?,?,?,?,?,?,?,?,0)",
                      ("JOB1", "t1", "graph_cleanup", "pending", "{}", "{}", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", "u1"))
        self.assertTrue(try_claim(store, "JOB1"))
        cfg = validate(load_config())
        cfg["jobs"] = {"max_job_seconds": 0.5}
        orig = _gq.cleanup_stale
        _gq.cleanup_stale = lambda s, t: _time.sleep(3)
        try:
            t0 = _time.time()
            status = run_job(store, cfg, DeterministicEmbedding(), tempfile.mkdtemp(),
                             os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "JOB1")
            elapsed = _time.time() - t0
        finally:
            _gq.cleanup_stale = orig
        self.assertEqual(status, "failed")
        self.assertLess(elapsed, 2.0, "timeout must bound the run")
        row = store.query_one("SELECT status, detail FROM jobs WHERE id='JOB1'")
        self.assertEqual(row["status"], "failed")
        self.assertIn("timeout", row["detail"])
        _time.sleep(3.0)
        row = store.query_one("SELECT status FROM jobs WHERE id='JOB1'")
        self.assertEqual(row["status"], "failed",
                         "late completion must not overwrite the timeout verdict")


class Audit4ZipCapTests(unittest.TestCase):
    """P2: aggregate decompressed ZIP total is capped before any work."""
    def _zip(self, sizes):
        import io, zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for i, n in enumerate(sizes):
                z.writestr(f"f{i}.txt", "x" * n)
        return buf.getvalue()

    def test_aggregate_cap_rejects_before_ingest(self):
        from common.config import load_config, validate
        from common.errors import RagosError
        from storage.store import Store
        from security.auth import AuthContext
        from ingestion.pipeline import ingest_zip
        from indexing.embedding import DeterministicEmbedding
        store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        cfg = validate(load_config())
        cfg["security"]["max_upload_bytes"] = 10_000
        cfg["security"]["max_zip_total_bytes"] = 15_000
        ctx = AuthContext("u1", "alice", "admin", "t1")
        with self.assertRaises(RagosError) as cm:
            ingest_zip(store, cfg, DeterministicEmbedding(), tempfile.mkdtemp(),
                       ctx, self._zip([8000, 8000]))
        self.assertEqual(cm.exception.status, 413)
        out = ingest_zip(store, cfg, DeterministicEmbedding(), tempfile.mkdtemp(),
                         ctx, self._zip([7000, 7000]))
        self.assertEqual(out["ingested"], 2)


class Audit4ParserCapTests(unittest.TestCase):
    """P2/P3: docx/xlsx member reads and JSON parsing are bounded."""
    def test_xml_member_caps(self):
        import io
        from common.errors import RagosError
        from ingestion.parsers import _read_xml_capped, _PARSE_XML_BUDGET
        from types import SimpleNamespace

        class FakeZip:
            def __init__(self, declared, actual):
                self._declared = declared; self._actual = actual
            def getinfo(self, name):
                return SimpleNamespace(file_size=self._declared)
            def open(self, info):
                return io.BytesIO(self._actual)

        with self.assertRaises(RagosError) as cm:
            _read_xml_capped(FakeZip(_PARSE_XML_BUDGET + 1, b"x"), "m.xml", _PARSE_XML_BUDGET)
        self.assertEqual(cm.exception.status, 413)
        # Lying header: declares 10 bytes, actually expands past budget.
        with self.assertRaises(RagosError) as cm:
            _read_xml_capped(FakeZip(10, b"x" * (_PARSE_XML_BUDGET + 1)), "m.xml", _PARSE_XML_BUDGET)
        self.assertEqual(cm.exception.status, 413)

    def test_json_depth_and_malformed(self):
        from common.errors import RagosError
        from ingestion.parsers import parse
        nested = {}; cur = nested
        for _ in range(150):
            cur["a"] = {}; cur = cur["a"]
        with self.assertRaises(RagosError) as cm:
            parse("json", json.dumps(nested).encode())
        self.assertEqual(cm.exception.status, 400)
        with self.assertRaises(RagosError) as cm:
            parse("json", b"{not json")
        self.assertEqual(cm.exception.status, 400)


class Audit4CleaningCapTests(unittest.TestCase):
    """P2: near-dup comparison is bounded; content past the cap is
    preserved, never dropped."""
    def _para(self, i):
        return " ".join(f"term{i}_{j}" for j in range(120))

    def test_cap_preserves_content_past_the_cap(self):
        from ingestion.cleaning import clean_text, NEAR_DUP_MAX_PARAS
        # Within the window, a near-dup (one word changed in a
        # 120-token paragraph, Jaccard ~0.92) is removed.
        paras = [self._para(i) for i in range(500)]
        near = paras[4].split(); near[60] = "changedtoken"
        paras.append(" ".join(near))
        cleaned, rep = clean_text("\n\n".join(paras))
        self.assertEqual(rep["paragraphs_kept"], 500)
        self.assertEqual(rep["duplicate_near_removed"], 1)
        # Past the cap, the same near-dup is KEPT (dedup degrades,
        # content never drops).
        paras = [self._para(i) for i in range(NEAR_DUP_MAX_PARAS)]
        near = paras[4].split(); near[60] = "changedtoken"
        paras.append(" ".join(near))
        cleaned, rep = clean_text("\n\n".join(paras))
        self.assertEqual(rep["paragraphs_kept"], NEAR_DUP_MAX_PARAS + 1)
        self.assertEqual(rep["duplicate_near_removed"], 0)


class Audit4CuratedInvalidationTests(unittest.TestCase):
    """P3: deleting a document invalidates curated answers citing it."""
    def test_curated_citing_deleted_doc_is_dropped(self):
        from storage.store import Store
        store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        store.execute("INSERT INTO documents(id, tenant_id, title) VALUES(?,?,?)",
                      ("DOC1", "t1", "Gone"))
        store.execute("INSERT INTO chunks(id, doc_id, tenant_id) VALUES(?,?,?)",
                      ("CHK1", "DOC1", "t1"))
        store.execute("INSERT INTO curated_answers(id, tenant_id, pattern, answer, citations_json, approved_by, created_at) VALUES(?,?,?,?,?,?,?)",
                      ("CUR1", "t1", "p1", "a1", json.dumps([{"chunk_id": "CHK1", "doc_id": "DOC1"}]), "u", "2026-01-01T00:00:00Z"))
        store.execute("INSERT INTO curated_answers(id, tenant_id, pattern, answer, citations_json, approved_by, created_at) VALUES(?,?,?,?,?,?,?)",
                      ("CUR2", "t1", "p2", "a2", json.dumps([{"chunk_id": "CHK9", "doc_id": "DOC9"}]), "u", "2026-01-01T00:00:00Z"))
        store.delete_document_cascade("DOC1")
        self.assertIsNone(store.query_one("SELECT id FROM curated_answers WHERE id='CUR1'"))
        self.assertIsNotNone(store.query_one("SELECT id FROM curated_answers WHERE id='CUR2'"))


class Audit4MirrorDeleteTests(unittest.TestCase):
    """P2: the mirror-delete helper calls delete_doc and never raises."""
    def test_delete_mirror_calls_adapter(self):
        import io, contextlib
        from unittest import mock
        import storage.vector as _vec
        calls = []

        class Fake:
            def delete_doc(self, doc_id, tenant_id):
                calls.append((doc_id, tenant_id))

        with mock.patch.object(_vec, "vector_store_for", return_value=Fake()):
            _vec.delete_mirror_for_doc({}, "t1", "DOC1")
        self.assertEqual(calls, [("DOC1", "t1")])

        class Boom:
            def delete_doc(self, doc_id, tenant_id):
                raise RuntimeError("mirror down")

        with mock.patch.object(_vec, "vector_store_for", return_value=Boom()):
            with contextlib.redirect_stderr(io.StringIO()):
                _vec.delete_mirror_for_doc({}, "t1", "DOC1")  # must not raise
