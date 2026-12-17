# Inflow audit — v1.22 (scheduling, triggers, and the full pipeline)

Scope of this audit: every path by which data enters the system
through a connector, every endpoint that configures or triggers
that flow, and the security + validation rules on each. It was
performed as part of the v1.22 scheduling/trigger work, which
touched the same code paths, and it covers v1.20–v1.22 inflow code.
Where the audit found a defect, the fix is in this release and is
listed under Findings; where it confirmed a rule, the test that
pins it is named.

## 1. Pipeline trace (what actually happens, in order)

1. **Create** — `POST /api/v1/connectors` (admin-only). The body is
   validated by `validate_connector_config` (shared with sync, so
   creation can never accept a config sync would reject): kind,
   secret scan (any key named token/api_key/password/secret/etc.
   anywhere in config is rejected), KB existence + embedding-model
   match, ACL roles, schedule mode/cron/timezone, `run_after`
   existence. `interval_seconds` is validated as an integer ≥ 0.
   An optional `trigger` object is validated (cooldown 0–3600)
   *before* the insert, so a bad cooldown never leaves a
   half-created connector. The token itself is created *after*
   the insert and returned exactly once in the 201 response.
2. **Enqueue** — every entry point (REST sync route, MCP
   `sync_connector`, webhook trigger, chain, recurrence) goes
   through `enqueue_connector_sync`: one `BEGIN IMMEDIATE`
   transaction that checks for a due-or-running job for the same
   connector (params-JSON match) and returns the existing job
   instead of creating a second one. A sync that is already
   running can never be duplicated by a trigger, a chain, or a
   double-click. A job scheduled for the *future* (tomorrow's
   cron run) deliberately does not block an immediate trigger
   today — answering a webhook with tomorrow's job would silently
   do nothing until then (see Finding 6).
3. **Execute** — the worker claims the job (atomic
   `status='pending'` → `'running'`), builds the execution
   context from the job's `user_id` (creator-role execution), and
   runs `run_connector_sync`, which re-checks, in order:
   connector exists in the tenant → connector enabled → KB still
   exists with a matching embedding model → source-specific
   reader. A disabled creator's job fails with `creator_disabled`
   before any source is read.
4. **Read** — one of five readers (directory, RSS, REST, database,
   MCP resources). Each re-validates its own inputs at sync time
   (SSRF guard on every fetched URL, directory containment,
   SQLite read-only URI, single-SELECT guard, MCP stdio gate).
   Credentials are re-read from the environment on every sync;
   nothing secret is ever read from config, the database, or a
   previous sync's state.
5. **Ingest** — each item goes through `ingest()` with the
   connector's `kb_id`/`acl_roles`/`acl_users`, so every document
   is tenant-isolated and ACL-tagged at creation. Versioning is
   source-scoped; byte-identical content is one row by the
   `UNIQUE(tenant_id, title, content_hash)` schema rule; a sync
   never supersedes a row another connector still references;
   removed items soft-delete. Per-item errors are collected, never
   fatal to the whole sync.
6. **After success** — only when there were no errors: (a) the
   next run is scheduled from the connector's schedule (manual =
   none; interval = now + interval; cron = next cron occurrence
   after now), and (b) each `run_after` dependent is enqueued
   (skipped with a visible note when missing or disabled; chain
   depth capped at 10). A failed sync schedules nothing and
   chains nothing — the operator re-runs it after fixing the
   source. This is the fail-visible rule: a broken source never
   looks healthy.
7. **Retrieve** — connector documents are ordinary documents:
   tenant isolation + document ACL + role/user/agent policies are
   enforced on every retrieval, graph, source, and session path.
   The connector layer adds no bypass.

## 2. Scheduling model (v1.22)

| Mode | Meaning | Next run computed from |
| --- | --- | --- |
| manual | Only explicit syncs (button, MCP tool, webhook, chain) | — |
| interval | Every N seconds (`interval_seconds` column) | Sync completion time (a triggered run resets the clock) |
| cron | 5-field cron in a named timezone (default UTC) | The next cron occurrence after now (a triggered run never shifts the schedule) |

Cron dialect: `*`, `*/n`, `a`, `a-b`, `a-b/n`, `a,b,c`, month and
weekday names, 0 and 7 both Sunday, standard dom/dow OR semantics.
Minute precision; the job poll loop runs every ~5 s, so a run
lands within seconds of its minute, never before it. Expressions
with no occurrence within 366 days are rejected at creation.
`POST /api/v1/connectors/preview-schedule` previews the next three
runs for a schedule that does not exist yet, so an admin can
verify a cron expression before committing to it.

Triggers, in addition to schedules:

- **Webhook trigger** — `POST /api/v1/connectors/{id}/trigger`
  with header `X-Connector-Trigger`. See §4.
- **Chain trigger** — `run_after: [ids]` on a connector. After a
  successful sync, each dependent is enqueued. Cycles are
  impossible by construction: a connector can only reference
  connectors that already exist, so every edge points to an older
  connector and the graph is a DAG. The depth cap (10) is defense
  in depth, not the primary guarantee.

