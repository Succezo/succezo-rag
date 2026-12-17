"""Persistent job queue (Tier 3 completion). Jobs are rows in the jobs
table, not in-memory work: a job created by POST /api/v1/jobs stays
'pending' in SQLite until a worker claims it, and a server restart
re-queues jobs that were 'running' instead of losing them. Claiming is
atomic (UPDATE ... WHERE status='pending', rowcount checked), so two
workers can never run the same job. The server runs an in-process poller
thread; scripts/job_worker.py runs the same loop out of process.

Audit 3 job-integrity fixes:
- Jobs run as their CREATOR (live role from the users table), never as
  a blanket admin context, and the creator must still hold the kind's
  permission at execution time; a deleted creator fails the job instead
  of falling back to a system+admin context.
- Unknown kinds fail with unknown_kind instead of silently running the
  destructive graph-cleanup default branch.
- Retries use exponential backoff (next_run_at) and fail fast on
  permanent errors (validation/not-found/bad params); retry detail
  keeps full params (needed to re-execute) while terminal detail keeps
  only redacted params (content never persists in a terminal record).
- Creation params live in the jobs.params column; detail is the working
  store while running and the result record when terminal. Old rows
  without params fall back to detail.
- Heartbeat fencing: try_claim stamps started_at/heartbeat_at, and the
  poller refreshes the heartbeat while a job runs, so reset_interrupted
  only re-queues jobs whose heartbeat is stale (a live long job is never
  stolen by a second worker starting up).

Audit 4, P1 (job liveness): a job wedged on a slow provider used to
sit in 'running' forever — no timeout, running jobs uncancellable,
and the heartbeat (which refreshes for as long as run_job executes)
masked the stuck job from reset_interrupted, whose stale-only rule
never fired. run_job now enforces jobs.max_job_seconds (default
1800) via a daemon worker thread + join; on timeout the job is
marked failed, but ONLY if still 'running' (rowcount-guarded), and
every terminal write in _run_job_inner carries the same guard, so a
late completion can never overwrite a timeout/cancel verdict. The
cancel route likewise accepts 'running' jobs (force-cancel). Caveat,
stated plainly: Python cannot kill a thread, so a timed-out or
cancelled job's thread keeps running to completion; its intermediate
effects (e.g. an ingest's inserts) may still land after the verdict.
The timeout bounds the operator-visible stuck state; it does not roll
back work. The poller stays sequential by design (a worker pool would
need a multi-job heartbeat + a thread-safety audit of the single-
connection Store); the timeout bounds head-of-line blocking to
max_job_seconds, and POST /jobs already runs one immediate thread
beside the poller.
"""
from __future__ import annotations
import json, os, time, threading
from common.errors import RagosError
from common.util import now_iso

# Permission per job kind, mirroring the sync route for the same work:
# graph_cleanup sync is admin-only; evals sync needs admin_read;
# graph_reports/raptor/ingest sync need upload; kb_export is a read.
KIND_PERMS = {"graph_cleanup": None, "evals": "admin_read", "graph_reports": "upload",
              "raptor": "upload", "ingest": "upload", "kb_export": "query",
              "retrieval_tune": None, "connector_sync": "upload"}
BACKOFF_SECONDS = [10, 30]  # after attempt 1 and 2 (attempt 3 is terminal)

_HEARTBEAT = {"job_id": None}
_HEARTBEAT_LOCK = threading.Lock()

def _redacted(params):
    return {k: v for k, v in (params or {}).items() if k not in ("content_b64", "content_text")}

def try_claim(store, job_id):
    cur = store.execute("UPDATE jobs SET status=?, updated_at=?, started_at=?, heartbeat_at=? WHERE id=? AND status='pending'",
                        ("running", now_iso(), now_iso(), now_iso(), job_id))
    return cur.rowcount == 1

