"""Fusion + reranking. Baseline: Reciprocal Rank Fusion (k=60). Weighted hybrid and
domain profiles from config. Evidence-aware rerank: term coverage + freshness, never
similarity alone as correctness."""
from __future__ import annotations
import math, time
from common.util import tokenize
def rrf(rank_lists, k=60):
    scores={}
    for lst in rank_lists:
        for rank,(score,item) in enumerate(lst, start=1):
            scores[item["id"]] = scores.get(item["id"],0.0) + 1.0/(k+rank)
    return scores
def weighted_fusion(lex, dense, lw, dw):
    # normalize each list to [0,1] by max, then weighted sum
    def norm(lst):
        m=max([s for s,_ in lst], default=0) or 1.0; return {c["id"]: s/m for s,c in lst}
    L,D=norm(lex),norm(dense); ids=set(L)|set(D)
    return {i: lw*L.get(i,0)+dw*D.get(i,0) for i in ids}
def freshness_boost(doc_updated_at, weight, half_life_days=365):
    try:
        import datetime
        dt=datetime.datetime.strptime(doc_updated_at, "%Y-%m-%dT%H:%M:%SZ")
        age_days=(datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)-dt).days
        return weight * (0.5 ** (age_days/max(half_life_days, 1)))
    except Exception: return 0.0
def rerank(query, candidates, doc_map, base_w=0.6, cov_w=0.35, fresh_w=0.05, half_life=365):
    """candidates: list of dicts with score, chunk. Weights are configurable."""
    qt=set(tokenize(query)); out=[]
    for cand in candidates:
        text=cand["chunk"]["text_content"].lower(); cov=sum(1 for t in qt if t in text)/max(len(qt),1)
        doc=doc_map.get(cand["chunk"]["doc_id"],{})
        fresh=freshness_boost(doc.get("updated_at",""), fresh_w, half_life)
        cand=dict(cand); cand["rerank_score"]=base_w*cand["score"]+cov_w*cov+fresh; cand["coverage"]=cov; out.append(cand)
    out.sort(key=lambda x:-x["rerank_score"]); return out
def cosine(a, b):
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(x * x for x in b)) or 1.0
    return dot / (na * nb)


def mmr_select(cands, vecs, top_k, lambda_mult=0.5):
    """Maximal Marginal Relevance: greedily pick the candidate that
    maximises lambda * relevance - (1 - lambda) * max similarity to
    anything already picked. Relevance is the candidate's score,
    normalised to [0, 1] by the max in the pool. Candidates without a
    vector are treated as maximally dissimilar (similarity 0), so a
    missing embedding can never suppress a relevant result — it can
    only make it look more diverse. Returns at most top_k, in
    selection order."""
    if not cands or top_k <= 0:
        return []
    pool = list(cands)
    max_s = max((c.get("rerank_score", c.get("score", 0.0)) for c in pool), default=0.0) or 1.0
    rel = {id(c): (c.get("rerank_score", c.get("score", 0.0)) / max_s) for c in pool}
    selected, remaining = [], list(pool)
    while remaining and len(selected) < top_k:
        best, best_val = None, None
        for c in remaining:
            v = vecs.get(c["chunk"]["id"])
            sim = max((cosine(v, vecs.get(s["chunk"]["id"])) for s in selected), default=0.0)
            val = lambda_mult * rel[id(c)] - (1.0 - lambda_mult) * sim
            if best_val is None or val > best_val:
                best, best_val = c, val
        selected.append(best)
        remaining.remove(best)
    return selected


def dedup_diversify(cands, max_per_doc=2):
    seen=set(); per_doc={}; out=[]
    for c in cands:
        txt=c["chunk"]["text_content"][:200]
        if txt in seen: continue
        seen.add(txt)
        d=c["chunk"]["doc_id"]; per_doc[d]=per_doc.get(d,0)+1
        if per_doc[d] > max_per_doc: continue
        out.append(c)
    return out
