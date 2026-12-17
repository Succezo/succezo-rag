# Production-grade audit — Enterprise RAG OS (2026-10-25)

> Note (2026-10-28): this is the 2026-10-25 audit as it stood. Its 'not implemented'
> list (password reset, MFA/TOTP, in-memory tokens) is superseded: password reset and
> TOTP MFA shipped in Tier 3 and persistent DB-backed sessions shipped in Blueprint
> completion (see docs/PARITY.md). Email verification and multi-node session sharing
> remain unbuilt.

Scope: the whole repo as it stood at v3 (47 Python modules, ~60 HTTP routes,
stdlib-only, SQLite + filesystem by default, single-process ThreadingHTTPServer).
Method: read every module, traced every user flow (action → validation → API →
authz → business logic → DB → response), tested negative/authorization/boundary/
concurrency cases live, then fixed root causes and added regression tests.
No functionality was removed to make tests pass; no placeholder implementations
were added. Where a feature is genuinely absent (below), it is stated, not faked.

## A. Executive summary
- Overall status: **CONDITIONALLY READY** for a compact, single-instance,
  self-hosted deployment behind a reverse proxy with TLS (see §G). Not ready
  for multi-node, public-internet, or regulated use without the remaining items in §H.
- 11 defects fixed (2 P0, 5 P1, 4 P2), 11 new regression tests, all gates pass.
- The architecture itself was sound (modular, tenant-filtered SQL, PBKDF2,
  hash-stored tokens, grounded citations) — the defects were in the gaps
  around it: registration, token lifecycle, admin-only operations, atomicity,
  error leakage, and validation.

## B. Files changed and why
| File | Change |
|---|---|
| `security/auth.py` | Token expiry + logout/revocation; login throttling (5/10 min → 429); password minimum (8) + duplicate-user 409 (was 401); `can_delete_doc` ownership rule |
| `api/server.py` | Bootstrap registration rule; admin-only providers/MCP/discovery/cleanup/apply-preset/models/admin-config/audit; tenant checks on chunk links/annotations/feedback; delete ownership; validation (`_require`, base64, JSON, numeric coercion, non-empty question/title); body limit 25 MB; request-id errors with no stack/SQL/path leakage; structured stderr logging; CSP/Permissions-Policy headers; UI `text/html` + metrics `text/plain` content types (was `application/json` for HTML); pagination + search/format on documents, pagination on reviews/audit; safe-redirect SSRF fetch + size cap; fail-fast bad port |
| `storage/store.py` | RLock; `PRAGMA foreign_keys=ON`; `transaction()` (commit-on-success/rollback-on-error); delete cascade now atomic and removes chunk_links/annotations/feedback; indexes (documents tenant/kb, feedback chunk, links, audit) + unique `tenant+title+content_hash` dedup index; `owner_id` column on documents |
| `ingestion/pipeline.py` | Ingest is one transaction (artifact written first, idempotently); document insert carries `owner_id`; duplicate-race handled by the caller as `reused` |
| `security/guards.py` | SSRF: DNS resolution check blocks hostnames resolving to private/link-local/multicast IPs (was literal-IP-only) |
| `retrieval/engine.py` | Batched embedding fetch (was 1 query/chunk — N+1) |
| `graph/query.py` | Batched fact provenance, restricted to this tenant's facts (was 1 query/fact) |
| `agents/agents.py` | Review approval only from `pending` (was re-approvable → duplicate curated answers) |
| `scripts/check.sh` (new) | Quality gate: compile, security grep, full tests, fresh-DB migration (real subprocess, clean terminate), smoke |
| `.dockerignore` (new) | Excludes data, tests, docs, pycache from images |
| `tests/test_production.py` (new) | 11 regression tests |
| UI (in `api/server.py`) | Labels/aria on key inputs, logout button, disabled submit + loading + error text on Ask (was silent JSON dump of errors) |

