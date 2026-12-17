"""Retrieval-efficiency loop: measure, report, tune, roll back.

Retrieval quality decays silently when nobody measures it: new
documents shift the corpus, a reranker setting goes stale, a profile
stops matching the questions. This module closes that loop with
evidence, not vibes:

1. **Measure.** Every retrieval operation records one lightweight event
   (tenant, user, agent, strategy, profile, top_k, returned count,
   result chunk ids, latency, cache hit/miss). Recording never breaks
   retrieval — an event failure is swallowed and logged.
2. **Report.** ``efficiency_report`` aggregates a window (default 30
   days): volume, cache-hit rate, zero-result rate, average and p95
   latency, per-strategy and per-profile breakdowns, chunk/answer
   feedback in the window, and feedback coverage (how many retrievals
   produced at least one user-rated chunk).
3. **Tune.** ``run_tuning`` applies only bounded, reversible,
   rule-based adjustments to the tenant's retrieval config — and only
   when the sample is big enough (default >= 30 events) to mean
   anything. Every run stores its before/after config, the metrics it
   acted on, and the exact changes, so any tuning can be undone.
4. **Roll back.** ``rollback_tuning`` restores the before-config of an
   applied run.

Tuning rules (thresholds are constants so they can be reasoned about,
not magic hidden in code):

* zero-result rate > 25%  -> widen recall: top_k +2 (cap 20),
  candidate_multiplier +1 (cap 6).
* average latency > 1500 ms -> narrow the candidate fan-out:
  candidate_multiplier -1 (floor 1).
* chunk-feedback net <= -10 in the window -> users keep marking
  results irrelevant, so raise the bar: min_score +0.05 (cap 0.30).

If no rule fires, the run records ``no_change`` — a tuning run that
changes nothing is a successful, honest result, not a failure.
Events older than 90 days are pruned by every tuning run (retention
bound, so the events table cannot grow forever).
"""
from __future__ import annotations
import json
from common.util import new_id, now_iso

MIN_EVENTS_DEFAULT = 30
WINDOW_DAYS_DEFAULT = 30
EVENT_RETENTION_DAYS = 90
ZERO_RATE_THRESHOLD = 0.25
LATENCY_MS_THRESHOLD = 1500.0
FEEDBACK_NET_THRESHOLD = -10


def record_event(store, tenant_id, user_id, agent_id, strategy, profile,
                 top_k, results, latency_ms, cache):
    """One INSERT per retrieval operation. Never raises to the caller."""
    try:
        ids = [r.get("chunk_id") for r in (results or []) if r.get("chunk_id")][:50]
        store.execute(
            "INSERT INTO retrieval_events(tenant_id, user_id, agent_id, strategy, profile,"
            " top_k, returned_count, chunk_ids_json, latency_ms, cache, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (tenant_id, user_id, agent_id, strategy, profile, top_k,
             len(results or []), json.dumps(ids), float(latency_ms or 0), cache, now_iso()))
    except Exception as e:
        import sys
        sys.stderr.write(f"retrieval event dropped: {e}\n")


def _window_start_iso(window_days):
    import datetime
    start = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=window_days)
    return start.strftime("%Y-%m-%dT%H:%M:%SZ")


def _events(store, tenant_id, window_days):
    start = _window_start_iso(window_days)
    return [dict(r) for r in store.query(
        "SELECT * FROM retrieval_events WHERE tenant_id=? AND created_at>=? ORDER BY created_at",
        (tenant_id, start))]


def _p95(values):
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, int(0.95 * len(s)))
    return round(float(s[idx]), 1)


