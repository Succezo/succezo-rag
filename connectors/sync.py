"""External source connectors with scheduled incremental sync.

Kinds (admin-created, tenant-scoped):
- directory: a server-local directory. Files are ingested by content
  hash; changed files re-ingest (as a new document version when doc
  versioning is on, else a new row — same rule as a manual ingest);
  files removed from the directory are soft-deleted (metadata
  connector_deleted, excluded from retrieval and lists, still
  servable by id for audit). The hard DELETE route remains the only
  way to purge rows. Path traversal is impossible by construction:
  the connector stores an absolute directory and sync only reads
  inside it (os.path.commonpath check per file).
- rss: an RSS/Atom feed URL, SSRF-checked with the same guard as
  /ingest/url (security/guards.check_url_allowed) including the
  configured ssrf_allowlist. Items are keyed by guid/link.

State lives on the connector row (last_state_json: {item_key:
{hash, doc_id, title}}). A sync is a job (kind connector_sync,
creator-role execution like every other job); when a connector has
interval_seconds > 0, a successful sync enqueues the next run with
next_run_at = now + interval, which the worker loop already honours
— no scheduler process is needed, and a restart never loses the
schedule (the pending job row survives it).

Sync never claims success for a partial failure: per-item errors are
collected and reported, and the job result carries ingested/updated/
deleted/failed counts.

v1.21 kinds (all admin-created, tenant-scoped, all flowing through
the same state machine above, so no inflow conflicts with another):
- rest: a generic declarative REST reader (connectors/presets.py)
  covering HubSpot, Salesforce, Zendesk, Jira, Slack, Notion and
  Confluence, plus any custom REST source described the same way.
  The API token is NEVER in the config: config names an environment
  variable (auth_env) and the token is re-read from the environment
  on every sync; the API/UI only report whether it is set.
- database: direct database inflow — SQLite (stdlib, read-only
  connection) and PostgreSQL (optional psycopg driver, same
  lazily-imported-extra pattern as pgvector) from a single SELECT
  the admin writes. MySQL / SQL Server have no stdlib driver and are
  deliberately not claimed here.
- mcp: resources of a registered MCP client (mcp_client_id), read
  through the existing MCP client (stdio gated by the deployer's
  security.allow_mcp_stdio_commands flag, exactly like /call).
  Text resources become documents; binary resources are reported as
  per-item failures, never ingested as blobs.

No-conflict rule (v1.21): every ingested row carries its source
identity in metadata (connector_id + connector_key), and the ingest
pipeline's dedup + versioning are scoped to that identity — two
sources ingesting the same title can never chain as versions of
each other or steal each other's reused row (see ingestion/pipeline.py).
"""
from __future__ import annotations
import hashlib
import json
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from common.errors import RagosError
from common.util import new_id, now_iso


def _state(conn):
    # sqlite3.Row has no .get() (it raises AttributeError, which an
    # earlier version of this helper silently swallowed — returning an
    # empty state on every run after the first). Bracket access only.
    try:
        s = json.loads(conn["last_state_json"] or "{}")
        return s if isinstance(s, dict) else {}
    except Exception:
        return {}


def _save_state(store, conn_id, state):
    store.execute("UPDATE connectors SET last_state_json=?, last_sync_at=? WHERE id=?",
                  (json.dumps(state), now_iso(), conn_id))


def _list_directory(path, recursive, extensions):
    out = []
    if recursive:
        for root, _dirs, files in os.walk(path):
            for f in files:
                out.append(os.path.join(root, f))
    else:
        for f in sorted(os.listdir(path)):
            p = os.path.join(path, f)
            if os.path.isfile(p):
                out.append(p)
    if extensions:
        exts = {e.lower().lstrip(".") for e in extensions}
        out = [p for p in out if p.rsplit(".", 1)[-1].lower() in exts]
    return sorted(out)


def _read_directory_items(conn, store=None, ctx=None, cfg=None):
    cfg = json.loads(conn["config_json"] or "{}")
    path = cfg.get("path", "")
    if not path or not os.path.isabs(path):
        raise RagosError("validation", "directory connector path must be absolute", 400)
    if not os.path.isdir(path):
        raise RagosError("not_found", f"directory not found: {path}", 404)
    base = os.path.realpath(path)
    items = []
    for p in _list_directory(path, cfg.get("recursive", False), cfg.get("extensions") or []):
        real = os.path.realpath(p)
        if os.path.commonpath([real, base]) != base:
            continue
        try:
            with open(real, "rb") as fh:
                data = fh.read()
        except OSError:
            continue
        items.append({"key": os.path.relpath(real, base), "title": os.path.relpath(real, base),
                      "data": data, "format": real.rsplit(".", 1)[-1].lower() if "." in real else "txt"})
    return items


