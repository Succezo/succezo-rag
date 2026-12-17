"""v1.21 connected inflow: MCP + business-app REST presets + direct
databases, source-scoped (no-conflict) dedup/versioning, RBAC
(disabled-creator jobs, MCP connector tools, connector ACLs), and
the Admin Connectors card. Secrets are never stored: tests use
environment variable NAMES and assert the API only reports set/not-set.
"""
import copy
import json
import os
import sqlite3
import sys
import tempfile
import unittest

from common.errors import RagosError


def _base_setup(tc):
    from storage.store import Store
    from common.config import load_config, validate
    from indexing.embedding import DeterministicEmbedding
    from security.auth import AuthContext
    tc.store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
    tc.store.execute(
        "INSERT INTO users(id, username, pw_hash, salt, role, tenant_id, created_at) VALUES(?,?,?,?,?,?,?)",
        ("u1", "admin1", "x", "s", "admin", "t1", "2026-01-01T00:00:00Z"))
    tc.cfg = validate(load_config())
    tc.emb = DeterministicEmbedding()
    tc.ctx = AuthContext("u1", "admin1", "admin", "t1")
    tc.art = tempfile.mkdtemp()


def _mk_connector(store, kind, name, config, interval=0):
    from common.util import new_id
    cid = new_id("CONN")
    store.execute("INSERT INTO connectors VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (cid, "t1", kind, name, json.dumps(config), interval, 1, None, "{}",
                   "u1", "2026-01-01T00:00:00Z"))
    return cid


def _doc_meta(store, doc_id):
    row = store.query_one("SELECT metadata_json FROM documents WHERE id=?", (doc_id,))
    return json.loads(row["metadata_json"] or "{}") if row else {}


def _doc_acl(store, doc_id):
    row = store.query_one("SELECT acl_roles FROM documents WHERE id=?", (doc_id,))
    return json.loads(row["acl_roles"] or "[]") if row else []


