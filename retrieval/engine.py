"""Retriever interface + orchestration: exact-id, lexical, dense, hybrid, graph,
filters, rewrite, decomposition, rerank, dedup/diversify, feedback boost.
Every knob comes from config (global<tenant<project, or per-request overrides).
All paths enforce tenant + document ACL before scoring."""
from __future__ import annotations
import re, json
from common.util import tokenize
from retrieval.bm25 import bm25_search
from ranking.fusion import rrf, weighted_fusion, rerank, dedup_diversify, mmr_select
from storage.store import unpack_vec

def authorized_chunks(store, ctx):
    # Access-policy layer (access/policy.py): the request context carries
    # the caller's effective access (role + user + agent, intersected).
    # With no policies it is absent and this is exactly the old query.
    # With policies, the window and KB scope become SQL filters on the
    # joined documents table, so excluded chunks are never loaded —
    # policy enforcement costs no Python-side filtering pass. The
    # document ACL below still applies on top: policies only narrow.
    access = getattr(ctx, "access", None) or {}
    kb_ids = access.get("kb_ids")
    if kb_ids is not None and len(kb_ids) == 0:
        return [], {}
    conds = ["c.tenant_id=?"]; params = [ctx.tenant_id]
    dconds = ["tenant_id=?"]; dparams = [ctx.tenant_id]
    if access.get("date_from"):
        conds.append("d.updated_at>=?"); params.append(access["date_from"])
        dconds.append("updated_at>=?"); dparams.append(access["date_from"])
    if access.get("date_to"):
        conds.append("d.updated_at<=?"); params.append(access["date_to"])
        dconds.append("updated_at<=?"); dparams.append(access["date_to"])
    if kb_ids:
        ph = ",".join("?" * len(kb_ids))
        conds.append(f"d.kb_id IN ({ph})"); params.extend(kb_ids)
        dconds.append(f"kb_id IN ({ph})"); dparams.extend(kb_ids)
    rows = store.query(
        "SELECT c.*, d.title AS doc_title, d.updated_at AS doc_updated FROM chunks c"
        " JOIN documents d ON d.id=c.doc_id WHERE " + " AND ".join(conds), tuple(params))
    docs = {r["id"]: dict(r) for r in store.query(
        "SELECT * FROM documents WHERE " + " AND ".join(dconds), tuple(dparams))}
    from security.auth import doc_visible_for as _dv
    out = []
    for c in rows:
        d = docs.get(c["doc_id"])
        if not d: continue
        if not _dv(ctx, d): continue
        out.append(dict(c))
    return out, docs

def cosine(a,b): return sum(x*y for x,y in zip(a,b))

def rewrite_query(q, cfg):
    if not cfg["retrieval"].get("query_rewrite", True): return q.strip()
    out=q.strip()
    for k,v in cfg["retrieval"].get("synonyms", {}).items():
        if k in out.lower() and v.split()[0] not in out.lower(): out += " " + v
    return out
def decompose_query(q, cfg):
    if not cfg["retrieval"].get("decompose", True): return [q]
    parts=[p.strip() for p in re.split(r"\s+and\s+|\?\s*", q) if p.strip()]
    return parts[:4] if len(parts)>1 else [q]
