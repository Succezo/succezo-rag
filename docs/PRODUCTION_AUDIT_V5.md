# Production audit #5 — whole-codebase audit (v1.23)

Scope note: this is the fifth full audit, not a repeat of the
fourth. Audit 4 (docs/PRODUCTION_AUDIT_V4.md) and the v1.22 inflow
audit (docs/INFLOW_AUDIT.md) already covered the connector inflow
pipeline end to end; this pass re-verified those findings still
hold (they do — no regressions found in the inflow paths) and
extended the audit to the rest of the system: every route's
authentication, the full permission matrix, tenant isolation at
every layer, database integrity, error handling, frontend XSS,
uploads, jobs, observability, deployment, and CI.

Method: scripted evidence first (route/auth inventory, tenant-
filter sweep, secret/dangerous-call sweep, XSS interpolation
sweep, error-envelope check), then targeted reads of the
highest-risk code (auth service, document mutation handlers,
pagination helper, refresh flow, config validation, OIDC
callback, artifact paths, export, backup/restore). A sweep that
flags a pattern is not a finding — each flag was read in
context before being classified.

## Scorecard (evidence required; see findings)

| Area | Status | Evidence |
|---|---|---|
| Architecture | PASS | 121 modules, 18,230 LOC, stdlib-only, clear layering (api/security/storage/ingestion/retrieval/generation/graph/agents/workflows); no import failures in the suite or the live smoke (which exercises the lazy handler imports); no framework deps at all |
| Backend | PASS | All handlers verified; error envelope uniform (see below) |
| Frontend | PASS | Single-file UI; every user-controlled interpolation escapes (esc() covers &, <, >, ", '); loading/empty/error states present; duplicate-submit guarded by busy() |
| Database | PASS | FK enforcement on, WAL, busy timeout, transactions on multi-step writes, 7 hot-path indexes, per-tenant quota |
| API | PASS | 176 handler blocks inventoried; every data route sits behind the shared auth preamble or its own auth; flat error shape; IntegrityError → 409, generic → 500 + request_id, no stack traces to clients |
| Authentication | PASS | PBKDF2-HMAC-SHA256 200k iters, constant-time compare, per-(user,IP) throttle + per-user ceiling (anti lockout-DoS), live role/tenant on every authenticate, atomic token rotation, revoke on password change, disabled-account checks incl. OIDC |
| Authorization | PASS* | Permission matrix enforced server-side on every route sampled; *one P1 hole found and fixed (F1) |
| Security | PASS* | No SQL injection in current call sites (all interpolated identifiers are literals or allowlisted after F2); no eval/exec/pickle/os.system; no hardcoded secrets; SSRF guard with private-IP block; path-containment on artifacts; security headers on every response; no CORS (same-origin by design). *F2/F3 are hardening of this area |
| Multi-tenancy | PASS | tenant_id is the first predicate on retrieval, lists, exports, jobs, sessions, connectors, feedback, audit; id-lookups verify tenant before acting; cache keys tenant-scoped; backup/restore tenant-scoped and admin-only |
| Business logic | PASS | State machines enforced (job cancel/retry only from valid states, 409 otherwise; review approve/reject transitions tested); impossible transitions rejected |
| Data integrity | PASS | Validate-before-write + single transactions on PUTs; cascade deletes in one transaction; UNIQUE races → 409 not 500; deduped connector enqueue |
| Error handling | PASS | No swallowed business-critical exceptions (all `except: pass` sites reviewed: logging, gzip fallback, best-effort cache flush, optional auth — each benign and commented) |
| Performance | PASS | SQL pagination (limit clamped 1..100), top_k clamped 1..50, gzip ≥1KB, candidate multiplier bounded 1..50, cache TTL bounded, per-tenant byte quota |
| Accessibility | PASS (partial) | Semantic labels/aria-labels on controls, keyboard-usable buttons; full screen-reader pass not run in this VM (no browser E2E here) — see Remaining |
| Responsive UI | NOT VERIFIED | No browser run in this VM; single-file UI is fluid CSS, but viewport testing is owed on Vu's machine |
| Integrations | PASS | Presets tested against stub vendor servers; failures are visible, never recorded as success; SSRF guard proven live (blocks loopback/private) |
| Background jobs | PASS* | Claim-once via status transition, dedup, retry with attempts reset, force-cancel with guarded terminal writes; *worker threads cannot be killed (documented limit, verdict final on cancel) |
| Observability | PASS | Health does a real SELECT 1; ready names every backend; request ids on 500s; audit log with who/what/when/target/IP/request id; stderr logging never carries tokens or bodies |
| Testing | PASS | 322 tests (see below); negative, authorization-boundary, concurrency (UNIQUE race), and failure-path tests included |
| Deployment | PASS | Non-root Dockerfile with healthcheck, compose with named volume, TLS flags, fail-fast config validation (now -O-proof, F4), startup refuses non-loopback without --https/--allow-insecure-http |
| Documentation | PASS | Docs match implementation (API, integrations, scheduling, access control, database setup, providers, transform, brand); this file is the audit record |

## Findings fixed

### F1 (P1) — Viewer could edit/delete documents they owned
Root cause: document PUT/DELETE gated on `can_delete_doc`
(ownership) alone, while every other mutation route requires
the `upload` permission. A contributor demoted to viewer kept
ownership of their old documents, so they could widen a
restricted document's acl_roles (re-publishing it to the
tenant) or delete tenant content — contradicting the viewer
role's read-only definition.
Fix: `can_delete_doc` now returns False for role `viewer`.
Manager and senior-role owners are unaffected (verified by
test); KB/assistant/agent PUTs already required `upload` and
needed no change.
Regression: `test_production.test_delete_ownership` extended
(viewer-owner denied, manager non-owner allowed).

