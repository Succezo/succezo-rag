"""Database-backend setup helpers (deploy-time wizard + Admin database card).

The app has three vector-store backends, all already implemented:

* ``sqlite``   — the default. Nothing to configure, nothing to run.
* ``pgvector`` — PostgreSQL + the pgvector extension. Needs a running
  Postgres server and the optional ``psycopg`` driver (never bundled,
  so the default deployment stays stdlib-only).
* ``qdrant``   — a running Qdrant server over HTTP.

This module holds the pure, testable logic shared by the wizard
(``scripts/setup.py``) and the Admin API (``POST /api/v1/admin/database``):

* building a Postgres DSN from separate host/port/database/user/secret
  fields, so an admin never has to hand-write a DSN string;
* parsing/redacting a DSN — a redacted view must never contain the
  secret, and a status response must never contain the full DSN;
* read-only connection tests, run BEFORE a new setting is saved, so a
  bad host/credential can never be saved and then brick vector search;
* the effective-backend status view (which source actually wins).

Precedence, stated once so docs, UI and code agree: a DSN saved in
config (file config, then the admin global profile) wins over the
``RAGOS_PG_DSN`` environment value; the environment value is used only
when no config DSN is set. The status view reports which source won,
so a saved change is never silently ignored.
"""
from __future__ import annotations
import os, re, urllib.parse, urllib.request, urllib.error

BACKENDS = ("sqlite", "pgvector", "qdrant")
_DB_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*$")


def build_pg_dsn(host, port, database, user, secret):
    """Build a Postgres DSN from fields. User/secret are URL-encoded so
    special characters in a password cannot corrupt the DSN."""
    host = (host or "").strip()
    database = (database or "").strip()
    user = (user or "").strip()
    if not host or "://" in host or "/" in host or "@" in host:
        raise ValueError("postgres host must be a plain hostname or IP (no scheme, path or userinfo)")
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise ValueError("postgres port must be a number")
    if not 1 <= port <= 65535:
        raise ValueError("postgres port must be 1..65535")
    if not database or not _DB_NAME_RE.match(database):
        raise ValueError("postgres database must be a plain name (letters, digits, _, ., -)")
    if not user:
        raise ValueError("postgres user must not be empty")
    secret = "" if secret is None else str(secret)
    return ("postgresql://%s:%s@%s:%d/%s" % (
        urllib.parse.quote(user, safe=""), urllib.parse.quote(secret, safe=""),
        host, port, urllib.parse.quote(database, safe="")))


def parse_pg_dsn(dsn):
    """Parse a DSN into fields. Raises ValueError on anything malformed.
    The returned dict DOES contain the secret — callers must redact
    before returning it anywhere (see redact_dsn / database_status)."""
    if not isinstance(dsn, str) or not dsn.strip():
        raise ValueError("postgres DSN is empty")
    u = urllib.parse.urlparse(dsn.strip())
    if u.scheme not in ("postgresql", "postgres") or not u.hostname or not u.path or u.path == "/":
        raise ValueError("postgres DSN must look like postgresql://user:secret@host:port/database")
    return {"host": u.hostname,
            "port": u.port or 5432,
            "database": urllib.parse.unquote(u.path.lstrip("/")),
            "user": urllib.parse.unquote(u.username or ""),
            "secret": urllib.parse.unquote(u.password or ""),
            "secret_set": bool(u.password)}


def redact_dsn(dsn):
    """Mask the secret inside a DSN (or any URL with userinfo). Safe to
    log and to show to admins; never contains the real secret."""
    if not isinstance(dsn, str) or "://" not in dsn:
        return dsn
    return re.sub(r"(://)[^/@]+@", r"\1***@", dsn)


def _mask_url(url):
    return redact_dsn(url)


def effective_pg_dsn(cfg):
    """Return (dsn, source) where source is 'config', 'env' or 'none'.
    Config wins over the environment value — that is what makes an
    Admin UI change take effect even when RAGOS_PG_DSN is set."""
    st = (cfg or {}).get("storage", {}) if isinstance(cfg, dict) else {}
    if st.get("pg_dsn"):
        return st["pg_dsn"], "config"
    env = os.environ.get("RAGOS_PG_DSN", "").strip()
    if env:
        return env, "env"
    return "", "none"


def database_status(cfg):
    """Redacted status view for GET /api/v1/admin/database. Contains no
    secret and no full DSN — only parts safe to display, plus flags."""
    st = (cfg or {}).get("storage", {}) if isinstance(cfg, dict) else {}
    backend = st.get("vector_store", "sqlite")
    if backend not in BACKENDS:
        backend = "sqlite"
    out = {"backend": backend, "configured": backend != "sqlite",
           "qdrant_url": _mask_url(st.get("qdrant_url", "")) if st.get("qdrant_url") else "",
           "qdrant_collection": st.get("qdrant_collection", "ragos_chunks"),
           "env_dsn_set": bool(os.environ.get("RAGOS_PG_DSN", "").strip())}
    dsn, source = effective_pg_dsn(cfg)
    out["dsn_source"] = source if backend == "pgvector" else "none"
    out["dsn_set"] = bool(dsn) if backend == "pgvector" else False
    if backend == "pgvector" and dsn:
        try:
            parts = parse_pg_dsn(dsn)
            out.update({"host": parts["host"], "port": parts["port"],
                        "database": parts["database"], "user": parts["user"],
                        "secret_set": parts["secret_set"]})
        except ValueError:
            out.update({"host": "", "port": 5432, "database": "", "user": "",
                        "secret_set": False, "dsn_invalid": True})
    else:
        out.update({"host": "", "port": 5432, "database": "", "user": "",
                    "secret_set": False})
    return out