def _read_rss_items(conn, store=None, ctx=None, cfg=None):
    from security.guards import check_url_allowed
    cfg = json.loads(conn["config_json"] or "{}")
    url = cfg.get("url", "")
    if not url:
        raise RagosError("validation", "rss connector url is required", 400)
    # Reuses the ingest/url SSRF guard (scheme, private IPs, DNS
    # rebinding, configured allowlist) — no second URL policy.
    check_url_allowed(url, None)
    req = urllib.request.Request(url, headers={"User-Agent": "SuccezoRAG-connector/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        raise RagosError("validation", f"feed is not valid XML: {e}", 400)
    items = []
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag not in ("item", "entry"):
            continue
        title, link, body = "", "", ""
        for ch in el:
            t = ch.tag.rsplit("}", 1)[-1]
            if t == "title":
                title = ch.text or ""
            elif t in ("link",):
                link = (ch.get("href") or ch.text or "").strip()
            elif t in ("description", "summary", "content"):
                body = ch.text or ""
            elif t == "guid":
                link = link or (ch.text or "").strip()
        key = link or title
        if not key:
            continue
        text = (title + "\n\n" + body).strip()
        if link and link not in text:
            text += f"\n\nSource: {link}"
        items.append({"key": key, "title": title or key, "data": text.encode(), "format": "txt"})
    return items


def _get_path(obj, path):
    """Dot path into JSON; a numeric segment indexes a list."""
    cur = obj
    for seg in (path or "").split("."):
        if isinstance(cur, dict):
            if seg not in cur:
                return None
            cur = cur[seg]
        elif isinstance(cur, list):
            try:
                cur = cur[int(seg)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return cur


_HTML_TAG = re.compile(r"<[^>]{1,500}>")


def _render_value(v):
    if v is None:
        return ""
    if isinstance(v, str):
        return _HTML_TAG.sub("", v) if "<" in v and ">" in v else v
    if isinstance(v, (dict, list)):
        try:
            return json.dumps(v, default=str)[:4000]
        except Exception:
            return str(v)[:4000]
    return str(v)


def _fetch_json(method, url, headers, params=None, body=None, timeout=30):
    """One REST page. Module-level so tests can monkeypatch it with a
    stub vendor server (the SSRF guard blocks loopback hosts, so a
    live local fake server cannot pass the same guard production
    traffic passes — the stub tests the mapping/pagination logic,
    and the guard itself is tested separately)."""
    if params:
        qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        if qs:
            url = url + ("&" if "?" in url else "?") + qs
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    try:
        return json.loads(raw)
    except Exception:
        raise RagosError("validation", "REST source did not return JSON", 400)


def _map_rest_item(row, fields):
    raw_id = _get_path(row, fields.get("id", "id"))
    if raw_id is None or str(raw_id) == "":
        return None
    title = None
    t = fields.get("title")
    if isinstance(t, dict) and "join" in t:
        parts = [_render_value(_get_path(row, cand)).strip() for cand in t["join"]]
        joined = t.get("sep", " ").join(p for p in parts if p)
        if joined:
            title = joined
    else:
        cands = t if isinstance(t, list) else ([t] if isinstance(t, str) else [])
        for cand in cands:
            v = _render_value(_get_path(row, cand))
            if v.strip():
                title = v.strip()
                break
    lines = []
    for p in (fields.get("text") or []):
        v = _render_value(_get_path(row, p))
        if v.strip():
            lines.append(f"{p.rsplit('.', 1)[-1]}: {v.strip()}")
    text = "\n".join(lines).strip()
    if not title:
        title = text[:80] if text else str(raw_id)
    return {"key": str(raw_id), "title": title,
            "data": (title + "\n\n" + text).strip().encode(), "format": "txt"}


def _read_rest_items(conn, store=None, ctx=None, cfg=None):
    from security.guards import check_url_allowed
    from connectors.presets import resolve_preset
    raw = json.loads(conn["config_json"] or "{}")
    spec = resolve_preset(raw)
    base = (spec.get("base_url") or "").rstrip("/")
    if not base:
        raise RagosError("validation", "rest connector base_url is required", 400)
    # Public vendor APIs pass the same SSRF guard as RSS. Private /
    # internal hosts are blocked by design (same rule as /ingest/url);
    # internal systems flow in through the database, directory or MCP
    # connectors instead. An allowlist in the deployer's file config
    # narrows, never widens, the guard.
    allow = ((cfg or {}).get("security", {}) or {}).get("ssrf_allowlist")
    check_url_allowed(base, allow or None)
    auth_env = spec.get("auth_env") or raw.get("auth_env")
    if not auth_env:
        raise RagosError("validation", "auth_env is required: name the environment variable holding the API token", 400)
    cred = os.environ.get(auth_env)
    if not cred:
        raise RagosError("validation", f"credential not set: environment variable {auth_env} is empty (the token itself is never stored)", 400)
    scheme = spec.get("auth_scheme", "Bearer")
    headers = {"User-Agent": "SuccezoRAG-connector/1.0", "Accept": "application/json",
               "Authorization": f"{scheme} {cred}"}
    headers.update(spec.get("headers") or {})
    params = dict(spec.get("params") or {})
    for rp in (spec.get("required_params") or []):
        if not params.get(rp):
            raise RagosError("validation", f"required parameter '{rp}' is empty — set it in the connector config params", 400)
    method = spec.get("method", "GET")
    body = dict(spec.get("body") or {}) if method == "POST" else None
    pagination = spec.get("pagination") or {"type": "none"}
    ptype = pagination.get("type", "none")
    max_pages = spec.get("max_pages", 100)
    timeout = spec.get("timeout", 30)
    items_path = spec.get("items_path", "results")
    fields = spec.get("fields") or {}
    url = base + "/" + (spec.get("path", "") or "").lstrip("/")
    out = []
    fetched = 0
    for _page in range(max_pages):
        page = _fetch_json(method, url, headers,
                           params=params if method == "GET" else None,
                           body=body, timeout=timeout)
        if isinstance(page, dict) and page.get("error"):
            raise RagosError("validation", f"REST source error: {str(page['error'])[:200]}", 400)
        rows = _get_path(page, items_path)
        if not isinstance(rows, list):
            raise RagosError("validation", f"REST source items_path '{items_path}' did not resolve to a list", 400)
        if not rows:
            break
        for row in rows:
            if isinstance(row, dict):
                item = _map_rest_item(row, fields)
                if item:
                    out.append(item)
        fetched += len(rows)
        if ptype == "none":
            break
        if ptype in ("after_param", "response_cursor"):
            nxt = _get_path(page, pagination.get("next_path", ""))
            if not nxt:
                break
            params[pagination["param"]] = str(nxt)
        elif ptype == "body_cursor":
            if not _get_path(page, pagination.get("has_more_path", "")):
                break
            nxt = _get_path(page, pagination.get("next_path", ""))
            if not nxt:
                break
            body[pagination["body_field"]] = str(nxt)
        elif ptype == "next_link":
            nxt = _get_path(page, pagination.get("next_path", ""))
            if not nxt:
                break
            if nxt.startswith("http://") or nxt.startswith("https://"):
                url = nxt
            elif nxt.startswith("/"):
                url = base + nxt
            else:
                url = base + "/" + nxt
            params = {}
        elif ptype == "startAt":
            total = _get_path(page, pagination.get("total_path", ""))
            if total is None or fetched >= int(total):
                break
            params[pagination["param"]] = str(fetched)
        else:
            raise RagosError("validation", f"unknown pagination type: {ptype}", 400)
    return out


def _read_postgres_rows(cfgd):
    if cfgd.get("dsn_env"):
        dsn = os.environ.get(cfgd["dsn_env"])
        if not dsn:
            raise RagosError("validation", f"credential not set: environment variable {cfgd['dsn_env']} is empty", 400)
    else:
        pw_env = cfgd.get("password_env")
        pw = os.environ.get(pw_env) if pw_env else ""
        if pw_env and not pw:
            raise RagosError("validation", f"credential not set: environment variable {pw_env} is empty", 400)
        dsn = ("postgresql://{}:{}@{}:{}/{}".format(
            urllib.parse.quote(str(cfgd.get("user", ""))), urllib.parse.quote(pw),
            cfgd.get("host", "localhost"), cfgd.get("port", 5432), cfgd.get("database", "")))
    try:
        import psycopg as _pg
    except ImportError:
        try:
            import psycopg2 as _pg
        except ImportError:
            raise RagosError("validation", "postgres connector needs psycopg (pip install psycopg[binary]); it is an optional extra like the pgvector driver", 400)
    con = _pg.connect(dsn, connect_timeout=15)
    try:
        cur = con.cursor()
        cur.execute(cfgd["query"])
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        con.close()


def _read_database_items(conn, store=None, ctx=None, cfg=None):
    cfgd = json.loads(conn["config_json"] or "{}")
    engine = cfgd.get("engine")
    query = (cfgd.get("query") or "").strip()
    if not query.upper().startswith("SELECT") or ";" in query:
        raise RagosError("validation", "query must be a single SELECT statement", 400)
    id_col = cfgd.get("id_column")
    title_col = cfgd.get("title_column")
    if not id_col or not title_col:
        raise RagosError("validation", "id_column and title_column are required", 400)
    limit = cfgd.get("limit", 1000)
    if engine == "sqlite":
        path = cfgd.get("path", "")
        if not path or not os.path.isabs(path) or not os.path.isfile(path):
            raise RagosError("not_found", "sqlite database file not found", 404)
        import sqlite3
        # Read-only URI: a connector query can never write, whatever
        # the admin typed (the SELECT guard above is the second layer).
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            cur = con.execute(query)
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        finally:
            con.close()
    elif engine == "postgres":
        rows = _read_postgres_rows(cfgd)
    else:
        raise RagosError("validation", f"unknown database engine: {engine} (sqlite and postgres are supported; MySQL/SQL Server need a driver)", 400)
    rows = rows[:limit]
    if cfgd.get("text_columns") is not None:
        text_cols = cfgd["text_columns"]
    elif rows:
        text_cols = [c for c in rows[0].keys() if c not in (id_col, title_col)]
    else:
        text_cols = []
    out = []
    for r in rows:
        if r.get(id_col) is None or str(r.get(id_col)) == "":
            continue
        title = str(r.get(title_col) or r.get(id_col))
        lines = []
        for c in text_cols:
            v = r.get(c)
            if v is None or str(v) == "":
                continue
            lines.append(f"{c}: {v}")
        out.append({"key": str(r[id_col]), "title": title,
                    "data": (title + "\n\n" + "\n".join(lines)).strip().encode(), "format": "txt"})
    return out


def _read_mcp_items(conn, store, ctx, cfg=None):
    from mcp.client import MCPClient
    cfgd = json.loads(conn["config_json"] or "{}")
    client_id = cfgd.get("mcp_client_id")
    row = store.query_one("SELECT * FROM mcp_clients WHERE id=? AND tenant_id=?",
                          (client_id, ctx.tenant_id)) if client_id else None
    if not row:
        raise RagosError("not_found", "mcp client not found", 404)
    if row["transport"] == "stdio" and not ((cfg or {}).get("security", {}) or {}).get("allow_mcp_stdio_commands", False):
        raise RagosError("forbidden", "stdio MCP commands are disabled by the deployer (security.allow_mcp_stdio_commands)", 403)
    cmd = json.loads(row["command_json"] or "[]")
    client = MCPClient(transport=row["transport"], command=cmd[0] if cmd else None,
                       args=cmd[1:] if len(cmd) > 1 else [], url=row["url"])
    prefix = cfgd.get("resource_prefix", "")
    max_resources = cfgd.get("max_resources", 100)
    items = []
    errors = []
    try:
        if row["transport"] == "stdio":
            client.connect_stdio()
        res = client.list_resources()
        resources = res.get("resources", []) if isinstance(res, dict) else []
        for r in resources[:max_resources]:
            uri = r.get("uri", "")
            if not uri:
                continue
            if prefix and not uri.startswith(prefix):
                continue
            try:
                data = client.read_resource(uri)
                contents = data.get("contents", []) if isinstance(data, dict) else []
                texts = [c.get("text", "") for c in contents if isinstance(c, dict) and c.get("text")]
                if not texts:
                    errors.append({"key": uri, "error": "binary resource not ingested (text resources only)"})
                    continue
                items.append({"key": uri, "title": r.get("name") or uri,
                              "data": "\n\n".join(texts).encode(), "format": "txt"})
            except Exception as e:
                errors.append({"key": uri, "error": str(e)[:200]})
    finally:
        client.close()
    # Tuple contract: the sync loop unpacks (items, pre_errors) so a
    # failed resource counts as failed without failing the whole sync.
    return items, errors


_SECRET_KEYS = {"token", "api_key", "apikey", "password", "secret", "bearer",
                "authorization", "passwd", "pwd"}


def _scan_secrets(obj):
    """A connector config must never carry a credential value: names
    of environment variables (auth_env / password_env / dsn_env) are
    the only credential references allowed. Scanned recursively so a
    value cannot hide inside params, body or headers."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and k.lower() in _SECRET_KEYS:
                raise RagosError("validation", f"connector config must not contain a secret value under '{k}': put the credential in an environment variable and name it (auth_env / password_env / dsn_env)", 400)
            _scan_secrets(v)
    elif isinstance(obj, list):
        for v in obj:
            _scan_secrets(v)


_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{1,127}")


def _check_kb(store, tenant_id, kb_id, embedder_name):
    """A connector's target KB must exist in the tenant and must not
    name a different embedding model (same RAGFlow invariant as the
    REST ingest route: mixing vector spaces breaks retrieval)."""
    row = store.query_one("SELECT config_json FROM kbs WHERE id=? AND tenant_id=?", (kb_id, tenant_id))
    if not row:
        raise RagosError("not_found", "kb not found", 404)
    try:
        kcfg = json.loads(row["config_json"] or "{}")
    except Exception:
        kcfg = {}
    emb = kcfg.get("embedding") if isinstance(kcfg.get("embedding"), dict) else {}
    model = (emb or {}).get("model")
    if model and embedder_name and model != embedder_name:
        raise RagosError("validation", f"kb embedding model ({model}) does not match this server's embedding model ({embedder_name})", 400)


def _validate_rest(config):
    from connectors.presets import resolve_preset, REST_PRESETS
    if config.get("preset") and config["preset"] not in REST_PRESETS:
        raise RagosError("validation", f"unknown preset: {config['preset']}", 400)
    spec = resolve_preset(config)
    base = spec.get("base_url", "")
    if not base:
        raise RagosError("validation", "base_url is required (or pick a preset)", 400)
    from security.guards import check_url_allowed
    check_url_allowed(base, None)
    auth_env = spec.get("auth_env") or config.get("auth_env")
    if not auth_env or not _ENV_NAME.fullmatch(auth_env):
        raise RagosError("validation", "auth_env must be an environment variable NAME (e.g. HUBSPOT_API_KEY), never the key itself", 400)
    if spec.get("method", "GET") not in ("GET", "POST"):
        raise RagosError("validation", "method must be GET or POST", 400)
    ptype = (spec.get("pagination") or {}).get("type", "none")
    if ptype not in ("none", "after_param", "response_cursor", "body_cursor", "next_link", "startAt"):
        raise RagosError("validation", f"unknown pagination type: {ptype}", 400)
    if not spec.get("items_path"):
        raise RagosError("validation", "items_path is required", 400)
    if not isinstance(spec.get("fields"), dict) or not spec["fields"].get("id"):
        raise RagosError("validation", "fields.id is required", 400)
    for rp in (spec.get("required_params") or []):
        if not (spec.get("params") or {}).get(rp):
            raise RagosError("validation", f"required parameter '{rp}' is empty — set it in the connector config params", 400)
    mp = spec.get("max_pages", 100)
    if isinstance(mp, bool) or not isinstance(mp, int) or not 1 <= mp <= 1000:
        raise RagosError("validation", "max_pages must be an integer 1..1000", 400)
    to = spec.get("timeout", 30)
    if isinstance(to, bool) or not isinstance(to, int) or not 5 <= to <= 120:
        raise RagosError("validation", "timeout must be an integer 5..120 seconds", 400)


def _validate_database(config):
    engine = config.get("engine")
    if engine not in ("sqlite", "postgres"):
        raise RagosError("validation", "engine must be sqlite or postgres", 400)
    query = (config.get("query") or "").strip()
    if not query.upper().startswith("SELECT") or ";" in query:
        raise RagosError("validation", "query must be a single SELECT statement", 400)
    if not config.get("id_column") or not config.get("title_column"):
        raise RagosError("validation", "id_column and title_column are required", 400)
    if config.get("text_columns") is not None and not isinstance(config["text_columns"], list):
        raise RagosError("validation", "text_columns must be a list", 400)
    limit = config.get("limit", 1000)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000:
        raise RagosError("validation", "limit must be an integer 1..10000", 400)
    if engine == "sqlite":
        path = config.get("path", "")
        if not isinstance(path, str) or not os.path.isabs(path):
            raise RagosError("validation", "sqlite path must be absolute", 400)
        if not os.path.isfile(path):
            raise RagosError("not_found", "sqlite database file not found", 404)
    else:
        if config.get("dsn_env"):
            if not _ENV_NAME.fullmatch(config["dsn_env"]):
                raise RagosError("validation", "dsn_env must be an environment variable NAME", 400)
        else:
            for f in ("host", "database", "user"):
                if not config.get(f):
                    raise RagosError("validation", f"postgres {f} is required (or use dsn_env)", 400)
            if config.get("password_env") and not _ENV_NAME.fullmatch(config["password_env"]):
                raise RagosError("validation", "password_env must be an environment variable NAME", 400)
            if config.get("port") is not None and (not isinstance(config["port"], int) or not 1 <= config["port"] <= 65535):
                raise RagosError("validation", "port must be an integer 1..65535", 400)


def validate_connector_config(kind, config, store, tenant_id, embedder_name, interval_seconds=0):
    """Shared by the REST create route and the sync path: one
    validation, so a connector that passes creation can never fail
    validation at sync time for a reason creation would have caught
    (the KB is re-checked at sync because it can change afterwards).
    interval_seconds is the route-level column, needed to validate
    interval mode (the column, not config, holds the interval)."""
    if kind not in ("directory", "rss", "rest", "database", "mcp"):
        raise RagosError("validation", "kind must be directory, rss, rest, database or mcp", 400)
    if not isinstance(config, dict):
        raise RagosError("validation", "config must be an object", 400)
    _scan_secrets(config)
    kb_id = config.get("kb_id")
    if kb_id is not None:
        if not isinstance(kb_id, str) or not kb_id:
            raise RagosError("validation", "kb_id must be a string", 400)
        _check_kb(store, tenant_id, kb_id, embedder_name)
    acl_roles = config.get("acl_roles")
    if acl_roles is not None:
        from security.auth import ROLES as _ROLES
        if not isinstance(acl_roles, list) or not set(acl_roles).issubset(set(_ROLES)):
            raise RagosError("validation", "acl_roles must be known roles", 400)
    acl_users = config.get("acl_users")
    if acl_users is not None and (not isinstance(acl_users, list) or not all(isinstance(u, str) for u in acl_users)):
        raise RagosError("validation", "acl_users must be a list of user ids", 400)
    # v1.22 scheduling: mode + cron + timezone, and run_after chains.
    sched = config.get("schedule")
    if sched is not None:
        if not isinstance(sched, dict):
            raise RagosError("validation", "schedule must be an object", 400)
        mode = sched.get("mode")
        if mode is None:
            mode = "cron" if sched.get("cron") else "manual"
        if mode not in ("manual", "interval", "cron"):
            raise RagosError("validation", "schedule.mode must be manual, interval or cron", 400)
        if mode == "interval" and (not interval_seconds or interval_seconds <= 0):
            raise RagosError("validation", "interval mode requires interval_seconds > 0", 400)
        if mode == "cron":
            from connectors.schedule import validate_cron as _vc
            _vc(sched.get("cron", ""), sched.get("timezone", "UTC"))
    run_after = config.get("run_after")
    if run_after is not None:
        if not isinstance(run_after, list) or not all(isinstance(x, str) for x in run_after):
            raise RagosError("validation", "run_after must be a list of connector ids", 400)
        if len(run_after) > 20:
            raise RagosError("validation", "run_after may list at most 20 connectors", 400)
        for dep in run_after:
            if not store.query_one("SELECT id FROM connectors WHERE id=? AND tenant_id=?", (dep, tenant_id)):
                raise RagosError("not_found", f"run_after connector not found: {dep}", 404)
        # No cycle check is needed: a connector can only reference
        # connectors that already exist, so every edge points to an
        # older connector and the run_after graph is a DAG by
        # construction. (A runtime depth cap still guards chains.)
    if kind == "directory":
        path = config.get("path", "")
        if not isinstance(path, str) or not os.path.isabs(path):
            raise RagosError("validation", "directory path must be absolute", 400)
        if not os.path.isdir(path):
            raise RagosError("not_found", "directory not found", 404)
    elif kind == "rss":
        from security.guards import check_url_allowed
        check_url_allowed(config.get("url", ""), None)
    elif kind == "rest":
        _validate_rest(config)
    elif kind == "database":
        _validate_database(config)
    elif kind == "mcp":
        cid = config.get("mcp_client_id")
        if not cid:
            raise RagosError("validation", "mcp_client_id is required", 400)
        if not store.query_one("SELECT id FROM mcp_clients WHERE id=? AND tenant_id=?", (cid, tenant_id)):
            raise RagosError("not_found", "mcp client not found", 404)
        mr = config.get("max_resources", 100)
        if isinstance(mr, bool) or not isinstance(mr, int) or not 1 <= mr <= 1000:
            raise RagosError("validation", "max_resources must be an integer 1..1000", 400)
    return dict(config)


def secret_status(kind, config):
    """What the GUI may show about a connector's credential: the
    environment variable NAME and whether it is currently set.
    The value is never read into a response, a log, or the config."""
    if kind == "rest":
        env = (config or {}).get("auth_env")
        return {"secret_env": env, "secret_set": bool(env and os.environ.get(env))}
    if kind == "database" and (config or {}).get("engine") == "postgres":
        env = (config or {}).get("password_env") or (config or {}).get("dsn_env")
        return {"secret_env": env, "secret_set": bool(env and os.environ.get(env))}
    return {"secret_env": None, "secret_set": None}


_READERS = {"directory": _read_directory_items, "rss": _read_rss_items,
            "rest": _read_rest_items, "database": _read_database_items,
            "mcp": _read_mcp_items}


def enqueue_connector_sync(store, tenant_id, connector_id, user_id, next_run_at=None, chain_depth=0, exclude_job_id=None):
    """Create a connector_sync job unless one is already pending or
    running for this connector. Returns (job_id, created). The
    pending check matches the params JSON (the canonical place the
    connector id lives); the check + insert run in one BEGIN
    IMMEDIATE transaction, so two concurrent triggers cannot both
    create a job. Only due jobs block: a future-scheduled job does
    not stop an immediate trigger (see the query below). Callers that want immediate execution spawn the
    claim thread themselves; otherwise the background poll loop
    picks the job up within ~5 s. next_run_at=None means 'run as
    soon as claimed'; a future value means 'not before then'.
    exclude_job_id is the job currently executing this sync: a
    recurrence enqueued from inside its own sync must not match
    itself, or no connector would ever reschedule (the running job
    is always a 'running' row for the same connector)."""
    params = {"connector_id": connector_id}
    if chain_depth:
        params["chain_depth"] = chain_depth
    like = f'%"connector_id": "{connector_id}"%'
    # Dedup matches only jobs that are actually about to run: a
    # RUNNING job, or a PENDING job that is due (no next_run_at, or
    # one in the past). A job scheduled for the FUTURE (a cron run
    # tomorrow) must NOT block an immediate trigger today — the
    # caller asked for a sync now, and answering with tomorrow's
    # job would silently do nothing until then. When the immediate
    # sync completes, its recurrence dedups against that same
    # future job instead of creating a second one.
    _now = now_iso()
    with store.transaction():
        if exclude_job_id:
            row = store.query_one(
                "SELECT id FROM jobs WHERE tenant_id=? AND kind='connector_sync'"
                " AND (status='running' OR (status='pending' AND (next_run_at IS NULL OR next_run_at <= ?)))"
                " AND params LIKE ? AND id != ? ORDER BY created_at LIMIT 1",
                (tenant_id, _now, like, exclude_job_id))
        else:
            row = store.query_one(
                "SELECT id FROM jobs WHERE tenant_id=? AND kind='connector_sync'"
                " AND (status='running' OR (status='pending' AND (next_run_at IS NULL OR next_run_at <= ?)))"
                " AND params LIKE ? ORDER BY created_at LIMIT 1",
                (tenant_id, _now, like))
        if row:
            return row["id"], False
        jid = new_id("JOB")
        store.execute(
            "INSERT INTO jobs(id, tenant_id, kind, status, detail, params, created_at, updated_at, user_id, attempts, next_run_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,0,?)",
            (jid, tenant_id, "connector_sync", "pending", json.dumps(params), json.dumps(params),
             now_iso(), now_iso(), user_id, next_run_at))
        return jid, True


def pending_next_runs(store, tenant_id):
    """Earliest pending scheduled run per connector, for list/detail
    display. One query + Python matching (not a LIKE on JSON): a
    pending job with next_run_at set is a scheduled run; a pending
    job without one is an immediate run and has no 'next' time."""
    out = {}
    for row in store.query(
            "SELECT params, next_run_at FROM jobs WHERE tenant_id=? AND kind='connector_sync'"
            " AND status='pending' AND next_run_at IS NOT NULL ORDER BY next_run_at",
            (tenant_id,)):
        try:
            params = json.loads(row["params"] or "{}")
        except Exception:
            continue
        cid = params.get("connector_id")
        if cid and cid not in out:
            out[cid] = row["next_run_at"]
    return out


def run_connector_sync(store, cfg, embedder, artifacts_dir, ctx, connector_id, chain_depth=0, current_job_id=None):
    """Run one sync. Returns counts; raises only for connector-level
    failures (missing connector, unreadable source). Per-item errors
    are collected, never fatal to the whole sync. chain_depth is
    how deep this sync sits in a run_after chain (0 = directly
    triggered or scheduled); it caps chain propagation.
    current_job_id is the job row running this sync (the worker
    passes it); recurrence must exclude it from the dedup check,
    or it would match itself and never reschedule."""
    from ingestion.pipeline import ingest as _ing
    conn = store.query_one("SELECT * FROM connectors WHERE id=? AND tenant_id=?",
                           (connector_id, ctx.tenant_id))
    if not conn:
        raise RagosError("not_found", "connector not found", 404)
    if not conn["enabled"]:
        raise RagosError("validation", "connector is disabled", 400)
    reader = _READERS.get(conn["kind"])
    if not reader:
        raise RagosError("validation", f"unknown connector kind: {conn['kind']}", 400)
    # Targeting is re-checked at sync time (the KB can change after
    # creation): same KB-exists + embedding-model rule as creation.
    _cfgd = json.loads(conn["config_json"] or "{}")
    _kb_id = _cfgd.get("kb_id")
    if _kb_id:
        _check_kb(store, ctx.tenant_id, _kb_id, embedder.name)
    res = reader(conn, store, ctx, cfg)
    if isinstance(res, tuple):
        items, _pre_errors = res
    else:
        items, _pre_errors = res, []
    state = _state(conn)
    seen = set()
    ingested = updated = deleted = 0
    errors = list(_pre_errors)
    notes = []
    for it in items:
        seen.add(it["key"])
        h = hashlib.sha256(it["data"]).hexdigest()
        prev = state.get(it["key"])
        if prev and prev.get("hash") == h:
            continue
        try:
            res = _ing(store, cfg, embedder, artifacts_dir, ctx, it["title"], it["format"], it["data"],
                       source_uri=f"connector:{conn['id']}:{it['key']}",
                       metadata={"connector_id": conn["id"], "connector_key": it["key"]},
                       kb_id=_kb_id, acl_roles=_cfgd.get("acl_roles"), acl_users=_cfgd.get("acl_users"))
            state[it["key"]] = {"hash": h, "doc_id": res["doc_id"], "title": it["title"]}
            if prev:
                updated += 1
                # The old row must stop retrieving even when global
                # doc versioning is off: sync owns this document (its
                # metadata carries connector_id), so the engine filter
                # hides sync-superseded rows unconditionally — UNLESS
                # another connector still references it. Byte-identical
                # content is one row by schema design (see the ingest
                # dedup note), so two connectors can share a row; if
                # one source changes, superseding would silently hide
                # the other source's item. Leave it live and note the
                # divergence instead: retrieval shows both versions,
                # nothing disappears.
                try:
                    _shared = False
                    for _orow in store.query("SELECT last_state_json FROM connectors WHERE tenant_id=? AND id!=?",
                                             (ctx.tenant_id, conn["id"])):
                        try:
                            _ostate = json.loads(_orow["last_state_json"] or "{}")
                        except Exception:
                            _ostate = {}
                        if any((v or {}).get("doc_id") == prev["doc_id"] for v in _ostate.values()):
                            _shared = True
                            break
                    if _shared:
                        notes.append({"key": it["key"],
                                      "note": "previous document still referenced by another connector; left live instead of superseded"})
                    else:
                        prow = store.query_one("SELECT metadata_json FROM documents WHERE id=? AND tenant_id=?",
                                               (prev.get("doc_id"), ctx.tenant_id))
                        if prow:
                            pmeta = json.loads(prow["metadata_json"] or "{}")
                            pmeta["superseded_by"] = res["doc_id"]
                            store.execute("UPDATE documents SET metadata_json=? WHERE id=?",
                                          (json.dumps(pmeta), prev["doc_id"]))
                except Exception:
                    pass
            else:
                ingested += 1
        except Exception as e:
            errors.append({"key": it["key"], "error": str(e)[:200]})
    # Removed items: soft-delete their documents (metadata flag, so
    # the engine filter excludes them; rows stay for audit).
    for key in list(state):
        if key in seen:
            continue
        doc_id = state[key].get("doc_id")
        if doc_id:
            try:
                row = store.query_one("SELECT metadata_json FROM documents WHERE id=? AND tenant_id=?",
                                      (doc_id, ctx.tenant_id))
                if row:
                    meta = json.loads(row["metadata_json"] or "{}")
                    meta["connector_deleted"] = True
                    store.execute("UPDATE documents SET metadata_json=? WHERE id=?",
                                  (json.dumps(meta), doc_id))
                    deleted += 1
            except Exception as e:
                errors.append({"key": key, "error": str(e)[:200]})
        del state[key]
    _save_state(store, conn["id"], state)
    result = {"connector_id": conn["id"], "ingested": ingested, "updated": updated,
              "deleted": deleted, "failed": len(errors), "errors": errors[:20],
              "notes": notes, "items_seen": len(seen)}
    # v1.22 scheduling: the next run follows the connector's
    # schedule (manual = none; interval = now + interval; cron =
    # next cron occurrence after now), enqueued with next_run_at
    # for the worker loop. A failed sync does NOT reschedule and
    # does NOT chain — the operator re-runs it after fixing the
    # source (same fail-visible rule as v1.20). A triggered run
    # never shifts a cron schedule (next occurrence is computed
    # from now, not from the last run); it does reset an interval
    # clock. Dedup means a recurrence never duplicates a manual
    # sync that is already pending.
    if not errors:
        try:
            from connectors.schedule import next_runs_for_schedule as _nrs
            import datetime as _dt
            _next = _nrs(_cfgd, conn["interval_seconds"] or 0, _dt.datetime.now(_dt.timezone.utc), 1)
        except Exception:
            _next = []
        if _next:
            enqueue_connector_sync(store, ctx.tenant_id, conn["id"], ctx.user_id, next_run_at=_next[0],
                                   exclude_job_id=current_job_id)
            result["next_run_at"] = _next[0]
            result["scheduled_next_run_at"] = _next[0]
        # Chains: on success, enqueue each dependent connector.
        # Depth-capped at 10 as defense in depth (the DAG invariant
        # already rules out cycles). Missing/disabled dependents
        # are noted, never fatal to this sync.
        if chain_depth < 10:
            for _dep in (_cfgd.get("run_after") or []):
                if _dep == conn["id"]:
                    continue
                _drow = store.query_one("SELECT id, enabled FROM connectors WHERE id=? AND tenant_id=?",
                                        (_dep, ctx.tenant_id))
                if not _drow:
                    notes.append({"key": _dep, "note": "run_after connector no longer exists; skipped"})
                    continue
                if not _drow["enabled"]:
                    notes.append({"key": _dep, "note": "run_after connector is disabled; skipped"})
                    continue
                enqueue_connector_sync(store, ctx.tenant_id, _dep, ctx.user_id, chain_depth=chain_depth + 1)
        else:
            notes.append({"key": conn["id"], "note": "chain depth cap (10) reached; dependents not enqueued"})
    return result
