"""SQL pagination allowlist (production audit 5).

`_paginate_sql` in api/server.py interpolates its table and sort
order into SQL. Every current caller passes literals, but safety
must not depend on every future call site staying literal, so the
allowlist lives here — importable and unit-testable without
booting the HTTP server — and the handler calls it first.
"""
import re

from common.errors import RagosError

PAGINATE_TABLES = ("jobs", "sessions", "workflow_runs", "feedback", "reviews", "audit")
_ORDER_RE = re.compile(r"[a-z_]+ (DESC|ASC)")


def validate_paginate(table, order):
    if table not in PAGINATE_TABLES:
        raise RagosError("validation", f"unknown list table: {table}", 400)
    if not _ORDER_RE.fullmatch(order or ""):
        raise RagosError("validation", "bad sort order", 400)
