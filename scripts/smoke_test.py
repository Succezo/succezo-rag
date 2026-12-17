"""Live smoke test: starts the server on a test port, exercises the full loop, prints
only observed values. Usage: python3 scripts/smoke_test.py [port]"""
import subprocess, sys, os, time, json, urllib.request, urllib.error, tempfile, socket
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = sys.argv[1] if len(sys.argv) > 1 else None
DATA = None
def call(method, path, body=None, token=None):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=15) as r: return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")
def run_smoke():
    env = dict(os.environ, RAGOS_PORT=PORT, RAGOS_DATA=DATA)
    proc = subprocess.Popen([sys.executable, "-m", "api.server"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        for _ in range(50):
            try:
                s, _ = call("GET", "/api/v1/health"); break
            except Exception: time.sleep(0.3)
        print("health", call("GET", "/api/v1/health"))
        print("register status", call("POST", "/api/v1/auth/register", {"username": "admin", "password": "pw123456", "role": "admin"})[0])
        s, login = call("POST", "/api/v1/auth/login", {"username": "admin", "password": "pw123456"}); tok = login["token"]; print("login", s, login.get("role"))
        doc = "Acme Corp reported revenue of 42 million dollars in 2024. Priya Sharma announced the Nova product launch. Acme Corp acquired Beta Ltd."
        print("ingest", call("POST", "/api/v1/documents", {"title": "Report", "format": "txt", "content_text": doc}, tok))
        print("ingest-again (idempotent)", call("POST", "/api/v1/documents", {"title": "Report", "format": "txt", "content_text": doc}, tok))
        s, q = call("POST", "/api/v1/query", {"question": "What is Acme Corp revenue?"}, tok)
        print("query status", s, "| citations", len(q["answer"]["citations"]), "| answer snippet:", q["answer"]["answer"][:200])
        # Audit 4, P2-6: the smoke test printed these and exited 0
        # regardless — a grounded-answer or tenant-isolation regression
        # would have passed the gate. Assert them now.
        assert s == 200 and q["retrieval"]["results"], "smoke: main query returned no evidence"
        assert q["answer"]["citations"], "smoke: main query returned no citations"
        print("graph", call("GET", "/api/v1/graph/neighbors?entity=Acme%20Corp", token=tok))
        print("discover (no runners expected healthy)", call("POST", "/api/v1/providers/discover", {"providers": [{"name": "ollama-local", "kind": "ollama", "base_url": "http://127.0.0.1:11434", "is_local": True}]}, tok))
        print("routing", call("POST", "/api/v1/routing/resolve", {"role": "answer", "mode": "local-first"}, tok))
        print("presets", call("GET", "/api/v1/admin/presets", token=tok))
        s, q2 = call("POST", "/api/v1/query", {"question": "What is Acme Corp revenue?", "strategy": "lexical", "style": "bulleted", "top_k": 1}, tok)
        print("per-request lexical+bulleted", s, "strategy:", q2["retrieval"]["strategy"], "results:", len(q2["retrieval"]["results"]))
        chunk_id = q["retrieval"]["results"][0]["chunk_id"] if q["retrieval"]["results"] else ""
        print("feedback", call("POST", "/api/v1/feedback", {"chunk_id": chunk_id, "relevant": True}, tok))
        print("workflow", call("POST", "/api/v1/workflows", {"name": "fast", "stages": ["retrieve", "generate"]}, tok))
        print("apply-preset speed", call("POST", "/api/v1/admin/apply-preset", {"preset": "speed", "scope": "tenant"}, tok))
        # NOTE: speed preset sets lexical+graph off for the tenant; reset to hybrid for unified checks by saving a tenant config patch
        call("POST", "/api/v1/admin/config", {"scope": "tenant", "config": {"retrieval": {"strategy": "hybrid", "graph_enabled": True, "rerank": True}}}, tok)
        s, kb = call("POST", "/api/v1/kbs", {"name": "Finance", "description": "financial reports"}, tok); kbid = kb["kb_id"]; print("kb", s, kbid)
        print("doc-in-kb", call("POST", "/api/v1/documents", {"title": "KBDoc", "format": "txt", "content_text": "Acme Corp revenue was 99 million.", "kb_id": kbid}, tok))
        print("kb-query", call("POST", "/api/v1/query", {"question": "Acme Corp revenue?", "kb_id": kbid}, tok)[0])
        s, ast = call("POST", "/api/v1/assistants", {"name": "FinanceBot", "kb_ids": [kbid]}, tok); print("assistant", s, ast.get("assistant_id"))
        print("assistant-chat", call("POST", f"/api/v1/assistants/{ast['assistant_id']}/chat", {"question": "Acme Corp revenue?"}, tok)[0])
        s, idx = call("POST", "/api/v1/indexes", {"name": "kw", "index_type": "keyword", "kb_id": kbid}, tok); print("index", s, idx.get("index_id"))
        print("index-query", call("POST", f"/api/v1/indexes/{idx['index_id']}/query", {"question": "Acme revenue"}, tok)[0])
        print("engine-subquestion", call("POST", "/api/v1/query-engines", {"engine": "subquestion", "question": "Acme revenue and Nova launch"}, tok)[0])
        print("mcp-tools-list", call("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, tok)[0])
        print("mcp-rag-search", call("POST", "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "rag_search", "arguments": {"question": "Acme revenue"}}}, tok)[0])
        print("kb-export", call("GET", f"/api/v1/kbs/{kbid}/export", token=tok)[0])
        print("transform-preview", call("POST", "/api/v1/transform/preview", {"text": "Hello world.\n\nHello world.\n\nAcme revenue 42."}, tok))
        print("agentic", call("POST", "/api/v1/query", {"question": "Compare Acme revenue and Nova launch and explain why they differ in detail?", "engine": "agentic"}, tok)[0])
        print("corrective", call("POST", "/api/v1/query", {"question": "Acme revenue?", "engine": "corrective"}, tok)[0])
        print("adaptive", call("POST", "/api/v1/query", {"question": "Acme revenue?", "engine": "adaptive"}, tok)[0])
        print("agent-create", call("POST", "/api/v1/agents", {"name": "Researcher", "tools": ["rag_search"]}, tok))
        print("structured", call("POST", "/api/v1/ingest/structured", {"title": "Rows", "rows": [{"product": "Nova", "price": 199}]}, tok))
        # zip ingestion is covered in unit tests (test_advanced) with a real in-memory zip
        print("storage", call("GET", "/api/v1/storage", token=tok))
        print("evals", call("POST", "/api/v1/evals/run", {}, tok))
        print("cross-tenant check: register tenant-b user, query should return 0 results")
        call("POST", "/api/v1/auth/register", {"username": "bob", "password": "pw123456", "tenant_id": "tenant-b", "role": "contributor"})
        _, lb = call("POST", "/api/v1/auth/login", {"username": "bob", "password": "pw123456"})
        s, qb = call("POST", "/api/v1/query", {"question": "What is Acme Corp revenue?"}, lb["token"])
        print("tenant-b results:", len(qb["retrieval"]["results"]), "(expected 0)")
        assert len(qb["retrieval"]["results"]) == 0, "smoke: CROSS-TENANT LEAK in query results"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def main():
    global PORT, DATA
    # Use a fresh directory and an available loopback port for every run.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", int(PORT) if PORT else 0))
        PORT = str(sock.getsockname()[1])
    with tempfile.TemporaryDirectory(prefix="succezo-rag-smoke-") as temp_dir:
        DATA = temp_dir
        run_smoke()


if __name__ == "__main__": main()