def feedback_scores(store, tenant_id):
    # Recency-weighted feedback: reranking must evolve as users keep
    # judging results. Recent judgments count fully; older ones decay
    # (<=30d: 1.0, <=90d: 0.5, older: 0.25), so a chunk that was good a
    # year ago cannot outrank what users endorse now. Fresh feedback
    # scores exactly as before (weight 1.0), so existing behaviour for
    # new feedback is unchanged.
    try:
        rows = store.query("SELECT chunk_id, relevant, created_at FROM feedback WHERE tenant_id=?", (tenant_id,))
    except Exception: return {}
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)
    out = {}
    for r in rows:
        try:
            age = (now - _dt.datetime.strptime(r["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)).days
        except Exception: age = 0
        w = 1.0 if age <= 30 else (0.5 if age <= 90 else 0.25)
        out[r["chunk_id"]] = out.get(r["chunk_id"], 0.0) + (w if r["relevant"] == 1 else -w)
    return out

_KEY_LOCKS = {}
_KEY_LOCKS_GUARD = __import__("threading").Lock()
def _lock_for_key(key):
    with _KEY_LOCKS_GUARD:
        if len(_KEY_LOCKS) > 1000: _KEY_LOCKS.clear()
        return _KEY_LOCKS.setdefault(key, __import__("threading").Lock())

def retrieve(store, cfg, embedder, ctx, query, top_k=None, profile="general", filters=None, use_graph=True):
    # Audit 3, P2-30: top_k was never clamped here (retrieval-test and
    # index-query passed caller values straight through; negative top_k
    # misbehaved via Python negative slicing), and only /query enforced
    # max_query_chars. Both are enforced centrally now, so every question
    # endpoint that retrieves gets the same bounds.
    from common.errors import RagosError as _RE2
    _maxq = cfg.get("limits", {}).get("max_query_chars", 4000) if isinstance(cfg.get("limits"), dict) else 4000
    if not isinstance(query, str) or not query.strip(): raise _RE2("validation", "question must be a non-empty string", 400)
    if len(query) > _maxq: raise _RE2("too_long", "question exceeds max_query_chars", 400)
    _rc = cfg["retrieval"]
    _eff_topk = top_k if top_k is not None else _rc["top_k"]
    try: _eff_topk = int(_eff_topk)
    except (TypeError, ValueError): raise _RE2("validation", "top_k must be an integer", 400)
    _eff_topk = max(1, min(_eff_topk, 50))
    # Policy merge for cache correctness and for the Python-side filters:
    # the policy window intersects any user-supplied date filter (latest
    # start, earliest end), and a policy KB allowlist is carried as
    # kb_ids so two callers with different access never share a cache
    # entry. authorized_chunks applies the same window in SQL.
    filters = dict(filters or {})
    _acc = getattr(ctx, "access", None) or {}
    if _acc.get("date_from"):
        filters["date_from"] = max(filters.get("date_from") or "", _acc["date_from"])
    if _acc.get("date_to"):
        filters["date_to"] = min(filters.get("date_to") or "9999", _acc["date_to"])
    if _acc.get("kb_ids") is not None:
        filters["kb_ids"] = sorted(_acc["kb_ids"])
    import json as _json
    import time as _time
    _t0 = _time.time()
    _cache = None
    try:
        from storage.cache import redis_for as _rf, cache_key as _ck
        _cache = _rf(cfg)
    except Exception: _cache = None
    _key = None
    if _cache is not None:
        try:
            _cfg_hash = __import__("hashlib").sha256(_json.dumps(cfg, sort_keys=True, default=str).encode()).hexdigest()[:16]
            _key = _ck(ctx.tenant_id, ctx.user_id, ctx.role, query, filters, _cfg_hash, profile=profile, top_k=_eff_topk, use_graph=use_graph)
        except Exception: _cache = None
    # Audit 3, P2-27 (cache stampede): identical concurrent cache misses
    # all ran full-corpus retrieval. A per-key lock serialises them; the
    # second waiter re-checks the cache before computing.
    _lk = _lock_for_key(_key) if _key else None
    _ctx_mgr = _lk if _lk is not None else __import__("contextlib").nullcontext()
    with _ctx_mgr:
        if _cache is not None and _key:
            try:
                _hit = _cache.get(_key)
                if _hit is not None:
                    _hit["cache"] = "hit"
                    from access.efficiency import record_event as _rec
                    _rec(store, ctx.tenant_id, ctx.user_id, getattr(ctx, "agent_id", None),
                         cfg["retrieval"]["strategy"], profile, _eff_topk, _hit.get("results", []),
                         (_time.time() - _t0) * 1000, "hit")
                    return _hit
            except Exception: _cache = None
        out = _retrieve_uncached(store, cfg, embedder, ctx, query, top_k=_eff_topk, profile=profile, filters=filters, use_graph=use_graph)
        out["top_k"] = _eff_topk
        from access.efficiency import record_event as _rec2
        _rec2(store, ctx.tenant_id, ctx.user_id, getattr(ctx, "agent_id", None),
              cfg["retrieval"]["strategy"], profile, _eff_topk, out.get("results", []),
              (_time.time() - _t0) * 1000, "miss" if _cache is not None else "disabled")
        if _cache is not None and _key:
            try: _cache.setex(_key, cfg.get("storage", {}).get("cache_ttl_seconds", 3600), out); out["cache"] = "miss"
            except Exception: out["cache"] = "redis_unavailable"
        else: out["cache"] = "disabled"
        return out

def _dense_search(store, cfg, embedder, ctx, qvec, chunks, top_k, mult):
    """One dense pass (vector store when configured, else batched
    SQLite cosine). Extracted so HyDE can run a second pass over the
    hypothetical paragraph with identical semantics. Returns
    ([(score, chunk)], vector_store_degraded, vector_store_used)."""
    from common.errors import RagosError as _RE
    dense, _vs_degraded, _qdrant_used = [], False, False
    _vs = None
    try:
        from storage.vector import vector_store_for as _vsf2; _vs = _vsf2(cfg)
    except Exception as _vse:
        import sys as _sys; _sys.stderr.write(f"vector store construction failed, SQLite fallback: {_vse}\n"); _vs = None; _vs_degraded = True
    if _vs is not None:
        try: _hits = _vs.search(qvec, ctx.tenant_id, top_k*mult)
        except Exception as _e: raise _RE("vector_store_unavailable", f"Qdrant search failed: {str(_e)[:200]}", 502)
        _by = {c["id"]: c for c in chunks}
        dense = [(s, _by[cid]) for cid, s in _hits if cid in _by]
        dense.sort(key=lambda x: -x[0]); dense = dense[:top_k*mult]
        _qdrant_used = True
    else:
        # Batched embedding fetch (was one query per chunk — N+1).
        by_id_all={c["id"]:c for c in chunks}
        for i in range(0, len(chunks), 500):
            batch=chunks[i:i+500]; ph=",".join("?"*len(batch))
            for row in store.query(f"SELECT chunk_id, vec FROM embeddings WHERE chunk_id IN ({ph}) AND model=? AND version=?", tuple(c["id"] for c in batch)+(embedder.name, embedder.version)):
                c=by_id_all.get(row["chunk_id"])
                if c: dense.append((cosine(qvec, unpack_vec(row["vec"])), c))
        dense.sort(key=lambda x:-x[0]); dense=dense[:top_k*mult]
    return dense, _vs_degraded, _qdrant_used


def _retrieve_uncached(store, cfg, embedder, ctx, query, top_k=None, profile="general", filters=None, use_graph=True):
    rc=cfg["retrieval"]; top_k = top_k or rc["top_k"]; mult=rc.get("candidate_multiplier",3); _vs_degraded = False
    prof = cfg["profiles"].get(profile, cfg["profiles"]["general"])
    chunks, docs = authorized_chunks(store, ctx)
    # v1.20 exclusions (metadata-based, so no schema change and no
    # positional-INSERT breakage): superseded versions (only when doc
    # versioning is on) and connector-deleted docs (soft-deleted by
    # sync; the manual DELETE route remains the hard delete). Pruning
    # here, before filters and graph, keeps every downstream path —
    # including graph visibility — consistent.
    _hide = set()
    for _d in docs.values():
        try: _m = json.loads(_d.get("metadata_json") or "{}")
        except Exception: _m = {}
        if _m.get("connector_deleted"):
            _hide.add(_d["id"])
        elif _m.get("superseded_by") and (
                cfg.get("ingestion", {}).get("doc_versioning_enabled") or _m.get("connector_id")):
            # Manual versions hide only when versioning is on;
            # sync-owned rows hide unconditionally (sync manages
            # their lifecycle even when manual versioning is off).
            _hide.add(_d["id"])
    if _hide:
        chunks = [c for c in chunks if c["doc_id"] not in _hide]
        docs = {k: v for k, v in docs.items() if k not in _hide}
    filters = {**(rc.get("filters") or {}), **(filters or {})}
    filters = {k:v for k,v in filters.items() if v}
    if filters.get("doc_id"): chunks=[c for c in chunks if c["doc_id"]==filters["doc_id"]]
    if filters.get("kb_ids") is not None:
        _allowed = set(filters["kb_ids"])
        chunks = [c for c in chunks if docs.get(c["doc_id"], {}).get("kb_id") in _allowed]
    if filters.get("kb_id"):
        kb_docs={r["id"] for r in store.query("SELECT id FROM documents WHERE kb_id=? AND tenant_id=?", (filters["kb_id"], ctx.tenant_id))}
        chunks=[c for c in chunks if c["doc_id"] in kb_docs]
    if filters.get("section"): chunks=[c for c in chunks if filters["section"].lower() in (c["section"] or "").lower()]
    if filters.get("format"): chunks=[c for c in chunks if docs.get(c["doc_id"],{}).get("format")==filters["format"]]
    if filters.get("date_from"): chunks=[c for c in chunks if (docs.get(c["doc_id"],{}).get("updated_at") or "")>=filters["date_from"]]
    if filters.get("date_to"): chunks=[c for c in chunks if (docs.get(c["doc_id"],{}).get("updated_at") or "")<=filters["date_to"]]
    exact=[]
    if rc.get("exact_first", True) and query.strip().upper().startswith(("DOC-","CHK-")):
        exact=[c for c in chunks if c["id"]==query.strip() or c["doc_id"]==query.strip()]
    q2 = rewrite_query(query, cfg); strategy=rc["strategy"]
    # v1.20 LLM rewrite: replaces the deterministic rewrite when it
    # succeeds (it already rephrases; stacking synonyms on top would
    # pollute it). Failure or disabled => deterministic q2, unchanged.
    _llm_rewritten = False
    if rc.get("llm_rewrite_enabled"):
        try:
            from retrieval.quality import llm_rewrite as _lr
            _lrq = _lr(store, cfg, query, ctx)
            if _lrq: q2 = _lrq; _llm_rewritten = True
        except Exception: pass
    lex = bm25_search(q2, chunks, top_k*mult, k1=rc.get("bm25_k1",1.2), b=rc.get("bm25_b",0.75)) if strategy in ("hybrid","lexical") else []
    dense=[]
    _hyde = None; hdense = []
    if strategy in ("hybrid","dense"):
        qvec = embedder.embed([q2])[0]
        dense, _vs_degraded, _qdrant_used = _dense_search(store, cfg, embedder, ctx, qvec, chunks, top_k, mult)
        # v1.20 HyDE: a second dense pass over the hypothetical answer
        # paragraph. Disabled, unconfigured, or failed => no second
        # pass and fusion is exactly as before.
        if rc.get("hyde_enabled"):
            try:
                from retrieval.quality import hyde_text as _ht
                _hyde = _ht(store, cfg, query, ctx)
                if _hyde:
                    hvec = embedder.embed([_hyde])[0]
                    hdense, _hd, _hq = _dense_search(store, cfg, embedder, ctx, hvec, chunks, top_k, mult)
                    _vs_degraded = _vs_degraded or _hd
            except Exception: _hyde = None; hdense = []
    if strategy=="lexical": combined={c["id"]: s for s,c in lex}
    elif strategy=="dense":
        if hdense:
            def _norm(lst):
                m=max([s for s,_ in lst], default=0) or 1.0; return {c["id"]: s/m for s,c in lst}
            _d, _h = _norm(dense), _norm(hdense)
            combined={cid: 0.5*_d.get(cid,0)+0.5*_h.get(cid,0) for cid in set(_d)|set(_h)}
        else: combined={c["id"]: s for s,c in dense}
    elif strategy=="exact": combined={c["id"]: 1.0 for c in exact}
    else:
        fm=rc.get("fusion_method","rrf_weighted")
        if fm=="rrf": combined=rrf([lex, dense, hdense] if hdense else [lex, dense], k=rc["rrf_k"])
        elif fm=="weighted":
            combined=weighted_fusion(lex, dense, prof["lexical_weight"], prof["dense_weight"])
            if hdense:
                _m=max([s for s,_ in hdense], default=0) or 1.0; _hn={c["id"]: s/_m for s,c in hdense}
                combined={cid: 0.75*combined.get(cid,0)+0.25*_hn.get(cid,0) for cid in set(combined)|set(_hn)}
        else:
            r=rrf([lex, dense, hdense] if hdense else [lex, dense], k=rc["rrf_k"]); w=weighted_fusion(lex, dense, prof["lexical_weight"], prof["dense_weight"])
            combined={cid: 0.5*r.get(cid,0)+0.5*w.get(cid,0) for cid in set(r)|set(w)}
    # feedback learning: positive feedback boosts, negative penalises (bounded, explicit)
    fb=feedback_scores(store, ctx.tenant_id); boost=rc.get("feedback_boost",0.1)
    for cid in combined: combined[cid]+=boost*fb.get(cid,0)
    combined={cid:s for cid,s in combined.items() if s>=rc.get("min_score",0.0)}
    by_id={c["id"]:c for c in chunks}
    cands=[{"chunk":by_id[cid],"score":s} for cid,s in sorted(combined.items(), key=lambda x:-x[1])[:top_k*2] if cid in by_id]
    if rc["rerank"]: cands=rerank(q2, cands, docs, base_w=rc.get("rerank_base_weight",0.6), cov_w=rc.get("rerank_coverage_weight",0.35), fresh_w=prof.get("freshness_weight",rc.get("rerank_freshness_weight",0.05)), half_life=rc.get("freshness_half_life_days",365))
    else: cands.sort(key=lambda x:-x["score"])
    _reranker_used = "deterministic"
    if cfg.get("advanced", {}).get("reranker_type") == "cross_encoder":
        try:
            from ranking.cross import cross_rerank as _cr
            _scores, _status = _cr(q2, [{"text": c["chunk"]["text_content"]} for c in cands], cfg)
            if _status == "cross_encoder":
                for _i, _c in enumerate(cands): _c["score"] = _scores.get(_i, _c["score"])
                cands.sort(key=lambda x: -x["score"]); _reranker_used = "cross_encoder"
            else: _reranker_used = "cross_encoder_not_configured"
        except Exception:
            _reranker_used = "cross_encoder_failed_fallback"
    # v1.20 diversification: "cap" is the existing per-document cap;
    # "mmr" replaces it with embedding-similarity MMR (dedup=False
    # still disables diversification entirely, as before).
    if rc["dedup"] and rc.get("diversify_mode", "cap") == "mmr":
        _vecs = {}
        _ids = [c["chunk"]["id"] for c in cands]
        for i in range(0, len(_ids), 500):
            batch = _ids[i:i+500]; ph = ",".join("?"*len(batch))
            for row in store.query(f"SELECT chunk_id, vec FROM embeddings WHERE chunk_id IN ({ph}) AND model=? AND version=?", tuple(batch)+(embedder.name, embedder.version)):
                _vecs[row["chunk_id"]] = unpack_vec(row["vec"])
        cands = mmr_select(cands, _vecs, top_k*2, lambda_mult=rc.get("mmr_lambda", 0.5))
    elif rc["dedup"]: cands=dedup_diversify(cands, max_per_doc=rc.get("max_per_doc",2))
    cands=cands[:top_k]
    graph_hits=[]
    if use_graph and rc["graph_enabled"] and strategy!="exact":
        from graph.query import graph_search, filter_graph_hits as _fgh
        # Audit 3, P1-7: graph hits used to bypass document ACL entirely
        # (chunks were filtered, graph facts were not). A path survives
        # only if at least one of its source chunks is visible to ctx.
        _vis = {c["id"] for c in chunks}
        graph_hits=_fgh(graph_search(store, ctx, query, cfg, visible_chunk_ids=_vis), _vis)
    return {"query":query,"rewritten":q2,"llm_rewritten":_llm_rewritten,"hyde":bool(_hyde),"hyde_text":(_hyde[:1000] if _hyde else None),"diversify_mode":rc.get("diversify_mode","cap"),"subquestions":decompose_query(query, cfg),"strategy":strategy,"fusion":rc.get("fusion_method"),"reranker":_reranker_used,"vector_store_degraded":_vs_degraded if strategy in ("hybrid","dense") else False,
            "results":[{"chunk_id":c["chunk"]["id"],"doc_id":c["chunk"]["doc_id"],"doc_title":docs.get(c["chunk"]["doc_id"],{}).get("title"),
                        "section":c["chunk"]["section"],"page":c["chunk"]["page"],"text":c["chunk"]["text_content"],
                        "score":round(c.get("rerank_score",c["score"]),4),"coverage":round(c.get("coverage",0),3)} for c in cands],
            "exact": [c["id"] for c in exact], "graph": graph_hits}
