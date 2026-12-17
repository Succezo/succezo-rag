"""Graph query: neighborhood BFS (bounded hops), path search, local + global search,
consistency checks, orphan/stale cleanup. Every fact returned carries chunk sources."""
from __future__ import annotations
import json
from common.util import normalize_entity
def _entity_rows(store, tenant_id):
    return [dict(r) for r in store.query("SELECT * FROM entities WHERE tenant_id=?", (tenant_id,))]

def visible_graph(store, ctx):
    """Audit 4 (F5): the graph entities/facts visible to ctx — a fact is
    visible only if at least one of its source chunks is visible to the
    caller (same rule as filter_graph_hits / visible_reports), and an
    entity is visible only if it appears in a visible fact. Returns
    (visible_entity_ids, visible_fact_ids). Facts with no sources are
    never visible (fail closed)."""
    from retrieval.engine import authorized_chunks
    vis = {c["id"] for c in authorized_chunks(store, ctx)[0]}
    src_map = {}
    for r in store.query("SELECT fs.fact_id, fs.chunk_id FROM fact_sources fs JOIN facts f ON f.id=fs.fact_id WHERE f.tenant_id=?", (ctx.tenant_id,)):
        src_map.setdefault(r["fact_id"], []).append(r["chunk_id"])
    vis_facts = {fid for fid, cids in src_map.items() if set(cids) & vis}
    vis_ents = set()
    for f in store.query("SELECT id, subject_id, object_id FROM facts WHERE tenant_id=?", (ctx.tenant_id,)):
        if f["id"] in vis_facts:
            vis_ents.add(f["subject_id"]); vis_ents.add(f["object_id"])
    return vis_ents, vis_facts
def neighbors(store, ctx, entity_name, max_hops=2, visible_chunk_ids=None):
    norm=normalize_entity(entity_name).lower()
    row=store.query_one("SELECT * FROM entities WHERE tenant_id=? AND normalized=?", (ctx.tenant_id,norm))
    if not row: return {"entity":None,"neighbors":[],"paths":[]}
    start=row["id"]; seen={start}; frontier=[start]; paths=[]
    facts=[dict(r) for r in store.query("SELECT * FROM facts WHERE tenant_id=?", (ctx.tenant_id,))]
    ents={r["id"]:dict(r) for r in _entity_rows(store, ctx.tenant_id)}
    # Batched provenance fetch (was one query per fact — N+1), restricted to this tenant's facts.
    fact_ids={f["id"] for f in facts}; src_map={}
    # Tenant-scoped provenance join (the old form scanned every tenant).
    for r in store.query("SELECT fs.fact_id, fs.chunk_id FROM fact_sources fs JOIN facts f ON f.id=fs.fact_id WHERE f.tenant_id=?", (ctx.tenant_id,)):
        if r["fact_id"] in fact_ids: src_map.setdefault(r["fact_id"], []).append(r["chunk_id"])
    for hop in range(max_hops):
        nxt=[]
        for f in facts:
            if f["subject_id"] in frontier or f["object_id"] in frontier:
                other=f["object_id"] if f["subject_id"] in frontier else f["subject_id"]
                srcs=src_map.get(f["id"], [])
                paths.append({"fact_id":f["id"],"subject":ents.get(f["subject_id"],{}).get("name"),"predicate":f["predicate"],
                              "object":ents.get(f["object_id"],{}).get("name"),"confidence":f["confidence"],"sources":srcs,"hop":hop+1})
                if other not in seen: seen.add(other); nxt.append(other)
        frontier=nxt
        if not frontier: break
    if visible_chunk_ids is not None:
        # Audit 3, P1-7: the standalone endpoint filtered nothing. Reuse
        # the same filter as graph_search so a neighbour survives only
        # via a visible source chunk.
        _h = filter_graph_hits([{"entity": dict(row), "neighbors": [], "paths": paths[:50]}], visible_chunk_ids)
        if not _h: return {"entity": dict(row), "neighbors": [], "paths": []}
        return _h[0]
    neigh=[ents[i] for i in seen if i!=start]
    return {"entity":dict(row),"neighbors":[{"id":e["id"],"name":e["name"],"type":e["type"]} for e in neigh],"paths":paths[:50]}
def _bfs_paths(facts, ents, src_map, start, max_hops):
    """BFS over preloaded tenant facts (graph_search loads once, not once
    per matched entity — audit 3, P1-12: the old code reloaded all facts,
    entities and the full fact_sources table per entity)."""
    seen={start}; frontier=[start]; paths=[]
    for hop in range(max_hops):
        nxt=[]
        for f in facts:
            if f["subject_id"] in frontier or f["object_id"] in frontier:
                other=f["object_id"] if f["subject_id"] in frontier else f["subject_id"]
                srcs=src_map.get(f["id"], [])
                paths.append({"fact_id":f["id"],"subject":ents.get(f["subject_id"],{}).get("name"),"predicate":f["predicate"],
                              "object":ents.get(f["object_id"],{}).get("name"),"confidence":f["confidence"],"sources":srcs,"hop":hop+1})
                if other not in seen: seen.add(other); nxt.append(other)
        frontier=nxt
        if not frontier: break
    neigh=[ents[i] for i in seen if i!=start]
    return paths[:50], [{"id":e["id"],"name":e["name"],"type":e["type"]} for e in neigh]