def efficiency_report(store, tenant_id, window_days=30):
    """Aggregate retrieval efficiency for a tenant over a window."""
    try:
        window_days = int(window_days)
    except (TypeError, ValueError):
        window_days = WINDOW_DAYS_DEFAULT
    window_days = max(1, min(window_days, 365))
    events = _events(store, tenant_id, window_days)
    start = _window_start_iso(window_days)
    total = len(events)
    lat = [e["latency_ms"] for e in events if e["latency_ms"] is not None]
    zero = sum(1 for e in events if (e["returned_count"] or 0) == 0)
    hits = sum(1 for e in events if e["cache"] == "hit")
    by_strategy, by_profile = {}, {}
    for e in events:
        for bucket, key in ((by_strategy, e["strategy"] or "unknown"),
                            (by_profile, e["profile"] or "general")):
            b = bucket.setdefault(key, {"count": 0, "zero": 0, "lat_sum": 0.0, "ret_sum": 0})
            b["count"] += 1
            b["zero"] += 1 if (e["returned_count"] or 0) == 0 else 0
            b["lat_sum"] += float(e["latency_ms"] or 0)
            b["ret_sum"] += int(e["returned_count"] or 0)
    for bucket in (by_strategy, by_profile):
        for b in bucket.values():
            b["zero_result_rate"] = round(b["zero"] / b["count"], 4) if b["count"] else 0.0
            b["avg_latency_ms"] = round(b["lat_sum"] / b["count"], 1) if b["count"] else 0.0
            b["avg_returned"] = round(b["ret_sum"] / b["count"], 2) if b["count"] else 0.0
            del b["zero"], b["lat_sum"], b["ret_sum"]
    # Feedback in the window: chunk-level + answer-level.
    fb = store.query_one(
        "SELECT COUNT(*) c, COALESCE(SUM(CASE WHEN relevant=1 THEN 1 ELSE -1 END),0) net,"
        " COALESCE(SUM(CASE WHEN relevant=1 THEN 1 ELSE 0 END),0) pos,"
        " COALESCE(SUM(CASE WHEN relevant=0 THEN 1 ELSE 0 END),0) neg"
        " FROM feedback WHERE tenant_id=? AND created_at>=?", (tenant_id, start))
    ans = store.query_one(
        "SELECT COUNT(*) c, COALESCE(AVG(rating),0) avg FROM answer_feedback"
        " WHERE tenant_id=? AND created_at>=? AND rating IS NOT NULL", (tenant_id, start))
    # Feedback coverage: events whose returned chunks include >=1 rated chunk.
    rated = set()
    all_ids = set()
    for e in events:
        try:
            ids = json.loads(e["chunk_ids_json"] or "[]")
        except Exception:
            ids = []
        all_ids.update(ids)
    for i in range(0, len(all_ids), 500):
        batch = list(all_ids)[i:i + 500]
        if not batch:
            break
        ph = ",".join("?" * len(batch))
        for r in store.query(f"SELECT DISTINCT chunk_id FROM feedback WHERE tenant_id=? AND chunk_id IN ({ph})",
                             (tenant_id, *batch)):
            rated.add(r["chunk_id"])
    covered = 0
    for e in events:
        try:
            ids = json.loads(e["chunk_ids_json"] or "[]")
        except Exception:
            ids = []
        if any(c in rated for c in ids):
            covered += 1
    metrics = {
        "window_days": window_days, "events": total,
        "cache_hit_rate": round(hits / total, 4) if total else 0.0,
        "zero_result_rate": round(zero / total, 4) if total else 0.0,
        "avg_latency_ms": round(sum(lat) / len(lat), 1) if lat else 0.0,
        "p95_latency_ms": _p95(lat),
        "avg_returned": round(sum(e["returned_count"] or 0 for e in events) / total, 2) if total else 0.0,
        "by_strategy": by_strategy, "by_profile": by_profile,
        "feedback": {"chunk_ratings": fb["c"], "chunk_net": fb["net"],
                     "chunk_positive": fb["pos"], "chunk_negative": fb["neg"],
                     "answer_ratings": ans["c"], "answer_avg_rating": round(ans["avg"], 2),
                     "feedback_coverage": round(covered / total, 4) if total else 0.0},
    }
    metrics["recommendations"] = _recommendations(metrics)
    return metrics


