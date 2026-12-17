"""Role-based data-access control for retrieval.

Two layers already existed and stay untouched:

* tenant isolation (a tenant never sees another tenant's data), and
* per-document ACL (``acl_roles`` / ``acl_users`` on each document,
  enforced by the single ``doc_visible_for`` predicate).

This module adds the third layer: **access policies** that further
restrict what a subject may retrieve. Policies only ever narrow access
— they can never widen it past the document ACL. That is the safety
property the whole design rests on.

A policy binds:

* a **subject** — a user (by user id), an agent (by agent id), or a
  whole role (``admin`` / ``executive`` / ``chief`` / ``manager`` /
  ``contributor`` / ``viewer``);
* a **scope** — all knowledge bases, or one specific KB;
* a **time window** — full history (``full``), the last 3 / 6 / 9 /
  12 months, or a custom date range.

Effective access is the **intersection** of every applicable policy:
the role policy, the user's own policies, and (for agent runs) the
agent's policies. Windows intersect by taking the latest start and the
earliest end; KB scopes intersect by set intersection. If the
intersection is empty, the subject retrieves nothing — visibly, with
the applied policies reported, never silently.

The window applies to a document's ``updated_at`` timestamp — the same
field the existing ``date_from`` / ``date_to`` retrieval filters use —
so policy windows and user filters compose by intersection too.

Performance, by design: with no policies in a tenant, effective access
is unrestricted and retrieval takes the exact path it took before (one
cheap indexed policy lookup per request). With policies, the window
and KB scope become SQL filters on the joined documents table
(``idx_documents_updated``), so excluded chunks are never loaded —
the policy does not slow retrieval by filtering in Python afterwards.
"""
from __future__ import annotations
import calendar, datetime, json
from common.util import new_id, now_iso

SUBJECT_TYPES = ("user", "agent", "role")
SCOPE_TYPES = ("all", "kb")
WINDOW_MODES = ("full", "last_3_months", "last_6_months", "last_9_months", "last_12_months", "custom")
WINDOW_MONTHS = {"last_3_months": 3, "last_6_months": 6, "last_9_months": 9, "last_12_months": 12}
ISO_FMT = "%Y-%m-%dT%H:%M:%SZ"


def _fmt(dt):
    return dt.strftime(ISO_FMT)


def _parse_iso(s):
    if not s:
        return None
    try:
        return datetime.datetime.strptime(s, ISO_FMT).replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        # Accept a bare date as well ("2026-01-15" -> start of that day).
        try:
            return datetime.datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            raise ValueError(f"date must be ISO (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ), got {s!r}")


def _subtract_months(dt, months):
    """Calendar-month subtraction (day clamped to the target month)."""
    total = dt.year * 12 + (dt.month - 1) - months
    year, month0 = divmod(total, 12)
    month = month0 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def window_bounds(mode, custom_from=None, custom_to=None, now=None):
    """Resolve a window mode to (date_from, date_to) ISO strings.
    date_from/date_to are None for an open end. Raises ValueError on
    bad modes, missing custom dates, or from > to."""
    if mode not in WINDOW_MODES:
        raise ValueError(f"window_mode must be one of: {', '.join(WINDOW_MODES)}")
    if mode == "full":
        return None, None
    if mode in WINDOW_MONTHS:
        ref = now or datetime.datetime.now(datetime.timezone.utc)
        start = _subtract_months(ref, WINDOW_MONTHS[mode]).replace(hour=0, minute=0, second=0, microsecond=0)
        return _fmt(start), None
    if not custom_from or not custom_to:
        raise ValueError("custom windows need both date_from and date_to")
    frm, to = _parse_iso(custom_from), _parse_iso(custom_to)
    if frm > to:
        raise ValueError("custom window date_from must not be after date_to")
    return _fmt(frm), _fmt(to)


def create_policy(store, tenant_id, subject_type, subject_id, scope_type,
                  scope_id, window_mode, date_from=None, date_to=None, created_by=""):
    """Validate (against live tenant data) and insert a policy.
    Raises ValueError on any bad field; the caller maps it to 400, and
    unknown referenced subjects/scopes to 404 via NotFound below."""
    from security.auth import ROLES
    if subject_type not in SUBJECT_TYPES:
        raise ValueError(f"subject_type must be one of: {', '.join(SUBJECT_TYPES)}")
    if not subject_id or not isinstance(subject_id, str):
        raise ValueError("subject_id must not be empty")
    if subject_type == "role" and subject_id not in ROLES:
        raise ValueError(f"unknown role: {subject_id}")
    if subject_type == "user" and not store.query_one(
            "SELECT id FROM users WHERE id=? AND tenant_id=?", (subject_id, tenant_id)):
        raise _NotFound(f"user not found: {subject_id}")
    if subject_type == "agent" and not store.query_one(
            "SELECT id FROM agents WHERE id=? AND tenant_id=?", (subject_id, tenant_id)):
        raise _NotFound(f"agent not found: {subject_id}")
    if scope_type not in SCOPE_TYPES:
        raise ValueError(f"scope_type must be one of: {', '.join(SCOPE_TYPES)}")
    if scope_type == "kb":
        if not scope_id or not store.query_one(
                "SELECT id FROM kbs WHERE id=? AND tenant_id=?", (scope_id, tenant_id)):
            raise _NotFound(f"kb not found: {scope_id}")
    else:
        scope_id = None
    frm, to = window_bounds(window_mode, date_from, date_to)
    pid = new_id("POL")
    store.execute(
        "INSERT INTO access_policies(id, tenant_id, subject_type, subject_id, scope_type, scope_id,"
        " window_mode, date_from, date_to, enabled, created_by, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (pid, tenant_id, subject_type, subject_id, scope_type, scope_id,
         window_mode, frm, to, 1, created_by, now_iso()))
    return get_policy(store, tenant_id, pid)


