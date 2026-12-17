"""RAPTOR-style hierarchical summaries, in own code.
Clusters are built by greedy embedding-similarity grouping (cosine to the
running cluster centroid, threshold from config advanced.raptor_threshold,
default 0.5) — this is NOT the GMM clustering of the original RAPTOR paper,
and it is labelled as such wherever it is reported. Each cluster gets a
stored deterministic summary (first sentence of each member chunk, truncated)
in the summaries table (scope='raptor', scope_id='<doc_id>:<cluster>'), so
parent retrieval can expand a matching summary back into its child chunks.
Regeneration invalidates the document's old RAPTOR summaries."""
from __future__ import annotations
import json, re, math
from common.util import new_id, now_iso
from storage.store import unpack_vec
from retrieval.engine import cosine

def _first_sentence(text):
    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    return sents[0] if sents else text[:200]

def build_raptor(store, cfg, embedder, ctx, doc_id):
    chunks = [dict(r) for r in store.query("SELECT * FROM chunks WHERE doc_id=? AND tenant_id=? ORDER BY idx", (doc_id, ctx.tenant_id))]
    if not chunks: return {"doc_id": doc_id, "clusters": []}
    vecs = {}
    for i in range(0, len(chunks), 500):
        batch = chunks[i:i+500]; ph = ",".join("?" * len(batch))
        for row in store.query(f"SELECT chunk_id, vec FROM embeddings WHERE chunk_id IN ({ph}) AND model=? AND version=?",
                               tuple(c["id"] for c in batch) + (embedder.name, embedder.version)):
            vecs[row["chunk_id"]] = unpack_vec(row["vec"])
    method = cfg.get("advanced", {}).get("raptor_method", "similarity")
    if method == "gmm":
        clusters = _gmm_clusters(chunks, vecs, cfg)
    else:
        clusters = _similarity_clusters(chunks, vecs, cfg)
    return _store_raptor_clusters(store, ctx, doc_id, chunks, clusters, method)

def _gmm_clusters(chunks, vecs, cfg):
    """Gaussian-mixture clustering (EM, diagonal covariance, deterministic
    k-means++-style seeding with a fixed seed). This is the real GMM of the
    original RAPTOR paper, not the similarity fallback. k = sqrt(n) capped
    at 8, minimum 1; chunks without vectors form singletons."""
    import math, random
    with_vec = [c for c in chunks if vecs.get(c["id"]) is not None]
    if not with_vec: return [{"chunk_ids": [c["id"]]} for c in chunks]
    dim = len(vecs[with_vec[0]["id"]])
    k = max(1, min(8, int(round(math.sqrt(len(with_vec))))))
    rng = random.Random(42)
    centroids = [list(vecs[with_vec[0]["id"]])]
    while len(centroids) < k:
        dists = [min(sum((a - b) ** 2 for a, b in zip(vecs[c["id"]], cen)) for cen in centroids) for c in with_vec]
        total = sum(dists) or 1.0
        pick = rng.random() * total; acc = 0.0; chosen = with_vec[-1]
        for c, d in zip(with_vec, dists):
            acc += d
            if acc >= pick: chosen = c; break
        centroids.append(list(vecs[chosen["id"]]))
    weights = [1.0 / k] * k; var = [[1.0] * dim for _ in range(k)]
    for _ in range(50):
        resp = []
        for c in with_vec:
            v = vecs[c["id"]]; ll = []
            for j in range(k):
                s = 0.0
                for d in range(dim):
                    diff = v[d] - centroids[j][d]; s += diff * diff / (var[j][d] + 1e-6) + math.log(var[j][d] + 1e-6)
                ll.append(math.log(weights[j] + 1e-12) - 0.5 * s)
            mx = max(ll); ex = [math.exp(x - mx) for x in ll]; tot = sum(ex) or 1.0
            resp.append([e / tot for e in ex])
        new_c, new_v, new_w = [], [], []
        for j in range(k):
            nj = sum(r[j] for r in resp) or 1e-9
            new_w.append(nj / len(with_vec))
            cen = [sum(resp[i][j] * vecs[with_vec[i]["id"]][d] for i in range(len(with_vec))) / nj for d in range(dim)]
            new_c.append(cen)
            new_v.append([max(1e-4, sum(resp[i][j] * (vecs[with_vec[i]["id"]][d] - cen[d]) ** 2 for i in range(len(with_vec))) / nj) for d in range(dim)])
        shift = max(abs(a - b) for cj, nj_ in zip(centroids, new_c) for a, b in zip(cj, nj_))
        centroids, var, weights = new_c, new_v, new_w
        if shift < 1e-4: break
    assign = {}
    for i, c in enumerate(with_vec):
        j = max(range(k), key=lambda jj: resp[i][jj]); assign.setdefault(j, []).append(c["id"])
    out = [{"chunk_ids": v} for v in assign.values()]
    have = {cid for cl in out for cid in cl["chunk_ids"]}
    for c in chunks:
        if c["id"] not in have: out.append({"chunk_ids": [c["id"]]})
    return out

