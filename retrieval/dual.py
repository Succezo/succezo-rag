"""LightRAG-style dual-level retrieval, in own code.
Low-level keywords: entities named in the question (graph entities matched by
substring) plus the question's own tokens. High-level keywords: theme terms of
each community — the most frequent non-stopword tokens across that community's
source chunks. Modes (LightRAG names, own behaviour):
- naive: plain hybrid retrieval, no graph.
- local: chunks sourced from the low-level entities' facts only.
- global: community reports only (via graph.reports.global_query).
- hybrid: low-level + high-level chunk union, fused by score.
- mix (default in LightRAG): low + high + plain hybrid union.
Every mode returns its keywords and its sources, so the dual-level claim is
inspectable rather than a label."""
from __future__ import annotations
import re
from collections import Counter
from common.util import tokenize
from retrieval.engine import retrieve, authorized_chunks
from graph.query import graph_search
from graph.reports import list_reports, global_query
STOP = set("the a an and or of to in on for with by is are was were be been it its this that from as at".split())

def low_keywords(store, ctx, question):
    # Audit 3, P1-7 follow-through: neighbour names from restricted docs
    # used to leak through dual keywords. Filter graph hits to visible
    # source chunks, as retrieval does.
    _chunks, _d = authorized_chunks(store, ctx)
    _vis = {c["id"] for c in _chunks}
    hits = graph_search(store, ctx, question, {"graph": {"max_hops": 1}}, visible_chunk_ids=_vis)
    names = []
    for h in hits:
        if h.get("entity"): names.append(h["entity"]["name"])
        for n in h.get("neighbors", []): names.append(n["name"])
    return {"entities": list(dict.fromkeys(names)), "tokens": tokenize(question)}

def high_keywords(store, ctx):
    from graph.reports import visible_reports as _vr
    reports = _vr(store, ctx, list_reports(store, ctx.tenant_id))
    themes = []
    for r in reports:
        toks = [t for t in tokenize(r["text"]) if t not in STOP]
        themes.append({"report_id": r["report_id"], "terms": [t for t, _ in Counter(toks).most_common(8)]})
    return themes

def _chunks_for_entities(store, ctx, entity_names):
    chunks, docs = authorized_chunks(store, ctx)
    ents = {r["name"]: r["id"] for r in store.query("SELECT * FROM entities WHERE tenant_id=?", (ctx.tenant_id,))}
    eids = {ents[n] for n in entity_names if n in ents}
    fact_ids = [r["id"] for r in store.query("SELECT * FROM facts WHERE tenant_id=?", (ctx.tenant_id,)) if r["subject_id"] in eids or r["object_id"] in eids]
    chunk_ids = set()
    for fid in fact_ids:
        for r in store.query("SELECT chunk_id FROM fact_sources WHERE fact_id=?", (fid,)): chunk_ids.add(r["chunk_id"])
    by_id = {c["id"]: c for c in chunks}
    return [{"chunk_id": cid, "doc_id": by_id[cid]["doc_id"], "doc_title": docs.get(by_id[cid]["doc_id"], {}).get("title"),
             "section": by_id[cid]["section"], "page": by_id[cid]["page"], "text": by_id[cid]["text_content"],
             "score": 1.0, "coverage": 1.0} for cid in chunk_ids if cid in by_id]

def _chunks_for_themes(store, ctx, question_tokens):
    reports = list_reports(store, ctx.tenant_id)
    themes = high_keywords(store, ctx)
    theme_by_report = {t["report_id"]: set(t["terms"]) for t in themes}
    used = [r for r in reports if theme_by_report.get(r["report_id"], set()) & set(question_tokens)]
    chunk_ids = list(dict.fromkeys(cid for r in used for cid in r["source_chunk_ids"]))
    chunks, docs = authorized_chunks(store, ctx); by_id = {c["id"]: c for c in chunks}
    # Reports whose chunks are all invisible contribute no chunks, and
    # must not appear in the used-report list either.
    used = [r for r in used if set(r.get("source_chunk_ids", [])) & set(by_id)]
    return [{"chunk_id": cid, "doc_id": by_id[cid]["doc_id"], "doc_title": docs.get(by_id[cid]["doc_id"], {}).get("title"),
             "section": by_id[cid]["section"], "page": by_id[cid]["page"], "text": by_id[cid]["text_content"],
             "score": 0.9, "coverage": 1.0} for cid in chunk_ids if cid in by_id], [r["report_id"] for r in used]

def dual_retrieve(store, cfg, embedder, ctx, question, mode="mix"):
    low = low_keywords(store, ctx, question); themes = high_keywords(store, ctx)
    if mode == "naive":
        ret = retrieve(store, cfg, embedder, ctx, question, use_graph=False)
        return {"mode": "naive", "low_keywords": low, "high_keywords": themes, "results": ret["results"]}
    if mode == "local":
        return {"mode": "local", "low_keywords": low, "high_keywords": themes,
                "results": _chunks_for_entities(store, ctx, low["entities"])}
    if mode == "global":
        g = global_query(store, cfg, embedder, ctx, question)
        return {"mode": "global", "low_keywords": low, "high_keywords": themes,
                "results": g["results"], "reports_used": g["reports_used"]}
    low_res = _chunks_for_entities(store, ctx, low["entities"])
    high_res, used_reports = _chunks_for_themes(store, ctx, low["tokens"])
    fused = {}
    for r in low_res + high_res: fused[r["chunk_id"]] = r
    if mode == "hybrid":
        return {"mode": "hybrid", "low_keywords": low, "high_keywords": themes,
                "results": sorted(fused.values(), key=lambda r: -r["score"])[:cfg["retrieval"]["top_k"]],
                "reports_used": used_reports}
    # mix: low + high + plain hybrid
    plain = retrieve(store, cfg, embedder, ctx, question, use_graph=False)["results"]
    for r in plain: fused.setdefault(r["chunk_id"], r)
    return {"mode": "mix", "low_keywords": low, "high_keywords": themes,
            "results": sorted(fused.values(), key=lambda r: -r["score"])[:cfg["retrieval"]["top_k"]],
            "reports_used": used_reports}
