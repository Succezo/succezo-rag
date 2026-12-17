"""Human + AI-agent retrieval.
AI agents: registered personas with a tool set (rag_search, graph, mcp tools by name,
query engines). Running an agent executes the agentic loop with its tools and returns
a trace — every step is logged, pausable at human-approval gates (see sessions review).
Human retrieval:
- Curated answers: a human-approved answer for a question pattern. When curated_first
  is on and a query matches a pattern (substring, case-insensitive), the curated answer
  is returned FIRST, labelled human_curated, with its stored citations — never silently
  mixed with model output.
- Chunk annotations: a human labels a chunk (e.g. outdated, gold, sensitive); annotations
  are returned alongside retrieval results for that chunk.
- Answer feedback: rating + comment on any answer, stored for evals and review.
- Review approval: approving a review item promotes its answer to curated."""
from __future__ import annotations
import json
from common.util import new_id, now_iso
AGENT_TOOLS = ["rag_search", "graph_neighbors", "subquestion", "summary", "mcp"]
def create_agent(store, ctx, name, description="", tools=None, config=None):
    ctx.check("upload"); aid = new_id("AGT")
    tools = [t for t in (tools or ["rag_search"]) if t in AGENT_TOOLS]
    store.execute("INSERT INTO agents VALUES(?,?,?,?,?,?,?)", (aid, ctx.tenant_id, name, description, json.dumps(tools), json.dumps(config or {}), now_iso()))
    return {"agent_id": aid, "name": name, "tools": tools}
def list_agents(store, ctx): return [dict(r) for r in store.query("SELECT * FROM agents WHERE tenant_id=?", (ctx.tenant_id,))]
def run_agent(store, cfg, embedder, ctx, agent, question):
    """Every declared tool is actually executed (fix: previously graph_neighbors
    returned a pointer string and subquestion/summary/mcp never ran at all).
    MCP output is labelled mcp:<client>:<tool> and treated as untrusted data,
    never auto-cited as a document; a failing external server is recorded as
    an error, never as success."""
    from retrieval.advanced import agentic_answer
    from retrieval.engine import retrieve
    from graph.query import graph_search
    from llamaindex.indexes import run_query_engine
    tools = json.loads(agent["tools_json"] or "[]")
    out = agentic_answer(store, cfg, embedder, ctx, question)
    tool_results = {}
    if "rag_search" in tools:
        ret = retrieve(store, cfg, embedder, ctx, question, use_graph=False)
        tool_results["rag_search"] = {"n_results": len(ret["results"]),
                                      "results": ret["results"][:3]}
    if "graph_neighbors" in tools:
        # graph_search finds every entity named in the question and returns
        # its real neighbours + fact paths with chunk sources.
        tool_results["graph_neighbors"] = graph_search(store, ctx, question, cfg)
    if "subquestion" in tools:
        tool_results["subquestion"] = run_query_engine(store, cfg, embedder, ctx, "subquestion", question)
    if "summary" in tools:
        tool_results["summary"] = run_query_engine(store, cfg, embedder, ctx, "summary", question)
    if "mcp" in tools:
        aconf = json.loads(agent.get("config_json") or "{}") if isinstance(agent, dict) else {}
        client_id = aconf.get("mcp_client_id"); tool_name = aconf.get("mcp_tool")
        if not client_id or not tool_name:
            tool_results["mcp"] = {"skipped": "no mcp_client_id/mcp_tool in agent config; set both to call an external MCP tool"}
        else:
            row = store.query_one("SELECT * FROM mcp_clients WHERE id=? AND tenant_id=?", (client_id, ctx.tenant_id))
            if not row:
                tool_results["mcp"] = {"error": f"mcp client not found: {client_id}"}
            else:
                try:
                    from mcp.client import MCPClient
                    import json as _json
                    cmd = _json.loads(row["command_json"] or "[]")
                    client = MCPClient(transport=row["transport"], command=cmd[0] if cmd else None,
                                       args=cmd[1:] if len(cmd) > 1 else [], url=row["url"])
                    if row["transport"] == "stdio": client.connect_stdio()
                    try:
                        res = client.call_tool(tool_name, aconf.get("mcp_arguments") or {"question": question})
                    finally:
                        client.close()
                    tool_results["mcp"] = {"source": f"mcp:{row['name']}:{tool_name}", "untrusted": True, "result": res}
                except Exception as e:
                    tool_results["mcp"] = {"error": str(e)[:300]}
    out["agent"] = agent["name"]; out["tools_used"] = tools; out["tool_results"] = tool_results
    if cfg.get("agents", {}).get("human_approval_required"):
        # Audit 3, P1-20: the answer used to be returned immediately with
        # approval as a mere label. A gated answer is NOT delivered: the
        # response carries only the review reference; the approver reads
        # the answer from the review and releases it via approval (which
        # creates the curated answer).
        _rev = new_id("REV")
        store.execute("INSERT INTO reviews VALUES(?,?,?,?,?,?,?,?)", (_rev, ctx.tenant_id, question, json.dumps(out.get("answer", {})), "agent answer awaiting human approval", "pending", now_iso(), None))
        out.pop("answer", None); out.pop("citations", None)
        out["approval"] = "pending_human_review"; out["review_id"] = _rev
    return out
