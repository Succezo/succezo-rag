#!/usr/bin/env python3
"""Deploy-time database setup wizard.

Run BEFORE first starting the server (or any time you want to change
the deployment's database):

    python3 scripts/setup.py
    python3 scripts/setup.py --non-interactive --backend pgvector \\
        --host 127.0.0.1 --db-name ragos --db-user ragos

It asks which database the deployment should use — SQLite (the
default, nothing to run), PostgreSQL + pgvector, or Qdrant — then
configures everything automatically:

* sqlite:   writes storage.vector_store=sqlite (no server needed).
* pgvector: collects host/port/database/user/secret, builds the DSN,
  tests the connection, enables the pgvector extension, and writes
  storage.vector_store=pgvector + storage.pg_dsn.
* qdrant:   collects the server URL, tests it, and writes
  storage.vector_store=qdrant + storage.qdrant_url.

The result is written to a JSON config file (default
config/compact.json, or --config PATH). Start the server with that
file:  RAGOS_CONFIG=config/compact.json python3 -m api.server

After deployment, an admin can change the database again from the
Admin tab (Database card) without touching this file — the admin
global profile overrides the file config.

Security notes, stated plainly:
* The secret you type here is written into the config file (that is
  what makes the deployment self-contained). Prefer a dedicated
  database user with rights only on this one database, and prefer
  file permissions 0600 on the config file. If you would rather keep
  the secret out of files entirely, set RAGOS_PG_DSN in the server
  environment instead and leave pg_dsn empty here — but note a config
  DSN, when set, wins over the environment value.
* The secret is never printed by this script, not even in summaries.
"""
from __future__ import annotations
import argparse, getpass, json, os, sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from common.config import DEFAULTS, deep_merge, validate  # noqa: E402
from common.brand import banner as brand_banner  # noqa: E402
from storage.database import (BACKENDS, build_pg_dsn, ensure_pgvector,  # noqa: E402
                              redact_dsn, test_backend)


def _ask(prompt, default=None):
    suffix = " [%s]" % default if default not in (None, "") else ""
    v = input(prompt + suffix + ": ").strip()
    return v if v else (default or "")


def _choose_backend(args):
    if args.backend:
        if args.backend not in BACKENDS:
            raise SystemExit("backend must be one of: " + ", ".join(BACKENDS))
        return args.backend
    print("Which database should this deployment use?")
    print("  1) sqlite    — built-in, no server to run (default)")
    print("  2) pgvector  — PostgreSQL + pgvector extension (scale-out, SQL)")
    print("  3) qdrant    — Qdrant vector database over HTTP")
    choice = _ask("Choice (1/2/3 or name)", "1").lower()
    return {"1": "sqlite", "2": "pgvector", "3": "qdrant"}.get(choice, choice if choice in BACKENDS else "sqlite")


def _collect(backend, args):
    patch = {"vector_store": backend, "pg_dsn": "", "qdrant_url": "", "qdrant_collection": "ragos_chunks"}
    if backend == "pgvector":
        host = args.host or (None if args.non_interactive else _ask("Postgres host", "127.0.0.1"))
        port = args.port or (None if args.non_interactive else _ask("Postgres port", "5432"))
        db = args.db_name or (None if args.non_interactive else _ask("Database name", "ragos"))
        user = args.db_user or (None if args.non_interactive else _ask("Database user", "ragos"))
        if args.non_interactive:
            secret = args.db_pass or ""
        else:
            secret = getpass.getpass("Database password (typed characters are hidden): ")
        if not host or not db or not user:
            raise SystemExit("pgvector needs --host, --db-name and --db-user (or answer the prompts)")
        patch["pg_dsn"] = build_pg_dsn(host, port or 5432, db, user, secret)
    elif backend == "qdrant":
        url = args.qdrant_url or (None if args.non_interactive else _ask("Qdrant URL", "http://127.0.0.1:6333"))
        if not url:
            raise SystemExit("qdrant needs --qdrant-url (or answer the prompt)")
        patch["qdrant_url"] = url
        patch["qdrant_collection"] = args.qdrant_collection or "ragos_chunks"
    return patch


