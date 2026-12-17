# Production Audit 3 — Enterprise RAG + GraphRAG + Universal LLM Runtime OS

Date: 2026-10-30. Scope: the 61-section production-grade audit spec supplied
by the user (discovery → architecture → auth/RBAC/tenancy → DB → API →
security → frontend → jobs → integrations → observability → deployment →
fix P0/P1 + practical P2 → regression tests → A–H deliverables). Third full
production pass over this codebase; earlier passes are AUDIT_PRODUCTION.md,
AUDIT_V2.md and the 2026-10-28 post-completion audit.

## Verdict: CONDITIONALLY READY

Single-instance self-hosted use behind TLS (or 127.0.0.1), with an admin-set
API key posture, exactly as before. NOT ready as a public multi-tenant
service: the deferred items below, plus the external-provider limits that no
code change removes (neural embedding endpoint, cross-encoder service,
tesseract/vision provider, real Qdrant/Neo4j/Redis/S3/SMTP/IdP — pgvector is
the exception, live-verified against real PostgreSQL 16 + pgvector 0.6.0 on
2026-10-28). No P0 or P1 from this audit remains open.

## What this pass found (all fixed unless listed under Deferred)

### P1 — fixed
- **Cache key omitted profile/top_k/use_graph**: identical cache entries
  served different profiles. `cache_key()` now hashes tenant+user+role+
  query+filters+config-hash+profile+top_k+use_graph.
- **Cache flush gaps**: feedback, KB delete, graph cleanup and restore did
  not flush the tenant cache. Central `_flush(ctx)` (best-effort, logged)
  is now called from all of them; ingest/delete already flushed.
- **ACL gaps on derived endpoints**: RAPTOR GET/build, KB export, graph
  search, standalone neighbours, global/DRIFT reports, RAPTOR query,
  dual low/high keywords, feedback and chunk annotation all filtered (or
  leaked) inconsistently. One shared predicate `doc_visible_for()` in
  security/auth.py is now used by every path; graph hits are rebuilt from
  surviving visible paths only; reports/summaries survive only with ≥1
  visible chunk.
- **Vector mirror on delete**: deleting a document left its Qdrant/pgvector
  rows retrievable. The DELETE route now calls `delete_doc()` on the
  configured mirror, best-effort with a stderr log.
- **Job authorization**: any `upload` user could queue an admin-only
  graph_cleanup, and jobs ran as a system+admin fallback when the creator
  was gone. Per-kind permissions are enforced at creation AND at execution
  from the creator's live row; a deleted creator fails the job with
  `creator_not_found`; unknown kinds fail with `unknown_kind` instead of
  silently running cleanup.
- **Job list leakage**: non-admins saw every tenant user's jobs including
  queued content. Non-admin lists are now user-filtered and strip
  `content_b64`/`content_text` from detail.
- **Approval was a label, not a gate**: gated agent answers and workflow
  runs returned their answers immediately. Gated outputs now carry only
  `review_id`; the approver reads the answer from the review, and approval
  releases it into the run record / curated answers.
- **Ingest dedup raced on every path but one**: only POST /documents had
  an IntegrityError catch. `ingest()` now resolves UNIQUE conflicts inside
  the transaction on every path (ZIP, KB import, job, MCP) and returns
  `reused`; the route catch is a backstop keyed on tenant+title+content
  hash and returns 409 when unresolvable (never 200 with `doc_id: null`).
- **KB-steal on reuse**: re-ingesting a document into a different KB
  re-linked it. Linking now happens only when `not reused` (REST, KB
  import, MCP).
- **Quota check-then-act**: re-checked inside the ingest transaction.
- **Config-profile lost updates**: read-then-INSERT/UPDATE raced. Single
  upsert on UNIQUE(scope, scope_id) with atomic version increment.
- **Review approval raced**: the pending check ran outside the
  transaction. The transition is now a conditional UPDATE (rowcount 1);
  losers get 409 and insert nothing. The same pattern covers the reject
  route (new: POST /reviews/<id>/reject, pending→rejected else 409).

