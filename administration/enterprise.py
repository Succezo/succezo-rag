"""Enterprise pack (v1.15): the capabilities top-tier RAG offerings
(Dify / RAGFlow / Onyx / Cohere-style enterprise tiers) ship that this
system lacked, accumulated into the existing system with its own
flows — no new service, no framework, stdlib only.

1. **API keys** — per-user keys for programmatic access, hashed at
   rest, scoped to a subset of the owner's permissions, optionally
   expiring. A key authenticates exactly like a session token (see
   AuthService.authenticate fallback) but carries its scopes, so a
   key can never do more than its owner, and a scoped key can do
   less. The raw key is shown exactly once, at creation.
2. **User management** — tenant admins list users, change roles and
   disable accounts. Guards: never disable yourself, never demote or
   disable the last active admin; disabling revokes sessions and keys
   immediately (session auth reads the live user row, so the effect
   is instant even for unrevoked tokens — the token check rejects
   disabled accounts outright).
3. **Query observability + analytics** — every /query request is
   logged (question, engine, evidence/citation counts, coverage,
   latency, ok/error) by the server's _send choke point, so all
   engines are covered without touching each engine branch. Admins
   list the log and read aggregates: volume, latency, zero-result
   rate, error rate, per-engine and per-user counts, top questions,
   average citation coverage.
4. **Eval datasets + quality-gate runs** — named question sets with
   must_contain expectations (the shipped golden.json was static and
   unmanageable). A run executes the existing observability run_evals
   (retrieval metrics: recall@5, MRR, nDCG, hit rate, MAP, context
   precision, exact match) under the caller's access policies and
   stores the run, so quality is tracked over time instead of
   asserted once.
5. **Webhooks** — tenant subscriptions (URL + event set + secret)
   with HMAC-SHA256-signed delivery in a background thread, for
   document_ingested, job_completed, eval_completed and
   tuning_applied. Delivery attempts are recorded; a failed delivery
   never fails the event that triggered it. Webhook secrets are the
   second deliberate stored-secret exception (after database
   passwords): a signing secret must be readable to sign, so it is
   stored in the config store and shown only once, at creation —
   list responses carry only a set flag.
6. **Grounding signal** — citation coverage (citations / evidence)
   is recorded per query and aggregated in analytics; the Ask UI
   shows it per answer. It is a measured ratio, never a "confidence
   score" claim.

Deliberately NOT in this pack (see docs/GAP_ENTERPRISE.md): SCIM
provisioning, SAML (OIDC already exists), customer-managed keys,
multi-region deployment, scheduled connector sync, and document
versioning — each needs either an external IdP/service or a storage
redesign, and is documented as the next step rather than faked.

This module imports no other product module (only stdlib + the
shared util) so it cannot create import cycles: the server, the jobs
worker and the pipeline all call into it, never the reverse. Auth
contexts are duck-typed (tenant_id, user_id, is_admin, can).
"""
from __future__ import annotations
import datetime, hashlib, hmac, json, re, secrets, threading, time, urllib.request
from common.util import new_id, now_iso

KNOWN_PERMS = {"read", "query", "graph", "review", "upload", "admin_read", "*"}
WEBHOOK_EVENTS = {"document_ingested", "job_completed", "eval_completed", "tuning_applied"}
MAX_QUESTION_LEN = 500


def _safe_int(value, default, lo, hi):
    """Clamped int for admin list params (audit 4, P2): the old
    int(limit or 50) raised ValueError on non-numeric input, which
    the routes did not catch, so ?limit=abc 500'd. Raises ValueError
    for non-numeric input; the routes map it to a 400."""
    try: v = int(value) if value is not None else default
    except (TypeError, ValueError): raise ValueError("limit must be an integer")
    return max(lo, min(v, hi))


