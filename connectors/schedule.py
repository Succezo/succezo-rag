"""Cron schedules for connectors (v1.22, stdlib only).

A connector's schedule is one of:
- manual: only explicit syncs (route, MCP tool, webhook trigger, chain).
- interval: every N seconds (the v1.20 `interval_seconds` column).
- cron: a 5-field cron expression in a named timezone (default UTC).

Cron dialect: minute hour day-of-month month day-of-week, with `*`,
`*/n`, `a`, `a-b`, `a-b/n`, `a,b,c`, and month/weekday names
(JAN..DEC, SUN..SAT; 0 and 7 both mean Sunday). Day-of-month and
day-of-week follow standard cron OR semantics: when both are
restricted, a day matches if EITHER matches; when one is `*`, the
other decides. Times are minute-precision; the server's job poll
loop runs every ~5 s, so a cron run lands within seconds of its
minute, never before it.

`next_run_at` values stored on jobs are UTC ISO-Z strings, the same
format `now_iso()` produces, so the poll loop's string comparison
(`next_run_at <= now`) orders them correctly.
"""
from __future__ import annotations
import datetime as _dt
import re

from common.errors import RagosError

_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
           "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_DOWS = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}


def _parse_field(field, lo, hi, names=None):
    """One cron field -> set of ints. Raises RagosError on any
    malformed input (the API surfaces the message verbatim, so it
    must name the problem, not just say 'invalid')."""
    field = (field or "").strip().lower()
    if not field:
        raise RagosError("validation", "cron field is empty", 400)
    out = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            raise RagosError("validation", f"cron field '{field}' has an empty list element", 400)
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            try:
                step = int(step_s)
            except ValueError:
                raise RagosError("validation", f"cron step '{step_s}' is not an integer", 400)
            if step <= 0:
                raise RagosError("validation", f"cron step '{step_s}' must be > 0", 400)
        else:
            base = part
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, b = base.split("-", 1)
            start, end = _num(a, lo, hi, names), _num(b, lo, hi, names)
            if start > end:
                raise RagosError("validation", f"cron range '{base}' starts after it ends", 400)
        else:
            start = end = _num(base, lo, hi, names)
        if start < lo or end > hi:
            raise RagosError("validation", f"cron value '{base}' is outside {lo}..{hi}", 400)
        out.update(range(start, end + 1, step))
    return out


def _num(token, lo, hi, names):
    token = token.strip()
    if names and token in names:
        return names[token]
    try:
        v = int(token)
    except ValueError:
        raise RagosError("validation", f"cron value '{token}' is not an integer or a known name", 400)
    if v < lo or v > hi:
        raise RagosError("validation", f"cron value {v} is outside {lo}..{hi}", 400)
    return v


def parse_cron(expr):
    """Parse + validate a 5-field expression. Returns the field sets
    plus whether dom/dow were restricted (for the OR rule)."""
    if not isinstance(expr, str):
        raise RagosError("validation", "cron expression must be a string", 400)
    fields = expr.strip().split()
    if len(fields) != 5:
        raise RagosError("validation", f"cron expression must have 5 fields (minute hour day-of-month month day-of-week), got {len(fields)}", 400)
    minute = _parse_field(fields[0], 0, 59)
    hour = _parse_field(fields[1], 0, 23)
    dom = _parse_field(fields[2], 1, 31)
    month = _parse_field(fields[3], 1, 12, _MONTHS)
    dow_raw = _parse_field(fields[4], 0, 7, _DOWS)
    dow = {0 if v == 7 else v for v in dow_raw}
    return {"minute": minute, "hour": hour, "dom": dom, "month": month, "dow": dow,
            "dom_restricted": fields[2].strip() != "*",
            "dow_restricted": fields[4].strip() != "*"}


def _matches(fields, moment):
    if moment.minute not in fields["minute"]:
        return False
    if moment.hour not in fields["hour"]:
        return False
    if moment.month not in fields["month"]:
        return False
    dom_match = moment.day in fields["dom"]
    # Python weekday(): Mon=0..Sun=6; cron: Sun=0..Sat=6.
    dow_match = ((moment.weekday() + 1) % 7) in fields["dow"]
    if fields["dom_restricted"] and fields["dow_restricted"]:
        return dom_match or dow_match
    if fields["dom_restricted"]:
        return dom_match
    if fields["dow_restricted"]:
        return dow_match
    return True


def _timezone(tz_name):
    if not tz_name:
        tz_name = "UTC"
    if tz_name == "UTC":
        return _dt.timezone.utc
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(tz_name)
    except Exception:
        raise RagosError("validation", f"unknown timezone: {tz_name}", 400)


def validate_cron(expr, tz_name="UTC"):
    """Validate expression + timezone together (the pair the API
    accepts); returns the parsed fields for reuse by callers."""
    fields = parse_cron(expr)
    _timezone(tz_name)
    return fields


def next_cron_times(expr, tz_name, from_dt, n=3):
    """Next n cron occurrences strictly after from_dt (aware UTC),
    returned as UTC ISO-Z strings. Scans minute by minute in the
    connector's timezone (so DST transitions behave like local
    wall-clock time); gives up after 366 days rather than looping
    forever on an unsatisfiable expression like Feb 30."""
    fields = parse_cron(expr)
    tz = _timezone(tz_name)
    if from_dt.tzinfo is None:
        from_dt = from_dt.replace(tzinfo=_dt.timezone.utc)
    cur = from_dt.astimezone(tz).replace(second=0, microsecond=0) + _dt.timedelta(minutes=1)
    out = []
    limit = cur + _dt.timedelta(days=366)
    while cur <= limit and len(out) < n:
        if _matches(fields, cur):
            out.append(cur.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        cur += _dt.timedelta(minutes=1)
    if not out:
        raise RagosError("validation", "cron expression has no occurrence within 366 days", 400)
    return out


def schedule_summary(config, interval_seconds):
    """Human-meaningful schedule for list/detail responses, from a
    connector's config + its legacy interval column. Legacy
    connectors (no schedule block) resolve exactly as v1.20 did."""
    sched = (config or {}).get("schedule") or {}
    mode = sched.get("mode")
    if mode is None:
        mode = "cron" if sched.get("cron") else ("interval" if (interval_seconds or 0) > 0 else "manual")
    out = {"mode": mode}
    if mode == "interval":
        out["interval_seconds"] = interval_seconds
    if mode == "cron":
        out["cron"] = sched.get("cron")
        out["timezone"] = sched.get("timezone", "UTC")
    return out


def next_runs_for_schedule(config, interval_seconds, from_dt, n=3):
    """Next n run times for a connector's schedule (UTC ISO-Z).
    Manual schedules have no next run. Interval runs are anchored at
    from_dt (a triggered run resets the interval clock — documented
    in docs/INTEGRATIONS.md); cron runs are the next cron
    occurrences after from_dt (a triggered run never shifts them)."""
    sched = (config or {}).get("schedule") or {}
    mode = sched.get("mode")
    if mode is None:
        mode = "cron" if sched.get("cron") else ("interval" if (interval_seconds or 0) > 0 else "manual")
    if mode == "manual":
        return []
    if mode == "interval":
        if not interval_seconds or interval_seconds <= 0:
            return []
        if from_dt.tzinfo is None:
            from_dt = from_dt.replace(tzinfo=_dt.timezone.utc)
        return [(from_dt + _dt.timedelta(seconds=interval_seconds * k)).astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                for k in range(1, n + 1)]
    return next_cron_times(sched.get("cron", ""), sched.get("timezone", "UTC"), from_dt, n)
