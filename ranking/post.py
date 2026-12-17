"""Node postprocessors (LlamaIndex/Haystack-style, own code):
- MMR (maximal marginal relevance): greedily pick results balancing relevance
  against diversity, using stored chunk embeddings (cosine). lambda_param
  trades relevance (1.0 = pure relevance) against diversity (0.0).
- LostInTheMiddle / LongContextReorder: reorder so the strongest evidence
  sits at the start and the end of the context, weaker evidence in the
  middle (the middle is where long-context models lose information).
  Both names map to the same documented reorder."""
from __future__ import annotations
from storage.store import unpack_vec
from retrieval.engine import cosine

def mmr_select(store, results, lambda_param=0.5, top_k=None):
    if not results: return []
    top_k = top_k or len(results)
    vecs = {}
    ids = [r["chunk_id"] for r in results]
    for i in range(0, len(ids), 500):
        batch = ids[i:i+500]; ph = ",".join("?" * len(batch))
        for row in store.query(f"SELECT chunk_id, vec FROM embeddings WHERE chunk_id IN ({ph})", tuple(batch)):
            vecs[row["chunk_id"]] = unpack_vec(row["vec"])
    selected, remaining = [], list(results)
    while remaining and len(selected) < top_k:
        best, best_score = None, None
        for r in remaining:
            v = vecs.get(r["chunk_id"])
            div = 0.0
            if v is not None:
                for s in selected:
                    sv = vecs.get(s["chunk_id"])
                    if sv is not None: div = max(div, cosine(v, sv))
            score = lambda_param * r.get("score", 0) - (1 - lambda_param) * div
            if best_score is None or score > best_score: best, best_score = r, score
        selected.append(best); remaining.remove(best)
    return selected

def lost_in_the_middle(results):
    """Sorted desc, then even-indexed items in order followed by odd-indexed
    items reversed: strongest first, second-strongest last, weakest middle."""
    ordered = sorted(results, key=lambda r: -r.get("score", 0))
    evens = ordered[0::2]; odds = ordered[1::2]
    return evens + list(reversed(odds))

def long_context_reorder(results):
    return lost_in_the_middle(results)
