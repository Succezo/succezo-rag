"""Completion audit tests: persistent tokens, persistent job queue,
Leiden, GMM RAPTOR, LLM-report hook, Redis RESP client, S3 signing,
Neo4j client shape."""
import os, sys, unittest, tempfile, json, socket, threading
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common.config import validate, load_config
from storage.store import Store
from security.auth import AuthService
from indexing.embedding import DeterministicEmbedding
from ingestion.pipeline import ingest
from graph.query import communities, _leiden_groups
from indexing.raptor import build_raptor
from graph.reports import generate_community_reports
from jobs.worker import try_claim, reset_interrupted, run_job, poll_once

TEXT = (b"Acme Corp reported revenue of 42 million dollars in 2024. "
        b"Priya Sharma announced the Nova product launch. Acme Corp acquired Beta Ltd. "
        b"Beta Ltd hired Priya Sharma. Nova launched in London. London office opened.")

class Completion(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp(); self.store = Store(os.path.join(tmp, "t.db"))
        auth = AuthService(self.store); auth.register("alice", "pw123456", "tenant-a", "admin")
        _, self.ctx = auth.login("alice", "pw123456"); self.auth = auth; self.emb = DeterministicEmbedding()
        self.cfg = validate(load_config()); self.art = os.path.join(tmp, "art")
        self.doc = ingest(self.store, self.cfg, self.emb, self.art, self.ctx, "D1", "txt", TEXT)
    def test_tokens_persist_across_auth_service_instances(self):
        tok, _ = self.auth.login("alice", "pw123456")
        auth2 = AuthService(self.store)
        ctx = auth2.authenticate(f"Bearer {tok}")
        self.assertEqual(ctx.username, "alice")
        auth2.logout(f"Bearer {tok}")
        with self.assertRaises(Exception): self.auth.authenticate(f"Bearer {tok}")
    def test_job_queue_claim_and_persist(self):
        from common.util import new_id, now_iso
        jid = new_id("JOB")
        self.store.execute("INSERT INTO jobs(id, tenant_id, kind, status, detail, created_at, updated_at, user_id, attempts) VALUES(?,?,?,?,?,?,?,?,?)", (jid, "tenant-a", "graph_cleanup", "pending", "{}", now_iso(), now_iso(), self.ctx.user_id, 0))
        self.assertTrue(try_claim(self.store, jid))
        self.assertFalse(try_claim(self.store, jid))  # second claim refused
        self.assertEqual(run_job(self.store, self.cfg, self.emb, self.art, os.path.dirname(os.path.dirname(os.path.abspath(__file__))), jid), "done")
        # interrupted job is re-queued
        jid2 = new_id("JOB")
        # A crashed worker leaves updated_at stale (heartbeat fencing:
        # a just-claimed job with a fresh heartbeat must NOT be stolen).
        self.store.execute("INSERT INTO jobs(id, tenant_id, kind, status, detail, created_at, updated_at, user_id, attempts) VALUES(?,?,?,?,?,?,?,?,?)", (jid2, "tenant-a", "graph_cleanup", "running", "{}", "2020-01-01T00:00:00Z", "2020-01-01T00:00:00Z", self.ctx.user_id, 0))
        self.assertEqual(reset_interrupted(self.store), 1)
        self.assertEqual(self.store.query_one("SELECT status FROM jobs WHERE id=?", (jid2,))["status"], "pending")
    def test_leiden_and_gmm(self):
        groups = communities(self.store, "tenant-a", "leiden")
        self.assertTrue(groups)
        flat = [n for g in groups for n in g]
        self.assertIn("Acme Corp", flat)
        cfg2 = validate(load_config()); cfg2["advanced"]["raptor_method"] = "gmm"
        out = build_raptor(self.store, cfg2, self.emb, self.ctx, self.doc["doc_id"])
        self.assertTrue(out["clusters"]); self.assertEqual(out["clusters"][0]["method"], "gmm")
        cfg2["advanced"]["raptor_method"] = "similarity"
        out2 = build_raptor(self.store, cfg2, self.emb, self.ctx, self.doc["doc_id"])
        self.assertEqual(out2["clusters"][0]["method"], "similarity_clustered_not_gmm")
    def test_llm_report_hook_and_fallback(self):
        reps = generate_community_reports(self.store, "tenant-a", "leiden", summarise_fn=lambda e, f, t: "LLM summary of " + ", ".join(e))
        self.assertTrue(reps); self.assertTrue(all(r["llm_written"] for r in reps))
        reps2 = generate_community_reports(self.store, "tenant-a", "leiden", summarise_fn=lambda e, f, t: None)
        self.assertTrue(all(not r["llm_written"] for r in reps2))
    def test_redis_resp_client_against_fake(self):
        # Minimal fake Redis speaking RESP for PING/GET/SETEX/DEL.
        store = {}
        srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); srv.bind(("127.0.0.1", 0)); srv.listen(1)
        port = srv.getsockname()[1]; stop = threading.Event()
        def serve():
            while not stop.is_set():
                try: conn, _ = srv.accept()
                except Exception: break
                conn.settimeout(5)
                buf = b""
                def read_line():
                    nonlocal buf
                    while b"\r\n" not in buf:
                        chunk = conn.recv(4096)
                        if not chunk: raise ConnectionError("closed")
                        buf += chunk
                    line, buf = buf.split(b"\r\n", 1); return line
                def read_bulk():
                    nonlocal buf
                    line = read_line(); n = int(line[1:])
                    while len(buf) < n + 2:
                        chunk = conn.recv(4096)
                        if not chunk: raise ConnectionError("closed")
                        buf += chunk
                    data, buf = buf[:n], buf[n+2:]; return data
                try:
                    line = read_line()
                    n = int(line[1:]); args = [read_bulk().decode() for _ in range(n)]
                    if args[0] == "PING": conn.sendall(b"+PONG\r\n")
                    elif args[0] == "GET":
                        v = store.get(args[1])
                        conn.sendall(b"$-1\r\n" if v is None else f"${len(v)}\r\n".encode() + v.encode() + b"\r\n")
                    elif args[0] == "SETEX": store[args[1]] = args[3]; conn.sendall(b"+OK\r\n")
                    elif args[0] == "DEL": store.pop(args[1], None); conn.sendall(b":1\r\n")
                    elif args[0] == "SCAN":
                        keys = [k for k in store if k.startswith(args[3].rstrip("*"))]
                        out = b"*2\r\n$1\r\n0\r\n*" + str(len(keys)).encode() + b"\r\n"
                        for k in keys: out += f"${len(k)}\r\n".encode() + k.encode() + b"\r\n"
                        conn.sendall(out)
                    else: conn.sendall(b"+OK\r\n")
                except Exception: pass
                finally: conn.close()
        th = threading.Thread(target=serve, daemon=True); th.start()
        try:
            from storage.cache import RedisClient
            rc = RedisClient("127.0.0.1", port)
            self.assertTrue(rc.ping()); rc.setex("k", 60, {"a": 1}); self.assertEqual(rc.get("k"), {"a": 1})
            rc.setex("ragos:tenant-a:abc", 60, {"x": 1}); rc.setex("ragos:tenant-b:def", 60, {"y": 1})
            self.assertEqual(rc.scan_delete("ragos:tenant-a:"), 1)
            self.assertIsNone(rc.get("ragos:tenant-a:abc")); self.assertEqual(rc.get("ragos:tenant-b:def"), {"y": 1})
        finally: stop.set(); srv.close()
    def test_s3_signing_shape(self):
        from storage.object import S3Client
        import urllib.request
        captured = {}
        orig = urllib.request.urlopen
        class FakeResp:
            status = 200
            def read(self): return b""
            def __enter__(self): return self
            def __exit__(self, *a): pass
        def fake(req, timeout=None):
            captured["auth"] = req.get_header("Authorization"); captured["url"] = req.full_url
            return FakeResp()
        urllib.request.urlopen = fake
        try:
            os.environ["RAGOS_S3_ACCESS_KEY"] = "AKID"; os.environ["RAGOS_S3_SECRET_KEY"] = "secret"
            S3Client("http://127.0.0.1:9000", "bkt").put("t/d/original.bin", b"hello")
        finally: urllib.request.urlopen = orig
        self.assertIn("AWS4-HMAC-SHA256", captured["auth"]); self.assertIn("bkt/t/d/original.bin", captured["url"])
    def test_neo4j_client_shape(self):
        from graph.neo4j import Neo4jClient
        import urllib.request, json as _json
        captured = {}
        class FakeResp:
            def read(self): return _json.dumps({"results": [{"columns": ["name", "type"], "data": [["Beta Ltd", "Organization"]]}], "errors": []}).encode()
            def __enter__(self): return self
            def __exit__(self, *a): pass
        orig = urllib.request.urlopen
        urllib.request.urlopen = lambda req, timeout=None: (captured.update({"url": req.full_url}), FakeResp())[1]
        try:
            out = Neo4jClient("http://127.0.0.1:7474", "neo4j").neighbours("Acme Corp", 1)
        finally: urllib.request.urlopen = orig
        self.assertEqual(out[0]["name"], "Beta Ltd"); self.assertIn("/db/neo4j/tx/commit", captured["url"])
