"""Cross-encoder reranking via an external rerank service (Tier 3 plug-in).
Supported response shapes (parsed flexibly, never assumed):
- Cohere-style: {"results": [{"index": i, "relevance_score": s}]}
- TEI-style: [{"index": i, "score": s}] or [{"score": s}] in document order
- OpenAI-style rerank: {"data": [{"index": i, "score": s}]}
The service URL and model come from config advanced.cross_encoder_url /
advanced.cross_encoder_model; the API key, if any, comes from the
RAGOS_RERANKER_API_KEY environment variable at call time — it is never
stored in config, the database, or logs. If no URL is configured, rerank()
returns status 'not_configured' and the caller keeps its original order.
On a provider error, rerank() raises (the caller falls back visibly and
records the fallback, it does not silently present un-reranked results as
cross-encoder results)."""
from __future__ import annotations
import json, os, urllib.request

def cross_rerank(query, candidates, cfg):
    """candidates: list of dicts with 'text'. Returns (scores_by_index, status)."""
    url = (cfg.get("advanced", {}).get("cross_encoder_url") or "").strip()
    if not url:
        return None, "not_configured"
    model = cfg.get("advanced", {}).get("cross_encoder_model", "")
    payload = {"model": model, "query": query, "documents": [c.get("text", "") for c in candidates]}
    headers = {"Content-Type": "application/json"}
    key = os.environ.get("RAGOS_RERANKER_API_KEY", "")
    if key: headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r: data = json.load(r)
    scores = {}
    if isinstance(data, dict) and "results" in data:
        for item in data["results"]: scores[int(item["index"])] = float(item.get("relevance_score", item.get("score", 0)))
    elif isinstance(data, dict) and "data" in data:
        for item in data["data"]: scores[int(item["index"])] = float(item.get("score", 0))
    elif isinstance(data, list):
        for i, item in enumerate(data): scores[int(item.get("index", i))] = float(item.get("score", item.get("relevance_score", 0)))
    else:
        raise ValueError("unrecognised reranker response shape")
    return scores, "cross_encoder"
