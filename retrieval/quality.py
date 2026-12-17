"""LLM-assisted retrieval quality: HyDE + LLM query rewriting.

Both features reuse the exact routing the answer pipeline uses
(orchestration.routing.resolve + provider adapters + circuit breaker),
so there is no second model-selection path to drift. Both are
best-effort: no routed model, no provider, a timeout, or an empty
reply all return None, and the caller falls back to the deterministic
path it already had. Nothing here ever raises into retrieval.
"""
from __future__ import annotations


def llm_complete(store, cfg, prompt, max_tokens=512, purpose="aux",
                 tenant_id=None, user_id=None):
    """One routed LLM completion. Returns (text, model_id) or (None, None)."""
    try:
        from orchestration.routing import resolve, CB
        from providers.adapters import adapter_for
        routed = resolve(store, cfg, "answer")
        cands = ([routed["model"]] + routed.get("fallback", [])) if routed.get("model") else []
        for cand in cands:
            if not cand:
                continue
            try:
                ad = adapter_for(cand["kind"], cand["base_url"])
                text = ad.generate(cand["model_id"], prompt,
                                   {**cfg.get("generation", {}), "max_tokens": max_tokens})
                if text and text.strip():
                    CB.record_success(cand["model_id"])
                    if tenant_id:
                        try:
                            from observability.cost import record_llm_cost
                            record_llm_cost(store, cfg, tenant_id, user_id, cand["model_id"],
                                            purpose, prompt, text)
                        except Exception:
                            pass
                    return text.strip(), cand["model_id"]
                CB.record_failure(cand["model_id"])
            except Exception:
                try:
                    CB.record_failure(cand["model_id"])
                except Exception:
                    pass
                continue
    except Exception:
        pass
    return None, None


def hyde_text(store, cfg, question, ctx=None):
    """Hypothetical-document expansion (HyDE): ask the LLM to write a
    short paragraph that would answer the question, then retrieve
    against that paragraph's embedding as well as the question's.
    Returns the paragraph or None (disabled, unconfigured, or failed).
    The paragraph is labelled as hypothetical wherever it is surfaced;
    it is never shown as an answer and never cited."""
    if not cfg.get("retrieval", {}).get("hyde_enabled", False):
        return None
    prompt = ("Write a short paragraph (3-5 sentences) that would directly answer "
              "this question, as if from a reference document. Do not add citations, "
              "headers, or preamble.\nQuestion: " + question)
    text, _ = llm_complete(store, cfg, prompt,
                           max_tokens=cfg["retrieval"].get("hyde_max_tokens", 256),
                           purpose="hyde",
                           tenant_id=getattr(ctx, "tenant_id", None),
                           user_id=getattr(ctx, "user_id", None))
    if not text or len(text) > 4000:
        return None
    return text


def llm_rewrite(store, cfg, question, ctx=None):
    """LLM query rewrite for retrieval: rephrase the question with
    search-friendly terms. Returns the rewrite or None (disabled,
    unconfigured, failed, or degenerate — too long, empty, or a
    verbatim echo with nothing added)."""
    if not cfg.get("retrieval", {}).get("llm_rewrite_enabled", False):
        return None
    prompt = ("Rewrite this question for document retrieval: keep its meaning, "
              "use precise search terms, and return ONLY the rewritten question, "
              "no explanation.\nQuestion: " + question)
    text, _ = llm_complete(store, cfg, prompt, max_tokens=128, purpose="rewrite",
                           tenant_id=getattr(ctx, "tenant_id", None),
                           user_id=getattr(ctx, "user_id", None))
    if not text or len(text) > 1000 or text.strip().lower() == question.strip().lower():
        return None
    return text.strip()
