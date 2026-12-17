"""Versioned transform profiles (v1.18).

A profile is a named set of cleaning options. Profiles are
tenant-scoped and append-only versioned: creating a profile with an
existing name writes a NEW version row (version = max + 1); nothing
is ever overwritten. Rollback likewise writes a new version copying
an older version's options. History is therefore a complete audit
trail, and because the transform engine is deterministic, re-running
a recorded version reproduces the same output — rollback is sound,
not approximate.

Built-ins (seeded lazily on first access, version 1):
  balanced — the shipped defaults (behaviour-preserving).
  strict   — drops short paragraphs, tighter near-dup threshold:
             for noisy exports where recall matters less than
             precision.
  minimal  — boilerplate stripping and dedup off: for documents
             where every line is load-bearing (code, contracts).

Tables (created by storage STORE schema):
  transform_profiles(tenant_id, name, version, options_json,
                     created_by, created_at,
                     PRIMARY KEY(tenant_id, name, version))
  transform_history(doc_id, version, profile_name, profile_version,
                    options_json, stats_json, created_by, created_at,
                    PRIMARY KEY(doc_id, version))
"""
from __future__ import annotations
import json
import re

from common.errors import RagosError
from common.util import now_iso
from ingestion.transform import DEFAULT_CLEANING_OPTS, validate_cleaning_opts

_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

BUILTIN_PROFILES = {
    "balanced": {},
    "strict": {"min_paragraph_chars": 20, "min_paragraph_words": 4,
               "near_dup_threshold": 0.85, "strip_boilerplate": True},
    "minimal": {"strip_boilerplate": False, "remove_duplicate_paragraphs": False,
                "min_paragraph_chars": 0, "min_paragraph_words": 0},
}


def _builtin_options(name):
    o = dict(DEFAULT_CLEANING_OPTS)
    o.update(validate_cleaning_opts(BUILTIN_PROFILES[name]))
    return o


def ensure_builtin_profiles(store, tenant_id, user_id):
    """Seed balanced/strict/minimal at version 1 if the tenant has no
    profiles at all. Idempotent; safe to call on every profile read."""
    row = store.query_one("SELECT COUNT(*) c FROM transform_profiles WHERE tenant_id=?", (tenant_id,))
    if row and row["c"]:
        return
    with store.transaction():
        row = store.query_one("SELECT COUNT(*) c FROM transform_profiles WHERE tenant_id=?", (tenant_id,))
        if row and row["c"]:
            return
        for name in ("balanced", "strict", "minimal"):
            store.execute(
                "INSERT OR IGNORE INTO transform_profiles VALUES(?,?,?,?,?,?)",
                (tenant_id, name, 1, json.dumps(_builtin_options(name)), user_id, now_iso()))


def _row_to_profile(row):
    return {"name": row["name"], "version": row["version"],
            "options": json.loads(row["options_json"]),
            "created_by": row["created_by"], "created_at": row["created_at"]}


def list_profiles(store, tenant_id, user_id):
    """Current version of each profile + how many versions exist."""
    ensure_builtin_profiles(store, tenant_id, user_id)
    rows = store.query(
        "SELECT p.*, (SELECT COUNT(*) FROM transform_profiles p2 "
        "WHERE p2.tenant_id=p.tenant_id AND p2.name=p.name) versions "
        "FROM transform_profiles p WHERE p.tenant_id=? AND p.version=("
        "SELECT MAX(version) FROM transform_profiles p3 "
        "WHERE p3.tenant_id=p.tenant_id AND p3.name=p.name) ORDER BY p.name",
        (tenant_id,))
    out = []
    for r in rows:
        d = _row_to_profile(r)
        d["versions"] = r["versions"]
        out.append(d)
    return out


def get_profile(store, tenant_id, name, user_id=None):
    """Current version of one profile, or None. Built-ins are seeded
    on first access so 'balanced' always resolves."""
    if user_id is not None:
        ensure_builtin_profiles(store, tenant_id, user_id)
    row = store.query_one(
        "SELECT * FROM transform_profiles WHERE tenant_id=? AND name=? "
        "ORDER BY version DESC LIMIT 1", (tenant_id, name))
    return _row_to_profile(row) if row else None


def create_profile(store, tenant_id, name, options, user_id):
    """Append a new version (1 for a new name). options are validated
    and merged over the shipped defaults, so a profile always carries
    a complete option set — no partial-profile resolution at ingest."""
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise RagosError("validation", "profile name must match [A-Za-z0-9_-]{1,64}", 400)
    opts = dict(DEFAULT_CLEANING_OPTS)
    opts.update(validate_cleaning_opts(options))
    with store.transaction():
        row = store.query_one(
            "SELECT MAX(version) m FROM transform_profiles WHERE tenant_id=? AND name=?",
            (tenant_id, name))
        version = (row["m"] or 0) + 1
        store.execute("INSERT INTO transform_profiles VALUES(?,?,?,?,?,?)",
                      (tenant_id, name, version, json.dumps(opts), user_id, now_iso()))
    return {"name": name, "version": version, "options": opts,
            "created_by": user_id, "created_at": now_iso()}


def profile_versions(store, tenant_id, name):
    """All versions of one profile, newest first. 404 when unknown."""
    rows = store.query(
        "SELECT * FROM transform_profiles WHERE tenant_id=? AND name=? ORDER BY version DESC",
        (tenant_id, name))
    if not rows:
        raise RagosError("not_found", f"unknown transform profile: {name}", 404)
    return [_row_to_profile(r) for r in rows]


def rollback_profile(store, tenant_id, name, version, user_id):
    """Append a NEW version copying an older version's options.
    History is never rewritten: the rollback itself is a version."""
    row = store.query_one(
        "SELECT * FROM transform_profiles WHERE tenant_id=? AND name=? AND version=?",
        (tenant_id, name, version))
    if not row:
        raise RagosError("not_found", f"unknown transform profile version: {name} v{version}", 404)
    return create_profile(store, tenant_id, name, json.loads(row["options_json"]), user_id)


def record_history(store, doc_id, version, profile_name, profile_version, options, stats, user_id):
    store.execute(
        "INSERT INTO transform_history VALUES(?,?,?,?,?,?,?,?)",
        (doc_id, version, profile_name, profile_version, json.dumps(options),
         json.dumps(stats), user_id, now_iso()))


def doc_history(store, tenant_id, doc_id):
    """Transform history for one document (tenant-checked by caller
    via doc visibility). Newest version first."""
    rows = store.query(
        "SELECT h.* FROM transform_history h JOIN documents d ON d.id=h.doc_id "
        "WHERE h.doc_id=? AND d.tenant_id=? ORDER BY h.version DESC", (doc_id, tenant_id))
    return [{"version": r["version"], "profile_name": r["profile_name"],
             "profile_version": r["profile_version"],
             "options": json.loads(r["options_json"]),
             "stats": json.loads(r["stats_json"]),
             "created_by": r["created_by"], "created_at": r["created_at"]} for r in rows]
