"""Configurable workflows: a pipeline is an ordered list of named stages from a
fixed, safe stage registry. No arbitrary code execution, no shell, no SQL from config.
Stages are executed in order by run_pipeline; every stage's output is recorded
in the run record, so a pipeline's intermediate steps are inspectable (Haystack-style
pipeline inspection, in our own registry)."""
from __future__ import annotations
import json
from common.util import new_id, now_iso
STAGES=["rewrite","retrieve","graph","rerank","generate","review"]
def validate_pipeline(spec):
    stages=spec.get("stages",[])
    if not stages: raise ValueError("pipeline needs stages")
    for s in stages:
        if s not in STAGES: raise ValueError(f"unknown stage: {s}")
    return spec
def describe(spec):
    return " -> ".join(spec["stages"])
def run_pipeline(store, cfg, embedder, ctx, workflow, question, filters=None):
    """Execute a stored custom workflow. workflow is a dict row (or dict with
    stages_json / stages). Returns the stage trace, retrieved results, graph
    hits, generated answer (if a generate stage ran), and the run status.
    If the workflow requires approval, the answer is recorded as a pending
    review (same pattern as agent human approval) and the run is marked
    pending_approval instead of final."""
    from retrieval.engine import retrieve, rewrite_query, authorized_chunks
    from graph.query import graph_search, filter_graph_hits as _fgh
    from ranking.fusion import rerank
    from generation.grounded import build_citations, deterministic_answer
    stages = workflow.get("stages") or json.loads(workflow.get("stages_json") or "[]")
    validate_pipeline({"stages": stages})
    filters = filters or {}
    run_id = new_id("WRUN")
    try:
        return _run_pipeline_inner(store, cfg, embedder, ctx, workflow, question, stages, filters, run_id)
    except Exception as _e:
        # Audit 3, P2-22: a stage failure used to leave NO run row at all,
        # so the failure was invisible in GET /workflows/<id>/runs. Record
        # the failed run, then return the failure (the route maps it to
        # a 500 body carrying run_id, not a silent 200).
        _fail = {"run_id": run_id, "workflow_id": workflow.get("id") or workflow.get("workflow_id"),
                 "workflow_name": workflow.get("name"), "question": question, "status": "failed",
                 "error": str(_e)[:300]}
        try:
            store.execute("INSERT INTO workflow_runs VALUES(?,?,?,?,?,?,?)",
                          (run_id, ctx.tenant_id, _fail["workflow_id"], question, "failed", json.dumps(_fail), now_iso()))
        except Exception: pass
        return _fail

def _run_pipeline_inner(store, cfg, embedder, ctx, workflow, question, stages, filters, run_id):
    from retrieval.engine import retrieve, rewrite_query, authorized_chunks
    from graph.query import graph_search, filter_graph_hits as _fgh
    from ranking.fusion import rerank
    from generation.grounded import build_citations, deterministic_answer
    current = question; results = []; graph_hits = []; answer = None; trace = []
    for stage in stages:
        if stage == "rewrite":
            current = rewrite_query(current, cfg)
            trace.append({"stage": "rewrite", "rewritten": current})
        elif stage == "retrieve":
            ret = retrieve(store, cfg, embedder, ctx, current, filters=filters)
            results = ret["results"]
            trace.append({"stage": "retrieve", "n_results": len(results), "strategy": ret["strategy"]})
        elif stage == "graph":
            _chunks, _docs = authorized_chunks(store, ctx)
            _vis = {c["id"] for c in _chunks}
            graph_hits = _fgh(graph_search(store, ctx, current, cfg, visible_chunk_ids=_vis), _vis)
            trace.append({"stage": "graph", "n_entities": len(graph_hits)})
        elif stage == "rerank":
            if results:
                chunks, doc_map = authorized_chunks(store, ctx)
                by_id = {c["id"]: c for c in chunks}
                cands = [{"chunk": by_id[r["chunk_id"]], "score": r["score"]} for r in results if r["chunk_id"] in by_id]
                rr = rerank(current, cands, doc_map, base_w=cfg["retrieval"].get("rerank_base_weight", 0.6),
                           cov_w=cfg["retrieval"].get("rerank_coverage_weight", 0.35),
                           fresh_w=cfg["retrieval"].get("rerank_freshness_weight", 0.05))
                results = [{"chunk_id": c["chunk"]["id"], "doc_id": c["chunk"]["doc_id"],
                            "doc_title": doc_map.get(c["chunk"]["doc_id"], {}).get("title"),
                            "section": c["chunk"]["section"], "page": c["chunk"]["page"],
                            "text": c["chunk"]["text_content"], "score": round(c["rerank_score"], 4),
                            "coverage": round(c.get("coverage", 0), 3)} for c in rr]
            trace.append({"stage": "rerank", "n_results": len(results)})
        elif stage == "generate":
            if results:
                cites = build_citations(results[:cfg["generation"]["max_citations"]])
                answer = deterministic_answer(current, results[:cfg["generation"]["max_citations"]], cites, cfg)
            trace.append({"stage": "generate", "answered": answer is not None})
        elif stage == "review":
            # Review stage pauses for a human: record the current answer (or
            # the retrieved evidence) as a pending review and stop the pipeline.
            rev = new_id("REV")
            store.execute("INSERT INTO reviews VALUES(?,?,?,?,?,?,?,?)",
                          (rev, ctx.tenant_id, question, json.dumps(answer or {"results": results}),
                           "workflow review stage", "pending", now_iso(), run_id))
            trace.append({"stage": "review", "review_id": rev, "status": "pending"})
            status = "pending_review"
            break
    else:
        status = "done"
    review_id = None
    if workflow.get("approval_required") and answer is not None:
        rev = new_id("REV")
        store.execute("INSERT INTO reviews VALUES(?,?,?,?,?,?,?,?)",
                      (rev, ctx.tenant_id, question, json.dumps(answer),
                       "workflow approval required", "pending", now_iso(), run_id))
        status = "pending_approval"; review_id = rev
        trace.append({"stage": "approval_gate", "review_id": rev, "status": "pending"})
    # Audit 3, P1-20: a gated run must not deliver its answer/results/graph
    # in the response OR in the stored run record — approval is a gate, not
    # a label. The approver reads the answer from the review; approval
    # releases it into the run record (see approve_review_as_curated).
    _gated = status in ("pending_review", "pending_approval")
    result = {"run_id": run_id, "workflow_id": workflow.get("id") or workflow.get("workflow_id"),
              "workflow_name": workflow.get("name"), "question": question, "rewritten": current,
              "stages": stages, "trace": trace, "results": [] if _gated else results,
              "graph": [] if _gated else graph_hits,
              "answer": None if _gated else answer, "status": status}
    if review_id: result["review_id"] = review_id
    try:
        store.execute("INSERT INTO workflow_runs VALUES(?,?,?,?,?,?,?)",
                      (run_id, ctx.tenant_id, result["workflow_id"], question, status, json.dumps(result), now_iso()))
    except Exception:
        pass  # run record is bookkeeping; a missing table must not fail the run
    return result
