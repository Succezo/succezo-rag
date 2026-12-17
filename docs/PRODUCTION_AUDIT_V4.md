# Production Audit #4 — Succezo Enterprise RAG OS (v1.17)

Date: 2026-10-31. Scope: the whole application, as specified in the
audit brief — architecture, frontend, backend, APIs, database, auth,
authorisation/RBAC, business logic, workflows, forms, validation,
integrations, jobs, notifications, file handling, search/filter/sort/
pagination, reporting, dashboards, settings, configuration, environment
handling, logging, error handling, security, performance, caching,
concurrency, transactions, deployment, observability, testing, CI/CD,
UX, responsive behaviour, accessibility, SEO where applicable,
dependencies, migrations, failure/recovery, data-loss prevention,
state machines, idempotency, security headers, and rate limiting.

Method: three parallel read-only audit slices (auth/tenancy; API/
validation/data-integrity/concurrency/jobs; frontend/UX/performance/
caching/observability/deployment) plus the main agent's own live
probes against running servers. All three slices are delivered,
merged, fixed, and re-validated below. Every auditor claim was
verified in code or live before fixing — one auditor claim (F3) was
refuted with evidence and is recorded as such, not "fixed". No
working functionality was removed to pass a test; no validation or
auth was weakened; no credentials were hardcoded; no error was
suppressed and no failed operation was recorded as success.

## A. Executive Summary

Audit 4 found and fixed **two P0 defects**, **sixteen P1 defects**,
**twenty-one P2 defects**, and **forty-three P3 items** (fixed or
adjudicated with reasons) across the three slices. The API slice
alone found no P0, two P1, eight P2, and twenty-four P3 items, and
verified the slice as SAFE on SQL injection, error leakage, body
handling, path traversal, SSRF guarding, in-slice tenant isolation,
`_cfg_for` security floors, MCP stdio gating, job execution context,
rate limiting, security headers, quota integrity, password-reset
ordering, the KB embedding-model invariant, and PII redaction design.
The most serious findings were:

- **P0 — any unauthenticated caller could join any existing tenant,
  and any tenant admin could mint an admin in any other tenant**
  (registration treated tenant membership as a caller-supplied field
  instead of a privileged grant). Fixed at the route: membership is
  now granted only by an admin of the target tenant, or by founding a
  new tenant.
- **P0 — the entire guided experience (Simple mode, onboarding
  checklist, Help, demo buttons, `/` shortcut) was dead on load.**
  A missing closing brace trapped the whole v1.14 guided block inside
  `resetTheme()`, so its functions were undefined globally; the
  signed-in Dashboard rendered "Could not load stats: updateOnboard
  is not defined". `node --check` passed (the code was syntactically
  valid) and the old UI tests only asserted substring presence, so
  this survived since v1.14. Fixed with one brace, and a new test
  actually executes the UI script under node with a DOM stub.
- **P1 — graph read endpoints bypassed document ACL** (reports,
  visualisation, communities showed restricted facts to viewers).
  Fixed with a shared `visible_graph()` predicate.
- **P1 — tenant backup silently omitted access policies**, so a
  restore widened access back to default. Fixed; answer_feedback was
  missing too and is now included.
- **P1 — the quality gate deleted `./data`** (the default data
  directory) although nothing in the gate creates it. Fixed with a
  refusal guard; a scratch empty DB found in `./data` during this
  audit was preserved aside, not deleted.
- **P1 — one ingest held the global store lock through embedding and
  graph extraction** (API slice), serialising the whole
  single-instance server for minutes for every other request and
  tenant. Fixed: compute happens outside the transaction; the
  transaction holds only the quota re-check and the inserts.
- **P1 — a wedged job stayed `running` forever** (API slice): no
  timeout, running jobs uncancellable, heartbeat masked stuck jobs,
  single-threaded poller. Fixed: `jobs.max_job_seconds` (default
  1800) with guarded terminal writes, and cancel now accepts running
  jobs. Python cannot kill a thread, so the timeout bounds the
  operator-visible stuck state; it does not roll back work (see §H).

No P0 or P1 remains open from any slice. The release verdict is
unchanged from audit 3 (see §G).

## B. Files Changed