def ensure_tables(store):
    store.execute("""CREATE TABLE IF NOT EXISTS api_keys(
        id TEXT PRIMARY KEY, tenant_id TEXT, user_id TEXT, name TEXT, prefix TEXT,
        key_hash TEXT, scopes_json TEXT, expires_at TEXT, last_used_at TEXT,
        revoked INTEGER DEFAULT 0, created_at TEXT)""")
    store.execute("""CREATE TABLE IF NOT EXISTS query_log(
        id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT, user_id TEXT,
        question TEXT, engine TEXT, results_count INTEGER, citations_count INTEGER,
        coverage REAL, latency_ms REAL, status TEXT, created_at TEXT)""")
    store.execute("""CREATE TABLE IF NOT EXISTS eval_datasets(
        id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, questions_json TEXT,
        created_by TEXT, created_at TEXT)""")
    store.execute("""CREATE TABLE IF NOT EXISTS eval_runs(
        id TEXT PRIMARY KEY, tenant_id TEXT, dataset_id TEXT, status TEXT,
        summary_json TEXT, results_json TEXT, created_by TEXT, created_at TEXT)""")
    store.execute("""CREATE TABLE IF NOT EXISTS webhooks(
        id TEXT PRIMARY KEY, tenant_id TEXT, url TEXT, events_json TEXT,
        secret TEXT, active INTEGER DEFAULT 1, created_by TEXT, created_at TEXT)""")
    store.execute("""CREATE TABLE IF NOT EXISTS webhook_deliveries(
        id INTEGER PRIMARY KEY AUTOINCREMENT, webhook_id TEXT, tenant_id TEXT,
        event TEXT, status TEXT, http_status INTEGER, created_at TEXT)""")