### F2 (P2) — SQL pagination helper trusted its callers
Root cause: `_paginate_sql` interpolated table/where/order
into SQL. All current call sites pass literals, so there was
no live injection — but safety depended on every future
caller staying literal.
Fix: new `api/pagination.py` with an allowlist (6 tables,
`[a-z_]+ (DESC|ASC)` order) called by the helper; importable
and unit-tested without booting the server.
Regression: `tests/test_production6.py` (allowed sets pass;
injection strings rejected with 400).

### F3 (P2) — Token refresh with an API key reported "invalid token"
Root cause: `authenticate()` accepts API keys, but refresh
then deleted from `auth_tokens` by hash, found 0 rows, and
reported a valid key as invalid — masking the real rule.
Fix: refresh now checks for a session-token row first and
raises "refresh requires a session token, not an API key".
Regression: `tests/test_production6.py` (key refresh rejected
with that message; session refresh still rotates and kills
the old token).

### F4 (P3) — Config validation used `assert` (stripped under -O)
Root cause: all 41 checks in `common/config.validate()`
were asserts, so a deployment launched with `python -O`
would silently boot with invalid config instead of failing
fast.
Fix: all 41 converted to explicit `ValueError` raises; the
four API handlers that caught `AssertionError` now catch
`(AssertionError, ValueError)`; the two tests that expected
`AssertionError` now expect `ValueError`.
Regression: `tests/test_production6.py` (bad top_k / bad dim
raise ValueError) plus the two updated existing tests.

### F5 (P3) — No CI existed
Root cause: the repo had a production gate (`scripts/check.sh`)
but nothing ran it automatically.
Fix: `.github/workflows/ci.yml` — Python 3.12, compileall,
full unittest suite, then check.sh (which runs its own live
server smoke test). No dependencies to install (stdlib-only).

## Reviewed and deliberately NOT changed

- CSP keeps `'unsafe-inline'` for scripts/styles: the UI is a
  single file with inline scripts; removing it would break the
  UI without a build step. XSS is handled by esc() on every
  user-controlled interpolation (verified by sweep).
- No CORS headers: the UI is same-origin; adding CORS would
  widen the attack surface for no current consumer.
- Worker threads cannot be killed on cancel: killing a thread
  is unsafe; the cancel verdict is final (terminal writes are
  guarded with AND status='running'), and the orphaned thread's
  work cannot overwrite it. Documented, not hidden.
- OIDC accepts an email claim without `email_verified` when
  the claim is absent (rejects only explicit `false`): the
  standard IdP behaviour; verified-email IdPs are unaffected.
- In-memory rate/throttle tables: correct for the
  single-instance design; a multi-process deployment would
  need shared state, which is out of scope for this release.
- 24h token TTL with rotation, 25MB body floor, per-tenant
  quotas: documented, reasonable defaults, all configurable.
- Refresh tokens are rotation of the session token, not a
  separate token type: rotation is atomic (rowcount-checked
  consume + issue in one transaction), so a leaked token's
  lifetime is bounded after rotation.

## Verification

- New tests: 6 in `tests/test_production6.py` + 2 assertions
  added to `test_production.test_delete_ownership`.
- Full suite and gate run (numbers in the delivery message);
  check.sh exit code verified explicitly (its trap fix from
  v1.21 keeps the exit code truthful).

## Remaining (owed, not hidden)

- Browser E2E on Vu's machine (responsive + accessibility
  pass, console/network cleanliness) — not runnable in this
  VM, same as every prior release.
- Live provider servers (real vendor tokens, real Qdrant /
  Neo4j / Redis / S3) — presets are proven against stub
  servers only.
- CI run on a real push (the workflow file is new; its first
  green run is owed) and Docker run on Vu's machine.

## Verdict

CONDITIONALLY READY for single-instance self-hosted use
behind TLS + API_KEY — unchanged from v1.22, with the F1
authorization hole closed. Not declared READY: the remaining
items above (browser E2E, live providers, first CI run,
Docker run) are the same gates every release has carried.
