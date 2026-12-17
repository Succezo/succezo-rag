"""Webhook trigger tokens for connectors (v1.22).

A connector can be triggered from outside (Zapier, a CRM workflow,
a shell script) without a user login: POST
/api/v1/connectors/{id}/trigger with header X-Connector-Trigger
holding the token. The token model follows the existing webhook
secret precedent (v1.15): the raw token is generated here, its
SHA-256 hash is stored, and the raw value is shown to the admin
exactly once — at creation/rotation — and never stored, logged,
or returned again.

Storage is a dedicated table (connector_triggers), NOT the
connector config: config is returned by list/detail responses, so
even a hash there would leak to every admin list call. The table
is created from SCHEMA, so existing databases gain it on next open
(the store runs SCHEMA with IF NOT EXISTS at startup).

Abuse resistance for an unauthenticated endpoint, in layers:
- 256-bit random token (secrets.token_hex(32)) + constant-time
  comparison; the connector id alone (48-bit random) authorizes
  nothing.
- Per-connector cooldown (default 60 s, 0..3600 s): a second
  trigger inside the window gets 429, never a second job.
- The trigger only ENQUEUES a job (deduped against pending/
  running jobs); it never spawns execution inline, and the job
  itself runs under the connector creator's role, so a disabled
  creator's triggered syncs fail like any other job.
- Every trigger is audit-logged with the connector's owner as
  attribution, and a disabled connector refuses triggers.
"""
from __future__ import annotations
import datetime as _dt
import hashlib
import hmac
import secrets

from common.errors import RagosError

DEFAULT_COOLDOWN_SECONDS = 60


def _parse_iso(value):
    try:
        return _dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
    except Exception:
        return None


def create_trigger_token(store, connector_id, cooldown_seconds=DEFAULT_COOLDOWN_SECONDS):
    """Generate + store a trigger token. Returns the RAW token: the
    caller must show it once and never persist it."""
    if isinstance(cooldown_seconds, bool) or not isinstance(cooldown_seconds, int) \
            or not 0 <= cooldown_seconds <= 3600:
        raise RagosError("validation", "cooldown_seconds must be an integer 0..3600", 400)
    raw = secrets.token_hex(32)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    store.execute("INSERT OR REPLACE INTO connector_triggers VALUES(?,?,?,?)",
                  (connector_id, digest, cooldown_seconds, None))
    return raw


def trigger_status(store, connector_id):
    """What the admin UI may show: enabled flag, cooldown, last
    trigger time. The token (or its hash) is never part of this."""
    row = store.query_one("SELECT cooldown_seconds, last_triggered_at FROM connector_triggers WHERE connector_id=?",
                          (connector_id,))
    if not row:
        return {"trigger_enabled": False, "cooldown_seconds": None, "last_triggered_at": None}
    return {"trigger_enabled": True, "cooldown_seconds": row["cooldown_seconds"],
            "last_triggered_at": row["last_triggered_at"]}


def delete_trigger_token(store, connector_id):
    cur = store.execute("DELETE FROM connector_triggers WHERE connector_id=?", (connector_id,))
    return cur.rowcount == 1


def verify_trigger(store, connector_id, presented):
    """Validate a presented trigger token. Returns the trigger row
    on success; raises 401 for a missing/disabled trigger or a bad
    token (both look identical to the caller — a disabled trigger
    and a wrong token are indistinguishable by design), and 429
    while the cooldown window is open."""
    row = store.query_one("SELECT * FROM connector_triggers WHERE connector_id=?", (connector_id,))
    if not row:
        raise RagosError("unauthorized", "webhook trigger is not enabled for this connector", 401)
    if not presented or not hmac.compare_digest(row["token_hash"], hashlib.sha256(presented.encode()).hexdigest()):
        raise RagosError("unauthorized", "invalid trigger token", 401)
    last = _parse_iso(row["last_triggered_at"]) if row["last_triggered_at"] else None
    if last is not None and (row["cooldown_seconds"] or 0) > 0:
        now = _dt.datetime.now(_dt.timezone.utc)
        remaining = (row["cooldown_seconds"] or 0) - int((now - last).total_seconds())
        if remaining > 0:
            raise RagosError("rate_limited", f"trigger cooling down, retry in {remaining}s", 429)
    return row


def mark_triggered(store, connector_id):
    from common.util import now_iso
    store.execute("UPDATE connector_triggers SET last_triggered_at=? WHERE connector_id=?",
                  (now_iso(), connector_id))