def main(argv=None):
    ap = argparse.ArgumentParser(description="Deploy-time database setup wizard")
    ap.add_argument("--config", default="config/compact.json", help="config file to write (default: config/compact.json)")
    ap.add_argument("--backend", choices=list(BACKENDS), help="sqlite, pgvector or qdrant (prompted if omitted)")
    ap.add_argument("--host", help="postgres host")
    ap.add_argument("--port", type=int, help="postgres port")
    ap.add_argument("--db-name", help="postgres database name")
    ap.add_argument("--db-user", help="postgres user")
    ap.add_argument("--db-pass", help="postgres secret (prefer the hidden prompt; avoid shell history)")
    ap.add_argument("--qdrant-url", help="qdrant base URL")
    ap.add_argument("--qdrant-collection", default="ragos_chunks")
    ap.add_argument("--non-interactive", action="store_true", help="fail instead of prompting")
    ap.add_argument("--save-anyway", action="store_true", help="write the config even if the connection test fails")
    ap.add_argument("--skip-test", action="store_true", help="do not test the connection")
    args = ap.parse_args(argv)

    print(brand_banner())
    print("Database setup: choose a backend and this wizard configures it.")
    backend = _choose_backend(args)
    patch = _collect(backend, args)

    tested = None
    if backend != "sqlite" and not args.skip_test:
        try:
            tested = test_backend(patch)
            print("Connection test: OK (%s)" % (tested,))
        except Exception as e:
            print("Connection test FAILED: %s" % e)
            if args.non_interactive and not args.save_anyway:
                raise SystemExit("not saving: connection test failed (use --save-anyway to write anyway)")
            if not args.non_interactive:
                if _ask("Save anyway?", "n").lower() not in ("y", "yes"):
                    raise SystemExit("aborted; nothing was written")
            tested = {"status": "failed", "error": str(e)[:200]}
    if backend == "pgvector" and tested and tested.get("postgres") == "ok":
        try:
            ensure_pgvector(patch["pg_dsn"])
            print("pgvector extension: enabled")
        except Exception as e:
            print("WARNING: could not enable pgvector extension: %s" % e)

    # Merge into the target config file, preserving everything else.
    base = json.loads(json.dumps(DEFAULTS))
    existing = {}
    if os.path.exists(args.config):
        with open(args.config) as f:
            existing = json.load(f)
    merged = validate(deep_merge(deep_merge(base, existing), {"storage": patch}))
    out = {"storage": merged["storage"]}
    # Keep any other sections the file already had, untouched.
    for k, v in existing.items():
        if k != "storage":
            out[k] = v
    os.makedirs(os.path.dirname(args.config) or ".", exist_ok=True)
    tmp = args.config + ".tmp"
    with open(tmp, "w") as f:
        json.dump(out, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, args.config)
    try:
        os.chmod(args.config, 0o600)
    except Exception as _ce:
        # Audit 4, P3-11: the old code silently ignored a chmod
        # failure, leaving the DSN-bearing config file at umask
        # permissions with no warning. Say so loudly.
        print(f"WARNING: could not restrict {args.config} to owner-only permissions ({_ce}) — check the file permissions manually.", flush=True)

    print("")
    print("Database configured: backend=%s" % backend)
    if backend == "pgvector":
        print("  DSN (redacted): %s" % redact_dsn(patch["pg_dsn"]))
    elif backend == "qdrant":
        print("  Qdrant URL: %s  collection: %s" % (patch["qdrant_url"], patch["qdrant_collection"]))
    print("  Wrote: %s" % args.config)
    print("")
    print("Start the server with:")
    print("  RAGOS_CONFIG=%s python3 -m api.server" % args.config)
    if backend in ("pgvector", "qdrant"):
        print("Then, as admin, run Vector sync (Admin tab) to copy existing")
        print("chunks into the new backend; new ingests mirror automatically.")
    print("An admin can change the database later from the Admin tab")
    print("(Database card) without editing this file.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