def curated_lookup(store, ctx, question):
    q = question.lower()
    for r in store.query("SELECT * FROM curated_answers WHERE tenant_id=?", (ctx.tenant_id,)):
        if r["pattern"].lower() in q or q in r["pattern"].lower():
            return {"answer": r["answer"], "citations": json.loads(r["citations_json"] or "[]"), "human_curated": True, "approved_by": r["approved_by"]}
    return None
def approve_review_as_curated(store, ctx, review_id):
    row = store.query_one("SELECT * FROM reviews WHERE id=? AND tenant_id=?", (review_id, ctx.tenant_id))
    if not row: return None
    ans = json.loads(row["answer_json"] or "{}")
    cid = new_id("CUR")
    # Audit 3, P2-20: the pending check used to run OUTSIDE the
    # transaction, so two simultaneous approves both passed it and both
    # inserted curated answers. The transition itself is now atomic: the
    # UPDATE claims the review only when it is still pending (rowcount
    # 1); the loser gets 409 and inserts nothing.
    with store.transaction():
        cur = store.execute("UPDATE reviews SET status='approved' WHERE id=? AND tenant_id=? AND status='pending'", (review_id, ctx.tenant_id))
        if cur.rowcount != 1:
            from common.errors import RagosError
            raise RagosError("invalid_state", "review is not pending", 409)
        store.execute("INSERT INTO curated_answers VALUES(?,?,?,?,?,?,?)", (cid, ctx.tenant_id, row["question"], ans.get("answer", ""), json.dumps(ans.get("citations", [])), ctx.user_id, now_iso()))
        # Audit 3, P2-22: a workflow run gated on this review is released
        # now — its stored result gains the approved answer and status done.
        _run_id = row["workflow_run_id"] if "workflow_run_id" in row.keys() else None
        if _run_id:
            _run = store.query_one("SELECT result_json FROM workflow_runs WHERE id=? AND tenant_id=?", (_run_id, ctx.tenant_id))
            if _run:
                try: _rj = json.loads(_run["result_json"] or "{}")
                except Exception: _rj = {}
                _rj["answer"] = ans; _rj["status"] = "done"
                store.execute("UPDATE workflow_runs SET status='done', result_json=? WHERE id=?", (json.dumps(_rj), _run_id))
    return {"curated_id": cid, "question": row["question"]}

def reject_review(store, ctx, review_id, reason=""):
    """Audit 3, P2-23: reviews had no reject path — a bad review could only
    be approved or left pending forever. pending -> rejected, else 409."""
    with store.transaction():
        cur = store.execute("UPDATE reviews SET status='rejected' WHERE id=? AND tenant_id=? AND status='pending'", (review_id, ctx.tenant_id))
        if cur.rowcount != 1:
            row = store.query_one("SELECT id FROM reviews WHERE id=? AND tenant_id=?", (review_id, ctx.tenant_id))
            if not row: return None
            from common.errors import RagosError
            raise RagosError("invalid_state", "review is not pending", 409)
    return {"review_id": review_id, "status": "rejected", "reason": reason}
def annotations_for(store, tenant_id, chunk_ids):
    out={}
    for r in store.query("SELECT * FROM chunk_annotations WHERE tenant_id=?", (tenant_id,)):
        if r["chunk_id"] in chunk_ids: out[r["chunk_id"]] = {"label": r["label"], "note": r["note"]}
    return out
