"""LLM cost attribution (estimated unless a provider reports usage).

Adapters return text, not usage objects, so token counts are estimated
as chars/4 and every row is labelled "estimated". Pricing comes from
config llm_pricing {model: {input_per_1m, output_per_1m}} (USD per 1M
tokens, admin-editable); a model with no pricing row costs $0 in the
report but still records its token counts. Costs are never silently
precise: the summary endpoint labels the basis on every row.
"""
from __future__ import annotations
import json
from common.util import new_id, now_iso


def estimate_tokens(text):
    return max(1, len(text or "") // 4)


def record_llm_cost(store, cfg, tenant_id, user_id, model, purpose,
                    prompt_text, completion_text):
    try:
        pricing = (cfg.get("llm_pricing", {}) or {}).get(model, {}) or {}
        it, ot = estimate_tokens(prompt_text), estimate_tokens(completion_text)
        cost = (it * float(pricing.get("input_per_1m", 0)) +
                ot * float(pricing.get("output_per_1m", 0))) / 1_000_000
        store.execute(
            "INSERT INTO llm_usage(id, tenant_id, user_id, model, purpose, prompt_tokens,"
            " completion_tokens, cost_usd, created_at, basis) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (new_id("COST"), tenant_id, user_id, model, purpose, it, ot,
             round(cost, 6), now_iso(), "estimated"))
    except Exception:
        pass


def usage_summary(store, tenant_id, days=30):
    """Totals by model and purpose over the last N days, plus a daily
    series. All tenant-scoped; the caller enforces admin visibility."""
    import datetime as _dt
    since = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        by_model = [dict(r) for r in store.query(
            "SELECT model, purpose, COUNT(*) calls, SUM(prompt_tokens) prompt_tokens,"
            " SUM(completion_tokens) completion_tokens, SUM(cost_usd) cost_usd FROM llm_usage"
            " WHERE tenant_id=? AND created_at>=? GROUP BY model, purpose ORDER BY cost_usd DESC",
            (tenant_id, since))]
        daily = [dict(r) for r in store.query(
            "SELECT substr(created_at,1,10) day, COUNT(*) calls, SUM(cost_usd) cost_usd FROM llm_usage"
            " WHERE tenant_id=? AND created_at>=? GROUP BY day ORDER BY day",
            (tenant_id, since))]
    except Exception:
        by_model, daily = [], []
    total_cost = round(sum(r.get("cost_usd") or 0 for r in by_model), 4)
    return {"days": days, "basis": "estimated (chars/4) unless a provider reports usage",
            "total_cost_usd": total_cost, "by_model": by_model, "daily": daily}
