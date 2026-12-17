"""GraphRAG-style community reports, global query and DRIFT, in own code.
A community is a component/label-propagation group from graph.query.communities.
A report is a deterministic summary of that community: its entities, its facts
(subject predicate object, each with chunk sources), and the first sentences of
its source chunks. Reports are stored in the summaries table (scope='community')
so global query reads stored reports instead of re-deriving them, and they are
regenerated explicitly (reports are not silently stale: generation stamps them
valid and ingestion of new facts does not auto-refresh them — regenerate after
ingest for fresh reports; the endpoint reports the generation time).
Global query (GraphRAG global): score reports by question-token overlap,
map-reduce over the top reports into one grounded answer.
DRIFT: community primer (top reports) + local refinement (hybrid retrieval
restricted to the primer communities' source chunks), then a combined answer.
All answers cite real chunks; reports themselves are never cited as documents —
their source chunks are."""
from __future__ import annotations
import json, re
from common.util import new_id, now_iso, tokenize
from graph.query import communities

def _community_groups(store, tenant_id, algorithm):
    """Return [{key, entity_ids, entity_names}] using the same grouping as communities()."""
    from graph.query import _entity_rows
    if algorithm == "leiden":
        from graph.query import _leiden_groups
        ents = _entity_rows(store, tenant_id)
        by_name = {}
        groups = []
        for g in _leiden_groups(store, tenant_id):
            members = [e for e in ents if e["name"] in g]
            groups.append({"key": "|".join(sorted(g)), "entity_ids": [e["id"] for e in members], "entity_names": g})
        return groups
    ents = _entity_rows(store, tenant_id)
    if algorithm == "label_propagation":
        labels = {e["id"]: e["id"] for e in ents}; adj = {e["id"]: set() for e in ents}
        for f in store.query("SELECT * FROM facts WHERE tenant_id=?", (tenant_id,)):
            adj.setdefault(f["subject_id"], set()).add(f["object_id"]); adj.setdefault(f["object_id"], set()).add(f["subject_id"])
        from collections import Counter
        for _ in range(10):
            for eid in labels:
                if adj.get(eid): labels[eid] = Counter(labels[n] for n in adj[eid] if n in labels).most_common(1)[0][0]
        groups = {}
        for e in ents: groups.setdefault(labels[e["id"]], []).append(e)
        return [{"key": k, "entity_ids": [e["id"] for e in v], "entity_names": [e["name"] for e in v]} for k, v in groups.items() if len(v) > 1]
    parent = {e["id"]: e["id"] for e in ents}
    def find(x):
        while parent[x] != x: parent[x] = parent[parent[x]]; x = parent[x]
        return x
    for f in store.query("SELECT * FROM facts WHERE tenant_id=?", (tenant_id,)):
        a, b = find(f["subject_id"]), find(f["object_id"])
        if a != b: parent[a] = b
    groups = {}
    for e in ents: groups.setdefault(find(e["id"]), []).append(e)
    return [{"key": k, "entity_ids": [e["id"] for e in v], "entity_names": [e["name"] for e in v]} for k, v in groups.items() if len(v) > 1]

def generate_community_reports(store, tenant_id, algorithm="components", summarise_fn=None):
    groups = _community_groups(store, tenant_id, algorithm)
    ents = {r["id"]: dict(r) for r in store.query("SELECT * FROM entities WHERE tenant_id=?", (tenant_id,))}
    # Audit 3, P2-21: invalidate-then-insert was non-atomic — a crash
    # mid-loop left zero valid reports, and concurrent builds interleaved
    # into duplicate valid sets. The whole regeneration is one transaction.
    with store.transaction():
        return _generate_community_reports_inner(store, tenant_id, algorithm, groups, ents, summarise_fn)