class _NotFound(Exception):
    pass


def get_policy(store, tenant_id, pid):
    row = store.query_one("SELECT * FROM access_policies WHERE id=? AND tenant_id=?", (pid, tenant_id))
    return dict(row) if row else None


def list_policies(store, tenant_id, subject_type=None, subject_id=None):
    sql = "SELECT * FROM access_policies WHERE tenant_id=?"
    params = [tenant_id]
    if subject_type:
        sql += " AND subject_type=?"; params.append(subject_type)
    if subject_id:
        sql += " AND subject_id=?"; params.append(subject_id)
    sql += " ORDER BY created_at, id"
    return [dict(r) for r in store.query(sql, tuple(params))]


def delete_policy(store, tenant_id, pid):
    row = store.query_one("SELECT id FROM access_policies WHERE id=? AND tenant_id=?", (pid, tenant_id))
    if not row:
        return False
    store.execute("DELETE FROM access_policies WHERE id=? AND tenant_id=?", (pid, tenant_id))
    return True


def set_policy_enabled(store, tenant_id, pid, enabled):
    row = store.query_one("SELECT id FROM access_policies WHERE id=? AND tenant_id=?", (pid, tenant_id))
    if not row:
        return None
    store.execute("UPDATE access_policies SET enabled=? WHERE id=? AND tenant_id=?",
                  (1 if enabled else 0, pid, tenant_id))
    return get_policy(store, tenant_id, pid)


def _applicable(store, tenant_id, ctx, agent_id):
    """All enabled policies for (role, user, agent) — in that order.
    Malformed rows (only possible via direct DB edits, since creation
    validates strictly) are skipped and logged, never applied."""
    import sys
    wanted = [("role", ctx.role), ("user", ctx.user_id)]
    if agent_id:
        wanted.append(("agent", agent_id))
    out = []
    for stype, sid in wanted:
        try:
            rows = store.query(
                "SELECT * FROM access_policies WHERE tenant_id=? AND subject_type=? AND subject_id=? AND enabled=1",
                (tenant_id, stype, sid))
        except Exception as e:
            # Audit 4, P1 (F6): skipping a failed subject query used to
            # WIDEN access — the intersection then covered only the
            # surviving policies. A lookup failure must fail closed:
            # propagate so _access installs the deny-all sentinel
            # instead of silently proceeding with a partial policy set.
            # (Malformed ROWS are still skipped below: creation
            # validates strictly, so a bad row can only come from
            # direct DB edits, and skipping it cannot widen access —
            # it can only fail to narrow, which the row's own
            # invalidity already makes unknowable.)
            raise RuntimeError(f"access policy lookup failed for {stype}:{sid}") from e
        for r in rows:
            d = dict(r)
            if d.get("window_mode") not in WINDOW_MODES or d.get("scope_type") not in SCOPE_TYPES:
                sys.stderr.write(f"access policy {d.get('id')} skipped: malformed row\n")
                continue
            out.append(d)
    return out


def effective_access(store, ctx, agent_id=None):
    """Intersect all applicable policies into one effective access dict.
    kb_ids None = unrestricted; [] = nothing allowed (empty intersection).
    date_from/date_to None = open end. Always includes the applied
    policies so the UI can show WHY access looks the way it does."""
    policies = _applicable(store, ctx.tenant_id, ctx, agent_id)
    date_from, date_to, kb_ids = None, None, None
    for p in policies:
        if p.get("date_from") and (date_from is None or p["date_from"] > date_from):
            date_from = p["date_from"]
        if p.get("date_to") and (date_to is None or p["date_to"] < date_to):
            date_to = p["date_to"]
        if p.get("scope_type") == "kb" and p.get("scope_id"):
            kb_ids = {p["scope_id"]} if kb_ids is None else (kb_ids & {p["scope_id"]})
    return {"date_from": date_from, "date_to": date_to,
            "kb_ids": None if kb_ids is None else sorted(kb_ids),
            "policies": policies,
            "restricted": bool(policies)}


def access_summary(store, ctx, agent_id=None):
    """Effective access + how much data it actually covers, for the
    'what can this user/agent see?' view. Counts documents that pass
    BOTH the policy and the document ACL (never the policy alone)."""
    from security.auth import doc_visible_for
    acc = effective_access(store, ctx, agent_id)
    sql = "SELECT * FROM documents WHERE tenant_id=?"
    params = [ctx.tenant_id]
    if acc["date_from"]:
        sql += " AND updated_at>=?"; params.append(acc["date_from"])
    if acc["date_to"]:
        sql += " AND updated_at<=?"; params.append(acc["date_to"])
    if acc["kb_ids"] is not None:
        if not acc["kb_ids"]:
            docs = []
        else:
            ph = ",".join("?" * len(acc["kb_ids"]))
            sql += f" AND kb_id IN ({ph})"; params.extend(acc["kb_ids"])
            docs = [dict(r) for r in store.query(sql, tuple(params))]
    else:
        docs = [dict(r) for r in store.query(sql, tuple(params))]
    visible = [d for d in docs if doc_visible_for(ctx, d)]
    total = store.query_one("SELECT COUNT(*) c FROM documents WHERE tenant_id=?", (ctx.tenant_id,))["c"]
    return {**acc,
            "policies": [{k: p[k] for k in ("id", "subject_type", "subject_id", "scope_type", "scope_id",
                                            "window_mode", "date_from", "date_to")} for p in acc["policies"]],
            "visible_documents": len(visible), "total_documents": total,
            "window": {"mode": acc["policies"][0]["window_mode"] if len(acc["policies"]) == 1 else "intersected",
                       "date_from": acc["date_from"], "date_to": acc["date_to"]}}