def _recommendations(metrics):
    """What the tuning rules WOULD do, without applying anything — so an
    admin can review before running a tuning job."""
    recs = []
    if metrics["events"] < MIN_EVENTS_DEFAULT:
        return [f"insufficient data: {metrics['events']} events in window (need >= {MIN_EVENTS_DEFAULT})"]
    if metrics["zero_result_rate"] > ZERO_RATE_THRESHOLD:
        recs.append("widen recall: raise top_k by 2 and candidate_multiplier by 1 (zero-result rate above 25%)")
    if metrics["avg_latency_ms"] > LATENCY_MS_THRESHOLD:
        recs.append("reduce latency: lower candidate_multiplier by 1 (average latency above 1500 ms)")
    if metrics["feedback"]["chunk_net"] <= FEEDBACK_NET_THRESHOLD:
        recs.append("raise precision bar: raise min_score by 0.05 (chunk feedback net at or below -10)")
    return recs or ["no change recommended: retrieval is within all thresholds"]


def run_tuning(store, cfg, tenant_id, created_by="", window_days=30, min_events=30):
    """Apply the tuning rules to the tenant's retrieval config.
    Returns the recorded run row. Always prunes events older than the
    retention bound, even when the sample is too small to tune."""
    from administration.config_api import effective_config, save_profile
    import datetime
    cutoff = (datetime.datetime.now(datetime.timezone.utc)
              - datetime.timedelta(days=EVENT_RETENTION_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        store.execute("DELETE FROM retrieval_events WHERE tenant_id=? AND created_at<?", (tenant_id, cutoff))
    except Exception:
        pass
    metrics = efficiency_report(store, tenant_id, window_days)
    eff = effective_config(store, cfg, tenant_id)
    before = dict(eff.get("retrieval", {}))
    changes = {}
    status = "no_change"
    if metrics["events"] < min_events:
        status = "insufficient_data"
    else:
        if metrics["zero_result_rate"] > ZERO_RATE_THRESHOLD:
            changes["top_k"] = min(int(before.get("top_k", 8)) + 2, 20)
            changes["candidate_multiplier"] = min(int(before.get("candidate_multiplier", 3)) + 1, 6)
        if metrics["avg_latency_ms"] > LATENCY_MS_THRESHOLD:
            changes["candidate_multiplier"] = max(int(changes.get("candidate_multiplier",
                                                                  before.get("candidate_multiplier", 3))) - 1, 1)
        if metrics["feedback"]["chunk_net"] <= FEEDBACK_NET_THRESHOLD:
            changes["min_score"] = round(min(float(before.get("min_score", 0.0)) + 0.05, 0.30), 3)
        if changes:
            # Drop no-op changes (already at the cap) so a run never
            # claims a change it did not make.
            changes = {k: v for k, v in changes.items() if before.get(k) != v}
            if changes:
                save_profile(store, "tenant", tenant_id, {"retrieval": changes}, "admin")
                status = "applied"
    after = dict(effective_config(store, cfg, tenant_id).get("retrieval", {}))
    rid = new_id("TUNE")
    store.execute(
        "INSERT INTO retrieval_tuning(id, tenant_id, before_json, after_json, metrics_json,"
        " changes_json, status, created_by, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (rid, tenant_id, json.dumps(before), json.dumps(after), json.dumps(metrics),
         json.dumps(changes), status, created_by, now_iso()))
    row = store.query_one("SELECT * FROM retrieval_tuning WHERE id=?", (rid,))
    return dict(row)


def list_tuning(store, tenant_id, limit=20):
    rows = store.query(
        "SELECT * FROM retrieval_tuning WHERE tenant_id=? ORDER BY created_at DESC, id DESC LIMIT ?",
        (tenant_id, max(1, min(int(limit or 20), 100))))
    return [dict(r) for r in rows]


def rollback_tuning(store, cfg, tenant_id, run_id):
    """Restore the before-config of an applied tuning run. Only applied
    runs can be rolled back, and only once."""
    from administration.config_api import save_profile
    row = store.query_one("SELECT * FROM retrieval_tuning WHERE id=? AND tenant_id=?", (run_id, tenant_id))
    if not row:
        return None
    if row["status"] != "applied":
        raise ValueError(f"only an applied tuning run can be rolled back (status: {row['status']})")
    before = json.loads(row["before_json"] or "{}")
    save_profile(store, "tenant", tenant_id, {"retrieval": before}, "admin")
    store.execute("UPDATE retrieval_tuning SET status=? WHERE id=?", ("rolled_back", run_id))
    return {"run_id": run_id, "status": "rolled_back", "restored_retrieval": before}
