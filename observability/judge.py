"""LLM-judge evaluators (LlamaIndex/RAGAS-style, gated by a real provider).
If no model is available, judge() returns status 'not_configured' with null
scores — it never invents a score. When a routed model is available, the
judge prompt asks for a JSON object with faithfulness, relevancy and
correctness in [0,1]; the reply is parsed strictly and any out-of-range or
unparseable reply is reported as an error, not coerced into a score."""
from __future__ import annotations
import json, re
from orchestration.routing import resolve, CB
from providers.adapters import adapter_for

def _parse_judge(text):
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m: return None
    try: d = json.loads(m.group(0))
    except Exception: return None
    out = {}
    for k in ("faithfulness", "relevancy", "correctness"):
        v = d.get(k)
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not (0 <= v <= 1): return None
        out[k] = round(float(v), 4)
    return out

def judge(store, cfg, ctx, question, answer, evidence_texts, model=None, confidential=False):
    routed = resolve(store, cfg, "answer", manual=model, confidential=confidential)
    candidates = [routed["model"]] + routed["fallback"] if routed["model"] else []
    if not candidates:
        return {"status": "not_configured", "faithfulness": None, "relevancy": None, "correctness": None,
                "note": "No routed model available; scores are null, not estimated."}
    prompt = ("Score the answer against the evidence as JSON only: "
              "{\"faithfulness\": 0-1, \"relevancy\": 0-1, \"correctness\": 0-1}. "
              f"Question: {question}\nAnswer: {answer}\nEvidence:\n" + "\n".join(evidence_texts[:8]))
    for cand in candidates:
        if not cand: continue
        try:
            ad = adapter_for(cand["kind"], cand["base_url"])
            text = ad.generate(cand["model_id"], prompt, {"temperature": 0})
            scores = _parse_judge(text)
            if scores is None: return {"status": "unparseable", "faithfulness": None, "relevancy": None, "correctness": None,
                                       "model": cand["model_id"], "raw": text[:500]}
            CB.record_success(cand["model_id"])
            return {"status": "judged", "model": cand["model_id"], **scores}
        except Exception as e:
            CB.record_failure(cand["model_id"]); continue
    return {"status": "provider_failed", "faithfulness": None, "relevancy": None, "correctness": None}
