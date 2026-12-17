"""Unified tests: KBs, assistants, indexes/query engines, MCP out + MCP in (fake server)."""
import os, sys, unittest, tempfile, json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common.config import load_config, validate
from storage.store import Store
from security.auth import AuthService
from indexing.embedding import DeterministicEmbedding
from ingestion.pipeline import ingest
from knowledge_bases.kb import create_kb, list_kbs, export_kb, create_assistant
from llamaindex.indexes import create_index, query_index, run_query_engine, synthesize
from mcp.server import MCPHandler, TOOLS
from mcp.client import MCPClient
CFG = validate(load_config())
DOC = "Acme Corp reported revenue of 42 million dollars in 2024. Priya Sharma announced the Nova product launch."

class U(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); self.store = Store(os.path.join(self.tmp, "t.db"))
        self.auth = AuthService(self.store); self.auth.register("alice", "pw123456", "tenant-a", "admin")
        _, self.ctx = self.auth.login("alice", "pw123456"); self.emb = DeterministicEmbedding()
        self.kb = create_kb(self.store, self.ctx, "Finance", "financial reports", {"retrieval": {"top_k": 5}})
        self.d = ingest(self.store, CFG, self.emb, os.path.join(self.tmp, "art"), self.ctx, "Report", "txt", DOC.encode())
        self.store.execute("UPDATE documents SET kb_id=? WHERE id=?", (self.kb["kb_id"], self.d["doc_id"]))
    def test_kb_scope_and_export(self):
        kbs = list_kbs(self.store, self.ctx); self.assertEqual(kbs[0]["doc_count"], 1)
        ex = export_kb(self.store, self.ctx, self.kb["kb_id"]); self.assertIn("42 million", ex["documents"][0]["text"])
        # KB-scoped retrieval finds it; a different KB finds nothing
        from retrieval.engine import retrieve
        self.assertTrue(retrieve(self.store, CFG, self.emb, self.ctx, "Acme revenue", filters={"kb_id": self.kb["kb_id"]})["results"])
        self.assertEqual(retrieve(self.store, CFG, self.emb, self.ctx, "Acme revenue", filters={"kb_id": "KB-NONE"})["results"], [])
    def test_indexes_and_engines(self):
        idx = create_index(self.store, self.ctx, "kw", "keyword", self.kb["kb_id"])
        out = query_index(self.store, CFG, self.emb, self.ctx, idx, "Acme revenue"); self.assertTrue(out["results"])
        sub = run_query_engine(self.store, CFG, self.emb, self.ctx, "subquestion", "Acme revenue and Nova launch")
        self.assertIn("subanswers", sub["answer"]); self.assertTrue(sub["answer"]["citations"])
        summ = run_query_engine(self.store, CFG, self.emb, self.ctx, "summary", "Acme revenue")
        self.assertTrue(summ["summary"])
        self.assertIn("42", synthesize("q", [{"text": "Acme revenue 42", "doc_id": "x"}], "compact"))
    def test_mcp_out(self):
        h = MCPHandler(self.store, CFG, self.emb, self.ctx, os.path.join(self.tmp, "art"))
        init = h.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}); self.assertEqual(init["result"]["serverInfo"]["name"], "enterprise-rag-os")
        tools = h.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        self.assertTrue(any(t["name"] == "rag_query" for t in tools["result"]["tools"]))
        call = h.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "rag_search", "arguments": {"question": "Acme revenue"}}})
        self.assertIn("42", call["result"]["content"][0]["text"])
        bad = h.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "nope", "arguments": {}}})
        self.assertIn("error", bad)
    def test_mcp_in_fake_stdio(self):
        fake = ("import sys,json\n"
                "for line in sys.stdin:\n"
                " d=json.loads(line); m=d.get('method'); i=d.get('id')\n"
                " r={'tools':[{'name':'echo_tool'}]} if m=='tools/list' else {'content':[{'type':'text','text':'hello-external'}]} if m=='tools/call' else {'protocolVersion':'2024-11-05'}\n"
                " print(json.dumps({'jsonrpc':'2.0','id':i,'result':r}),flush=True)\n")
        client = MCPClient(transport="stdio", command=sys.executable, args=["-c", fake])
        try:
            client.connect_stdio(); tools = client.list_tools(); self.assertEqual(tools["tools"][0]["name"], "echo_tool")
            res = client.call_tool("echo_tool", {"x": 1}); self.assertIn("hello-external", json.dumps(res))
        finally: client.close()
if __name__ == "__main__": unittest.main()