class SourceScopeTests(unittest.TestCase):
    def setUp(self):
        _base_setup(self)

    def _ing(self, title, text, meta=None, cfg=None):
        from ingestion.pipeline import ingest
        return ingest(self.store, cfg or self.cfg, self.emb, self.art, self.ctx,
                      title, "txt", text.encode(), metadata=meta)

    def test_identical_bytes_deduplicate_across_sources(self):
        # Schema rule, not a choice: UNIQUE(tenant_id, title,
        # content_hash) makes byte-identical content one row. The
        # no-conflict guarantee lives in versioning (different
        # content) and in the sync layer's shared-row rule, not here.
        a = self._ing("Acme", "same bytes", {"connector_id": "C1", "connector_key": "k1"})
        b = self._ing("Acme", "same bytes", {"connector_id": "C2", "connector_key": "k1"})
        self.assertTrue(b.get("reused"))
        self.assertEqual(b["doc_id"], a["doc_id"])
        c = self._ing("Acme", "same bytes")
        self.assertTrue(c.get("reused"))
        self.assertEqual(c["doc_id"], a["doc_id"])

    def test_shared_row_not_superseded_by_one_source(self):
        # Two directory connectors deliver the same file (same name,
        # same bytes): one shared row. When the first source changes
        # its file, the old row must stay live for the second source.
        from connectors.sync import run_connector_sync
        d1 = tempfile.mkdtemp()
        d2 = tempfile.mkdtemp()
        for d in (d1, d2):
            with open(os.path.join(d, "note.txt"), "w") as fh:
                fh.write("shared content here")
        c1 = _mk_connector(self.store, "directory", "src1", {"path": d1})
        c2 = _mk_connector(self.store, "directory", "src2", {"path": d2})
        run_connector_sync(self.store, self.cfg, self.emb, self.art, self.ctx, c1)
        run_connector_sync(self.store, self.cfg, self.emb, self.art, self.ctx, c2)
        old_id = self.store.query_one("SELECT id FROM documents")["id"]
        with open(os.path.join(d1, "note.txt"), "w") as fh:
            fh.write("changed content here")
        r = run_connector_sync(self.store, self.cfg, self.emb, self.art, self.ctx, c1)
        self.assertEqual(r["updated"], 1)
        self.assertTrue(r["notes"], "the divergence must be reported, not silent")
        self.assertNotIn("superseded_by", _doc_meta(self.store, old_id),
                         "the row shared with the second source must stay live")

    def test_versioning_is_source_scoped(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["ingestion"]["doc_versioning_enabled"] = True
        a = self._ing("Report", "version one", {"connector_id": "C1", "connector_key": "k1"}, cfg)
        b = self._ing("Report", "version two", {"connector_id": "C2", "connector_key": "k1"}, cfg)
        self.assertEqual(b.get("version"), 1, "a second source starts its own chain at v1")
        self.assertNotIn("superseded_by", _doc_meta(self.store, a["doc_id"]),
                         "the first source's live doc must not be superseded by another source")
        c = self._ing("Report", "version three", {"connector_id": "C1", "connector_key": "k1"}, cfg)
        self.assertEqual(c.get("version"), 2)
        self.assertEqual(_doc_meta(self.store, a["doc_id"]).get("superseded_by"), c["doc_id"])

    def test_manual_never_chains_onto_connector(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["ingestion"]["doc_versioning_enabled"] = True
        a = self._ing("Report", "connector content", {"connector_id": "C1", "connector_key": "k1"}, cfg)
        b = self._ing("Report", "manual content", cfg=cfg)
        self.assertEqual(b.get("version"), 1)
        self.assertNotIn("superseded_by", _doc_meta(self.store, a["doc_id"]))


class RestReaderTests(unittest.TestCase):
    def setUp(self):
        _base_setup(self)
        os.environ["TEST_CONN_KEY"] = "dummy-value"
        self.addCleanup(lambda: os.environ.pop("TEST_CONN_KEY", None))
        import connectors.sync as sync
        self._orig_fetch = sync._fetch_json
        self.addCleanup(lambda: setattr(sync, "_fetch_json", self._orig_fetch))
        # Sandbox DNS resolves every hostname to a private IP, so the
        # SSRF guard would block even public vendor hosts here. The
        # guard itself is tested separately below with the real
        # function; the reader tests need the mapping/pagination logic.
        import security.guards as guards
        self._orig_guard = guards.check_url_allowed
        guards.check_url_allowed = lambda url, allowlist=None: True
        self.addCleanup(lambda: setattr(guards, "check_url_allowed", self._orig_guard))

    def _stub(self, handler):
        import connectors.sync as sync
        calls = []
        def fake(method, url, headers, params=None, body=None, timeout=30):
            calls.append({"method": method, "url": url, "params": dict(params or {}),
                          "body": copy.deepcopy(body) if body else None})
            return handler(calls[-1])
        sync._fetch_json = fake
        return calls

    def _sync(self, cid):
        from connectors.sync import run_connector_sync
        return run_connector_sync(self.store, self.cfg, self.emb, self.art, self.ctx, cid)

    def test_hubspot_preset_sync_update_delete(self):
        state = {"mutated": False}

        def handler(call):
            if state["mutated"]:
                # Second scan: one contact changed, one removed.
                return {"results": [
                    {"id": "101", "properties": {"firstname": "Ada", "lastname": "Byron", "email": "ada@x", "company": "Acme", "phone": "1"}},
                    {"id": "102", "properties": {"firstname": "Grace", "lastname": "Hopper", "email": "grace@x", "company": "Acme", "phone": "2"}},
                ]}
            if call["params"].get("after") == "n1":
                return {"results": [
                    {"id": "103", "properties": {"firstname": "Alan", "lastname": "Turing", "email": "alan@x", "company": "Acme", "phone": "3"}},
                ]}
            return {"results": [
                {"id": "101", "properties": {"firstname": "Ada", "lastname": "Lovelace", "email": "ada@x", "company": "Acme", "phone": "1"}},
                {"id": "102", "properties": {"firstname": "Grace", "lastname": "Hopper", "email": "grace@x", "company": "Acme", "phone": "2"}},
            ], "paging": {"next": {"after": "n1"}}}

        self._stub(handler)
        cid = _mk_connector(self.store, "rest", "hubspot", {"preset": "hubspot_contacts", "auth_env": "TEST_CONN_KEY"})
        r1 = self._sync(cid)
        self.assertEqual((r1["ingested"], r1["updated"], r1["deleted"]), (3, 0, 0))
        titles = {r["title"] for r in self.store.query("SELECT title FROM documents WHERE tenant_id='t1'")}
        self.assertIn("Ada Lovelace", titles, "preset title must join first + last name")
        state["mutated"] = True
        r2 = self._sync(cid)
        self.assertEqual((r2["ingested"], r2["updated"], r2["deleted"]), (0, 1, 1))
        titles = {r["title"] for r in self.store.query("SELECT title FROM documents WHERE tenant_id='t1'")}
        self.assertIn("Ada Byron", titles)

    def test_startat_and_nextlink_pagination(self):
        def jira(call):
            if call["params"].get("startAt") == "2":
                return {"issues": [{"key": "P-3", "fields": {"summary": "Third", "description": "d3", "status": {"name": "Open"}}}], "total": 3}
            return {"issues": [{"key": "P-1", "fields": {"summary": "First", "description": "d1", "status": {"name": "Open"}}},
                                {"key": "P-2", "fields": {"summary": "Second", "description": "d2", "status": {"name": "Done"}}}], "total": 3}
        calls = self._stub(jira)
        from connectors.sync import _read_rest_items
        conn = {"config_json": json.dumps({"preset": "jira_issues", "auth_env": "TEST_CONN_KEY"})}
        items = _read_rest_items(conn, self.store, self.ctx, self.cfg)
        self.assertEqual([i["key"] for i in items], ["P-1", "P-2", "P-3"])
        self.assertEqual(calls[1]["params"].get("startAt"), "2")

        def zendesk(call):
            if "page2" in call["url"]:
                return {"tickets": [{"id": 9, "subject": "Second", "description": "d", "status": "open", "priority": "low"}],
                        "next_page": None}
            return {"tickets": [{"id": 8, "subject": "First", "description": "d", "status": "open", "priority": "high"}],
                    "next_page": "https://x.zendesk.com/api/v2/tickets.json?page2"}
        self._stub(zendesk)
        conn = {"config_json": json.dumps({"preset": "zendesk_tickets", "auth_env": "TEST_CONN_KEY"})}
        items = _read_rest_items(conn, self.store, self.ctx, self.cfg)
        self.assertEqual([i["key"] for i in items], ["8", "9"])

    def test_notion_post_body_cursor(self):
        def notion(call):
            self.assertEqual(call["method"], "POST")
            if (call["body"] or {}).get("start_cursor") == "abc":
                return {"results": [{"id": "p2", "properties": {"Name": {"title": [{"plain_text": "Second"}]}}}],
                        "has_more": False, "next_cursor": None}
            return {"results": [{"id": "p1", "properties": {"Name": {"title": [{"plain_text": "First"}]}}}],
                    "has_more": True, "next_cursor": "abc"}
        self._stub(notion)
        from connectors.sync import _read_rest_items
        conn = {"config_json": json.dumps({"preset": "notion_pages", "auth_env": "TEST_CONN_KEY"})}
        items = _read_rest_items(conn, self.store, self.ctx, self.cfg)
        self.assertEqual([i["title"] for i in items], ["First", "Second"])

    def test_ssrf_guard_blocks_private_rest_host(self):
        import security.guards as guards
        guards.check_url_allowed = self._orig_guard
        try:
            from connectors.sync import _read_rest_items
            conn = {"config_json": json.dumps({"base_url": "http://127.0.0.1:9/x", "auth_env": "TEST_CONN_KEY",
                                               "path": "/items", "items_path": "items",
                                               "fields": {"id": "id"}})}
            with self.assertRaises(RagosError) as cm:
                _read_rest_items(conn, self.store, self.ctx, self.cfg)
            self.assertEqual(cm.exception.code, "ssrf_blocked")
        finally:
            guards.check_url_allowed = lambda url, allowlist=None: True


class ValidationTests(unittest.TestCase):
    def setUp(self):
        _base_setup(self)
        # Same sandbox-DNS note as RestReaderTests: the guard is
        # patched to a no-op here and tested with the real function
        # in test_rest_private_host_rejected below.
        import security.guards as guards
        self._orig_guard = guards.check_url_allowed
        guards.check_url_allowed = lambda url, allowlist=None: True
        self.addCleanup(lambda: setattr(guards, "check_url_allowed", self._orig_guard))

    def _validate(self, kind, config):
        from connectors.sync import validate_connector_config
        return validate_connector_config(kind, config, self.store, "t1", self.emb.name)

    def test_rest_validation(self):
        with self.assertRaises(RagosError):
            self._validate("rest", {"preset": "no_such_preset", "auth_env": "TEST_X"})
        with self.assertRaises(RagosError):
            self._validate("rest", {"preset": "hubspot_contacts"})
        with self.assertRaises(RagosError):
            self._validate("rest", {"preset": "hubspot_contacts", "auth_env": "lowercase_key"})
        with self.assertRaises(RagosError):
            self._validate("rest", {"preset": "slack_messages", "auth_env": "TEST_X"})
        with self.assertRaises(RagosError):
            self._validate("rest", {"preset": "hubspot_contacts", "auth_env": "TEST_X",
                                    "params": {"api_key": "leaked-value"}})
        ok = self._validate("rest", {"base_url": "https://api.example.com", "auth_env": "TEST_X",
                                     "path": "/v1/items", "items_path": "items",
                                     "fields": {"id": "id"}})
        self.assertEqual(ok["base_url"], "https://api.example.com")

    def test_rest_private_host_rejected(self):
        import security.guards as guards
        guards.check_url_allowed = self._orig_guard
        try:
            with self.assertRaises(RagosError) as cm:
                self._validate("rest", {"base_url": "http://127.0.0.1:9/x", "auth_env": "TEST_X",
                                        "path": "/items", "items_path": "items",
                                        "fields": {"id": "id"}})
            self.assertEqual(cm.exception.code, "ssrf_blocked")
        finally:
            guards.check_url_allowed = lambda url, allowlist=None: True

    def test_database_validation(self):
        with self.assertRaises(RagosError):
            self._validate("database", {"engine": "sqlite", "path": "relative.db",
                                        "query": "SELECT 1", "id_column": "id", "title_column": "t"})
        with self.assertRaises(RagosError):
            self._validate("database", {"engine": "sqlite", "path": "/tmp/x.db",
                                        "query": "DELETE FROM t", "id_column": "id", "title_column": "t"})
        with self.assertRaises(RagosError):
            self._validate("database", {"engine": "postgres", "query": "SELECT 1",
                                        "id_column": "id", "title_column": "t"})
        with self.assertRaises(RagosError):
            self._validate("rest", {"base_url": "https://api.example.com", "auth_env": "TEST_X",
                                    "path": "/x", "items_path": "items",
                                    "fields": {"id": "id"}, "kb_id": "KB-NOPE"})

    def test_secret_status_never_reveals_values(self):
        from connectors.sync import secret_status
        os.environ["TEST_CONN_KEY"] = "top-secret-value"
        self.addCleanup(lambda: os.environ.pop("TEST_CONN_KEY", None))
        st = secret_status("rest", {"auth_env": "TEST_CONN_KEY"})
        self.assertTrue(st["secret_set"])
        self.assertNotIn("top-secret-value", json.dumps(st))
        st = secret_status("rest", {"auth_env": "TEST_CONN_MISSING_XYZ"})
        self.assertFalse(st["secret_set"])
        self.assertEqual(secret_status("directory", {}), {"secret_env": None, "secret_set": None})

    def test_postgres_credential_checked_before_driver(self):
        from connectors.sync import _read_postgres_rows
        with self.assertRaises(RagosError) as cm:
            _read_postgres_rows({"dsn_env": "TEST_CONN_MISSING_XYZ", "query": "SELECT 1"})
        self.assertIn("credential not set", str(cm.exception))


class DatabaseReaderTests(unittest.TestCase):
    def setUp(self):
        _base_setup(self)
        self.dbpath = os.path.join(tempfile.mkdtemp(), "src.db")
        con = sqlite3.connect(self.dbpath)
        con.execute("CREATE TABLE articles(id INTEGER PRIMARY KEY, title TEXT, body TEXT)")
        con.execute("INSERT INTO articles VALUES(1, 'First', 'Body one')")
        con.execute("INSERT INTO articles VALUES(2, 'Second', 'Body two')")
        con.commit()
        con.close()
        self.cid = _mk_connector(self.store, "database", "articles",
                                 {"engine": "sqlite", "path": self.dbpath,
                                  "query": "SELECT id, title, body FROM articles ORDER BY id",
                                  "id_column": "id", "title_column": "title"})

    def _sync(self):
        from connectors.sync import run_connector_sync
        return run_connector_sync(self.store, self.cfg, self.emb, self.art, self.ctx, self.cid)

    def test_sqlite_sync_update_delete(self):
        r1 = self._sync()
        self.assertEqual((r1["ingested"], r1["updated"], r1["deleted"]), (2, 0, 0))
        con = sqlite3.connect(self.dbpath)
        con.execute("UPDATE articles SET body='Body one revised' WHERE id=1")
        con.execute("DELETE FROM articles WHERE id=2")
        con.commit()
        con.close()
        r2 = self._sync()
        self.assertEqual((r2["ingested"], r2["updated"], r2["deleted"]), (0, 1, 1))
        row = self.store.query_one(
            "SELECT canonical_text.text_content FROM canonical_text JOIN documents ON documents.id=canonical_text.doc_id "
            "WHERE documents.title='First' ORDER BY documents.rowid DESC LIMIT 1")
        self.assertIn("Body one revised", row["text_content"])


class McpReaderTests(unittest.TestCase):
    FAKE_SERVER = '''
import json, sys
def send(o):
    sys.stdout.write(json.dumps(o) + "\\n"); sys.stdout.flush()
for line in sys.stdin:
    try:
        msg = json.loads(line)
    except Exception:
        continue
    m = msg.get("method"); mid = msg.get("id")
    if m == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "fake", "version": "1"}}})
    elif m == "resources/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"resources": [{"uri": "docs://a", "name": "Doc A"}, {"uri": "docs://b", "name": "Doc B"}, {"uri": "blob://x", "name": "Blob"}]}})
    elif m == "resources/read":
        uri = (msg.get("params") or {}).get("uri")
        if uri == "docs://a":
            res = {"contents": [{"uri": uri, "mimeType": "text/plain", "text": "Alpha content here"}]}
        elif uri == "docs://b":
            res = {"contents": [{"uri": uri, "mimeType": "text/plain", "text": "Beta content here"}]}
        else:
            res = {"contents": [{"uri": uri, "mimeType": "application/octet-stream", "blob": "aGVsbG8="}]}
        send({"jsonrpc": "2.0", "id": mid, "result": res})
    else:
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
'''

    def setUp(self):
        _base_setup(self)
        self.cfg["security"]["allow_mcp_stdio_commands"] = True
        script = os.path.join(tempfile.mkdtemp(), "fake_mcp.py")
        with open(script, "w") as fh:
            fh.write(self.FAKE_SERVER)
        from common.util import new_id
        self.mid = new_id("MCP")
        self.store.execute("INSERT INTO mcp_clients VALUES(?,?,?,?,?,?,?)",
                           (self.mid, "t1", "fake", "stdio",
                            json.dumps([sys.executable, script]), "", "2026-01-01T00:00:00Z"))
        self.cid = _mk_connector(self.store, "mcp", "fake-mcp", {"mcp_client_id": self.mid})

    def _sync(self):
        from connectors.sync import run_connector_sync
        return run_connector_sync(self.store, self.cfg, self.emb, self.art, self.ctx, self.cid)

    def test_mcp_resources_sync(self):
        r1 = self._sync()
        self.assertEqual((r1["ingested"], r1["failed"]), (2, 1), "binary resources fail per-item, never as documents")
        titles = {r["title"] for r in self.store.query("SELECT title FROM documents WHERE tenant_id='t1'")}
        self.assertEqual(titles, {"Doc A", "Doc B"})
        r2 = self._sync()
        self.assertEqual((r2["ingested"], r2["updated"], r2["deleted"]), (0, 0, 0))

    def test_mcp_stdio_gated(self):
        self.cfg["security"]["allow_mcp_stdio_commands"] = False
        with self.assertRaises(RagosError) as cm:
            self._sync()
        self.assertEqual(cm.exception.code, "forbidden")


class RbacTests(unittest.TestCase):
    def setUp(self):
        _base_setup(self)

    def test_disabled_creator_job_fails(self):
        import os as _os
        from jobs.worker import _run_job_inner
        from common.util import new_id
        self.store.execute(
            "INSERT INTO users(id, username, pw_hash, salt, role, tenant_id, created_at) VALUES(?,?,?,?,?,?,?)",
            ("u2", "contrib1", "x", "s", "contributor", "t1", "2026-01-01T00:00:00Z"))
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "f.txt"), "w") as fh:
            fh.write("hello world")
        cid = _mk_connector(self.store, "directory", "docs", {"path": d})
        self.store.execute("UPDATE users SET disabled=1 WHERE id='u2'")
        jid = new_id("JOB")
        self.store.execute(
            "INSERT INTO jobs(id, tenant_id, kind, status, detail, params, created_at, updated_at, user_id, attempts)"
            " VALUES(?,?,?,?,?,?,?,?,?,0)",
            (jid, "t1", "connector_sync", "running", json.dumps({"connector_id": cid}),
             json.dumps({"connector_id": cid}), "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", "u2"))
        root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
        self.assertEqual(_run_job_inner(self.store, self.cfg, self.emb, self.art, root, jid), "failed")
        row = self.store.query_one("SELECT status, detail FROM jobs WHERE id=?", (jid,))
        self.assertEqual(row["status"], "failed")
        self.assertIn("creator_disabled", row["detail"])
        self.assertEqual(self.store.query_one("SELECT COUNT(*) AS n FROM documents")[0], 0)

    def test_mcp_connector_tools_rbac(self):
        from mcp.server import MCPHandler
        from security.auth import AuthContext
        cid = _mk_connector(self.store, "directory", "docs", {"path": tempfile.mkdtemp()})
        admin = MCPHandler(self.store, self.cfg, self.emb, self.ctx, self.art)
        resp = admin.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": "list_connectors", "arguments": {}}})
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(len(payload["connectors"]), 1)
        self.assertEqual(payload["connectors"][0]["kind"], "directory")
        viewer = MCPHandler(self.store, self.cfg, self.emb,
                            AuthContext("u9", "viewer1", "viewer", "t1"), self.art)
        resp = viewer.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                              "params": {"name": "sync_connector", "arguments": {"connector_id": cid}}})
        self.assertIn("error", resp, "a viewer must not drive a sync through MCP")
        resp = admin.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                             "params": {"name": "sync_connector", "arguments": {"connector_id": cid}}})
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertIn("job_id", payload)
        self.assertIsNotNone(self.store.query_one("SELECT id FROM jobs WHERE id=?", (payload["job_id"],)))

    def test_connector_doc_acl_enforced_in_retrieval(self):
        from connectors.sync import run_connector_sync
        from retrieval.engine import retrieve
        from security.auth import AuthContext
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "secret.txt"), "w") as fh:
            fh.write("Acme Corp reported revenue of 42 million dollars in 2024. Zebra stripes are unique.")
        cid = _mk_connector(self.store, "directory", "docs",
                            {"path": d, "acl_roles": ["admin"]})
        run_connector_sync(self.store, self.cfg, self.emb, self.art, self.ctx, cid)
        doc_id = self.store.query_one("SELECT id FROM documents")["id"]
        self.assertEqual(_doc_acl(self.store, doc_id), ["admin"])
        admin_ret = retrieve(self.store, self.cfg, self.emb, self.ctx, "Acme revenue zebra")
        self.assertTrue(any(r["doc_id"] == doc_id for r in admin_ret["results"]))
        viewer = AuthContext("u9", "viewer1", "viewer", "t1")
        viewer_ret = retrieve(self.store, self.cfg, self.emb, viewer, "Acme revenue zebra")
        self.assertFalse(any(r["doc_id"] == doc_id for r in viewer_ret["results"]))


class UiPresenceTests(unittest.TestCase):
    def test_v121_connector_card_present(self):
        html = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "api", "ui.html"), encoding="utf-8").read()
        for needle in ("connCard", "conn_kind", "conn_preset", "conn_name", "connCreate",
                       "connList", "connSync", "connToggle", "connDelete",
                       "conn_g_directory", "conn_g_rss", "conn_g_rest",
                       "conn_g_database", "conn_g_mcp"):
            self.assertIn(needle, html)


if __name__ == "__main__":
    unittest.main()