if __name__ == "__main__": unittest.main()

class PgVectorAndProviders(unittest.TestCase):
    def test_pgvector_adapter_via_stub_psycopg(self):
        import sys, types
        executed = []
        class FakeCur:
            def __init__(self): self._rows = []
            def execute(self, sql, params=None): executed.append((sql, params))
            def fetchone(self): return (1,)
            def fetchall(self): return [("CHK-1", 0.9), ("CHK-2", 0.5)]
            def __enter__(self): return self
            def __exit__(self, *a): pass
        class FakeConn:
            def cursor(self): return FakeCur()
            def commit(self): pass
            def __enter__(self): return self
            def __exit__(self, *a): pass
        stub = types.ModuleType("psycopg"); stub.connect = lambda dsn: FakeConn()
        sys.modules["psycopg"] = stub
        try:
            from storage.vector import PgVectorClient, vector_store_for
            c = PgVectorClient("postgresql://u@localhost/db")
            c.ensure_collection(4)
            self.assertTrue(any("CREATE EXTENSION IF NOT EXISTS vector" in s for s, _ in executed))
            c.upsert([("CHK-1", [0.1, 0.2, 0.3, 0.4], "tenant-a", "DOC-1")])
            self.assertTrue(any("ON CONFLICT (chunk_id)" in s for s, _ in executed))
            hits = c.search([0.1, 0.2, 0.3, 0.4], "tenant-a", 5)
            self.assertEqual(hits[0][0], "CHK-1")
            self.assertTrue(any("tenant_id=%s" in s for s, _ in executed))
            cfg = validate(load_config()); cfg["storage"]["vector_store"] = "pgvector"; cfg["storage"]["pg_dsn"] = "postgresql://u@localhost/db"
            self.assertIsInstance(vector_store_for(cfg), PgVectorClient)
        finally: del sys.modules["psycopg"]
    def test_embedding_openai_key_header(self):
        import urllib.request, json as _json
        from indexing.embedding import HttpEmbedding
        captured = {}
        class FakeResp:
            def read(self): return _json.dumps({"data": [{"embedding": [0.5, 0.5]}]}).encode()
            def __enter__(self): return self
            def __exit__(self, *a): pass
        orig = urllib.request.urlopen
        urllib.request.urlopen = lambda req, timeout=None: (captured.update({"auth": req.get_header("Authorization")}), FakeResp())[1]
        try:
            os.environ["RAGOS_EMBEDDING_API_KEY"] = "sk-test"
            vecs = HttpEmbedding("http://127.0.0.1:9999", "text-embedding-3-small", kind="openai_compat").embed(["hello"])
        finally: urllib.request.urlopen = orig; os.environ.pop("RAGOS_EMBEDDING_API_KEY", None)
        self.assertEqual(captured["auth"], "Bearer sk-test"); self.assertEqual(vecs, [[0.5, 0.5]])
