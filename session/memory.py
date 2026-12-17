"""Chat memory summarisation (LlamaIndex summary-memory pattern, own code).
When a session exceeds history_max_messages, the oldest excess messages are
not silently deleted: they are condensed into a stored session summary
(first sentence of each message, labelled by role) in the summaries table
(scope='session', scope_id=session id), and only then removed. The summary
is returned with the session's messages so later turns keep the context."""
from __future__ import annotations
import json, re
from common.util import new_id, now_iso

def _first_sentence(text):
    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    return sents[0] if sents else text[:200]

def summarize_excess(store, tenant_id, session_id, max_messages):
    rows = [dict(r) for r in store.query("SELECT * FROM messages WHERE session_id=? ORDER BY id", (session_id,))]
    if len(rows) <= max_messages: return None
    excess = rows[:len(rows) - max_messages]
    prev = store.query_one("SELECT * FROM summaries WHERE tenant_id=? AND scope='session' AND scope_id=? AND valid=1", (tenant_id, session_id))
    parts = []
    if prev: parts.append(prev["text_content"])
    parts.append(" | ".join(f"{m['role']}: {_first_sentence(m['text_content'])}" for m in excess))
    text = " ".join(parts)
    # Audit 3, P2-9: invalidate + insert + per-message deletes were
    # separate autocommits; one transaction keeps exactly one valid
    # session summary even under concurrent message writes.
    with store.transaction():
        store.execute("UPDATE summaries SET valid=0 WHERE tenant_id=? AND scope='session' AND scope_id=?", (tenant_id, session_id))
        store.execute("INSERT INTO summaries VALUES(?,?,?,?,?,?,?,?)",
                      (new_id("SUM"), tenant_id, "session", session_id, text, json.dumps([m["id"] for m in excess]), now_iso(), 1))
        for m in excess: store.execute("DELETE FROM messages WHERE id=?", (m["id"],))
    return text

def session_summary(store, tenant_id, session_id):
    row = store.query_one("SELECT * FROM summaries WHERE tenant_id=? AND scope='session' AND scope_id=? AND valid=1 ORDER BY created_at DESC, id DESC", (tenant_id, session_id))
    return row["text_content"] if row else None