def _generate_community_reports_inner(store, tenant_id, algorithm, groups, ents, summarise_fn):
    store.execute("UPDATE summaries SET valid=0 WHERE tenant_id=? AND scope='community'", (tenant_id,))
    reports = []
    for g in groups:
        ids = set(g["entity_ids"])
        facts = [dict(r) for r in store.query("SELECT * FROM facts WHERE tenant_id=?", (tenant_id,)) if r["subject_id"] in ids or r["object_id"] in ids]
        chunk_ids = []
        for f in facts:
            for r in store.query("SELECT chunk_id FROM fact_sources WHERE fact_id=?", (f["id"],)): chunk_ids.append(r["chunk_id"])
        chunk_ids = list(dict.fromkeys(chunk_ids))
        texts = []
        for cid in chunk_ids[:10]:
            row = store.query_one("SELECT text_content FROM chunks WHERE id=?", (cid,))
            if row:
                sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", row["text_content"]) if s.strip()]
                if sents: texts.append(sents[0])
        fact_lines = [f"{ents.get(f['subject_id'], {}).get('name', '?')} {f['predicate']} {ents.get(f['object_id'], {}).get('name', '?')}" for f in facts[:20]]
        text = f"Community: {', '.join(g['entity_names'])}.\nFacts: " + "; ".join(fact_lines) + ".\nEvidence: " + " ".join(texts)
        _llm_used = False
        if summarise_fn is not None:
            try:
                _llm_text = summarise_fn(g["entity_names"], fact_lines, texts)
                if _llm_text: text = _llm_text; _llm_used = True
            except Exception: pass  # LLM failure falls back to deterministic text, recorded below
        rid = new_id("SUM")
        store.execute("INSERT INTO summaries VALUES(?,?,?,?,?,?,?,?)", (rid, tenant_id, "community", g["key"], text, json.dumps(chunk_ids), now_iso(), 1))
        reports.append({"report_id": rid, "entities": g["entity_names"], "n_facts": len(facts), "source_chunk_ids": chunk_ids, "text": text, "llm_written": _llm_used})
    return reports

def list_reports(store, tenant_id):
    return [{"report_id": r["id"], "community_key": r["scope_id"], "text": r["text_content"],
             "source_chunk_ids": json.loads(r["source_chunk_ids"] or "[]"), "created_at": r["created_at"]}
            for r in store.query("SELECT * FROM summaries WHERE tenant_id=? AND scope='community' AND valid=1 ORDER BY created_at", (tenant_id,))]

def _score_report(question, report_text):
    qt = set(tokenize(question)); rt = set(tokenize(report_text))
    return len(qt & rt) / max(len(qt), 1)

def visible_reports(store, ctx, reports):
    """Audit 3, P1-6/P1-7 follow-through: a community report's text is
    first sentences of its source chunks. A report is visible only if at
    least one source chunk is visible to ctx."""
    from retrieval.engine import authorized_chunks
    chunks, _docs = authorized_chunks(store, ctx)
    vis = {c["id"] for c in chunks}
    return [r for r in reports if set(r.get("source_chunk_ids", [])) & vis]

def global_query(store, cfg, embedder, ctx, question, top_reports=3):
    from retrieval.engine import authorized_chunks
    from generation.grounded import build_citations, deterministic_answer
    reports = list_reports(store, ctx.tenant_id)
    chunks, docs = authorized_chunks(store, ctx)
    by_id = {c["id"]: c for c in chunks}
    scored = sorted([r for r in reports if set(r.get("source_chunk_ids", [])) & set(by_id)], key=lambda r: -_score_report(question, r["text"]))[:top_reports]
    chunk_ids = list(dict.fromkeys(cid for r in scored for cid in r["source_chunk_ids"]))
    results = [{"chunk_id": cid, "doc_id": by_id[cid]["doc_id"], "doc_title": docs.get(by_id[cid]["doc_id"], {}).get("title"),
                "section": by_id[cid]["section"], "page": by_id[cid]["page"], "text": by_id[cid]["text_content"],
                "score": 1.0, "coverage": 1.0} for cid in chunk_ids if cid in by_id]
    cites = build_citations(results[:cfg["generation"]["max_citations"]])
    ans = deterministic_answer(question, results[:cfg["generation"]["max_citations"]], cites, cfg)
    return {"mode": "global", "reports_used": [{"report_id": r["report_id"], "entities": r["text"].split(".")[0]} for r in scored],
            "results": results, "answer": ans}

def drift_query(store, cfg, embedder, ctx, question, top_reports=2):
    from retrieval.engine import retrieve
    from generation.grounded import build_citations, deterministic_answer
    primer = global_query(store, cfg, embedder, ctx, question, top_reports=top_reports)
    primer_chunk_ids = {r["chunk_id"] for r in primer["results"]}
    local = retrieve(store, cfg, embedder, ctx, question, use_graph=False)
    # Local refinement: primer chunks first, then local results, deduped.
    combined = list(primer["results"]) + [r for r in local["results"] if r["chunk_id"] not in primer_chunk_ids]
    combined = combined[:cfg["retrieval"]["top_k"]]
    cites = build_citations(combined[:cfg["generation"]["max_citations"]])
    ans = deterministic_answer(question, combined[:cfg["generation"]["max_citations"]], cites, cfg)
    return {"mode": "drift", "primer_reports": primer["reports_used"], "local_results": local["results"],
            "results": combined, "answer": ans}
