"""LlamaIndex-style indexes and query engines, implemented over our own retrieval.
Index types (all are views over the same canonical chunks — no duplicated text):
- vector: dense+hybrid retrieval (existing engine)
- keyword: BM25 keyword table
- list: documents in order, for summarisation / list queries
- tree: hierarchical — document summaries, then a root summary over them
- knowledge_graph: graph traversal (existing graph engine)
Query engines:
- retriever (default): retrieve -> synthesize
- subquestion: decompose -> answer each -> synthesize combined
- router: pick the KB/index whose description best matches the question keywords
- summary: tree/list summarisation of the top documents
Response synthesizers: simple (top passages), refine (iteratively refine with each
passage), compact (dedupe + compress), tree_summarize (per-doc then combined).
Transforms: HyDE (hypothetical-document expansion — LLM if available, else keyword
expansion from the question itself; never presented as a real document), query rewrite.
"""
from __future__ import annotations
import json, re
from retrieval.engine import retrieve, authorized_chunks
from retrieval.bm25 import bm25_search
from generation.grounded import build_citations, deterministic_answer
from common.util import tokenize

def create_index(store, ctx, name, index_type, kb_id=None, description=""):
    if index_type not in ("vector", "keyword", "list", "tree", "knowledge_graph"):
        raise ValueError(f"unknown index type: {index_type}")
    from common.util import new_id, now_iso
    iid=new_id("IDX")
    store.execute("INSERT INTO indexes VALUES(?,?,?,?,?,?,?)", (iid, ctx.tenant_id, name, index_type, kb_id, description, now_iso()))
    return {"index_id": iid, "name": name, "index_type": index_type, "kb_id": kb_id}
def list_indexes(store, ctx):
    return [dict(r) for r in store.query("SELECT * FROM indexes WHERE tenant_id=?", (ctx.tenant_id,))]

def _kb_filter(cfg, kb_id):
    return {"doc_id": None}  # placeholder replaced by caller via filters below

def query_index(store, cfg, embedder, ctx, index, question, top_k=None):
    """Run a single index. Index types now behave differently (parity fix —
    previously list/tree/kg all just ran the hybrid engine):
    - vector: hybrid retrieval, score order.
    - keyword: BM25 only.
    - list: documents in order (title, then page), with a sequential summary.
    - tree: per-document summaries, then a root summary over them.
    - knowledge_graph: graph traversal only (entities/neighbours, no chunk scores).
    KB scoping is done by filtering chunks to that KB's docs."""
    itype = index["index_type"]
    doc_ids = None
    if index.get("kb_id"):
        doc_ids = [r["id"] for r in store.query("SELECT id FROM documents WHERE kb_id=? AND tenant_id=?", (index["kb_id"], ctx.tenant_id))]
    if itype == "keyword":
        chunks, _ = authorized_chunks(store, ctx)
        if doc_ids is not None: chunks = [c for c in chunks if c["doc_id"] in doc_ids]
        lex = bm25_search(question, chunks, top_k or cfg["retrieval"]["top_k"])
        return {"index": index["name"], "type": "keyword",
                "results": [{"chunk_id": c["id"], "doc_id": c["doc_id"], "text": c["text_content"], "score": round(s, 4)} for s, c in lex]}
    if itype == "knowledge_graph":
        from graph.query import graph_search
        hits = graph_search(store, ctx, question, cfg)
        if doc_ids is not None:
            hits = [h for h in hits if not h.get("doc_id") or h["doc_id"] in doc_ids]
        return {"index": index["name"], "type": "knowledge_graph", "graph": hits, "results": []}
    ret = retrieve(store, cfg, embedder, ctx, question, top_k=top_k, use_graph=False)
    if doc_ids is not None: ret["results"] = [r for r in ret["results"] if r["doc_id"] in doc_ids]
    if itype == "list":
        ordered = sorted(ret["results"], key=lambda r: (r.get("doc_title") or "", r.get("page") or 1))
        return {"index": index["name"], "type": "list", "results": ordered,
                "summary": synthesize(question, ordered, "simple")}
    if itype == "tree":
        by_doc = {}
        for r in ret["results"]: by_doc.setdefault(r["doc_id"], []).append(r)
        doc_summaries = [{"doc_id": d, "doc_title": rs[0].get("doc_title"), "summary": synthesize(question, rs, "simple")} for d, rs in by_doc.items()]
        return {"index": index["name"], "type": "tree", "results": ret["results"],
                "doc_summaries": doc_summaries, "root_summary": synthesize(question, ret["results"], "tree_summarize")}
    ret["index"] = index["name"]; ret["type"] = itype
    return ret