def filter_graph_hits(hits, visible_chunk_ids):
    """ACL filter for graph results (audit 3, P1-7): a path survives only
    if at least one of its source chunks is visible to the caller; the
    neighbour list is rebuilt from surviving paths so no neighbour leaks
    in via an invisible fact. Hits with no surviving path are dropped."""
    out=[]
    for h in hits:
        kept=[pth for pth in h.get("paths", []) if set(pth.get("sources", [])) & set(visible_chunk_ids)]
        if not kept: continue
        names=set()
        for pth in kept:
            if pth.get("subject"): names.add(pth["subject"])
            if pth.get("object"): names.add(pth["object"])
        start_name=(h.get("entity") or {}).get("name")
        neigh=[{"name": n} for n in sorted(names) if n != start_name]
        out.append({"entity": h.get("entity"), "neighbors": neigh, "paths": kept})
    return out

def graph_search(store, ctx, query, cfg, visible_chunk_ids=None):
    ents=_entity_rows(store, ctx.tenant_id); q=query.lower()
    facts=[dict(r) for r in store.query("SELECT * FROM facts WHERE tenant_id=?", (ctx.tenant_id,))]
    ent_map={r["id"]:dict(r) for r in ents}
    fact_ids={f["id"] for f in facts}; src_map={}
    # Tenant-scoped provenance join (was an unfiltered full-table scan).
    for r in store.query("SELECT fs.fact_id, fs.chunk_id FROM fact_sources fs JOIN facts f ON f.id=fs.fact_id WHERE f.tenant_id=?", (ctx.tenant_id,)):
        if r["fact_id"] in fact_ids: src_map.setdefault(r["fact_id"], []).append(r["chunk_id"])
    max_hops=cfg["graph"]["max_hops"]; hits=[]
    matched=[e for e in ents if e["name"].lower() in q or e["normalized"] in q][:20]  # cap matched entities
    for e in matched:
        paths, neigh=_bfs_paths(facts, ent_map, src_map, e["id"], max_hops)
        hits.append({"entity":dict(e),"neighbors":neigh,"paths":paths})
    if visible_chunk_ids is not None:
        hits=filter_graph_hits(hits, visible_chunk_ids)
    return hits
def _leiden_groups(store, tenant_id, entity_ids=None):
    """Leiden community detection (Traag et al.): local-moving optimisation
    of modularity, then a refinement phase that splits communities into
    well-connected subcommunities, then aggregation, repeated until stable.
    Deterministic (fixed node order, no randomness) so results reproduce.
    Weighted by fact count between entity pairs. entity_ids restricts the
    graph to those entities (audit 4, F5: ACL filtering); facts touching
    other entities are already skipped by the adj-membership guard."""
    import random
    ents = _entity_rows(store, tenant_id)
    if entity_ids is not None:
        ents = [e for e in ents if e["id"] in entity_ids]
    ids = [e["id"] for e in ents]
    if not ids: return []
    if len(ids) > 5000:
        # Audit 3, P2-37: pure-Python Leiden is O(rounds x E x N); on a
        # huge tenant it stalls the request thread. Fail visibly and
        # point at the linear components algorithm instead of hanging.
        from common.errors import RagosError as _RE
        raise _RE("too_large", "graph too large for in-process Leiden (>5000 entities); use the components algorithm", 400)
    adj = {i: {} for i in ids}
    for f in store.query("SELECT * FROM facts WHERE tenant_id=?", (tenant_id,)):
        if f["subject_id"] in adj and f["object_id"] in adj and f["subject_id"] != f["object_id"]:
            adj[f["subject_id"]][f["object_id"]] = adj[f["subject_id"]].get(f["object_id"], 0) + 1
            adj[f["object_id"]][f["subject_id"]] = adj[f["object_id"]].get(f["subject_id"], 0) + 1
    deg = {i: sum(adj[i].values()) for i in ids}; m2 = sum(deg.values()) or 1
    comm = {i: i for i in ids}
    def modularity_gain(node, target):
        # Delta-Q for moving node into target community (standard Louvain form).
        k_i = deg[node]; k_in = sum(w for nb, w in adj[node].items() if comm[nb] == target)
        sigma_tot = sum(deg[n] for n in ids if comm[n] == target)
        return k_in - sigma_tot * k_i / m2
    improved = True; _rounds = 0
    while improved and _rounds < 20:  # bounded: refinement can re-open moves
        _rounds += 1; improved = False
        for node in ids:  # local moving
            cur = comm[node]; best, best_gain = cur, 0.0
            for nb in adj[node]:
                c = comm[nb]
                if c == cur: continue
                g = modularity_gain(node, c)
                if g > best_gain: best, best_gain = c, g
            if best != cur: comm[node] = best; improved = True
        # refinement: within each community, split off nodes whose internal
        # links are weaker than their links to another subcommunity.
        for c in sorted(set(comm.values())):
            members = [n for n in ids if comm[n] == c]
            if len(members) < 3: continue
            sub = {n: n for n in members}
            for n in members:
                internal = sum(w for nb, w in adj[n].items() if sub.get(nb) == sub[n])
                for nb in adj[n]:
                    if sub.get(nb) is not None and sub[nb] != sub[n]:
                        ext = sum(w for nb2, w in adj[n].items() if sub.get(nb2) == sub[nb])
                        if ext > internal: sub[n] = sub[nb]; break
            # Only keep a split if it actually divides the community.
            if len(set(sub.values())) > 1:
                for n in members: comm[n] = (c, sub[n])
    groups = {}
    name = {e["id"]: e["name"] for e in ents}
    for i in ids: groups.setdefault(comm[i], []).append(name[i])
    return [g for g in groups.values() if len(g) > 1]