# ---------------------------------------------------------------- API keys
def _key_hash(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def create_api_key(store, ctx, name, scopes, expires_days=None):
    """Create a key for the caller's own account. Scopes must be a
    subset of the caller's permissions (admins may use '*'). Returns
    (public_row, raw_key) — the raw key is never stored and never
    retrievable again."""
    ensure_tables(store)
    if not name or not isinstance(name, str) or len(name) > 128:
        raise ValueError("name must be a non-empty string (max 128 chars)")
    scopes = list(scopes or ["query", "read"])
    for s in scopes:
        if s not in KNOWN_PERMS:
            raise ValueError(f"unknown scope: {s!r}")
    if "*" in scopes and not ctx.is_admin():
        raise ValueError("only admins may create '*' scoped keys")
    if not ctx.is_admin():
        for s in scopes:
            if s != "*" and not ctx.can(s):
                raise ValueError(f"scope {s!r} exceeds your permissions")
    raw = "sk-ragos-" + secrets.token_urlsafe(24)
    kid = new_id("KEY")
    expires = None
    if expires_days is not None:
        # Audit 4, P3: cap expiry at 3650 days — a huge value made an
        # effectively permanent key by accident. A negative value is
        # deliberately NOT clamped: it yields an already-expired key,
        # which grants nothing, and the v1.15 test suite pins exactly
        # that behaviour (test_expiry_and_disabled_owner). Non-integers
        # still raise ValueError -> 400.
        _days = min(int(expires_days), 3650)
        expires = (datetime.datetime.now(datetime.timezone.utc)
                   + datetime.timedelta(days=_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    store.execute("INSERT INTO api_keys VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (kid, ctx.tenant_id, ctx.user_id, name, raw[:12], _key_hash(raw),
                   json.dumps(scopes), expires, None, 0, now_iso()))
    return ({"id": kid, "name": name, "prefix": raw[:12], "scopes": scopes,
             "expires_at": expires, "revoked": 0}, raw)


def list_api_keys(store, ctx):
    """Own keys, or every key in the tenant for admins. Never returns
    a hash or a raw key — only the public prefix."""
    ensure_tables(store)
    if ctx.is_admin():
        rows = store.query("SELECT id, user_id, name, prefix, scopes_json, expires_at, last_used_at, revoked, created_at FROM api_keys WHERE tenant_id=? ORDER BY created_at DESC", (ctx.tenant_id,))
    else:
        rows = store.query("SELECT id, user_id, name, prefix, scopes_json, expires_at, last_used_at, revoked, created_at FROM api_keys WHERE tenant_id=? AND user_id=? ORDER BY created_at DESC", (ctx.tenant_id, ctx.user_id))
    out = []
    for r in rows:
        d = dict(r)
        d["scopes"] = json.loads(d.pop("scopes_json") or "[]")
        d["secret_set"] = True
        out.append(d)
    return out


def revoke_api_key_by_raw(store, ctx, raw):
    """Revoke the API key presented as `raw`, if it belongs to the
    caller. Used by logout (audit 4, F8): logging out with a key must
    invalidate that key, not report success while it stays live.
    Returns True when a key was revoked."""
    ensure_tables(store)
    row = store.query_one("SELECT * FROM api_keys WHERE key_hash=? AND tenant_id=?", (_key_hash(raw), ctx.tenant_id))
    if not row or row["user_id"] != ctx.user_id:
        return False
    store.execute("UPDATE api_keys SET revoked=1 WHERE id=?", (row["id"],))
    return True


def revoke_api_key(store, ctx, key_id):
    """Revoke your own key, or any key in the tenant as admin."""
    ensure_tables(store)
    row = store.query_one("SELECT * FROM api_keys WHERE id=? AND tenant_id=?", (key_id, ctx.tenant_id))
    if not row:
        raise LookupError("api key not found")
    if row["user_id"] != ctx.user_id and not ctx.is_admin():
        raise PermissionError("cannot revoke another user's key")
    store.execute("UPDATE api_keys SET revoked=1 WHERE id=?", (key_id,))
    return {"id": key_id, "revoked": True}


def authenticate_api_key(store, raw):
    """Validate a raw API key. Returns (user_id, username, role,
    tenant_id, scopes) or None. Disabled accounts and expired or
    revoked keys are rejected; last use is recorded."""
    ensure_tables(store)
    row = store.query_one("SELECT * FROM api_keys WHERE key_hash=?", (_key_hash(raw),))
    if not row or row["revoked"]:
        return None
    if row["expires_at"] and row["expires_at"] < now_iso():
        return None
    user = store.query_one("SELECT username, role, tenant_id, disabled FROM users WHERE id=?", (row["user_id"],))
    if not user:
        return None
    try:
        disabled = user["disabled"]
    except Exception:
        disabled = 0
    if disabled:
        return None
    store.execute("UPDATE api_keys SET last_used_at=? WHERE id=?", (now_iso(), row["id"]))
    return (row["user_id"], user["username"], user["role"], user["tenant_id"],
            json.loads(row["scopes_json"] or "[]"))


# ------------------------------------------------------------ user management
def list_users(store, ctx):
    """Tenant users without any credential material (no hashes, no
    salts). Admin-only at the route layer."""
    rows = store.query("SELECT id, username, role, tenant_id, disabled, created_at FROM users WHERE tenant_id=? ORDER BY created_at", (ctx.tenant_id,))
    return [dict(r) for r in rows]


def update_user(store, ctx, user_id, role=None, disabled=None):
    """Change role and/or disabled flag. Guards: cannot change
    yourself, cannot leave the tenant without an active admin.
    Disabling revokes sessions and API keys immediately."""
    from security.auth import ROLES
    row = store.query_one("SELECT * FROM users WHERE id=? AND tenant_id=?", (user_id, ctx.tenant_id))
    if not row:
        raise LookupError("user not found")
    if user_id == ctx.user_id:
        raise ValueError("cannot change your own role or disabled flag (use another admin)")
    if role is not None and role not in ROLES:
        raise ValueError(f"unknown role: {role!r}")
    cur_role = row["role"]
    try:
        cur_disabled = bool(row["disabled"])
    except Exception:
        cur_disabled = False
    new_role = role if role is not None else cur_role
    new_disabled = cur_disabled if disabled is None else bool(disabled)
    # Audit 4, P2 (F9): the last-admin guard and the update were
    # separate autocommits, so two concurrent demotes could both pass
    # the count check and strand a tenant with zero admins. The check
    # and the writes now run in one BEGIN IMMEDIATE transaction, so
    # the second demote re-reads the count after the first commits
    # and is refused.
    with store.transaction():
        if cur_role == "admin" and (new_role != "admin" or new_disabled):
            others = store.query_one("SELECT COUNT(*) c FROM users WHERE tenant_id=? AND role='admin' AND id<>? AND (disabled IS NULL OR disabled=0)", (ctx.tenant_id, user_id))
            if not others or others["c"] < 1:
                raise ValueError("cannot demote or disable the last active admin")
        if role is not None:
            store.execute("UPDATE users SET role=? WHERE id=?", (new_role, user_id))
        if disabled is not None:
            store.execute("UPDATE users SET disabled=? WHERE id=?", (1 if new_disabled else 0, user_id))
        if new_disabled:
            store.execute("DELETE FROM auth_tokens WHERE user_id=?", (user_id,))
            store.execute("UPDATE api_keys SET revoked=1 WHERE user_id=?", (user_id,))
    return {"id": user_id, "role": new_role, "disabled": new_disabled}


# ------------------------------------------------------- observability / analytics
def log_query(store, tenant_id, user_id, question, engine, results_count,
              citations_count, coverage, latency_ms, status):
    ensure_tables(store)
    store.execute("INSERT INTO query_log(tenant_id, user_id, question, engine, results_count, citations_count, coverage, latency_ms, status, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (tenant_id, user_id, (question or "")[:MAX_QUESTION_LEN], engine,
                   results_count, citations_count, coverage, latency_ms, status, now_iso()))
    # Audit 4, P3: the query log was unbounded. Keep the latest 10,000
    # entries per tenant; older rows are pruned on insert (cheap: one
    # indexed DELETE, same pattern as the webhook-delivery cap).
    store.execute("DELETE FROM query_log WHERE tenant_id=? AND id NOT IN (SELECT id FROM query_log WHERE tenant_id=? ORDER BY id DESC LIMIT 10000)",
                  (tenant_id, tenant_id))


def list_query_log(store, ctx, limit=50, user_id=None, status=None):
    ensure_tables(store)
    limit = _safe_int(limit, 50, 1, 200)
    sql = "SELECT * FROM query_log WHERE tenant_id=?"
    args = [ctx.tenant_id]
    if user_id:
        sql += " AND user_id=?"; args.append(user_id)
    if status:
        sql += " AND status=?"; args.append(status)
    sql += " ORDER BY id DESC LIMIT ?"; args.append(limit)
    return [dict(r) for r in store.query(sql, tuple(args))]


def analytics(store, ctx, window_days=30):
    """Aggregates over the query log window. All rates are over the
    queries actually logged in the window — never over all time
    unless the window says so."""
    ensure_tables(store)
    days = _safe_int(window_days, 30, 1, 365)
    cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = store.query("SELECT * FROM query_log WHERE tenant_id=? AND created_at>=?", (ctx.tenant_id, cutoff))
    rows = [dict(r) for r in rows]
    total = len(rows)
    ok = [r for r in rows if r["status"] == "ok"]
    lat = [r["latency_ms"] for r in rows if r["latency_ms"] is not None]
    cov = [r["coverage"] for r in rows if r["coverage"] is not None]
    by_engine, by_user, by_q = {}, {}, {}
    for r in rows:
        by_engine[r["engine"] or "standard"] = by_engine.get(r["engine"] or "standard", 0) + 1
        by_user[r["user_id"] or ""] = by_user.get(r["user_id"] or "", 0) + 1
        q = (r["question"] or "")[:120]
        by_q[q] = by_q.get(q, 0) + 1
    return {
        "window_days": days, "queries": total,
        "avg_latency_ms": round(sum(lat) / len(lat), 1) if lat else None,
        "zero_result_rate": round(sum(1 for r in ok if not r["results_count"]) / max(len(ok), 1), 4) if ok else None,
        "error_rate": round(sum(1 for r in rows if r["status"] != "ok") / max(total, 1), 4) if total else None,
        "avg_citation_coverage": round(sum(cov) / len(cov), 4) if cov else None,
        "by_engine": dict(sorted(by_engine.items(), key=lambda kv: -kv[1])),
        "by_user": dict(sorted(by_user.items(), key=lambda kv: -kv[1])[:10]),
        "top_questions": dict(sorted(by_q.items(), key=lambda kv: -kv[1])[:10]),
    }


# ------------------------------------------------------------------ eval datasets
def create_dataset(store, ctx, name, questions):
    """A named quality gate: questions with must_contain substrings
    (and optional expected answers). Validation happens here so a
    malformed dataset can never be stored and then fail a run."""
    ensure_tables(store)
    if not name or not isinstance(name, str) or len(name) > 128:
        raise ValueError("name must be a non-empty string (max 128 chars)")
    if not isinstance(questions, list) or not questions:
        raise ValueError("questions must be a non-empty list")
    clean = []
    for q in questions:
        if not isinstance(q, dict) or not q.get("question"):
            raise ValueError("each question needs a 'question' string")
        mc = q.get("must_contain", [])
        if not isinstance(mc, list) or not all(isinstance(s, str) for s in mc):
            raise ValueError("must_contain must be a list of strings")
        clean.append({"question": q["question"], "must_contain": mc,
                      "expected": q.get("expected", ""), "kb_id": q.get("kb_id") or None})
    did = new_id("EVAL")
    store.execute("INSERT INTO eval_datasets VALUES(?,?,?,?,?,?)",
                  (did, ctx.tenant_id, name, json.dumps(clean), ctx.user_id, now_iso()))
    return {"id": did, "name": name, "questions": clean}


def list_datasets(store, ctx):
    ensure_tables(store)
    out = []
    for r in store.query("SELECT * FROM eval_datasets WHERE tenant_id=? ORDER BY created_at DESC", (ctx.tenant_id,)):
        d = dict(r)
        d["questions"] = json.loads(d.pop("questions_json") or "[]")
        out.append(d)
    return out


def run_dataset(store, cfg, embedder, ctx, dataset_id):
    """Run a dataset through the existing retrieval evaluator under
    the caller's access policies, and store the run. The run result
    is returned as well, so callers need not re-fetch it."""
    ensure_tables(store)
    from observability.metrics import run_evals
    row = store.query_one("SELECT * FROM eval_datasets WHERE id=? AND tenant_id=?", (dataset_id, ctx.tenant_id))
    if not row:
        raise LookupError("eval dataset not found")
    questions = json.loads(row["questions_json"] or "[]")
    result = run_evals(store, cfg, embedder, ctx, questions)
    rid = new_id("EVALRUN")
    store.execute("INSERT INTO eval_runs VALUES(?,?,?,?,?,?,?,?)",
                  (rid, ctx.tenant_id, dataset_id, "done", json.dumps(result["aggregate"]),
                   json.dumps(result["per_question"]), ctx.user_id, now_iso()))
    run = {"id": rid, "dataset_id": dataset_id, "status": "done",
           "summary": result["aggregate"], "per_question": result["per_question"], "n": result["n"]}
    try:
        dispatch(store, ctx.tenant_id, "eval_completed", {"dataset_id": dataset_id, "run_id": rid, "summary": result["aggregate"]})
    except Exception:
        pass
    return run


def list_runs(store, ctx, limit=50):
    ensure_tables(store)
    limit = _safe_int(limit, 50, 1, 200)
    out = []
    for r in store.query("SELECT * FROM eval_runs WHERE tenant_id=? ORDER BY created_at DESC LIMIT ?", (ctx.tenant_id, limit)):
        d = dict(r)
        d["summary"] = json.loads(d.pop("summary_json") or "{}")
        d["per_question"] = json.loads(d.pop("results_json") or "[]")
        out.append(d)
    return out


def delete_dataset(store, ctx, dataset_id):
    ensure_tables(store)
    row = store.query_one("SELECT id FROM eval_datasets WHERE id=? AND tenant_id=?", (dataset_id, ctx.tenant_id))
    if not row:
        raise LookupError("eval dataset not found")
    store.execute("DELETE FROM eval_datasets WHERE id=?", (dataset_id,))
    return {"id": dataset_id, "deleted": True}


# ---------------------------------------------------------------------- webhooks
def _webhook_url_safe(url):
    """Audit 4, P2 (F7): a webhook URL must not reach internal services
    (cloud metadata, intranet hosts). Loopback stays allowed — it is
    the documented local-development case — and public hosts stay
    allowed; private, reserved, link-local, multicast and CGNAT
    destinations are blocked, by literal IP and by DNS resolution
    (rebinding defence, mirroring security.guards.check_url_allowed
    minus its loopback block, which webhooks intentionally exempt).
    Raises ValueError on a blocked destination."""
    from urllib.parse import urlparse
    import ipaddress, socket
    host = (urlparse(url).hostname or "")
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    def _bad(ip_str):
        try:
            ip = ipaddress.ip_address(ip_str)
            return (ip.is_private or ip.is_reserved or ip.is_link_local
                    or ip.is_multicast or ip in ipaddress.ip_network("100.64.0.0/10"))
        except ValueError:
            return False
    if _bad(host):
        raise ValueError("webhook URL points at a non-public address")
    try:
        for _fam, _typ, _proto, _canon, sockaddr in socket.getaddrinfo(host, None):
            if _bad(sockaddr[0]):
                raise ValueError("webhook URL resolves to a non-public address")
    except ValueError:
        raise
    except Exception:
        pass  # unresolvable: creation still allowed; delivery fails safely
    return True


def create_webhook(store, ctx, url, events, secret=None):
    """Subscribe a URL to events. http is allowed only for loopback
    (local development); anything else must be https. The secret is
    returned once; later reads only report that one is set."""
    ensure_tables(store)
    from urllib.parse import urlparse
    if not url or not isinstance(url, str):
        raise ValueError("url is required")
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.netloc:
        raise ValueError("url must be an absolute http(s) URL")
    if u.scheme == "http" and u.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("http webhooks are allowed only for loopback URLs; use https")
    _webhook_url_safe(url)
    events = list(events or [])
    for e in events:
        if e not in WEBHOOK_EVENTS:
            raise ValueError(f"unknown event: {e!r} (choose from: {', '.join(sorted(WEBHOOK_EVENTS))})")
    if not events:
        raise ValueError("events must be a non-empty list")
    secret = secret or secrets.token_urlsafe(24)
    wid = new_id("WH")
    store.execute("INSERT INTO webhooks VALUES(?,?,?,?,?,?,?,?)",
                  (wid, ctx.tenant_id, url, json.dumps(events), secret, 1, ctx.user_id, now_iso()))
    return ({"id": wid, "url": url, "events": events, "secret_set": True, "active": 1}, secret)


def list_webhooks(store, ctx):
    ensure_tables(store)
    out = []
    for r in store.query("SELECT id, url, events_json, active, created_by, created_at FROM webhooks WHERE tenant_id=? ORDER BY created_at DESC", (ctx.tenant_id,)):
        d = dict(r)
        d["events"] = json.loads(d.pop("events_json") or "[]")
        d["secret_set"] = True
        out.append(d)
    return out


def delete_webhook(store, ctx, webhook_id):
    ensure_tables(store)
    row = store.query_one("SELECT id FROM webhooks WHERE id=? AND tenant_id=?", (webhook_id, ctx.tenant_id))
    if not row:
        raise LookupError("webhook not found")
    store.execute("DELETE FROM webhooks WHERE id=?", (webhook_id,))
    return {"id": webhook_id, "deleted": True}


def list_deliveries(store, ctx, webhook_id=None, limit=50):
    ensure_tables(store)
    limit = _safe_int(limit, 50, 1, 200)
    if webhook_id:
        rows = store.query("SELECT * FROM webhook_deliveries WHERE tenant_id=? AND webhook_id=? ORDER BY id DESC LIMIT ?", (ctx.tenant_id, webhook_id, limit))
    else:
        rows = store.query("SELECT * FROM webhook_deliveries WHERE tenant_id=? ORDER BY id DESC LIMIT ?", (ctx.tenant_id, limit))
    return [dict(r) for r in rows]


def _deliver_one(store, hook, event, payload):
    # Audit 4 (F7): re-validate the destination at dispatch, not only
    # at creation — a hostname that was public can later resolve
    # privately (DNS rebinding), and a stored subscription predates the
    # creation-time check. Blocked deliveries are recorded, not silent.
    try:
        _webhook_url_safe(hook["url"])
    except ValueError:
        store.execute("INSERT INTO webhook_deliveries(webhook_id, tenant_id, event, status, http_status, created_at) VALUES(?,?,?,?,?,?)",
                      (hook["id"], hook["tenant_id"], event, "blocked", None, now_iso()))
        return
    body = json.dumps({"event": event, "tenant_id": hook["tenant_id"],
                       "payload": payload, "sent_at": now_iso()}).encode()
    sig = "sha256=" + hmac.new((hook["secret"] or "").encode(), body, hashlib.sha256).hexdigest()
    req = urllib.request.Request(hook["url"], data=body, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "X-Succezo-Event": event,
                                          "X-Succezo-Signature": sig})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            store.execute("INSERT INTO webhook_deliveries(webhook_id, tenant_id, event, status, http_status, created_at) VALUES(?,?,?,?,?,?)",
                          (hook["id"], hook["tenant_id"], event, "ok", resp.status, now_iso()))
    except Exception as e:
        code = getattr(e, "code", None)
        store.execute("INSERT INTO webhook_deliveries(webhook_id, tenant_id, event, status, http_status, created_at) VALUES(?,?,?,?,?,?)",
                      (hook["id"], hook["tenant_id"], event, "failed", code, now_iso()))
    # Bound the delivery log per tenant so a chatty webhook cannot grow it forever.
    store.execute("DELETE FROM webhook_deliveries WHERE tenant_id=? AND id NOT IN (SELECT id FROM webhook_deliveries WHERE tenant_id=? ORDER BY id DESC LIMIT 200)",
                  (hook["tenant_id"], hook["tenant_id"]))


def dispatch(store, tenant_id, event, payload):
    """Fire-and-forget delivery to every active subscription for the
    event. Never raises: a webhook failure must never fail the event
    that triggered it (ingest, job completion, eval completion)."""
    try:
        ensure_tables(store)
        hooks = store.query("SELECT * FROM webhooks WHERE tenant_id=? AND active=1", (tenant_id,))
        hooks = [dict(h) for h in hooks if event in json.loads(h["events_json"] or "[]")]
        for hook in hooks:
            threading.Thread(target=_deliver_one, args=(store, hook, event, payload), daemon=True).start()
    except Exception:
        pass