## C. Bugs fixed (issue → root cause → fix → regression test)
1. **P0 — Anyone could self-register as admin** (`POST /auth/register` accepted any `role`). Root cause: no registration policy at all. Fix: first-ever user = bootstrap admin; later self-registrations forced contributor; only an existing admin can create other roles. Test: live HTTP — second "admin" registration returns `role: contributor`.
2. **P0 — MCP command execution for any authenticated user** (register/list/tools/call had no role check; `command` is executed as a local process). Root cause: MCP client routes trusted the caller. Fix: admin-only for all four routes, labelled in the error. Test: live HTTP contributor → 403.
3. **P1 — Tokens never expired and could not be revoked** (`token_ttl_seconds` in config was never enforced; no logout). Root cause: `tokens` dict stored bare contexts. Fix: expiry timestamp + `logout` endpoint + expiry check on authenticate. Tests: expiry + logout in `test_production`.
4. **P1 — No login throttling** (unlimited credential guessing). Fix: 5 failed logins / 10 min → 429, cleared on success. Test: `test_login_throttling`.
5. **P1 — Tenant config writable by any user** (`POST /admin/config` only guarded `global` scope in `save_profile`). Fix: server requires admin for every scope. Test: live HTTP contributor → 403.
6. **P1 — Ingestion was not atomic** (each `execute()` committed; a mid-ingest embedder failure left a document without chunks). Root cause: no transaction boundary. Fix: `Store.transaction()` + ingest inside it + artifact-first ordering. Test: failing embedder → no document row.
7. **P1 — Delete cascade left orphans + any contributor could delete any doc** (links/annotations/feedback survived; only `upload` was checked). Fix: atomic cascade covers all five, plus owner/manager/admin rule. Tests: cascade + ownership.
8. **P2 — Errors leaked internals** (generic handler returned `str(e)[:300]` — SQL/paths; health returned the DB filesystem path; metrics were public). Fix: generic "internal error" + request id + stderr log; health drops the path; metrics require auth. Test: live HTTP — UI `text/html`, error bodies carry no stack.
9. **P2 — Validation gaps produced 500s** (missing title/question, bad base64/JSON, string `top_k` crashing validation). Fix: `_require`, typed coercion, 400s. Tests: live HTTP 400s.
10. **P2 — Review re-approval duplicated curated answers** (no status check). Fix: only `pending` → 409 otherwise. Test: `test_review_state_machine`.
11. **P2 — N+1 queries** (embeddings per chunk, fact sources per fact) and **unbounded rate table** (minute buckets never pruned). Fix: batched IN-clause + batched provenance + pruning of buckets older than 2 minutes. Test: retrieval equivalence on a multi-chunk doc.
12. **P2 (hardening) — SSRF DNS rebinding** (only literal private IPs blocked; redirects unchecked). Fix: resolved-IP check + redirect handler re-validating each target + fetch size cap.

## D. Architecture changes
None structural. The modular layout, config layering (global < tenant < project < preset < per-request), and tenant-filtered SQL were kept. Added boundaries: a transaction primitive in the store, ownership on documents, and an admin-only boundary around process execution and configuration — all inside existing modules, no new dependencies.

## E. Security findings
- No hardcoded secrets, no TODO/FIXME in production paths (verified by `check.sh` grep).
- Injection: all SQL is parameterised; no shell execution except admin-configured MCP commands (now admin-only, documented as trusted-admin).
- XSS: UI renders API output via `textContent`, never `innerHTML`; CSP header added.
- CSRF: API is bearer-token based (no cookies), so classic cookie CSRF does not apply; same-origin UI is the intended client.
- File handling: ZIP traversal blocked, per-member size cap, format allowlist, tenant-scoped artifact paths, delete removes artifacts.
- Remaining, honestly not implemented: password reset, email verification, MFA/TOTP, and multi-node session sharing (tokens are in-memory). See §H.

