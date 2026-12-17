"""Versioned config profiles. Precedence: global < tenant < project.
Security policy ALWAYS overrides convenience: a tenant/project may not widen
allow_remote, raise upload limits, or disable audit below the global security floor."""
from __future__ import annotations
import json
from common.config import deep_merge, validate
from common.util import new_id, now_iso
SECURITY_FLOOR_KEYS=[("security","allow_remote"),("security","audit_enabled"),("security","max_upload_bytes")]
def effective_config(store, cfg, tenant_id=None, project_id=None):
    eff=cfg
    for scope,sid in [("global","global"),("tenant",tenant_id),("project",project_id)]:
        if not sid: continue
        row=store.query_one("SELECT config_json FROM config_profiles WHERE scope=? AND scope_id=?", (scope,sid))
        if row: eff=deep_merge(eff, json.loads(row["config_json"]))
    # security floor: global security values win
    grow=store.query_one("SELECT config_json FROM config_profiles WHERE scope='global' AND scope_id='global'")
    if grow:
        g=json.loads(grow["config_json"])
        for sec,key in SECURITY_FLOOR_KEYS:
            if sec in g and key in g[sec]: eff.setdefault(sec,{})[key]=g[sec][key]
    # Audit v2 fix: the floor above only applied when a global DB profile existed,
    # so a tenant patch could widen security beyond the shipped file config
    # (e.g. re-enable remote models when the file config forbids them, or raise
    # upload limits). The file config is now the hard floor for these three keys.
    file_sec = cfg.get("security", {})
    if "allow_remote" in file_sec and not file_sec["allow_remote"]: eff.setdefault("security", {})["allow_remote"] = False
    if "audit_enabled" in file_sec and file_sec["audit_enabled"]: eff.setdefault("security", {})["audit_enabled"] = True
    if "max_upload_bytes" in file_sec: eff.setdefault("security", {})["max_upload_bytes"] = min(eff.get("security", {}).get("max_upload_bytes", file_sec["max_upload_bytes"]), file_sec["max_upload_bytes"])
    # Audit pass 3, P1-4: stdio MCP commands execute local processes. The
    # deployer's file config is the hard floor: if it forbids stdio
    # commands, no tenant admin profile may re-enable them.
    if file_sec.get("allow_mcp_stdio_commands") is False: eff.setdefault("security", {})["allow_mcp_stdio_commands"] = False
    return validate(eff)
def save_profile(store, scope, scope_id, patch, actor_role):
    if actor_role!="admin" and scope=="global": raise Exception("only admin may change global config")
    # Audit 3, P1-16: read-then-INSERT raced (two concurrent first writes
    # both inserted, later reads picked an arbitrary one) and concurrent
    # updates lost each other (both wrote version N+1). Single upsert on
    # the UNIQUE(scope, scope_id) index; version increments atomically.
    # Audit 4, P2-12: the upsert made the VERSION increment atomic, but
    # the MERGED CONTENT was not — two concurrent saves (two admin
    # tabs) each merged from version N and the second write silently
    # dropped the first's patch. The whole read-merge-write now runs in
    # one transaction (BEGIN IMMEDIATE + the store RLock), so the
    # second saver merges from the first saver's committed row.
    with store.transaction():
        row=store.query_one("SELECT * FROM config_profiles WHERE scope=? AND scope_id=?", (scope,scope_id))
        cur=json.loads(row["config_json"]) if row else {}
        merged=deep_merge(cur,patch)
        if row:
            store.execute("INSERT INTO config_profiles(id,scope,scope_id,config_json,version,updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT(scope,scope_id) DO UPDATE SET config_json=excluded.config_json, version=config_profiles.version+1, updated_at=excluded.updated_at",
                          (row["id"],scope,scope_id,json.dumps(merged),row["version"]+1,now_iso()))
        else:
            store.execute("INSERT INTO config_profiles VALUES(?,?,?,?,?,?) ON CONFLICT(scope,scope_id) DO UPDATE SET config_json=excluded.config_json, version=config_profiles.version+1, updated_at=excluded.updated_at",
                          (new_id("CFG"),scope,scope_id,json.dumps(merged),1,now_iso()))
        row2=store.query_one("SELECT * FROM config_profiles WHERE scope=? AND scope_id=?", (scope,scope_id))
    # Return the merged config too: the old return contract carried it
    # (callers read ["config"]["retrieval"]...); dropping it broke one.
    # Audit 4, P3-1: the dead second return below (referencing an
    # undefined `ver`) is deleted — it was unreachable and confusing.
    return {"scope": scope, "scope_id": scope_id, "version": row2["version"] if row2 else 1, "config": merged}