| File | Change |
|---|---|
| `api/server.py` | Registration tenant-grant rules; `_require_global_admin`; graph ACL filtering; policy-fail-closed sentinel; fail-fast upload checks; explicit `query` checks; chunk-links ACL; OIDC disabled check; trusted-proxy client IP; `_flush` uses effective config; restore `needs_vector_sync`; `_security_headers()` helper (also fixes SSE missing HSTS); non-loopback HTTP refusal + `--allow-insecure-http`; startup bind/data-dir errors; body cap unified with `max_upload_bytes`; S3-delete failure logging; `/ready` backends map; non-string question logging guard; self-reset type guards; **API slice:** route type validation (documents/structured/URL/config/mmr_lambda/preset/hops) + legacy-row hardening; unknown-engine 400; stream observability logging + disconnect handling; flat error shape on PATCH/OPTIONS/`send_error`; PUT empty-name/title 400; PUT guard before body parse; workflow failure 422; restore error mapping (400 vs 403); permission-before-existence on DELETE kbs/assistants/indexes/agents; exact-segment document/raptor routing; vector-sync keyset paging; jobs-list `params` stripping; cancel accepts running jobs; DELETE workflows + DELETE curated; job-create existence checks (ingest `kb_id`, raptor `doc_id`) + tuning bounds; session/feedback text caps; vector-mirror delete wiring on document delete + demo unload |
| `api/ui.html` | P0 brace fix + `tok` declaration moved above guided block; `clearSession` blanks all data containers + history, called on login; Library Prev/Next pagination; `confirm()` on destructive admin actions; `busy()` guards on evalRun/fbChunk/accDel/accToggle/keyRevoke/whDel/evalDel/tuneRollback/approveRev + disable-user confirm; 67 cryptic `aria-label`s replaced with visible label text; tab `aria-controls` + arrow-key navigation; loading placeholders + error divs on list loaders |
| `security/auth.py` | Non-string password guards (register/login/login_step1/change/reset); disabled check in TOTP step 2 |
| `access/policy.py` | `_applicable` raises on lookup error instead of failing open |
| `graph/query.py` | `visible_graph()`; `communities()`/`_leiden_groups()` accept `entity_ids` |
| `administration/enterprise.py` | Webhook SSRF check (creation + dispatch); `revoke_api_key_by_raw`; last-admin guard in one transaction; API-key expiry cap (3650 days); `eval/judge` admin_read check; Neo4j neighbours query check + ACL name filter; feedback scoping (own-or-admin) |
| `administration/backup.py` | `access_policies` + `answer_feedback` in backup/restore; backup `stats` (row counts) |
| `administration/config_api.py` | `save_profile` read-merge-write in one transaction; dead second return removed |
| `storage/cache.py` | Per-thread persistent Redis connection + retry-once; SCAN staleness note |
| `storage/object.py` | S3 `delete` propagates non-404 errors; endpoint scheme validation; key URL-encoding |
| `storage/vector.py` | Qdrant/pgvector upserts batched at 500 (pgvector multi-row INSERT, deduped); `delete_mirror_for_doc` (best-effort, never raises) wired into document delete + demo unload |
| `observability/metrics.py` | Eval corpus loaded once per run + per-signature relevant-set cache |
| `jobs/worker.py`, `scripts/job_worker.py` | Poll loop accepts a stop event; worker drains on SIGTERM/SIGINT; **API slice:** `run_job` wrapper — inner work on a daemon thread + `join(max_job_seconds)`, timeout marks the job failed only via a guarded `UPDATE … AND status='running'`; every terminal write guarded the same way; superseded writes skip the completion webhook; poller stays sequential by design (bounded now by the timeout) |
| `scripts/check.sh` | Refuses when `./data` is non-empty; no longer deletes `data`; security grep widened to all production packages; `trap` cleanup; mktemp server log |
| `scripts/smoke_test.py` | Asserts main-query evidence + citations and cross-tenant 0 results |
| `scripts/setup.py` | chmod failure warns instead of silently passing |
| `docs/SECURITY.md` | Documents the audit-4 rules (registration, global writes, trusted proxies, webhooks, graph ACL, fail-closed policies, backups, non-loopback HTTP) |
| `tests/test_production5.py` | 52 tests in file, 28 audit-4 additions (slices 1/3: proxy/webhook dispatch 2, backup policies 1, Redis reuse 1, config-save race 1; API slice: 23 — HTTP route validation 15, ingest-lock liveness 1, job timeout 1, ZIP cap 1, parser caps 2, cleaning cap 1, curated invalidation 1, mirror delete 1) |
| `ingestion/pipeline.py` | **API slice:** parse/clean/chunk/embed/link-scoring moved OUTSIDE `store.transaction()` (transaction = quota re-check + inserts only); vector mirror + artifact/S3 writes moved AFTER commit (failures flagged `vector_mirror_failed`/`artifact_failed` + stderr log, never aborting or orphaning on rollback); ZIP aggregate cap (`security.max_zip_total_bytes`, default `max_upload_bytes × 10`) with per-member streaming caps on actual bytes; module docstring corrected (same-title/different-content creates a NEW v1 row; same-title versioning is deferred) |
| `ingestion/parsers.py` | **API slice:** docx/xlsx decompression capped (50MB shared budget, declared + actual bytes, `too_large` 413); JSON malformed → 400, `walk()` depth cap 100 → 400, `RecursionError` → 400 |
| `ingestion/cleaning.py` | **API slice:** near-dup Jaccard comparison capped at 1000 paragraphs (exact-dup removal still applies to all; content past the cap is preserved, dedup degrades, never lossy) |
| `storage/store.py` | **API slice:** `transaction()` BEGIN IMMEDIATE failure no longer swallowed (rollback once, retry, then propagate); `delete_document_cascade` also drops curated answers citing the deleted doc/chunks |
| `common/config.py` | **API slice:** new `"jobs": {"max_job_seconds": 1800}` section; `candidate_multiplier` validated 1..50 |
| `administration/enterprise.py` | **API slice:** `_safe_int` guard; query-log/analytics/eval-runs/webhook-deliveries non-numeric limit/window → 400 |
| `docs/API.md` | **API slice:** fully rewritten (v1.17) — ~90 routes with auth/validation notes; stale claims corrected (GET admin/config takes no scope param; `/audit` admin-only not admin_read; `/reviews` needs `review` perm); all audit-4 behaviours documented, including intentionally absent endpoints |
| `tests/test_ui_exec.py` | NEW: executes the real UI script under node with a DOM stub; asserts guided functions are top-level and run at load |
| `docs/PRODUCTION_AUDIT_V4.md` | This report |