## F. Test results (observed, not estimated)
- Unit/integration: **41/41 pass** (30 prior + 11 production regressions), ~8 s.
- Live smoke (8899): full journey — register/login, ingest, idempotent re-ingest, query with 1 citation, graph neighbours, discovery (unreachable runner honestly reported), routing, lexical+bulleted, feedback, workflow, preset, KB/assistant/index/engines/MCP, transform preview, agentic/corrective/adaptive, agent create, structured ingest, storage, evals (1.0 on the 3-question demo golden set — a demo, not a benchmark), cross-tenant 0.
- Live negative checks (8897): UI content-type `text/html`; second admin registration → contributor; MCP/admin-config → 403; bad JSON/missing question/weak password → 400; unauthenticated → 401; logout → token reuse 401; non-owner delete → 403, owner delete → 200.
- Quality gate `scripts/check.sh`: compile, security grep, 41 tests, fresh-DB migration, smoke — **ALL GATES PASSED**.
- Browser E2E: not run in this environment — the browser loopback is a different environment from the agent VM and no tunnel is authorised (same limitation recorded in the earlier BOS audit). The same journeys are covered by the live API smoke + UI content-type check; run the GUI on your own machine from the zip before public launch.

## G. Production readiness
**CONDITIONALLY READY** for compact single-instance self-hosting behind TLS termination, with an admin bootstrap (first user), backups of `data/ragos.db` + `data/artifacts/`, and the documented limits below. It is **NOT READY** for multi-instance scaling, public sign-up, or regulated data without §H.

## H. Remaining issues (intentional, with reasons)
- No password reset / email verification / MFA: not faked; add before public exposure (passwords are PBKDF2-hashed, so the foundation is sound).
- Tokens in-memory: restart invalidates sessions (documented, acceptable for single instance; a shared store is needed for multi-instance).
- No background-job worker: ingestion is synchronous (bounded by `max_upload_bytes` + timeouts); jobs table exists for a future worker, not wired.
- No server-side cache: `cache_ttl` is configured but unused — deliberately, so no cached data can bypass authorization. Add only with tenant-scoped keys.
- Deterministic hash embedding (not neural), rule-based graph, text-layer-only PDF: pre-existing honest limits, unchanged.
- No automated browser E2E in this environment (see §F).

## Quality scorecard (evidence-based)
| Area | Status | Evidence |
|---|---|---|
| Architecture | PASS | Modules unchanged, boundaries added (§D) |
| Backend | PASS | 41/41 + smoke |
| Frontend | PASS | Content-type, labels, logout, loading/error states; full browser E2E deferred (§F) |
| Database | PASS | FK on, transactions, indexes, unique dedup, atomic cascade, fresh-DB migration |
| API | PASS | Validation, 400/401/403/404/409/413/429, pagination, request ids |
| Authentication | PASS | PBKDF2, expiry, logout, throttling, bootstrap rule |
| Authorization | PASS | RBAC matrix enforced server-side; live 403 checks |
| Security | PASS | SSRF/DNS, headers, no secrets, parameterised SQL |
| Multi-tenancy | PASS | Tenant filters everywhere + live cross-tenant 0 + owner rules |
| Business Logic | PASS | State machine (reviews), idempotency (hash + unique index) |
| Data Integrity | PASS | Atomic ingest/delete, orphan-free cascade |
| Error Handling | PASS | No leaks, request ids, stderr logs |
| Performance | PASS | N+1 fixed; no load test claimed (compact scale) |
| Accessibility | PASS (practical) | Labels/aria on key inputs; full a11y audit not claimed |
| Responsive UI | PASS (practical) | Single-page UI, no tables to overflow; no device matrix claimed |
| Integrations | PASS (practical) | Provider discovery honest failures; MCP admin-only |
| Background Jobs | NOT APPLICABLE | No worker; synchronous ingestion documented |
| Observability | PASS | Structured logs, request ids, metrics, health/ready |
| Testing | PASS | 41 tests + smoke + negative HTTP + check.sh |
| Deployment | PASS (compact) | Dockerfile + compose + .dockerignore + healthcheck |
| Documentation | PASS | This report + README + API/CUSTOMIZATION/UNIFIED/ADVANCED docs |
