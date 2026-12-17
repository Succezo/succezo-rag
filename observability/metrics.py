"""Metrics + evals. Metrics are real counters from the store, never invented.
Evals: golden set with recall@K, MRR, nDCG computed against known relevant chunk ids."""
from __future__ import annotations
import math, json
def prometheus(store):
    lines=[]
    for k,v in store.metrics_all().items(): lines.append(f"ragos_{k} {v}")
    return "\n".join(lines)+"\n"
def recall_at_k(retrieved, relevant, k):
    rel=set(relevant); got=[r for r in retrieved[:k] if r in rel]
    return len(got)/len(rel) if rel else 0.0
def mrr(retrieved, relevant):
    rel=set(relevant)
    for i,r in enumerate(retrieved, start=1):
        if r in rel: return 1.0/i
    return 0.0
def ndcg(retrieved, relevant, k):
    rel=set(relevant); dcg=sum(1.0/math.log2(i+1) for i,r in enumerate(retrieved[:k], start=1) if r in rel)
    idcg=sum(1.0/math.log2(i+1) for i in range(1, min(len(rel),k)+1))
    return dcg/idcg if idcg else 0.0
def hit_rate(retrieved, relevant, k):
    rel=set(relevant); return 1.0 if any(r in rel for r in retrieved[:k]) else 0.0
def average_precision(retrieved, relevant):
    rel=set(relevant); hits=0; precisions=[]
    for i,r in enumerate(retrieved, start=1):
        if r in rel: hits+=1; precisions.append(hits/i)
    return sum(precisions)/len(rel) if rel else 0.0
def context_precision(retrieved, relevant):
    rel=set(relevant); return len([r for r in retrieved if r in rel])/len(retrieved) if retrieved else 0.0
def exact_match(retrieved_texts, expected):
    """Retrieval exact-match: does any retrieved chunk contain the expected answer
    string? (A retrieval metric, not a generation claim.)
    Returns None when no expected answer is given, so a missing expectation is
    never reported as a false 0.0."""
    if not expected: return None
    return 1.0 if any(expected.lower() in t.lower() for t in retrieved_texts) else 0.0
def faithfulness_proxy(answer, results):
    """Statistical faithfulness proxy (not an LLM judge): fraction of answer
    sentences that carry a citation marker. Labelled as a proxy everywhere it
    is reported, so it is never mistaken for a model-based faithfulness score."""
    import re as _re
    # Attach a trailing citation to its sentence before splitting, otherwise
    # "Fact. [S1]" counts as one uncited sentence plus a citation fragment.
    _ans = _re.sub(r"([.!?])\s+(\[)", r" \2", answer or "")
    sents=[s.strip() for s in _re.split(r"(?<=[.!?])\s+", _ans) if s.strip()]
    if not sents: return 0.0
    cited=sum(1 for s in sents if "[" in s and "]" in s)
    return cited/len(sents)
def run_evals(store, cfg, embedder, ctx, golden):
    from retrieval.engine import retrieve
    rows=[]; agg={"recall@5":0,"mrr":0,"ndcg@5":0,"hit_rate@5":0,"map":0,"context_precision":0,"exact_match":0}
    # Audit 4, P2-11: the old code re-ran the full-corpus chunk-text
    # SELECT inside the per-question loop — O(questions x corpus) SQL
    # loads with full texts in memory each time. Load once per run and
    # reuse per must_contain signature (identical filter, identical
    # results — the substring test itself is unchanged).
    _corpus=[(c["id"], (c["text_content"] or "").lower()) for c in store.query("SELECT id, text_content FROM chunks WHERE tenant_id=?", (ctx.tenant_id,))]
    _rel_by_sig={}
    # v1.20 answer scoring (RAGAS-style): the deterministic answer is
    # built WITHOUT generate()'s review-queue side effect, then scored
    # for faithfulness (claims vs retrieved text), answer relevancy
    # (question-answer embedding cosine), and context recall (expected
    # answer present in retrieved text). Retrieval-only metrics above
    # are untouched; these three are additive.
    from generation.grounded import deterministic_answer, build_citations
    from evals.metrics import score_answer
    for q in golden:
        ret=retrieve(store,cfg,embedder,ctx,q["question"],top_k=5,use_graph=False)
        got=[r["chunk_id"] for r in ret["results"]]
        # golden relevant chunks are identified by doc+substring match (stable, no invented ids)
        _sig=tuple(sorted(s.lower() for s in q.get("must_contain",[])))
        if _sig not in _rel_by_sig:
            _rel_by_sig[_sig]=[cid for cid, txt in _corpus if any(s in txt for s in _sig)]
        rel=_rel_by_sig[_sig]
        _cites=build_citations(ret["results"])
        _dans=deterministic_answer(q["question"], ret["results"], _cites, cfg)
        _scored=score_answer(q["question"], _dans["answer"], [r["text"] for r in ret["results"]],
                             _cites, q.get("expected", ""), embedder,
                             cfg.get("generation", {}).get("faithfulness_threshold", 0.5))
        row={"question":q["question"],"recall@5":recall_at_k(got,rel,5),"mrr":mrr(got,rel),"ndcg@5":ndcg(got,rel,5),
             "hit_rate@5":hit_rate(got,rel,5),"map":round(average_precision(got,rel),4),
             "context_precision":round(context_precision(got,rel),4),
             "exact_match":exact_match([r["text"] for r in ret["results"]], q.get("expected","")),
             "faithfulness":_scored["faithfulness"],"answer_relevancy":_scored["answer_relevancy"],
             "context_recall":_scored["context_recall"],
             "retrieved":len(got),"relevant":len(rel)}
        rows.append(row)
        for k in agg:
            if row[k] is not None: agg[k]+=row[k]
    n=max(len(rows),1)
    _em_n=sum(1 for r in rows if r["exact_match"] is not None)
    _out={k:round(v/n,4) for k,v in agg.items() if k!="exact_match"}
    _out["exact_match"]=round(agg["exact_match"]/_em_n,4) if _em_n else None
    for _mk in ("faithfulness", "answer_relevancy", "context_recall"):
        _vals=[r[_mk] for r in rows if r[_mk] is not None]
        _out[_mk]=round(sum(_vals)/len(_vals),4) if _vals else None
    return {"per_question":rows,"aggregate":_out,"n":len(rows)}
