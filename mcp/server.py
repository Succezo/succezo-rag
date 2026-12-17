"""MCP OUT: a JSON-RPC 2.0 MCP server over HTTP (/mcp) and stdio (scripts/mcp_server.py).
Protocol: initialize, ping, tools/list, tools/call, resources/list, prompts/list.
Tools are thin wrappers over the existing, ACL-enforced pipeline — MCP does not bypass
tenant isolation, and tool results are labelled with their source (never cited as if
they were a document). The stdio server is local-only: do not expose it on a network."""
from __future__ import annotations
import json

TOOLS = [
 {"name": "rag_query", "description": "Answer a question with hybrid retrieval + graph + citations from authorized sources.",
  "inputSchema": {"type": "object", "properties": {"question": {"type": "string"}, "profile": {"type": "string"}, "top_k": {"type": "integer"}}, "required": ["question"]}},
 {"name": "rag_search", "description": "Retrieve passages (no generation) for a question.",
  "inputSchema": {"type": "object", "properties": {"question": {"type": "string"}, "top_k": {"type": "integer"}}, "required": ["question"]}},
 {"name": "rag_ingest", "description": "Ingest a text document into the caller's tenant.",
  "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}, "format": {"type": "string"}, "content_text": {"type": "string"}, "kb_id": {"type": "string"}}, "required": ["title", "content_text"]}},
 {"name": "graph_neighbors", "description": "Graph neighbours + provenance for an entity.",
  "inputSchema": {"type": "object", "properties": {"entity": {"type": "string"}, "hops": {"type": "integer"}}, "required": ["entity"]}},
 {"name": "list_documents", "description": "List documents visible to the caller.",
  "inputSchema": {"type": "object", "properties": {}}},
 {"name": "list_models", "description": "List discovered models and verified capabilities (unknown = null).",
  "inputSchema": {"type": "object", "properties": {}}},
 {"name": "evaluate", "description": "Run the golden-question eval suite and return recall/MRR/nDCG.",
  "inputSchema": {"type": "object", "properties": {}}},
 {"name": "list_connectors", "description": "List the caller's tenant's source connectors with secret-set flags (admin-only; secret values are never shown).",
  "inputSchema": {"type": "object", "properties": {}}},
 {"name": "connector_status", "description": "One connector's config, secret-set flag and tracked-item count (admin-only).",
  "inputSchema": {"type": "object", "properties": {"connector_id": {"type": "string"}}, "required": ["connector_id"]}},
 {"name": "sync_connector", "description": "Start a connector sync job (admin-only); returns the job id. The job runs under the caller's role, like every other job.",
  "inputSchema": {"type": "object", "properties": {"connector_id": {"type": "string"}}, "required": ["connector_id"]}},
]

class MCPHandler:
    def __init__(self, store, cfg, embedder, ctx, artifacts_dir):
        self.store=store; self.cfg=cfg; self.embedder=embedder; self.ctx=ctx; self.artifacts=artifacts_dir
    def handle(self, msg):
        mid=msg.get("id"); method=msg.get("method"); params=msg.get("params") or {}
        try:
            if method=="initialize":
                result={"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "enterprise-rag-os", "version": "2.1"}}
            elif method=="ping": result={}
            elif method=="tools/list": result={"tools": TOOLS}
            elif method=="resources/list": result={"resources": [{"uri": "rag://documents", "name": "documents", "mimeType": "application/json"}]}
            elif method=="prompts/list": result={"prompts": [{"name": "grounded_answer", "description": "Answer only from retrieved, cited evidence"}]}
            elif method=="tools/call": result=self._call_tool(params.get("name"), params.get("arguments") or {})
            elif method in ("notifications/initialized", "notifications/cancelled"): return None
            else: raise ValueError(f"unknown method: {method}")
        except Exception as e:
            # Audit pass 3, P3: MCP errors previously echoed internal
            # details (paths, SQL) to the caller. Generic message here;
            # details go to stderr for the operator.
            import sys as _sys; _sys.stderr.write(f"mcp error method={method}: {type(e).__name__}: {e}\n")
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": "internal error"}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    def _text(self, obj): return {"content": [{"type": "text", "text": json.dumps(obj)[:8000]}], "isError": False}
    def _call_tool(self, name, args):
        from retrieval.engine import retrieve
        from orchestration.pipeline import run_query
        from graph.query import neighbors
        from ingestion.pipeline import ingest
        from model_registry.registry import list_models
        from observability.metrics import run_evals
        from security.auth import AuthService
        import os
        if name=="rag_query":
            out=run_query(self.store, self.cfg, self.embedder, self.ctx, args["question"], profile=args.get("profile","general"))
            return self._text({"answer": out["answer"]["answer"], "citations": out["answer"]["citations"]})
        if name=="rag_search":
            ret=retrieve(self.store, self.cfg, self.embedder, self.ctx, args["question"], top_k=args.get("top_k"))
            return self._text(ret)
        if name=="rag_ingest":
            res=ingest(self.store, self.cfg, self.embedder, self.artifacts, self.ctx, args["title"], args.get("format","txt"), args["content_text"].encode())
            if args.get("kb_id") and not res.get("reused"):
                # Tenant-checked: the REST ingest path validates kb_id;
                # the old MCP path attached any KB id without checking.
                # No-steal (audit 3, P2-5): a reused document keeps its
                # original KB; only a freshly ingested doc is linked.
                if not self.store.query_one("SELECT id FROM kbs WHERE id=? AND tenant_id=?", (args["kb_id"], self.ctx.tenant_id)): raise ValueError("kb not found")
                self.store.execute("UPDATE documents SET kb_id=? WHERE id=?", (args["kb_id"], res["doc_id"]))
            return self._text(res)
        if name=="graph_neighbors":
            return self._text(neighbors(self.store, self.ctx, args["entity"], args.get("hops",2)))
        if name=="list_documents":
            # Audit pass 3, P2-10: the old query filtered by tenant only,
            # leaking titles of ACL-restricted documents to same-tenant
            # viewers. Apply doc_visible like the REST list does.
            from security.auth import AuthService as _AS
            _rows=[dict(r) for r in self.store.query("SELECT * FROM documents WHERE tenant_id=?", (self.ctx.tenant_id,))]
            _auth = _AS(self.store)
            rows=[{"id": r["id"], "title": r["title"], "format": r["format"]} for r in _rows if _auth.doc_visible(self.ctx, r)]
            return self._text({"documents": rows})
        if name=="list_models": return self._text({"models": list_models(self.store)})
        if name in ("list_connectors", "connector_status", "sync_connector"):
            # v1.21: connector management over MCP is admin-only, the
            # same rule as the REST connector routes. Errors surface
            # as the generic MCP envelope by design (audit 3).
            if not self.ctx.is_admin(): raise ValueError("admin-only")
            from connectors.sync import secret_status as _ss
            if name=="list_connectors":
                out=[]
                for r in [dict(x) for x in self.store.query("SELECT * FROM connectors WHERE tenant_id=? ORDER BY created_at DESC", (self.ctx.tenant_id,))]:
                    cfgd=json.loads(r["config_json"] or "{}")
                    out.append({"id": r["id"], "kind": r["kind"], "name": r["name"], "enabled": bool(r["enabled"]),
                                "interval_seconds": r["interval_seconds"], "last_sync_at": r["last_sync_at"],
                                "items_tracked": len(json.loads(r["last_state_json"] or "{}")), **_ss(r["kind"], cfgd)})
                return self._text({"connectors": out})
            row=self.store.query_one("SELECT * FROM connectors WHERE id=? AND tenant_id=?", (args["connector_id"], self.ctx.tenant_id))
            if not row: raise ValueError("connector not found")
            if name=="connector_status":
                cfgd=json.loads(row["config_json"] or "{}")
                return self._text({"id": row["id"], "kind": row["kind"], "name": row["name"], "enabled": bool(row["enabled"]),
                                   "interval_seconds": row["interval_seconds"], "last_sync_at": row["last_sync_at"],
                                   "items_tracked": len(json.loads(row["last_state_json"] or "{}")),
                                   "config": cfgd, **_ss(row["kind"], cfgd)})
            if not row["enabled"]: raise ValueError("connector is disabled")
            # v1.22: the shared enqueue path (dedup against a pending/
            # running sync), same as the REST sync route.
            from connectors.sync import enqueue_connector_sync as _ecs
            jid, _created=_ecs(self.store, self.ctx.tenant_id, args["connector_id"], self.ctx.user_id)
            if _created:
                from jobs.worker import try_claim as _claim, run_job as _runj
                import threading as _th
                _root=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                def _do(jid=jid):
                    if _claim(self.store, jid): _runj(self.store, self.cfg, self.embedder, self.artifacts, _root, jid)
                _th.Thread(target=_do, daemon=True).start()
            self.store.audit(self.ctx.tenant_id, self.ctx.user_id, "connector_sync", args["connector_id"], f"job {jid} via MCP")
            return self._text({"job_id": jid, "connector_id": args["connector_id"], "status": "pending"})
        if name=="evaluate":
            # Audit pass 3, P2-10: /evals/run requires admin_read; the MCP
            # tool previously let any authenticated caller run evals.
            self.ctx.check("admin_read")
            golden=json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "evals", "golden.json"))) if os.path.exists(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "evals", "golden.json")) else []
            return self._text(run_evals(self.store, self.cfg, self.embedder, self.ctx, golden))
        raise ValueError(f"unknown tool: {name}")