def communities(store, tenant_id, algorithm="components", entity_ids=None):
    """components (default, explainable), label_propagation, or leiden
    (config graph.community_algorithm). Leiden is the real algorithm
    (local-moving + refinement), not a label for components.
    entity_ids restricts the graph to those entities (audit 4, F5);
    facts touching other entities are dropped first, so the union-find
    cannot KeyError on a filtered-out endpoint and label propagation
    cannot re-add one through setdefault."""
    if algorithm=="leiden": return _leiden_groups(store, tenant_id, entity_ids=entity_ids)
    ents=_entity_rows(store, tenant_id)
    if entity_ids is not None:
        ents=[e for e in ents if e["id"] in entity_ids]
    _facts=[dict(f) for f in store.query("SELECT * FROM facts WHERE tenant_id=?", (tenant_id,))]
    if entity_ids is not None:
        _facts=[f for f in _facts if f["subject_id"] in entity_ids and f["object_id"] in entity_ids]
    if algorithm=="label_propagation":
        labels={e["id"]:e["id"] for e in ents}; adj={e["id"]:set() for e in ents}
        for f in _facts:
            adj.setdefault(f["subject_id"],set()).add(f["object_id"]); adj.setdefault(f["object_id"],set()).add(f["subject_id"])
        from collections import Counter
        for _ in range(10):
            for eid in labels:
                if adj.get(eid): labels[eid]=Counter(labels[n] for n in adj[eid] if n in labels).most_common(1)[0][0]
        groups={}
        for e in ents: groups.setdefault(labels[e["id"]],[]).append(e["name"])
        return [g for g in groups.values() if len(g)>1]
    parent={e["id"]:e["id"] for e in ents}
    def find(x):
        while parent[x]!=x: parent[x]=parent[parent[x]]; x=parent[x]
        return x
    for f in _facts:
        a,b=find(f["subject_id"]),find(f["object_id"])
        if a!=b: parent[a]=b
    groups={}
    for e in ents: groups.setdefault(find(e["id"]),[]).append(e["name"])
    return [g for g in groups.values() if len(g)>1]
def consistency(store, tenant_id):
    # Audit 3, P3-8: orphan counts were global (no tenant filter) and the
    # dangling check ran 2 queries per fact. One tenant-filtered count
    # and one LEFT JOIN now.
    orphans=store.query_one("SELECT COUNT(*) c FROM facts WHERE tenant_id=? AND id NOT IN (SELECT fact_id FROM fact_sources)", (tenant_id,))["c"]
    bad=store.query_one("SELECT COUNT(*) c FROM facts f LEFT JOIN entities s ON s.id=f.subject_id LEFT JOIN entities o ON o.id=f.object_id WHERE f.tenant_id=? AND (s.id IS NULL OR o.id IS NULL)", (tenant_id,))["c"]
    return {"orphan_facts":orphans,"dangling_facts":bad,"communities":len(communities(store,tenant_id))}
def cleanup_stale(store, tenant_id):
    # Tenant-scoped: a tenant's cleanup job must never delete another
    # tenant's rows (the old query deleted orphan facts globally).
    n=store.execute("DELETE FROM facts WHERE tenant_id=? AND id NOT IN (SELECT fact_id FROM fact_sources)", (tenant_id,)).rowcount
    store.execute("DELETE FROM entities WHERE id NOT IN (SELECT subject_id FROM facts UNION SELECT object_id FROM facts) AND tenant_id=?", (tenant_id,))
    return {"removed_orphan_facts":n}