def test_pg_connection(dsn):
    """Read-only connection test: SELECT 1 + pgvector extension check.
    Raises RuntimeError with a safe message (never echoes the DSN).
    Returns {"postgres": "ok", "pgvector_extension": bool}."""
    try:
        import psycopg
    except ImportError:
        raise RuntimeError("psycopg is not installed: run pip install 'psycopg[binary]' to enable the pgvector backend")
    try:
        conn = psycopg.connect(dsn, connect_timeout=10)
    except Exception as e:
        raise RuntimeError("could not connect to postgres: %s" % (str(e)[:200],))
    try:
        with conn, conn.cursor() as cur:
            cur.execute("SELECT 1"); cur.fetchone()
            cur.execute("SELECT COUNT(*) FROM pg_extension WHERE extname='vector'")
            has_vector = cur.fetchone()[0] > 0
        return {"postgres": "ok", "pgvector_extension": has_vector}
    except Exception as e:
        raise RuntimeError("postgres connection test failed: %s" % (str(e)[:200],))
    finally:
        try: conn.close()
        except Exception: pass


def ensure_pgvector(dsn):
    """Deploy-time setup step (wizard only): CREATE EXTENSION IF NOT
    EXISTS vector. The chunk table itself is created by Vector sync
    (ensure_collection) once the server runs."""
    try:
        import psycopg
    except ImportError:
        raise RuntimeError("psycopg is not installed: run pip install 'psycopg[binary]' to enable the pgvector backend")
    try:
        conn = psycopg.connect(dsn, connect_timeout=10)
    except Exception as e:
        raise RuntimeError("could not connect to postgres: %s" % (str(e)[:200],))
    try:
        with conn, conn.cursor() as cur:
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
            conn.commit()
    except Exception as e:
        raise RuntimeError("could not enable the pgvector extension: %s" % (str(e)[:200],))
    finally:
        try: conn.close()
        except Exception: pass


def test_qdrant_connection(url):
    """Read-only Qdrant health check. Raises RuntimeError on failure."""
    if not isinstance(url, str) or not url.strip().startswith(("http://", "https://")):
        raise ValueError("qdrant url must start with http:// or https://")
    req = urllib.request.Request(url.rstrip("/") + "/", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            if r.status != 200:
                raise RuntimeError("qdrant returned HTTP %d" % r.status)
        return {"qdrant": "ok"}
    except urllib.error.HTTPError as e:
        raise RuntimeError("qdrant returned HTTP %d" % e.code)
    except Exception as e:
        raise RuntimeError("could not reach qdrant: %s" % (str(e)[:200],))


def validate_database_fields(body):
    """Validate an admin/wizard database request body. Returns the
    storage patch (pg_dsn/qdrant fields) WITHOUT saving anything.
    `body` may omit the "password" key entirely to mean 'keep the stored
    secret'; an explicit empty value means trust/secretless auth."""
    backend = (body.get("backend") or "").strip()
    if backend not in BACKENDS:
        raise ValueError("backend must be one of: sqlite, pgvector, qdrant")
    patch = {"vector_store": backend, "pg_dsn": "", "qdrant_url": "", "qdrant_collection": "ragos_chunks"}
    if backend == "pgvector":
        if body.get("dsn"):
            # Raw DSN still accepted (back-compat with the old UI field),
            # but the structured fields are the recommended path.
            parse_pg_dsn(body["dsn"])
            patch["pg_dsn"] = body["dsn"].strip()
        else:
            secret = body.get("_stored_secret", "") if "password" not in body else body.get("password", "")
            patch["pg_dsn"] = build_pg_dsn(body.get("host"), body.get("port", 5432),
                                           body.get("database"), body.get("user"), secret)
    elif backend == "qdrant":
        url = (body.get("qdrant_url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise ValueError("qdrant_url must start with http:// or https://")
        patch["qdrant_url"] = url
        if body.get("qdrant_collection"):
            patch["qdrant_collection"] = str(body["qdrant_collection"])
    return patch


def test_backend(patch):
    """Run the read-only connection test for a candidate storage patch.
    sqlite always passes; pgvector/qdrant raise RuntimeError/ValueError
    with a safe message on failure."""
    if patch["vector_store"] == "pgvector":
        return test_pg_connection(patch["pg_dsn"])
    if patch["vector_store"] == "qdrant":
        return test_qdrant_connection(patch["qdrant_url"])
    return {"sqlite": "ok"}