def _similarity_clusters(chunks, vecs, cfg):
    thr = cfg.get("advanced", {}).get("raptor_threshold", 0.5)
    clusters = []  # [{centroid, chunk_ids}]
    for c in chunks:
        v = vecs.get(c["id"])
        placed = False
        for cl in clusters:
            if v is not None and cosine(v, cl["centroid"]) >= thr:
                cl["chunk_ids"].append(c["id"]); cl["centroid"] = [x + y for x, y in zip(cl["centroid"], v)]
                placed = True; break
        if not placed:
            clusters.append({"centroid": list(v) if v is not None else [], "chunk_ids": [c["id"]]})
    return clusters

def _store_raptor_clusters(store, ctx, doc_id, chunks, clusters, method):
    # Audit 3, P2-21: invalidate + per-cluster inserts were separate
    # autocommits; wrap in one transaction (see reports regeneration).
    with store.transaction():
        store.execute("UPDATE summaries SET valid=0 WHERE tenant_id=? AND scope='raptor' AND scope_id LIKE ?", (ctx.tenant_id, f"{doc_id}:%"))
        by_id = {c["id"]: c for c in chunks}
        out = []
        for i, cl in enumerate(clusters):
            summary = " ".join(_first_sentence(by_id[cid]["text_content"]) for cid in cl["chunk_ids"])[:2000]
            sid = new_id("SUM")
            store.execute("INSERT INTO summaries VALUES(?,?,?,?,?,?,?,?)",
                          (sid, ctx.tenant_id, "raptor", f"{doc_id}:{i}", summary, json.dumps(cl["chunk_ids"]), now_iso(), 1))
            out.append({"summary_id": sid, "cluster": i, "chunk_ids": cl["chunk_ids"], "summary": summary, "method": "gmm" if method == "gmm" else "similarity_clustered_not_gmm"})
        return {"doc_id": doc_id, "clusters": out}

def list_raptor(store, ctx, doc_id):
    return [{"summary_id": r["id"], "cluster": r["scope_id"].rsplit(":", 1)[-1],
             "summary": r["text_content"], "chunk_ids": json.loads(r["source_chunk_ids"] or "[]")}
            for r in store.query("SELECT * FROM summaries WHERE tenant_id=? AND scope='raptor' AND scope_id LIKE ? AND valid=1 ORDER BY scope_id", (ctx.tenant_id, f"{doc_id}:%"))]

def raptor_query(store, cfg, embedder, ctx, question, top_summaries=3):
    """Retrieve matching RAPTOR summaries (token overlap, deterministic), then
    expand into their child chunks for grounded answering."""
    from common.util import tokenize
    qt = set(tokenize(question))
    summaries = [dict(r) for r in store.query("SELECT * FROM summaries WHERE tenant_id=? AND scope='raptor' AND valid=1", (ctx.tenant_id,))]
    from retrieval.engine import authorized_chunks
    chunks, docs = authorized_chunks(store, ctx); by_id = {c["id"]: c for c in chunks}
    # Audit 3, P1-6 follow-through: summary text is first sentences of
    # chunks; a summary whose chunks are all invisible must not leak.
    summaries = [r for r in summaries if set(json.loads(r["source_chunk_ids"] or "[]")) & set(by_id)]
    scored = sorted(summaries, key=lambda r: -len(qt & set(tokenize(r["text_content"]))))[:top_summaries]
    chunk_ids = list(dict.fromkeys(cid for r in scored for cid in json.loads(r["source_chunk_ids"] or "[]")))
    results = [{"chunk_id": cid, "doc_id": by_id[cid]["doc_id"], "doc_title": docs.get(by_id[cid]["doc_id"], {}).get("title"),
                "section": by_id[cid]["section"], "page": by_id[cid]["page"], "text": by_id[cid]["text_content"],
                "score": 1.0, "coverage": 1.0} for cid in chunk_ids if cid in by_id]
    return {"mode": "raptor", "summaries_used": [{"summary_id": r["id"], "scope_id": r["scope_id"], "summary": r["text_content"][:300]} for r in scored],
            "results": results, "method": "similarity_clustered_not_gmm"}