def reset_interrupted(store):
    """On startup: re-queue jobs left 'running' by a crash/restart — but
    ONLY stale ones. A job with a fresh heartbeat is alive (possibly in
    another worker process); re-queueing it would duplicate execution.
    Pre-heartbeat rows (NULL heartbeat) are re-queued only if untouched
    for over an hour, so an upgrade never steals a just-started job.
    Creation params in 'detail' MUST be preserved: the old code overwrote
    detail with a note, so re-queued jobs lost kb_id/title/doc_id."""
    rows = store.query("SELECT id, detail, params, heartbeat_at, updated_at FROM jobs WHERE status='running'")
    now = time.time()
    requeued = 0
    for r in rows:
        hb = r["heartbeat_at"]; stale = False
        if hb:
            try:
                import datetime as _dt
                _hb = _dt.datetime.strptime(hb, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc).timestamp()
                stale = (now - _hb) > 120
            except Exception: stale = True
        else:
            try:
                import datetime as _dt
                _up = _dt.datetime.strptime(r["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc).timestamp()
                stale = (now - _up) > 3600
            except Exception: stale = True
        if not stale: continue
        try: _params = json.loads(r["params"] or r["detail"] or "{}")
        except Exception: _params = {}
        if not isinstance(_params, dict): _params = {}
        _params["_interrupted_note"] = "interrupted by restart, re-queued"
        store.execute("UPDATE jobs SET status=?, detail=?, params=?, updated_at=? WHERE id=?",
                      ("pending", json.dumps(_params), json.dumps(_params), now_iso(), r["id"]))
        requeued += 1
    return requeued

def _heartbeat_loop(store, interval=30):
    while True:
        time.sleep(interval)
        with _HEARTBEAT_LOCK: jid = _HEARTBEAT["job_id"]
        if jid:
            try: store.execute("UPDATE jobs SET heartbeat_at=? WHERE id=? AND status='running'", (now_iso(), jid))
            except Exception: pass

def run_job(store, cfg, embedder, artifacts_dir, root_dir, job_id):
    """Execute one claimed job to done/failed, bounded by a wall-clock
    timeout (audit 4, P1). Returns its final status."""
    try: _timeout = float((cfg.get("jobs") or {}).get("max_job_seconds", 1800))
    except Exception: _timeout = 1800
    if not _timeout or _timeout <= 0: _timeout = 1800
    _done = threading.Event(); _result = {}
    def _target():
        try: _result["status"] = _run_job_inner(store, cfg, embedder, artifacts_dir, root_dir, job_id)
        except Exception as _e: _result["error"] = str(_e)[:300]
        finally: _done.set()
    threading.Thread(target=_target, daemon=True).start()
    if _done.wait(timeout=_timeout): return _result.get("status", "failed")
    # Timeout: fail the job ONLY if it is still running. If it finished
    # between the join timeout and this UPDATE, the guarded UPDATE
    # affects 0 rows and the re-read below reports the true status.
    cur = store.execute("UPDATE jobs SET status=?, detail=?, updated_at=?, attempts=attempts+1 WHERE id=? AND status='running'",
                        ("failed", json.dumps({"error": f"timeout: job exceeded max_job_seconds ({_timeout:g}s)"}), now_iso(), job_id))
    if cur.rowcount == 1:
        with _HEARTBEAT_LOCK:
            if _HEARTBEAT["job_id"] == job_id: _HEARTBEAT["job_id"] = None
        return "failed"
    _row = store.query_one("SELECT status FROM jobs WHERE id=?", (job_id,))
    return _row["status"] if _row else "failed"

def _run_job_inner(store, cfg, embedder, artifacts_dir, root_dir, job_id):
    """Execute one claimed job to done/failed. Returns its final status.
    Every terminal write is guarded with AND status='running', so a
    timeout or force-cancel verdict (see run_job) can never be
    overwritten by this job's late completion."""
    row = store.query_one("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not row: return "not_found"
    if row["status"] != "running": return "invalid_state"  # audit 3, P3-10: never re-run a done/failed job
    kind, tenant = row["kind"], row["tenant_id"]
    try: params = json.loads(row["params"] or row["detail"] or "{}")
    except Exception: params = {}
    if not isinstance(params, dict): params = {}
    from security.auth import AuthContext as _AC
    # Creator-role execution (audit 3, P1-18): no system+admin fallback.
    _user = store.query_one("SELECT * FROM users WHERE id=?", (row["user_id"],)) if row["user_id"] else None
    if not _user:
        store.execute("UPDATE jobs SET status=?, detail=?, updated_at=? WHERE id=? AND status='running'",
                      ("failed", json.dumps({**_redacted(params), "error": "creator_not_found", "attempts": (row["attempts"] or 0) + 1}), now_iso(), job_id))
        return "failed"
    # v1.21 RBAC: a disabled creator's jobs must not keep running —
    # without this, a recurring connector sync created by an admin
    # would keep pulling external data after the account was
    # disabled. Sign-in already blocks disabled accounts; job
    # execution is the second place the check belongs.
    if "disabled" in _user.keys() and _user["disabled"]:
        store.execute("UPDATE jobs SET status=?, detail=?, updated_at=? WHERE id=? AND status='running'",
                      ("failed", json.dumps({**_redacted(params), "error": "creator_disabled", "attempts": (row["attempts"] or 0) + 1}), now_iso(), job_id))
        return "failed"
    _ctx = _AC(_user["id"], _user["username"], _user["role"], tenant)
    _perm = KIND_PERMS.get(kind, "upload")
    if _perm is None:
        if not _ctx.is_admin():
            store.execute("UPDATE jobs SET status=?, detail=?, updated_at=? WHERE id=? AND status='running'",
                          ("failed", json.dumps({**_redacted(params), "error": "permission_revoked", "attempts": (row["attempts"] or 0) + 1}), now_iso(), job_id))
            return "failed"
    elif not _ctx.can(_perm):
        store.execute("UPDATE jobs SET status=?, detail=?, updated_at=? WHERE id=? AND status='running'",
                      ("failed", json.dumps({**_redacted(params), "error": "permission_revoked", "attempts": (row["attempts"] or 0) + 1}), now_iso(), job_id))
        return "failed"
    try:
        if kind == "kb_export":
            from knowledge_bases.kb import export_kb as _ex
            out = _ex(store, _ctx, params.get("kb_id", ""))
            if not out: raise RagosError("not_found", "kb not found", 404)
            # Audit 3, P1-22: the old kb_export job reduced the export to
            # a document count and discarded it. Persist the export as a
            # tenant-scoped artifact the creator can retrieve via
            # GET /api/v1/jobs/<id>/result.
            _adir = os.path.join(artifacts_dir, tenant); os.makedirs(_adir, exist_ok=True)
            _af = os.path.join(_adir, f"job_{job_id}_kb_export.json")
            with open(_af, "w") as _fh: json.dump(out, _fh)
            detail = json.dumps({**_redacted(params), "documents": len(out["documents"]), "kb": out["kb"]["name"], "result_ref": f"job_{job_id}_kb_export.json"})
        elif kind == "evals":
            from observability.metrics import run_evals as _ev
            golden = json.load(open(os.path.join(root_dir, "evals", "golden.json"))) if os.path.exists(os.path.join(root_dir, "evals", "golden.json")) else []
            detail = json.dumps({**_redacted(params), "result": _ev(store, cfg, embedder, _ctx, golden)})
        elif kind == "connector_sync":
            from connectors.sync import run_connector_sync as _cs
            detail = json.dumps({**_redacted(params), "result": _cs(store, cfg, embedder, artifacts_dir, _ctx, params["connector_id"], chain_depth=params.get("chain_depth", 0), current_job_id=job_id)})
        elif kind == "ingest":
            import base64 as _b64
            from ingestion.pipeline import ingest as _ing
            from administration.config_api import effective_config as _ec
            from ingestion.transform_profiles import get_profile as _gp
            from ingestion.transform import validate_cleaning_opts as _vco
            _data = _b64.b64decode(params["content_b64"], validate=True) if params.get("content_b64") else params.get("content_text", "").encode()
            _cfg = _ec(store, cfg, tenant)  # tenant effective config, so the flush uses the tenant's cache settings
            # v1.18: same resolution as the route (profile, then
            # cleaning overrides); validated at creation, so a
            # missing profile here is a hard failure, not a retry.
            _tf_opts = dict(_cfg.get("cleaning") or {})
            _tf_prof = None
            if params.get("transform_profile"):
                _prow = _gp(store, tenant, params["transform_profile"], _ctx.user_id)
                if not _prow:
                    raise RagosError("not_found", f"unknown transform profile: {params['transform_profile']}", 404)
                _tf_opts = dict(_prow["options"])
                _tf_prof = {"name": _prow["name"], "version": _prow["version"]}
            if params.get("cleaning") is not None:
                _tf_opts.update(_vco(params["cleaning"]))
            _res = _ing(store, _cfg, embedder, artifacts_dir, _ctx, params["title"], params.get("format", "txt"), _data, params.get("metadata"), params.get("acl_roles"), params.get("acl_users"), kb_id=params.get("kb_id"), chunk_method=params.get("chunk_method"),
                        transform={"profile": _tf_prof, "options": _tf_opts})
            detail = json.dumps({**_redacted(params), "result": _res})
        elif kind == "graph_reports":
            from graph.reports import generate_community_reports as _gcr
            _reps = _gcr(store, tenant, cfg["graph"].get("community_algorithm", "components"))
            detail = json.dumps({**_redacted(params), "result": {"reports": len(_reps)}})
        elif kind == "raptor":
            from indexing.raptor import build_raptor as _br
            _out = _br(store, cfg, embedder, _ctx, params["doc_id"])
            detail = json.dumps({**_redacted(params), "result": {"clusters": len(_out["clusters"])}})
        elif kind == "graph_cleanup":
            from graph.query import cleanup_stale as _cl
            detail = json.dumps({**_redacted(params), "result": _cl(store, tenant)})
        elif kind == "retrieval_tune":
            # Retrieval-efficiency loop, async form: same bounded rules as
            # the synchronous tuning endpoint; the run row (with before/
            # after config) is the durable record, retrievable via the
            # tuning list and reversible via its rollback endpoint.
            from access.efficiency import run_tuning as _rt
            _run = _rt(store, cfg, tenant, created_by=_ctx.user_id,
                       window_days=params.get("window_days", 30),
                       min_events=params.get("min_events", 30))
            detail = json.dumps({**_redacted(params), "result": {
                "run_id": _run["id"], "status": _run["status"],
                "changes": json.loads(_run["changes_json"] or "{}")}})
        else:
            raise RagosError("unknown_kind", f"unknown job kind: {kind}", 400)
        _cur = store.execute("UPDATE jobs SET status=?, detail=?, updated_at=? WHERE id=? AND status='running'", ("done", detail, now_iso(), job_id))
        if _cur.rowcount != 1:
            # Timeout or force-cancel landed first: this completion is
            # superseded. No completion webhook — the job did not
            # complete under its own verdict.
            return "superseded"
        # Enterprise pack (v1.15): job completion webhook (best effort).
        try:
            from administration.enterprise import dispatch as _disp
            _disp(store, tenant, "job_completed", {"job_id": job_id, "kind": kind})
        except Exception: pass
        return "done"
    except Exception as e:
        # Audit 3 follow-through: terminal/retry detail used to carry only
        # the message, so "unknown_kind" failures were indistinguishable
        # from other errors in the job list. Prefix the error code.
        _err = f"{e.code}: {e}" if isinstance(e, RagosError) else str(e)[:300]
        _row2 = store.query_one("SELECT attempts FROM jobs WHERE id=?", (job_id,))
        _attempts = (int(_row2["attempts"]) if _row2 and _row2["attempts"] is not None else 0) + 1
        # Fail fast on permanent errors (audit 3, P2-17): validation,
        # not-found and bad-params failures must not burn retries.
        _permanent = isinstance(e, RagosError) and e.status in (400, 404, 409)
        _permanent = _permanent or isinstance(e, (KeyError, ValueError, TypeError))
        if not _permanent and _attempts < 3:
            import datetime as _dt
            _next = (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(seconds=BACKOFF_SECONDS[_attempts - 1])).strftime("%Y-%m-%dT%H:%M:%SZ")
            # Full params preserved (retry must re-execute); error/attempts
            # AFTER params so a previous retry's stale values cannot
            # overwrite the new ones (audit 3, P3-3).
            store.execute("UPDATE jobs SET status=?, detail=?, params=?, updated_at=?, attempts=?, next_run_at=? WHERE id=? AND status='running'",
                          ("pending", json.dumps({**params, "error": _err, "attempts": _attempts}), json.dumps(params), now_iso(), _attempts, _next, job_id))
            return "retrying"
        store.execute("UPDATE jobs SET status=?, detail=?, updated_at=?, attempts=? WHERE id=? AND status='running'",
                      ("failed", json.dumps({**_redacted(params), "error": _err, "attempts": _attempts}), now_iso(), _attempts, job_id))
        return "failed"

def poll_once(store, cfg, embedder, artifacts_dir, root_dir):
    """Claim and run every due pending job once. Returns number completed."""
    now = now_iso()
    rows = store.query("SELECT id FROM jobs WHERE status='pending' AND (next_run_at IS NULL OR next_run_at <= ?) ORDER BY created_at, id", (now,))
    done = 0
    for r in rows:
        if try_claim(store, r["id"]):
            with _HEARTBEAT_LOCK: _HEARTBEAT["job_id"] = r["id"]
            try: run_job(store, cfg, embedder, artifacts_dir, root_dir, r["id"])
            finally:
                with _HEARTBEAT_LOCK: _HEARTBEAT["job_id"] = None
            done += 1
    return done

def poll_loop(store, cfg, embedder, artifacts_dir, root_dir, interval=5, stop=None):
    threading.Thread(target=_heartbeat_loop, args=(store,), daemon=True).start()
    # Audit 4, P3-10: the out-of-process worker used to die mid-job on
    # SIGTERM. poll_once claims jobs atomically and reset_interrupted
    # re-queues them on restart, so this was robustness polish, not
    # data loss — but a drain is cheap: the worker script passes a
    # stop event set by its SIGTERM/SIGINT handler, and the loop exits
    # between jobs (never mid-job) instead of dying inside one.
    while stop is None or not stop.is_set():
        try: poll_once(store, cfg, embedder, artifacts_dir, root_dir)
        except Exception as _e:
            import sys as _sys; _sys.stderr.write(f"job poll error: {_e}\n")
        if stop is not None and stop.is_set(): break
        time.sleep(interval)
