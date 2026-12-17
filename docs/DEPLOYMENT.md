# Deployment & scale-out (purpose, cost, backup, migration — per additional service)
Compact (default): `python3 -m api.server` or `docker compose -f deploy/docker-compose.yml up`.
No Postgres, vector DB, graph DB, Redis, broker or object store is required.
Balanced: vector scale-out is Qdrant or pgvector (storage/vector.py).
pgvector needs the optional psycopg package (pip install "psycopg[binary]")
and a PostgreSQL server with the pgvector extension. Easiest path:
run `python3 scripts/setup.py` before first start — it asks which
database to use and configures it (host, database, user, password,
connection test, pgvector extension) automatically, writing the result
to config/compact.json; start with RAGOS_CONFIG=config/compact.json.
After deployment, an admin can change the database from the Admin tab
(Database card) — backend, host, port, database name, user and password
fields, connection tested before saving; a saved config DSN takes
precedence over RAGOS_PG_DSN. After switching to a different database,
re-sync with POST /api/v1/vector/sync (a password-only change needs no
sync). Qdrant needs storage.vector_store=qdrant and storage.qdrant_url.
See docs/PROVIDERS.md and docs/DATABASE_SETUP.md.
Distributed: add Qdrant (vector scale), Neo4j (graph scale), Redis (cache/rate-limit),
a persistent queue (ingestion backpressure) or object storage (artifact scale) — each
only with a written purpose, backup strategy and rollback (revert to compact tables).
Non-root container: see deploy/Dockerfile (USER raguser, HEALTHCHECK on /health).
TLS: the server binds 127.0.0.1 by default and must not be exposed directly.
For network access, terminate TLS at a reverse proxy (nginx/Caddy) in front of
127.0.0.1:8890, or run with --https --cert <pem> --key <pem> (TLS 1.2+, HSTS).
The built-in --https path uses the supplied certificate; use a CA-signed cert
in production, not the self-signed development one.
Backup: do NOT hot-copy a running data/ragos.db (SQLite may be mid-transaction).
Stop the server first, then copy data/ragos.db + data/artifacts/, or use the
in-app tenant backup (POST /api/v1/backup) / restore (POST /api/v1/restore)
endpoints, which read through the store. Restore: copy back, restart.
Reserved config keys (present in defaults, validated where noted, but NOT
enforced at runtime — do not rely on them as controls): security.require_auth
(auth is always on; False changes nothing), security.session_expiry_seconds
(token lifetime is security.token_ttl_seconds), retrieval.max_results
(retrieval uses the request/config top_k), storage.total_budget_bytes and
storage.per_tenant_bytes (reported by GET /api/v1/storage only; the enforced
upload limit is security.max_upload_bytes), and the ui section (theme is
validated but the single static UI does not re-theme from it).
storage.cache_max_items (the Redis mirror has no local item cap; Redis
server-side maxmemory is the control), limits.max_ingest_batch (not an
ingest cap; the structured-ingest endpoint caps rows at 1000 separately
and document size is bounded by security.max_upload_bytes).
Recovery: re-ingest is idempotent; graph cleanup removes orphan facts.
Upgrades: config has a version field; migrations are additive SQLite DDL in storage/store.py SCHEMA.
Capacity: report via GET /api/v1/storage; quotas in config (total, per-tenant, upload, cache TTL).
Scaling: SQLite retrieval scans the tenant corpus per query (BM25 +
hash-embedding scoring in Python). For large corpora, configure a
scale-out vector backend (Qdrant or pgvector) as the vector store; the
SQLite path is the default for single-instance self-hosting, not a
high-throughput retrieval engine.
Secrets: env vars / secret manager only; never commit tokens or passwords.