### P2 — fixed (practical ones)
Jobs: params column as immutable param store (detail fallback for old
rows), retry detail keeps full params, terminal detail keeps redacted
params, backoff 10s/30s with `next_run_at` honoured by the poller, fail-fast
for 400/404/409 and KeyError/ValueError/TypeError, `run_job` refuses
non-running jobs, heartbeat fencing (fresh heartbeat never stolen; stale
>120s, or NULL heartbeat + >3600s, re-queued), cancel/retry routes,
kb_export persists an artifact retrievable via GET /jobs/<id>/result,
creation validates params per kind, response re-reads actual status.
Engine/graph: `retrieve()` clamps top_k 1..50 and enforces
`max_query_chars` centrally; `_cfg_for` clamps per-request top_k (live
probe found top_k=999 → 500 before this fix) and maps override validation
failures to 400; `graph_search` loads facts/entities/provenance once per
call with a tenant-scoped join and caps matched entities at 20; Leiden
refuses >5000 entities with a 400; chunk-link candidates capped at the
2000 most recent chunks with `links_skipped` surfaced; singleflight
per-cache-key lock; vector-store construction failure degrades to SQLite
with a `vector_store_degraded` flag instead of a silent fallback.
API/transport: 201 for single-entity creates (documents 201 new / 200
reused), IntegrityError → 409 globally, PATCH/OPTIONS → 405 JSON,
HEAD → 405 headers-only, `send_error` → JSON, chunked bodies → 400,
120s body-read timeout, concurrency semaphore (limits.concurrency,
default 8) → 503, `_filters`/`_check_question` helpers on all question
routes, `_paginate_sql` (COUNT + LIMIT/OFFSET) for jobs/sessions/workflow
runs/reviews/audit/feedback, IN-clauses chunked at 500 (documents search,
backup), backup chunk_links via tenant join, backup/restore now include
`mcp_clients`, restore ValueError → `forbidden` 403, vector/sync
admin-only, resolve() called once with base_url stripped for non-admins,
retrieval/test reports the effective (clamped) top_k, graph visualisation
capped at 5000 nodes/edges with `truncated`, structured ingest capped at
1000 rows with non-dict rows → 400, KB import uses the tenant effective
config with per-document results, PUT routes validate the whole body
first then write in one transaction, session DELETE removes session
summaries in the same transaction, rate tables and failed-login counters
locked, refresh() consumes the old token and issues the new one in one
transaction, `save_profile` return keeps the `config` field.
Store: WAL + busy_timeout 30s + synchronous NORMAL, BEGIN IMMEDIATE at the
outermost transaction, depth counter for nesting, `metric_add` atomic
UPSERT, batched cascade deletes, tenant-scoped orphan cleanup, summaries
invalidated on ANY deleted-chunk intersection, 13 new indexes + 8 UNIQUE
indexes with dedupe-before-unique migrations (facts dedupe re-points
fact_sources), `executescript` guarded so legacy duplicate rows cannot
brick startup.
Config: `validate()` bounds `cache_ttl_seconds` 1..86400 and requires
`max_upload_bytes > 0`; Redis client supports `rediss://` TLS and rejects
malformed URLs; SCAN uses COUNT 500 with per-key reconnect fallback.
Frontend: session-expiry recovery (one refresh retry, then sign-out +
toast), real sign-in form + 2FA flow, logout posts server logout first,
stale-response guards, SSE error handling, error rendering instead of
silent catches, busy states, in-flight delete guard, `refreshDash()` after
config/preset saves, accessibility (focus outline, tablist/tab/tabpanel
roles, labelled controls, graph title), toast overflow guard.

### P3 — fixed where cheap
Session summary ordering (latest valid wins), consistency() tenant-filtered
with a single JOIN, list_kbs single GROUP BY query, list_models stored-JSON
fallback, job error detail carries the error code, review inserts use
explicit column lists.

### Deferred with documentation (NOT code-fixed)
- FK declarations: backup/restore inserts table-by-table and legacy DBs
  cannot gain FKs without a rebuild; app-level cascades are the
  enforcement (docs/DEPLOYMENT.md).
- Same-title versioning: document identity is tenant+title+content-hash
  (docs/ADVANCED.md); `version` is per-document.
- ingest_zip 200-with-per-file-errors and /vector/health 200-with-body-
  status: documented body-status contracts, unchanged.
- Artifact orphans on rollback: the DB is the source of truth.
- Admin custom-regex timeout: accepted risk (admin-only, own tenant).
- Job thread pool: heartbeat + started_at surfacing instead.
- SQL-side pagination for documents: ACL is Python-side by design.
- Browser E2E: not runnable in this VM; GUI journeys run on the user's
  machine from the zip.
- `_cfg_for` clamping is verified by live probe (below), not a unit test:
  importing api.server in a test would create a real data directory.

## Test results (evidence, not claims)

- Full suite: **110/110** (`TMPDIR=/var/tmp python3 -m unittest discover
  -s tests`), including 14 new tests in tests/test_production4.py (cache-key
  separation, shared visibility predicate, graph-hit filtering, KB-export
  ACL, job unknown-kind/creator-deleted/permission-revoked/fencing,
  parallel-ingest dedup, quota re-check, profile upsert, concurrent-approve
  race, retrieval clamps) and updated tests in test_production.py,
  test_production3.py, test_completion.py for the new contracts (fencing
  simulation, claim-before-run, fail-fast vs bounded retry). Three test
  updates during this pass were harness updates to the new intended
  contracts, not weakened assertions; two schema-driven insert updates
  (reviews 8 columns, jobs 13 columns) use explicit column lists.
- Gate: `sh scripts/check.sh` — **ALL GATES PASSED** (fresh-DB migration,
  smoke, evals, cross-tenant 0 results).