## C. Bugs Fixed

### P0

- **Self-registration joined any existing tenant (auditor 1, F1).**
  Root cause: the register route trusted the body's `tenant_id`.
  Fix: authenticated callers must be admin and the new user is forced
  into the caller's tenant; non-admin authenticated callers get 403;
  unauthenticated callers may only found a new tenant (existing
  tenant → 403). Zero-user bootstrap unchanged. Regression tests:
  `Audit4TenantRegistrationTests` (live HTTP).
- **Tenant admin minted an admin in another tenant (auditor 1, F2).**
  Same root cause and fix as F1.
- **Guided experience trapped inside `resetTheme` (auditor 3, P0-1).**
  Root cause: missing `}` after `applyTheme()` in `resetTheme`
  (`api/ui.html`, was line 315); the function closed 18 lines later,
  so `readUiMode/applyUiMode/setUiMode/onboardDone/updateOnboard/
  dismissOnboard/demoLoad/demoUnload/buildHelpBtns/loadHelp` and the
  `/` keydown listener were function-scoped and undefined globally.
  Consequences: Simple mode never applied, Help row empty, Dashboard
  stats failed with "updateOnboard is not defined", every guided
  onclick threw ReferenceError. Fix: `resetTheme` now closes on its
  own line; the `tok/role/tenant` declaration moved above the guided
  block. Regression test: `tests/test_ui_exec.py` executes the script
  under node and asserts the functions exist at top level, Simple
  mode applies at load, Help buttons build, nav builds, and the
  signed-out Dashboard renders without throwing. Negative control:
  the test FAILS on the reintroduced trapped version and PASSES on
  the fix.

### P1

- **Graph reads bypassed document ACL (auditor 1, F5).** New
  `visible_graph()` in `graph/query.py` (fact visible iff ≥1 source
  chunk visible; entity visible iff in a visible fact; source-less
  facts never visible). Applied to `/graph/reports`
  (`visible_reports`), `/graph/visualisation`, `/graph/communities`
  (new `entity_ids` filter; union-find/label-propagation can no
  longer re-add filtered entities). `graph/consistency` left as
  tenant aggregate counts (no content). Proven live: admin sees 4
  nodes/6 edges, both communities, both reports; viewer sees only
  the open doc's (1 community, 1 report, 3 edges).
- **Access-policy lookup failures failed OPEN (auditor 1, F6).**
  `_applicable` now raises on a per-subject query error; the server
  installs a deny-all sentinel (`kb_ids: []`, `restricted: True`)
  that yields zero retrieval results with a distinct cache key.
  Non-retrieval routes don't consult `ctx.access`, so they keep
  working.
- **Any tenant admin wrote GLOBAL config / switched the deployment
  database (auditor 1, F4).** New `_require_global_admin`: when
  `RAGOS_GLOBAL_ADMIN_TENANT` is set, only admins of that tenant may
  do global writes (others 403); when unset, behaviour is unchanged
  (single-tenant default). Documented in `docs/SECURITY.md`.
- **Webhook SSRF (auditor 1, F7).** `_webhook_url_safe` blocks
  private/reserved/link-local/multicast/CGNAT targets by literal IP
  and DNS resolution, at creation and at dispatch (blocked
  deliveries recorded as "blocked"). Loopback stays allowed as the
  documented dev case.
- **Logout with an API key reported success but the key stayed live
  (auditor 1, F8).** Logout now revokes the presented key and returns
  `credential_revoked: "api_key"` (session logout: `"session"`).
- **Last-admin guard race (auditor 1, F9).** Guard check + updates in
  one transaction (BEGIN IMMEDIATE + RLock). Deterministic
  regression test, negative-controlled.
- **IP throttles collapsed behind a reverse proxy (auditor 1, F10).**
  `_client_ip` honors `X-Forwarded-For` only when the direct peer is
  in `RAGOS_TRUSTED_PROXIES`.
- **`POST /evals/judge` ungated (auditor 1, F11).** Now requires
  `admin_read`, matching evals/run and MCP evaluate.
- **`POST /graph/neo4j/neighbours` unchecked, no ACL (auditor 1,
  F12).** Now requires `query` and name-filters mirror output to
  entities visible via visible source chunks (sound approximation —
  the mirror stores names, not provenance — documented).