def synthesize(question, results, mode="simple"):
    """Response synthesizer modes over already-retrieved, cited results."""
    if mode=="refine":
        # iteratively: start with first passage, refine by appending each next passage's first sentence
        parts=[]
        for r in results:
            sents=[s.strip() for s in re.split(r"(?<=[.!?])\s+", r["text"]) if s.strip()]
            if sents: parts.append(sents[0])
        return "Refined synthesis: " + " ".join(parts)
    if mode=="tree_summarize":
        by_doc={}
        for r in results: by_doc.setdefault(r["doc_id"], []).append(r["text"][:200])
        return " | ".join(f"{doc}: {texts[0]}" for doc, texts in by_doc.items())
    if mode=="compact":
        seen=set(); out=[]
        for r in results:
            key=r["text"][:80]
            if key not in seen: seen.add(key); out.append(r["text"][:200])
        return " ".join(out)
    if mode=="accumulate":
        # LlamaIndex accumulate: one short answer per passage, then combine.
        parts=[]
        for r in results:
            sents=[s.strip() for s in re.split(r"(?<=[.!?])\s+", r["text"]) if s.strip()]
            if sents: parts.append(f"- {sents[0]}")
        return "Accumulated answers:\n" + "\n".join(parts) + ("\nCombined: " + " ".join(parts) if parts else "")
    # simple
    return " ".join(r["text"][:300] for r in results[:3])

def hyde_expansion(question, llm_text=None):
    """HyDE: if an LLM hypothetical document is supplied, use it as an expanded query
    (labelled hypothetical, never cited as evidence); otherwise keyword-expand."""
    if llm_text: return llm_text
    return question + " " + " ".join(tokenize(question))

def run_query_engine(store, cfg, embedder, ctx, engine, question, index=None, kb_ids=None):
    """engine: retriever | subquestion | router | summary | multi_step | fusion"""
    if engine == "multi_step":
        # Sequential decomposition: each step's synthesis feeds the next step's
        # retrieval (as extra query terms), then a final combined answer.
        from retrieval.engine import decompose_query
        subs = decompose_query(question, cfg); context_terms = ""; answers = []
        for sub in subs:
            ret = retrieve(store, cfg, embedder, ctx, sub + (" " + context_terms if context_terms else ""), use_graph=False)
            syn = synthesize(sub, ret["results"], "simple")
            answers.append({"step": sub, "results": ret["results"][:3], "synthesis": syn})
            context_terms = " ".join(tokenize(syn)[:20])
        combined = [r for a in answers for r in a["results"]]
        cites = build_citations(combined[:cfg["generation"]["max_citations"]])
        ans = deterministic_answer(question, combined[:cfg["generation"]["max_citations"]], cites, cfg)
        ans["steps"] = answers
        return {"engine": "multi_step", "answer": ans, "results": combined}
    if engine == "fusion":
        # LlamaIndex QueryFusion: multi-query variants + RRF fusion over retrievers.
        from retrieval.advanced import multi_query_variants, fuse_variant_results
        variants = multi_query_variants(question, cfg)
        vrets = [retrieve(store, cfg, embedder, ctx, v, use_graph=False) for v in variants]
        fused = fuse_variant_results(vrets, cfg["retrieval"]["top_k"])
        return {"engine": "fusion", "variants": variants, "results": fused}
    if engine=="subquestion":
        from retrieval.engine import decompose_query
        subs=decompose_query(question, cfg)
        answers=[]
        for sub in subs:
            ret=retrieve(store, cfg, embedder, ctx, sub, use_graph=False)
            answers.append({"subquestion": sub, "results": ret["results"][:3], "synthesis": synthesize(sub, ret["results"], "simple")})
        combined=[r for a in answers for r in a["results"]]
        cites=build_citations(combined[:cfg["generation"]["max_citations"]])
        ans=deterministic_answer(question, combined[:cfg["generation"]["max_citations"]], cites, cfg)
        ans["subanswers"]=answers
        return {"engine": "subquestion", "answer": ans, "results": combined}
    if engine=="router":
        # route to the KB whose name/description shares the most question tokens
        from knowledge_bases.kb import list_kbs
        kbs=list_kbs(store, ctx); qt=set(tokenize(question)); best=None; best_score=0
        for kb in kbs:
            score=len(qt & set(tokenize(kb["name"]+" "+kb["description"])))
            if score>best_score: best_score=score; best=kb
        if best:
            ret=retrieve(store, cfg, embedder, ctx, question, use_graph=False)
            doc_ids=[r["id"] for r in store.query("SELECT id FROM documents WHERE kb_id=? AND tenant_id=?", (best["id"], ctx.tenant_id))]
            ret["results"]=[r for r in ret["results"] if r["doc_id"] in doc_ids]
            return {"engine": "router", "routed_to": best["name"], "routed_kb_id": best["id"], "results": ret["results"]}
        ret=retrieve(store, cfg, embedder, ctx, question)
        return {"engine": "router", "routed_to": None, "results": ret["results"]}
    if engine=="summary":
        ret=retrieve(store, cfg, embedder, ctx, question, top_k=10, use_graph=False)
        return {"engine": "summary", "summary": synthesize(question, ret["results"], "tree_summarize"), "results": ret["results"]}
    # retriever (default), optionally through a named index
    if index:
        return {"engine": "retriever", "index_result": query_index(store, cfg, embedder, ctx, index, question)}
    ret=retrieve(store, cfg, embedder, ctx, question)
    return {"engine": "retriever", "results": ret["results"]}