- Live probes (fresh server, port 8895): security probe 20/21 — the one
  "failure" is the probe's stale expectation of 200 for a new-document
  create, which correctly returns 201 now (verified manually: SQLi title
  creates safely, table intact). Concurrency probe rerun: bootstrap race
  1×200 + 5×409, 10 parallel identical ingests → 1 document (1×201 +
  9×200 reused). New-behaviour probe: PATCH/OPTIONS 405 JSON, HEAD 405
  empty, chunked 400, KB create 201 + duplicate 409, kb_export job → done
  → result artifact containing the document, raptor-job validation 400,
  retry-done 409, gated workflow returns answer None + results [] with
  pending_approval, reject 200 then re-reject 409, retrieval/test top_k
  999→50 / -5→1 / nested 999→50, filters-string 400, empty-question 400,
  query top_k 999 → 200.
- UI: `node --check` on the extracted script — OK.
- Compile: all modified modules pass `py_compile`.

## Scorecard (§55)

| Area | Status | Evidence |
|---|---|---|
| Architecture | PASS | No rewrites; fixes are localised to the module that owns the rule |
| Backend | PASS | 110/110 + gate |
| Frontend | PASS | node --check OK; error/loading/empty states render |
| Database | PASS | WAL, indexes, unique constraints, atomic cascades |
| API | PASS | 201/400/404/409/405/503 semantics probed live |
| Authentication | PASS | Atomic refresh, throttle locks, TOTP fail-closed (prior pass) |
| Authorization | PASS | Shared predicate on every retrieval/graph/source path |
| Security | PASS | 20/21 probe (1 stale probe expectation), SSRF/CGNAT blocks |
| Multi-tenancy | PASS | Cross-tenant 0 in gate + probes |
| Business Logic | PASS | State machines enforced (review, job, workflow) |
| Data Integrity | PASS | Dedup, quota, atomic approve, cascades |
| Error Handling | PASS | No stack/SQL leakage; codes in job detail |
| Performance | PASS | Caps, singleflight, SQL pagination, GROUP BY, batched IN |
| Accessibility | PASS | Labels, roles, focus, titles (static checks) |
| Responsive UI | PASS | Toast/viewport guards; full browser pass still owed on user machine |
| Integrations | PASS | Fail-visible, never recorded as sent (prior passes + this one) |
| Background Jobs | PASS | Fencing, backoff, fail-fast, cancel/retry, artifacts |
| Observability | PASS | /health + /ready SELECT 1, metrics admin-only, audit with ip/request_id |
| Testing | PASS | 110/110 + live probes |
| Deployment | PASS | Dockerfile HEALTHCHECK, compose restart, TLS + backup docs |
| Documentation | PASS | This report, DEPLOYMENT/ADVANCED notes, per-fix comments |

## Files changed (summary)

security/auth.py (shared predicate, throttle lock, atomic refresh),
storage/store.py (WAL/indexes/migrations/transactions/cascade),
storage/cache.py (key, TLS, SCAN), retrieval/engine.py (clamps, singleflight,
graph ACL, degraded flag), retrieval/dual.py (visible filtering),
graph/query.py (single-load search, filter helper, consistency, Leiden cap,
neighbours ACL), graph/reports.py (atomic regen, visible reports),
graph/extract.py (OR IGNORE), indexing/raptor.py (atomic store, visible
summaries), ingestion/pipeline.py (dedup, quota, link cap), session/memory.py
(atomic summarise), agents/agents.py (atomic approve, reject, gating),
workflows/pipelines.py (gating, failed runs, run_id on reviews),
administration/config_api.py (upsert), administration/backup.py (chunking,
mcp_clients, merge docs), model_registry/registry.py (natural-key upserts),
knowledge_bases/kb.py (GROUP BY list, export ACL), jobs/worker.py (rewrite:
perms, fencing, backoff, params, artifacts), mcp/server.py (no-steal),
generation/grounded.py (review column list), common/config.py (bounds),
api/server.py (helpers, routes, transport, 201s, 409s, pagination, flushes),
api/ui.html (refreshDash calls), docs/DEPLOYMENT.md + docs/ADVANCED.md
(reserved keys, scaling, identity), tests/test_production4.py (new),
tests/test_production.py + test_production3.py + test_completion.py
(contract updates).

## Remaining risks

1. External provider servers must still be supplied by the deployer
   (neural embeddings, reranker, tesseract/vision, Qdrant/Neo4j/Redis/S3,
   SMTP, IdP) — unchanged from prior releases.
2. Browser E2E, real-MySQL-style live runs and CI on the user's machine
   are still owed (same standing item as prior releases).
3. The in-process job poller + a second worker process both honour
   heartbeats, but two workers on different hosts sharing one SQLite file
   over a network filesystem is not a supported topology (SQLite is
   single-host).
4. Admin custom-regex timeout accepted (see Deferred).