- **`GET /chunks/<id>/links` tenancy-only (auditor 1, F13).** Now
  resolves chunk → document and requires `doc_visible`, else 404.
  Live-proven (viewer → 404 on an admin doc's chunk).
- **Disabled check missing in TOTP step 2 + OIDC callback (auditor 1,
  F14).** Added in `verify_2fa` and before `_issue` in the callback.
- **Logout/login left the previous user's rendered data in the DOM
  (auditor 3, P1-1).** `clearSession` now blanks every data
  container (was 4) and clears the per-browser question history
  (a single localStorage key shared across users); it also runs on
  login, so login-as-B never shows A's leftovers. Static chrome
  (Help buttons, preset list) is not user data and is left alone.
- **`check.sh` deleted `./data` (auditor 3, P1-2).** The gate now
  refuses when `./data` exists and is non-empty, and only removes
  `data-smoke`. A scratch empty DB (0 users, 0 documents) found in
  `./data` during this audit was preserved aside, not deleted.
- **Tenant backup omitted `access_policies` (auditor 3, P1-3) and
  `answer_feedback` (P3-18).** Both are now backed up and restored;
  a restore without policies used to silently widen access.
- **Non-string input returned 500 (main agent's own find).**
  `POST /query` with a non-string question crashed the
  observability pre-step before route validation; same class in all
  password paths. Fixed with isinstance guards; validation still
  rejects. Regression test negative-controlled.
- **Ingest held the global store lock through embedding + graph
  extraction (API slice, P1).** `ingestion/pipeline.py` ran the
  embedding loop, vector upsert, chunk-link scoring, and
  `extract_facts` inside `store.transaction()`, which holds the
  single RLock shared by every `Store.execute/query`. One large
  ingest stalled every other request — including reads, all tenants
  — for its duration. Fix: parse/clean/chunk/embed/link-scoring now
  run before the transaction; the transaction holds only the quota
  re-check and the inserts (documents, canonical text, chunks,
  embeddings, pre-scored link INSERTs, `extract_facts`, audit).
  Pre-transaction dedup SELECT kept, so a common re-ingest still
  returns `reused` before any compute. Regression test:
  `Audit4IngestLockTests` — a 2.0s embedder must not block a store
  query (<1.5s, 0 documents committed) and the ingest then completes
  with 1 document.
- **Job liveness: no timeout, running jobs uncancellable, heartbeat
  masked stuck jobs (API slice, P1).** `run_job` had no deadline;
  cancel allowed only `pending`; the 30s heartbeat refreshed for as
  long as `run_job` executed, so the >120s stale restart never
  re-queued a stuck job; the poller is single-threaded, so one long
  job head-of-line-blocked every pending job. Fix: new config
  `jobs.max_job_seconds` (default 1800); `run_job` runs the old body
  as `_run_job_inner` on a daemon thread + `join(timeout)`; on
  timeout it marks the job failed only via a guarded
  `UPDATE … AND status='running'` (attempts+1, detail
  `timeout: job exceeded max_job_seconds (…)s`) and clears its
  heartbeat slot; if the guarded update hits 0 rows it re-reads and
  returns the true status. Every terminal write in `_run_job_inner`
  is guarded the same way (creator-not-found, permission-revoked,
  done, retry-pending, terminal-failed); the done path checks
  rowcount and returns "superseded" without firing the completion
  webhook when the write was dropped. Cancel now accepts `pending`
  AND `running` (`was_running: true`). Poller stays sequential by
  design — a pool would need multi-job heartbeat + a thread-safety
  audit of the single-connection Store — but head-of-line blocking
  is now bounded by `max_job_seconds`, and POST /jobs already runs
  one immediate thread beside the poller. Caveat (see §H): Python
  cannot kill a thread, so a timed-out/cancelled job's thread keeps
  running and its intermediate effects may still land. Regression
  test: `Audit4JobTimeoutTests` — a 3s sleeping job with a 0.5s
  limit fails in <2s with "timeout" in detail and stays failed after
  the inner thread finishes.

### P2

- **Cache flush used file config, not effective config (P2-1).**
  `_flush` now uses `effective_config(...)`, like the delete and
  ACL paths — Redis enabled via the Providers card is flushed on
  restore/feedback/cleanup/demo/KB-unlink.
- **Restore didn't sync vector mirrors (P2-2).** Restore now returns
  `needs_vector_sync: true` (and the backend name) when a non-SQLite
  backend is configured; SQLite deployments are unaffected.
- **Backup unbounded (P2-3).** Payload now reports `stats` (per-table
  row counts). Streaming is deferred (admin-only, single-instance,
  no data-loss risk — see §H).
- **Security grep missed secret-handling dirs (P2-4).** Now covers
  all production packages (not `tests/`).
- **Gate could orphan a server / temp dir (P2-5).** `trap` kills the
  background server and removes temp files on EXIT, success or
  failure.
- **Smoke test printed but never asserted its key checks (P2-6).**
  Now asserts main-query evidence + citations and cross-tenant 0.
- **Library pagination (P2-7).** Prev/Next controls + "showing X–Y
  of Z"; Search resets to page 1. Server-side in-memory pagination
  retained deliberately (see §H: `doc_visible_for`'s JSON ACL logic
  cannot be pushed into SQL without changing visibility semantics;
  the response already projects metadata columns only).
- **Destructive admin actions had no confirmation (P2-8).**
  `confirm()` on keyRevoke/whDel/evalDel/accDel and on disabling a
  user (which revokes sessions + keys).
- **S3 delete swallowed every error (P2-9).** Only 404 is quiet;
  other errors propagate and the document-delete path logs the
  orphaned key (the document delete itself still succeeds — failing
  it because S3 is down would be worse).
- **Redis opened a connection per command (P2-10).** One persistent
  connection per thread, retry-once on a dead connection
  (ConnectionError/OSError only; -ERR is not retried). Regression
  test with a counting fake server: ping+setex+get use exactly 1
  connection; the existing fake-server suite still passes.
- **Eval runs scanned the corpus per question (P2-11).** Corpus
  loaded once per run + per-`must_contain`-signature cache; filter
  logic and results identical.
- **Config save was read-modify-write (P2-12).** Whole
  read-merge-write in one transaction. Regression test with two
  concurrent saves: both patches survive; negative control (wrapper
  stripped) loses one patch.
- **Non-loopback HTTP was fail-open (P2-13).** Binding a
  non-loopback address without `--https` is now refused unless
  `--allow-insecure-http` is passed (the TLS-reverse-proxy case).
  Verified live both ways.
- **Deleted documents' vectors were never removed from Qdrant/
  pgvector (API slice, P2).** `storage/vector.py` defined
  `delete_doc` for both adapters with zero callers; DELETE documents
  called only the cascade + Redis flush + S3 delete + artifact
  rmtree. Bounded impact (retrieval filters vector hits through
  SQLite authorised chunks, so deleted content did not leak), but
  the vectors remained indefinitely: storage growth, stale-data/GDPR
  remnant, a leak the moment any consumer reads the vector store
  directly. Fix: `delete_mirror_for_doc(cfg, tenant_id, doc_id)`
  (best-effort, logs failures, never raises) called after the
  cascade on DELETE documents and in demo unload (which also gained
  S3 delete + artifact rmtree per removed demo doc). Regression
  test: `Audit4MirrorDeleteTests` (mock adapter: delete called with
  (doc_id, tenant_id); a raising adapter does not propagate).
- **Vector mirror writes were non-transactional inside a DB
  transaction (API slice, P2).** A later failure in the ingest block
  rolled back SQLite but left mirrored points orphaned. Fix: the
  mirror upsert now runs AFTER commit; a post-commit failure sets
  `vector_mirror_failed: true` in the response + a stderr log
  instead of aborting the ingest. Artifact `original.bin` + S3 put
  moved after commit the same way (`artifact_failed: true` on S3
  failure, no more 502 on a rolled-back ingest).
- **Type-validation gaps returned 500 instead of 400 (API slice,
  P2).** Wrong-typed input crashed with the generic 500 (no leak,
  wrong status — and one tenant-wide breakage: an int `title`
  stored via flexible typing then crashed the whole tenant's
  document list on `r["title"].lower()`). Fixed with a small
  validation pass at each route: POST documents (title/format/
  content_b64/content_text str, metadata dict, acl_roles list);
  structured ingest (title str, every row a dict); ingest URL (url
  str, title str if present); admin config (`config` dict if
  present); query postprocessor `mmr_lambda` float → 400;
  neo4j neighbours hops int-parse + range 1..10 → 400 (validated
  BEFORE the client call); enterprise list functions via `_safe_int`
  (query-log limit 1..200, analytics days 1..365, eval-runs,
  webhook-deliveries — `?limit=abc` → 400). GET documents list
  hardened with `str(r["title"])` so legacy wrong-typed rows can't
  500 the list. Regression tests in `Audit4ApiSliceHttpTests`.
- **ZIP ingest had no aggregate decompressed cap (API slice, P2).**
  200 members × 20MB = 4GB of ingest work (embed + graph extract,
  under the global lock) from a ≤25MB upload. Per-tenant quota
  bounded committed data but not transient work or wall-clock.
  Fix: `ingest_zip` prefilters ingestible members, sums declared
  `file_size`, rejects 413 when the total exceeds
  `security.max_zip_total_bytes` (new optional key; default
  `max_upload_bytes × 10`); `_read_member_capped` streams each
  member in 64KB chunks enforcing both the per-member cap and the
  remaining aggregate on ACTUAL bytes (a lying header yields a
  per-member QuotaError 429 entry; other read errors a `bad_zip`
  400 entry). Regression test: `Audit4ZipCapTests` (2×8000 → 413
  with max_upload 10,000 / max_zip_total 15,000; 2×7000 → 2 docs).
- **Decompression without bounds in document parsers (API slice,
  P2).** `parsers.parse()` capped input at 50MB, but that is the
  *compressed* size for docx/xlsx zip containers; member XML was
  fully decompressed with no cap. Fix: `_read_xml_capped` checks
  declared size then streams actual bytes against a shared 50MB
  budget across members (missing member → parse_error 400;
  over → too_large 413); docx/xlsx re-raise RagosError unwrapped.
  JSON: malformed → 400 (was ValueError → 500), `walk()` depth cap
  100 → 400, `RecursionError` → 400. Regression test:
  `Audit4ParserCapTests`.
- **Near-duplicate cleaning was quadratic with no paragraph cap
  (API slice, P2).** `clean_text` compared each paragraph's shingle
  set against all previously seen sets — O(P²) inside the
  (then-)global-lock transaction. Fix: near-dup comparison and
  shingle-set growth stop at 1000 paragraphs; exact-dup removal
  still applies to all paragraphs; content past the cap is
  PRESERVED (dedup degrades, never lossy). Regression test:
  `Audit4CleaningCapTests` (near-dup within 500 paras removed;
  same near-dup past the cap kept).
- **`/vector/sync` loaded the entire tenant embedding set into
  memory (API slice, P2).** Fix: keyset paging (`ORDER BY
  e.chunk_id LIMIT 256`, `chunk_id > last`), upserting per page;
  `ensure_collection` on the first page (or with config dim when
  empty); response shape unchanged.
- **GET `/jobs` redaction was incomplete (API slice, P2).** The list
  stripped `content_b64`/`content_text` from `detail` only; the
  `params` column — which for pending/retry ingest jobs contains
  the full content — was returned verbatim. Bounded impact (list is
  owner-or-tenant-admin scoped, so own/tenant-admin data, not
  cross-tenant), but it defeated the stated redaction intent. Fix:
  the same keys are stripped from `params` in list output.
  Live-proven: an ingest job's list entry contains no content text.
- **Body cap vs upload cap mismatch (API slice, P2).** Already fixed
  by the frontend slice (P3-15: body cap unified to
  `max(25MB, max_upload_bytes*4//3 + 1MB)`); recorded here as
  overlap, not a second fix.

### P3 (fixed or adjudicated)

Fixed: dead second return in `config_api.py` (P3-1); security-header
helper extracted, which also fixed the SSE path missing HSTS (P3-2);
67 cryptic `aria-label`s (bare element ids) replaced with visible
label text (P3-3); tab `aria-controls` + arrow-key navigation (P3-4,
partial — see below); `busy()` guards on evalRun/fbChunk/accDel/
accToggle/keyRevoke/whDel/evalDel/tuneRollback/approveRev (P3-5);
loading placeholders on list loaders + error divs for loadAsts/
loadIdxs (P3-6); `/ready` now names configured backends + live-health
endpoints (P3-8, gate unchanged — see below); bind/data-dir startup
errors are readable messages (P3-9); job worker drains on SIGTERM/
SIGINT (P3-10); setup wizard chmod failure warns (P3-11); SCAN
mid-scan miss noted (P3-12); S3 endpoint scheme validated + keys
URL-encoded (P3-13); vector upserts batched at 500 (P3-14); body cap
unified with `max_upload_bytes` + base64 overhead, 25MB floor
(P3-15); gate server log uses mktemp (P3-19).

Adjudicated, not changed, with reasons: login errors ARE announced
— the login catch toasts into the `aria-live` region as well as
rendering into `#loginOut`, so the P3-4 login-error claim is refuted;
free-text logging stays (P3-7 — single-instance, rotation belongs to
the supervisor); `localStorage` bearer token + `unsafe-inline` CSP
stays (P3-16 — accepted tradeoff for the inline-script architecture;
the mitigation is the verified `esc()` discipline); pyflakes stays
optional-skip (P3-17 — stdlib-only project, no lint dependency;
compileall + the widened security grep are the gates).

### P3 — API slice (24 items: 18 fixed, 1 partial, 5 adjudicated)

Fixed: unknown query `engine` → 400 (absent engine still means
default); `/query/stream` now logs completed streams via `log_query`
directly (engine None, same field semantics as `_send`) and catches
`BrokenPipeError`/`ConnectionResetError` quietly on disconnect;
error shape unified to flat `{"error": code, "message": …}` on
PATCH/OPTIONS/`send_error`; PUT present-but-empty name/title → 400
(all four PUT branches); workflow run failure 500 → 422
`workflow_failed` (run row preserved); restore error mapping —
non-dict backup → 400, KeyError/TypeError/AttributeError → 400,
ValueError (tenant mismatch) stays 403; DELETE kbs/assistants/
indexes/agents check `upload` BEFORE existence (no oracle); GET
document requires exactly 5 segments, GET/POST raptor exactly 6
(extra suffix → 404); PUT method guard moved BEFORE `_body()`
(unsupported PUT + malformed JSON → 405, not 400); `_audit`
failures now logged to stderr (request still succeeds);
`_cfg_for` preset must be str → 400, `graph_max_hops` clamped
1..10, `candidate_multiplier` validated 1..50 in config
validation; job creation validates ingest `kb_id` existence → 404,
raptor `doc_id` existence → 404, ingest content types, and
retrieval_tune `window_days`/`min_events` positive ints → 400 (sync
tuning route rejects negatives too); session message `text` must be
str ≤ 1,000,000 chars → 400; feedback comments (both routes) must be
str ≤ 100,000 chars → 400; `transaction()` BEGIN IMMEDIATE failure
no longer swallowed (rollback once, retry, then propagate — fail
fast instead of proceeding with weaker atomicity than the docstring
claims); `delete_document_cascade` drops curated answers whose
`citations_json` mentions the deleted doc/chunks (random IDs, so no
prose false-positives); artifact orphans on failed ingest fixed by
the post-commit move (see P2); demo unload artifacts fixed (see
P2); stale curated citations fixed (see cascade above); the pipeline
docstring's version claim corrected (same-title versioning is a
documented deferred item, not current behaviour).

Partial: missing DELETEs — added DELETE workflows (upload perm;
runs + workflow in one transaction) and DELETE curated (review
perm). NOT added, documented as intentional in `docs/API.md`:
reviews (approval audit trail), feedback, MCP clients,
providers/models; single-item GETs for kbs/assistants/agents/
indexes/workflows (lists + KB export only).

Adjudicated, not changed, with reasons: GET `/feedback`
tenant-wide exposure was already fixed by slice 1 (own-or-admin);
GET `/storage` full artifact walk stays (the UI Dashboard uses its
`db_bytes`/`artifact_bytes`/`tenant_bytes` totals; it has its own
early auth+rate block); documents/export full-CSV and jobs/result
artifact load stay (documented in API.md as intentionally absent
from pagination); SSRF DNS-rebinding TOCTOU stays as a documented
residual risk (`check_url_allowed` resolves and blocks private IPs,
but the fetch re-resolves; redirect targets are re-checked, the
initial fetch is not pinned — pinning needs a custom resolver and is
deferred); `/mcp` anonymous context verified safe in `mcp/server.py`
(`initialize` returns only static protocol metadata, `ping` returns
`{}`; all other methods auth-gated); `/admin/presets` no admin check
= constants only, documented; `Server: SuccezoRAG/<version>` header
and `/health` embedding-provider field = deliberate branding, note
only; `docs/API.md` gap (14 lines covering ~15 of ~90 endpoints)
closed by the full rewrite, not by trimming the API.

### Refuted, not fixed

- **Auditor 1, F3 (upload permission allegedly unenforced on create
  routes):** live probes showed viewers get `403 "role viewer may
  not upload"` on documents/kbs/assistants/agents — enforcement lives
  in the service layer (`ingestion/pipeline.py`, `knowledge_bases/
  kb.py`, `agents/agents.py`), not route branches. Hardening added
  anyway: fail-fast `ctx.check("upload")` on `/ingest/url`,
  `/ingest/zip`, `/ingest/structured`, `/kbs/import`, so unauthorised
  callers can't trigger a fetch/parse.

### Deliberately not fixed (carried from earlier audits)

Existence oracle (404-before-403 on some DELETE routes — standard
tradeoff); audit table unbounded retention (audit rows are evidence;
pruning is a policy decision); refresh-with-API-key fails closed
(documented UX inconsistency); implicit `query` on remaining minor
routes beyond those explicitly gated.

## D. Architecture Changes

- **Tenant membership is a grant, not a field.** Registration no
  longer trusts caller-supplied tenancy; the deployer tier for
  global writes is env-gated (`RAGOS_GLOBAL_ADMIN_TENANT`) so
  single-tenant behaviour is unchanged by default.
- **One security-header helper** for all three response paths
  (`_send`, `_send_bytes`, SSE) — this also closed an HSTS gap on SSE.
- **Fail-closed as a principle:** policy lookup errors deny
  retrieval; non-loopback cleartext HTTP refuses; S3 delete failures
  surface instead of vanishing.
- **One effective config everywhere it matters:** cache flushes now
  use the same effective config as retrieval, delete, and ACL
  paths.
- **Compute before the transaction, mirrors after the commit.**
  Ingest's expensive work (parse/clean/chunk/embed/link-scoring)
  runs lock-free; the transaction holds only the quota re-check and
  the inserts; vector mirrors, artifacts, and S3 objects land after
  commit with flagged, non-fatal failures instead of orphaned
  points or 502s on rollback.
- **Jobs have a bounded operator-visible lifetime.**
  `jobs.max_job_seconds` (default 1800) + guarded terminal writes +
  running-cancel replace the unbounded stuck-`running` state; the
  poller stays sequential by design, bounded by the same timeout.
- **No architectural rewrite.** No framework added, no module moved,
  no route removed, no behaviour changed except where a finding
  required it. The stdlib-only, SQLite-default shape is unchanged.

## E. Security Findings

All P0/P1 security findings above are fixed and regression-tested.
Residual, honestly stated:

- Bearer tokens live in `localStorage` and the CSP requires
  `'unsafe-inline'` (single-file inline UI). The XSS mitigation is
  the `esc()` discipline, verified by sampling every interpolated
  value in this audit (answers, citations, evidence, titles, KB/
  agent/webhook/key/eval/policy rows, graph names; toasts and Help
  use `textContent`). A stored-XSS via a missed interpolation would
  bypass this — the UI execution test does not prove esc() coverage.
- Provider secrets remain environment-only at call time (two
  deliberate stored-secret exceptions, unchanged: database
  credentials via wizard/Admin card; webhook signing secrets shown
  once). Provider-status reports secret-set flags only.
- The API is same-origin only by default: no CORS headers,
  `OPTIONS` → 405.
- Rate limits: per-user per-minute role-based buckets; IP throttles
  on register (>20) and forgot-password (>10); login throttling (5
  failures → 429); `/metrics` admin-only + rate-limited.
- Security headers on all paths: nosniff, DENY framing,
  no-referrer, restrictive Permissions-Policy, CSP, HSTS when HTTPS
  (or `X-Forwarded-Proto: https`), `X-Request-ID` on every response.
- API-slice residuals: job timeout/cancel cannot kill the worker
  thread (late effects may land — see §H); SSRF DNS-rebinding
  TOCTOU is a documented residual risk (see §C P3); vector-mirror
  drift is possible only on a post-commit mirror failure, which is
  flagged in the response and logged (reconciled by `/vector/sync`,
  which adds but never removes — a full mirror reconciliation is
  deferred, see §H).

## F. Test Results

| Suite | Result |
|---|---|
| Unit/integration (unittest discover) | **226/226 OK** (was 197 at audit start; +6 slices 1/3, +23 API slice — see §B; re-run after the 1.17 version bump) |
| Quality gate (`scripts/check.sh`) | **ALL GATES PASSED** (compileall, widened security grep, full suite, fresh-DB boot on 8898, smoke on 8899 with new asserts; re-run after the API-slice fixes) |
| Live fresh-DB probe (register → login → ingest → cited query → feedback → access policy → API key → logout-revoke → webhook block → backup/restore → graph ACL → pagination) | **20/20 PASS** |
| Live API-slice probe (fresh DB, port 8921: type-validation 400s, unknown engine, mmr_lambda, preset, neo4j hops, doc suffix 404, PATCH flat shape, PUT 405, stream completion + query-log entry, cancel-running-job, zip ingest, jobs params stripping) | **18/18 PASS** (three initial failures were probe bugs — 8-char password minimum, stream `[DONE]` marker that the route never sends, jobs-list `id` vs `job_id` key — each corrected in the probe and re-verified; no app bug) |
| Live version probe (fresh DB, port 8923) | **1.17 confirmed** in `/health` (`product_version: "1.17"`) |
| Live security probes (cross-tenant, IDOR, escalation, unauthenticated admin, error leakage, rate limits, pagination, validation types) | All correct (400/401/403/404/413 as appropriate; no leakage) |
| UI JS syntax (`node --check`, both script blocks) | OK |
| UI execution (node + DOM stub) | OK on fixed code; FAILS on reintroduced P0 (negative control) |
| Lint (pyflakes) | Skipped — not installed (stdlib-only; see §C P3-17) |
| Type checking | None — stdlib-only project, no type gate (unchanged) |
| Migration test | No schema change in this audit (no new tables/columns); fresh-DB boot + existing-DB boot both exercised (check.sh fresh-DB; probe servers on existing DBs) |
| Browser E2E | Not runnable in this VM (loopback URLs rejected by the browser tool); GUI journeys run on Vu's machine from the zip — still owed |

Note on `/tmp`: the VM's `/tmp` (512MB tmpfs) was 100% full during
this audit (another chat's ~1,367 pytest scratch dirs). Tests and
check.sh were run with `TMPDIR=/var/tmp`. This is environmental, not
a code bug; nothing in `/tmp` was mass-deleted.

## G. Production Readiness

**CONDITIONALLY READY** — for single-instance self-hosted use behind
TLS (or behind a TLS-terminating reverse proxy with
`--allow-insecure-http`), with an API key / admin account set. NOT
ready as a public multi-tenant service: no SCIM/SAML, no
customer-managed keys, no multi-region, no certifications; external
provider servers (neural embedding endpoint, rerank service,
tesseract/vision provider, real Qdrant/Neo4j/Redis/S3/Postgres,
SMTP, IdP) must still be supplied by the deployer. The verdict is
unchanged from audit 3 because the remaining verification (browser
E2E on Vu's machine, live provider servers, CI) is still owed, even
though every P0/P1 found in all three slices is fixed.

## H. Remaining Issues

- **Job timeout cannot kill the worker thread (API slice, P1
  caveat):** a timed-out or cancelled job's thread keeps running
  and its intermediate effects may still land; the timeout bounds
  only the operator-visible stuck state. A cooperative
  cancel-between-stages flag is the follow-up; it was not added
  because job stages are not currently checkpointed.
- **SSRF DNS-rebinding TOCTOU (API slice, P3 residual):** the initial
  fetch is not pinned to the checked IP. Pinning needs a custom
  resolver or Host-header connect; deferred as accepted residual
  risk for a self-hosted single-instance deployment.
- **Vector mirror reconciliation is add-only (API slice, P2
  follow-up):** `/vector/sync` adds missing points but never removes
  drifted ones; post-commit mirror failures are flagged + logged, so
  drift is visible, but a full reconciliation sweep is deferred.
- **Ingest dedup races waste one embedding pass (API slice,
  behaviour note):** concurrent same-content ingests both compute
  before the in-transaction dedup resolves one to `reused`. Correct
  outcome, wasted work only.
- **Backup streaming (P2-3, partial):** payload now reports its size,
  but very large tenants are still materialised in memory and
  returned as one JSON body. Admin-only and single-instance, so this
  is a scaling limit, not a correctness or security issue.
- **Server-side document pagination (P2-7, partial):** the UI pages
  now, but the server still loads all tenant documents for ACL
  filtering. Pushing `doc_visible_for` into SQL would risk changing
  visibility semantics; the response already projects metadata only.
- **`/ready` aggregate (P3-8, partial):** the gate stays DB-only by
  design (cache is optional, vector degradation is partial); the
  endpoint now names backends and their live-health endpoints.
- **Structured logging (P3-7), CSP tradeoff (P3-16), pyflakes skip
  (P3-17):** accepted as documented in §C.
- **Standing verification owed (unchanged):** CI run, real-MySQL-style
  live run, browser pass on Vu's machine, live gateway/provider
  servers, Docker run on Vu's machine, Streamlit-style browser E2E
  (N/A — no Streamlit here; the UI pass is the node execution test
  plus a real browser pass on Vu's machine).
- **Standing honest limits (unchanged):** deterministic hash
  embedding by default (neural only via a real endpoint); rule-based
  graph extraction; PDF text-layer only; media needs tesseract or a
  vision/transcription provider; no email verification; 2FA pending
  tokens in-memory (5-minute lifetime); golden eval set is a tiny
  3-question demo set — never a production benchmark.

## Quality scorecard

| Area | Verdict |
|---|---|
| Architecture | PASS |
| Backend | PASS |
| Frontend | PASS (after P0-1 fix; was FAIL) |
| Database | PASS |
| API | PASS (API slice merged: 2 P1, 8 P2, 24 P3 fixed/adjudicated; full route table in docs/API.md) |
| Authentication | PASS |
| Authorization | PASS |
| Security | PASS |
| Multi-tenancy | PASS (with deployer-tier gate documented) |
| Business Logic | PASS |
| Data Integrity | PASS |
| Error Handling | PASS |
| Performance | PASS |
| Accessibility | PASS (after P3-3/P3-4 fixes) |
| Responsive UI | PASS (unchanged: sticky nav, horizontal scroll, tables scroll) |
| Integrations | PASS (with honest external-server limits) |
| Background Jobs | PASS (after timeout + running-cancel fix; thread-kill caveat in §H) |
| Observability | PASS |
| Testing | PASS |
| Deployment | PASS (after P1-2/P2-5/P2-13 fixes) |
| Documentation | PASS |
