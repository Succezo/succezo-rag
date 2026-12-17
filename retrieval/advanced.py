"""Industry-advanced retrieval patterns (2024-2026 consensus), implemented here:
- Adaptive RAG: classify query complexity (simple / moderate / complex) from structure,
  then choose the cheapest sufficient pipeline. ~60-70% of production queries are simple.
- Multi-query: generate deterministic query variants (original, synonym-expanded,
  entity-focused, HyDE-style) and fuse results — closes vocabulary mismatch.
- Corrective RAG (CRAG): grade retrieved evidence (coverage + score); if below threshold,
  retry with a different strategy / larger top-k / graph, and only then admit insufficiency.
- Agentic RAG (ReAct-style, bounded): plan -> retrieve -> critique -> rewrite -> retrieve
  again, up to max_iterations, with a full trace. No unbounded loops, no tool execution
  beyond the retrieval/graph/MCP tools already in this system.
- Parent-document retrieval: retrieve small chunks, then return the parent section
  (all chunks of that doc+section concatenated) as the cited evidence unit.
- Cross-encoder-style reranker: deterministic version is the existing evidence rerank;
  llm version asks a routed LLM to order candidate ids (fallback to deterministic on any failure)."""
from __future__ import annotations
import re
from common.util import tokenize
from retrieval.engine import retrieve, decompose_query, rewrite_query
from generation.grounded import build_citations, deterministic_answer

def classify_query(question):
    q = question.lower(); toks = tokenize(question)
    if any(w in q for w in ("compare", "difference between", "versus", "vs", "and", "how does", "why", "what caused")) or len(toks) > 12 or "?" in question and question.count(" and ") >= 1:
        return "complex"
    if len(toks) > 6 or any(w in q for w in ("which", "how", "what", "when", "where")):
        return "moderate"
    return "simple"
def multi_query_variants(question, cfg):
    variants = [question, rewrite_query(question, cfg)]
    # entity-focused: keep only capitalised / long tokens
    ent = " ".join(w for w in re.findall(r"[A-Z][a-z]+", question))
    if ent and ent not in variants: variants.append(ent)
    # HyDE-style hypothetical phrasing (labelled, never cited)
    if question.strip(): variants.append(question + " summary overview details")
    return variants[:4]
def fuse_variant_results(variant_results, top_k):
    scores={}
    for ret in variant_results:
        for i, r in enumerate(ret["results"]):
            scores[r["chunk_id"]] = scores.get(r["chunk_id"], 0) + 1.0/(60+i+1)
            scores.setdefault(r["chunk_id"]+"_obj", r)
    ordered = sorted([k for k in scores if not k.endswith("_obj")], key=lambda k: -scores[k])
    return [scores[k+"_obj"] for k in ordered[:top_k]]
def parent_expand(store, ctx, results):
    """Group chunk results by (doc, section); return parent passages as evidence."""
    groups={}
    for r in results: groups.setdefault((r["doc_id"], r.get("section") or ""), []).append(r)
    out=[]
    for (doc_id, section), rs in groups.items():
        chunks = store.query("SELECT text_content FROM chunks WHERE doc_id=? AND section=? ORDER BY idx", (doc_id, section)) if section else store.query("SELECT text_content FROM chunks WHERE doc_id=? ORDER BY idx", (doc_id,))
        text = "\n".join(c["text_content"] for c in chunks)
        out.append({**rs[0], "text": text[:3000], "parent": True, "parent_chunk_count": len(chunks)})
    return out
def grade_evidence(results, question):
    qt = set(tokenize(question))
    if not results: return 0.0
    cov = sum(1 for r in results if qt & set(tokenize(r["text"]))) / max(len(results), 1)
    return round(cov, 3)
def corrective_retrieve(store, cfg, embedder, ctx, question, **kw):
    """CRAG: try, grade, correct. Returns attempts trace so the correction is auditable."""
    attempts=[]; ret = retrieve(store, cfg, embedder, ctx, question, **kw); attempts.append({"strategy": cfg["retrieval"]["strategy"], "grade": grade_evidence(ret["results"], question)})
    thr = cfg.get("advanced", {}).get("corrective_threshold", 0.3)
    if attempts[0]["grade"] < thr:
        import copy
        cfg2 = copy.deepcopy(cfg); cfg2["retrieval"]["strategy"] = "lexical" if cfg["retrieval"]["strategy"] != "lexical" else "dense"
        cfg2["retrieval"]["top_k"] = cfg["retrieval"]["top_k"] * 2
        ret2 = retrieve(store, cfg2, embedder, ctx, question, **kw); attempts.append({"strategy": cfg2["retrieval"]["strategy"], "grade": grade_evidence(ret2["results"], question)})
        if attempts[1]["grade"] > attempts[0]["grade"]: ret = ret2
        if ret["results"] and grade_evidence(ret["results"], question) < thr:
            # graph fallback
            ret3 = retrieve(store, cfg, embedder, ctx, question, use_graph=True, **kw); attempts.append({"strategy": "graph", "grade": grade_evidence(ret3["results"], question)})
            if attempts[-1]["grade"] > grade_evidence(ret["results"], question): ret = ret3
    ret["corrective_attempts"] = attempts
    return ret
def agentic_answer(store, cfg, embedder, ctx, question, **kw):
    """Bounded agentic loop: plan, retrieve, critique, rewrite, retrieve, answer."""
    steps=[]; complexity = classify_query(question) if cfg.get("advanced", {}).get("adaptive_enabled", True) else "moderate"
    steps.append({"step": "plan", "complexity": complexity})
    if complexity == "simple":
        ret = retrieve(store, cfg, embedder, ctx, question, **kw); steps.append({"step": "retrieve", "strategy": cfg["retrieval"]["strategy"], "n": len(ret["results"])})
        return {"mode": "agentic", "complexity": complexity, "steps": steps, "retrieval": ret}
    ret = corrective_retrieve(store, cfg, embedder, ctx, question, **kw)
    steps.append({"step": "retrieve+correct", "attempts": ret.get("corrective_attempts"), "n": len(ret["results"])})
    grade = grade_evidence(ret["results"], question); steps.append({"step": "critique", "grade": grade})
    max_iter = cfg.get("advanced", {}).get("agentic_max_iterations", 3)
    for i in range(max_iter):
        if grade >= 0.5 or not ret["results"]: break
        # rewrite via subquestions, fuse
        subs = decompose_query(question, cfg)
        variant_results = [retrieve(store, cfg, embedder, ctx, s, **kw) for s in subs]
        fused = fuse_variant_results(variant_results, cfg["retrieval"]["top_k"])
        ret = {**ret, "results": fused}; grade = grade_evidence(fused, question)
        steps.append({"step": f"rewrite+retrieve-{i+1}", "subquestions": subs, "grade": grade, "n": len(fused)})
    cites = build_citations(ret["results"][:cfg["generation"]["max_citations"]])
    ans = deterministic_answer(question, ret["results"][:cfg["generation"]["max_citations"]], cites, cfg)
    return {"mode": "agentic", "complexity": complexity, "steps": steps, "retrieval": ret, "answer": ans}
def llm_rerank_candidates(candidates, question, llm_text=None):
    """If an LLM ordering is supplied (ids in order), apply it; otherwise keep order.
    The caller (routing) supplies llm_text only when a model is actually available."""
    if not llm_text: return candidates
    ids = re.findall(r"(CHK-[A-Z0-9]+)", llm_text)
    order = {cid: i for i, cid in enumerate(ids)}
    return sorted(candidates, key=lambda c: order.get(c["chunk_id"], 999))