A connector may combine a schedule with triggers: a cron-scheduled
connector can also be webhook-triggered, and a triggered run still
schedules the next cron run. Dedup keeps the combinations from
ever producing two concurrent syncs of one connector.

## 3. Endpoint matrix (all inflow-adjacent routes)

| Route | Auth | Validation | Verdict |
| --- | --- | --- | --- |
| POST /api/v1/connectors | admin | full `validate_connector_config` + interval + trigger cooldown | OK |
| GET /api/v1/connectors | admin | tenant-scoped list; config + secret flags + schedule + next run + trigger flag | OK |
| GET /api/v1/connectors/{id} | admin | tenant lookup, 404 otherwise | OK |
| GET /api/v1/connectors/{id}/next-runs | admin | tenant lookup; schedule computation | OK |
| GET /api/v1/connectors/{id}/trigger | admin | tenant lookup; status only, never a token | OK |
| POST /api/v1/connectors/{id}/sync | admin | tenant lookup, enabled check, dedup | OK |
| POST /api/v1/connectors/{id}/toggle | admin | tenant lookup, boolean body | OK |
| POST /api/v1/connectors/{id}/trigger-token | admin | tenant lookup, cooldown 0–3600; returns raw token once | OK |
| DELETE /api/v1/connectors/{id}/trigger-token | admin | tenant lookup, 404 when no token | OK |
| POST /api/v1/connectors/{id}/trigger | **token only** | see §4 | OK |
| DELETE /api/v1/connectors/{id} | admin | tenant lookup; also deletes the trigger token row | OK |
| GET /api/v1/connectors/presets | admin | catalogue only, no secrets in presets | OK |
| POST /api/v1/connectors/preview-schedule | admin | mode/cron/timezone/interval validation, no side effects | OK |
| POST /mcp tools list_connectors / connector_status / sync_connector | admin (Bearer) | same rules as the REST routes; sync via shared enqueue | OK |
| POST /mcp initialize / ping | none (protocol) | return no data | OK (by MCP design) |
| POST /api/v1/documents (+ /ingest/*) | `upload` permission | tenant + KB + ACL on ingest | OK (unchanged) |
| GET /api/v1/mcp/clients, POST /api/v1/mcp/clients, /tools, /call | admin | client rows are tenant-scoped; stdio gated by deployer flag | OK (unchanged) |

## 4. Webhook trigger security

- **Token model**: 256-bit random (`secrets.token_hex(32)`),
  SHA-256 hash stored in a dedicated `connector_triggers` table,
  raw value shown exactly once (at creation or rotation) and
  never stored, logged, or returned again. The table exists
  precisely because connector `config` is returned by list/detail
  responses — even a hash in config would leak to every admin
  list call.
- **Comparison**: constant-time (`hmac.compare_digest`) against
  the stored hash. A missing trigger and a wrong token both
  return 401, so the two cases are indistinguishable to a caller.
- **No execution inline**: the trigger only enqueues a job. The
  job runs under the connector creator's role through the normal
  worker, so a disabled creator's triggered syncs fail, and a
  disabled connector refuses the trigger (400) before any
  enqueue. Triggered jobs are audit-logged with the connector's
  owner as attribution.
- **Abuse resistance**: per-connector cooldown (default 60 s,
  configurable 0–3600 s) returns 429 inside the window; dedup
  collapses concurrent triggers into one job. The connector id
  in the URL authorizes nothing by itself.
- **Lifecycle**: rotation = regeneration (old token dies
  immediately); deleting the connector deletes its token row;
  deleting the token disables triggering. There is no way to
  retrieve a token after its one display.
- **Accepted limits**: the trigger URL's connector id is not
  secret (it is part of the URL the admin shares with their
  automation), so unknown ids return 404 while bad tokens return
  401 — id enumeration is not a meaningful attack here (48-bit
  random id + 256-bit token). The trigger URL returned by the API
  is a path; the admin prefixes it with the deployment's public
  origin. Triggering requires the deployment to be reachable
  from the calling system — localhost-only deployments cannot
  receive webhooks, by design.

## 5. Validation matrix (what is rejected, where)

- Secrets in config (any depth, incl. params/body/headers) → 400
  at create and at sync (same function, both paths).
- Credential variable names must match `^[A-Z][A-Z0-9_]{1,127}$`
  → 400 otherwise; values are never accepted in config at all.
- Unknown preset, unknown kind, unknown KB (404), KB with a
  mismatched embedding model, unknown ACL role → rejected.
- Interval mode with `interval_seconds` ≤ 0 → 400; cron mode
  with a malformed expression or unknown timezone → 400 with the
  specific problem named (field, range, step, or name).
- `run_after` not a list, > 20 entries, or referencing a
  connector outside the tenant → 400/404.
- Trigger cooldown outside 0–3600 → 400.
- SSRF: any fetched URL (REST base, RSS feed) whose host
  resolves to a private/loopback/link-local/reserved address is
  blocked at create and again at sync (DNS can change between
  the two). The deployer allowlist narrows this further when set.
- Directory: the path must be absolute and stay inside itself
  after symlink resolution; traversal is rejected.
- SQLite: opened read-only (`mode=ro`); the file must exist.
  PostgreSQL: exactly one SELECT, no `;`, credential checked
  before the driver is even imported. MySQL/SQL Server are
  refused (no stdlib driver) rather than half-supported.
- MCP stdio commands are refused unless the deployer explicitly
  enabled them; MCP binary resources fail per-item, never as
  blobs.

## 6. Findings fixed in v1.22

1. **Recurrence self-match (real bug, caught by the new HTTP
   test).** The v1.22 enqueue dedup matched the sync job that was
   itself running, so a recurrence enqueued from inside a sync
   always found "a running job for this connector" — itself — and
   never created the next run. No connector would ever have
   rescheduled under the new code. Fixed by threading the
   running job's id through the worker into `run_connector_sync`
   and excluding it from the dedup check
   (`exclude_job_id`). The unit tests missed this because they
   call sync directly with no job row; the HTTP test (real job
   row, real worker) caught it — which is why end-to-end
   verification stays mandatory for scheduling code.
2. **Enqueue unification.** The REST sync route, the MCP
   `sync_connector` tool, and the new trigger/chain/recurrence
   paths previously each built job rows by hand. All five now go
   through `enqueue_connector_sync`, so dedup, params shape, and
   `next_run_at` handling cannot drift between entry points.
3. **Trigger token storage.** The first sketch stored the token
   hash in connector config; the audit rejected it because
   config is returned by list/detail. The dedicated
   `connector_triggers` table (created from SCHEMA, so existing
   databases gain it on next open) is the fix.
4. **Connector delete orphaning tokens.** Deleting a connector
   left its trigger row behind. Delete now removes the token row
   in the same request; pending jobs for the deleted connector
   fail visibly as not_found when the worker picks them up.
5. **Near-miss: trigger route placement.** The anonymous trigger
   branch must sit before the general `ctx = self._auth()` in
   `do_POST`; placing it in `do_GET` by anchor mistake would
   have made GETs enqueue syncs. Caught by inspection before
   any test ran, and verified by the placement check in §3
   (trigger POST is unauthenticated; trigger GET is the admin
   status route, a different branch).
6. **Future scheduled jobs blocking immediate triggers (real
   bug, caught by the standalone probe).** The first dedup
   matched any pending job, so after a cron sync completed, a
   webhook trigger returned the *future* cron job as
   `already_pending` — accepted, but nothing would run until
   tomorrow. Fixed: dedup matches only running jobs and due
   pending jobs (`next_run_at IS NULL OR next_run_at <= now`).
   The immediate sync then runs, and its own recurrence dedups
   against the existing future job instead of duplicating it.

## 7. Confirmed sound, no change

- Disabled connectors refuse at three layers: sync route (400),
  worker entry (400), and chain/recurrence (skipped with a
  note). Disabling stops already-queued jobs, not just future
  ones.
- Failed syncs schedule nothing and chain nothing; per-item
  errors count as failure for this purpose (a partially-failed
  sync does not silently keep the schedule alive on stale data).
- Ingest-time ACL/tenant checks are independent of the connector
  layer: a connector cannot smuggle a document past tenant
  isolation or document ACL, and retrieval re-checks everything
  (proven by the v1.21 admin-sees/viewer-does-not test, kept
  green).
- The job poll loop claims only due jobs
  (`next_run_at IS NULL OR next_run_at <= now`), claims
  atomically, and re-queues only stale interrupted jobs on
  restart — so a server restart never duplicates or loses a
  scheduled sync, it only delays it to the next poll.
- No route in §3 returns a secret value; the only secret ever
  returned is a trigger token at the single moment of creation
  or rotation, and the API never returns one afterwards.

## 8. Evidence

- `tests/test_scheduling.py`: 28 tests — cron parsing/next
  times/timezones/OR semantics/invalid input, schedule
  validation, enqueue dedup (incl. future jobs not blocking
  immediate syncs), interval/cron/manual recurrence,
  failed-sync no-reschedule, disabled-connector worker refusal,
  chains (enqueue, disabled skip, depth cap), trigger tokens
  (hash-only storage, cooldown, rotation, delete), and HTTP
  tests (preview, cron schedule in list, bad-schedule rejection,
  full trigger lifecycle incl. viewer 403s, route dedup with a
  planted running job, GUI ids).
- Full suite: 316 tests, all passing; `scripts/check.sh`: ALL
  GATES PASSED (exit 0); live probe 11/11 for the v1.22 surface
  (preview, cron create/sync/next-run, webhook trigger +
  cooldown path, token delete) plus 19/19 for the v1.21 routes.
- Honest limits carried from v1.21 (stub-tested presets, no live
  vendor proof from this sandbox, MySQL/SQL Server unsupported,
  Notion metadata only, no inbound webhook *ingestion* — the
  v1.22 trigger enqueues a *sync*, it does not accept pushed
  documents) still apply.
