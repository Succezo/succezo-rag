# Database setup — choosing and changing the deployment's database

## The three backends

| Backend | What you need | When to pick it |
|---|---|---|
| `sqlite` (default) | Nothing. Built into the app. | Compact single-instance deployment. This is the default and the only backend with zero setup. |
| `pgvector` | A PostgreSQL server with the pgvector extension, plus `pip install "psycopg[binary]"` (deliberately not bundled, so the default stays stdlib-only). | You already run Postgres, or you want vectors in SQL alongside your other data. |
| `qdrant` | A running Qdrant server (see `deploy/docker-compose.yml` for a commented service). | Dedicated vector-database scale-out. |

Only the **vector store** changes. Documents, chunks, graph, sessions,
jobs and config always live in the app's SQLite database — switching
backends never moves or deletes them. What moves is the dense-vector
mirror used for dense search.

## Deploy time: the setup wizard (recommended)

Run before first starting the server:

```
python3 scripts/setup.py
```

It asks which database to use, then configures everything
automatically: connection details, a connection test, and (for
pgvector) enabling the pgvector extension. The result is written to
`config/compact.json` (or `--config PATH`). Start with:

```
RAGOS_CONFIG=config/compact.json python3 -m api.server
```

Non-interactive (CI/scripted deploys):

```
python3 scripts/setup.py --non-interactive --backend pgvector \
  --host 127.0.0.1 --db-name ragos --db-user ragos
# (password is prompted hidden, or pass --db-pass; prefer the prompt —
#  a flag value lands in shell history)
```

If the connection test fails, the wizard saves nothing unless you
confirm (interactive) or pass `--save-anyway`. A failed test is never
recorded as a successful setup.

## After deployment: the Admin Database card

Admin tab → Database card (global, admin-only). Fields, not a raw DSN:

* backend select (sqlite / pgvector / qdrant)
* Postgres host, port, database name, user, password
* Qdrant URL and collection

Behaviour, by design:

* **Test before save.** Test connection runs first; a failed test
  leaves the previous configuration untouched and reports the error.
  The UI always tests on save; the API lets you opt out with
  `test_connection: false` (e.g. when the driver will be installed
  later), in which case the response says so.
* **Password changes are safe.** Leaving the password blank keeps the
  stored password. Changing only the password does not need a vector
  migration. Changing the backend, host or database name does: the card
  says so, and Vector sync (Admin tab, or
  `POST /api/v1/vector/sync`) copies the tenant's chunks into the new
  backend. New ingests mirror automatically after that.
* **Nothing secret comes back.** `GET /api/v1/admin/database` returns
  host/port/database/user and set-flags only — never a password or a
  full DSN. The audit log records backend/host/database, never the
  secret.
* **Precedence is explicit, not silent.** A DSN saved in config (file,
  then the admin global profile) wins over the `RAGOS_PG_DSN`
  environment value; the environment value is used only when no config
  DSN is set. The status view reports `dsn_source` (`config`, `env`,
  `none`) and the card warns when both are set, so a saved change is
  never silently ignored.

API equivalents (all admin-only):

* `GET /api/v1/admin/database` — redacted status.
* `POST /api/v1/admin/database/test` — test a candidate without saving.
* `POST /api/v1/admin/database` — validate + test + save. Body:
  `backend`, `host`, `port`, `database`, `user`, `password` (omit to
  keep the stored one), `qdrant_url`, `qdrant_collection`,
  `test_connection` (default true; set false to save without testing,
  e.g. when the driver is installed later). Response includes
  `needs_sync` and the saved `version`.

## Security notes (plainly stated)

* A password saved through the wizard or the Database card is stored
  in the app's config store (file config, or the admin global profile
  in the database). That is what makes the deployment self-contained,
  and it is a deliberate change from the earlier "secrets only from
  environment" rule for database credentials specifically — other API
  keys (embedding, rerank) still come from environment variables only.
  If you would rather keep the database secret out of files entirely,
  set `RAGOS_PG_DSN` in the server environment and leave the config
  DSN empty; but note that once a config DSN is saved, it wins.
* Use a dedicated database user with rights only on this one database.
* Keep the config file at `0600` (the wizard does this automatically).
* The server binds 127.0.0.1 by default; the Admin UI and its database
  card must stay behind TLS (reverse proxy or `--https`) if exposed
  beyond localhost — same rule as the rest of the admin surface.

## Docker Compose

`deploy/docker-compose.yml` includes a commented `postgres` service
(`pgvector/pgvector:pg16`). Uncomment it, start it, then point the
wizard (or the Database card) at it: host `postgres` from inside the
app container, or `127.0.0.1` with the published port from outside.
