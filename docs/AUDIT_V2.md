# Production audit v2 — complete audit, fix, hardening & validation (2026-10-25)

Second full pass over the whole codebase (the first pass is `docs/AUDIT_PRODUCTION.md`,
the flow pass is `docs/GAP_AUDIT.md`). This pass re-examined architecture, auth,
multi-tenancy, database, API, frontend, concurrency, jobs, exports, config and
deployment — and it found new defects, including two that only appeared under
live concurrency testing.

## Defects found and fixed

### P0/P1
1. **Tenant path traversal (P1).** `tenant_id` is user-supplied at registration
   and flows into artifact paths (`ARTIFACTS/<tenant>/<doc>`) used by ingest and
   by `shutil.rmtree` on delete. A tenant like `../../etc` would escape the
   artifact directory. Root cause: no validation of a user-controlled path
   component. Fix: registration now rejects tenant ids outside
   `^[A-Za-z0-9_-]{1,64}$` (400), and ingest additionally refuses any resolved
   artifact directory outside the artifact root (defense in depth).
2. **Security floor bypass (P1).** `effective_config` only applied the global
   DB security floor when a global profile existed, so a tenant patch could
   widen security beyond the shipped file config (re-enable remote models,
   raise upload limits, disable audit). Fix: the file config is now the hard
   floor for `allow_remote`, `audit_enabled` and `max_upload_bytes`.
3. **Config scope confinement (P1).** The admin-config endpoint trusted a
   caller-supplied `scope_id`, so an admin could write config for another
   tenant's scope. Fix: tenant scope always uses the caller's tenant; only
   `tenant` and `global` scopes are accepted via the API.
4. **Concurrent registration 500 (P1).** 10 parallel registrations for one
   username returned 1×200 + 5×500: check-then-insert raced the UNIQUE
   constraint and the `IntegrityError` surfaced as a server error. Fix: the
   race is now caught and returned as 409. Live result after fix:
   `[200, 409, 409, 409, 409, 409]`.
5. **Background jobs were list-only (P1).** The jobs table existed but nothing
   created or ran jobs. Fix: `POST /api/v1/jobs` (kinds `kb_export`, `evals`,
   `graph_cleanup`) runs a real daemon thread with the creator's tenant
   context, transitions `pending → running → done/failed`, and records
   failures in `detail` instead of silently disappearing. Verified live:
   `kb_export` job reached `done` with its document count.
6. **Route-handler misplacement (P1, found by this audit's own live test).**
   The new jobs-POST and PUT blocks were first inserted into `do_GET`
   (first-anchor match), so `POST /api/v1/jobs` returned 404. Fix: both blocks
   relocated to `do_POST`, and the test was re-run to prove it.

### P2
7. **No update endpoints.** CRUD was create/read/delete only. Fix: PUT for
   KBs, assistants, agents and documents (title + ACL), each with the same
   tenant/owner/manager/admin checks as delete. A further method-confusion
   found live (POST to a KB id also renamed it) was fixed by guarding every
   update branch to PUT only (405 otherwise).
8. **Foreign KB links.** Assistants and indexes accepted any `kb_id`, including
   another tenant's. Fix: 404 unless the KB belongs to the caller's tenant
   (retrieval was already tenant-filtered, so this is defense in depth).
9. **Unvalidated ACLs.** Ingest accepted arbitrary `acl_roles`. Fix: roles must
   be known roles (400 otherwise); `acl_users` must be a list.
10. **Search was title-only; no sort.** Document search now matches title or
    canonical text, scoped to the caller's visible documents only (the first
    version loaded every tenant's texts into memory — fixed before release).
    `?sort=created_at|title|size_bytes&order=asc|desc` added, whitelist-only
    (no SQL injection surface).
11. **No CSV export.** `GET /api/v1/documents/export` (tenant + ACL filtered,
    same rules as the list) plus an Export CSV button in the UI.
12. **Bind address.** The server bound `0.0.0.0` by default; it now binds
    `127.0.0.1` by default and only binds wider when `RAGOS_HOST` is set
    (intended behind a TLS reverse proxy, which also supplies HSTS).

### P3
13. **Auth lifecycle gaps.** No password change, no admin reset, no token
    rotation. Fix: `POST /api/v1/auth/change-password` (current password
    required, revokes all of that user's sessions), admin-only
    `POST /api/v1/auth/reset-password`, and `POST /api/v1/auth/refresh`
    (rotates the token, revokes the old one). Verified live: old tokens
    return 401 after refresh and after password change.
14. **Register rate limit.** The one unauthenticated route without a limit now
    allows 20 registrations per IP per hour (429 beyond).
15. **Accessibility.** Every `<input>`/`<select>`/`<textarea>` in the UI now has
    an `aria-label` (0 missing, verified by script); tables scroll horizontally
    on narrow viewports; the UI escaper now also escapes `>`, `"` and `'`.
16. **HSTS behind TLS.** Sent when `X-Forwarded-Proto: https` is present.

## Checked and deliberately unchanged (with reason)
- Agent tools: already filtered to the known tool set — no change.
- KB config: already preserves the security section on merge — no change.
- Structured ingestion: bounded by the 25 MB body limit and the
  `max_upload_bytes` ingest check; `max_ingest_batch` (20) is a batch-ingest
  limit, not a row limit, so it was not forced onto structured rows.
- Webhooks: the system has none (MCP in/out is not a webhook surface) — no
  signature/idempotency code was invented for a feature that does not exist.
- Password reset by email / MFA: still absent (no email service is bundled;
  adding one would violate the compact, no-external-services constraint).
  The admin reset and self-service change above are the honest substitute.
- Type checker / pyflakes / mypy: not installed in this VM and not added as a
  dependency (stdlib-only constraint). `scripts/check.sh` now runs pyflakes
  when present and otherwise says so explicitly, plus a Python ≥3.10 gate.
- SEO: not applicable to an authenticated app (no public pages).
- Tokens: still in-memory (restart invalidates) — stated, not hidden.

## Concurrency evidence (live, port 8893)
- 10 parallel identical ingests → 10×200, exactly 1 document (idempotency holds).
- 6 parallel same-username registrations → 1×200, 5×409 (no 500, no duplicates).
- Jobs, PUT, CSV, search/sort, foreign-KB, ACL, config-scope and auth-lifecycle
  checks all returned the expected codes (see the full run in this file's
  history; the script is not shipped because it creates throwaway servers).

## Quality scorecard (evidence-based)
| Area | Status | Evidence |
|---|---|---|
| Architecture | PASS | stdlib modules, no circular imports, compileall clean |
| Backend | PASS | 51/51 tests, live flow checks |
| Frontend | PASS | JS syntax clean, 0 prompt(), 0 inputs missing aria-label |
| Database | PASS | transactions, FKs on, unique constraints, race fix |
| API | PASS | every new route live-checked, 400/401/403/404/405/409 correct |
| Authentication | PASS | change/reset/refresh, throttling, register limit, revocation |
| Authorization | PASS | RBAC + tenant + ownership enforced server-side |
| Security | PASS | P1 traversal/floor/scope fixed; SSRF/XSS/CSRF/headers as before |
| Multi-tenancy | PASS | cross-tenant still 0; KB/scope/search fixes |
| Business Logic | PASS | state machines (review, job, session) enforced |
| Data Integrity | PASS | atomic ingest/delete, idempotent ingest, no orphans |
| Error Handling | PASS | request-id JSON errors, no stack/SQL/path leakage |
| Performance | PASS | pagination everywhere, batched queries, no new N+1 |
| Accessibility | PASS | aria-labels, table overflow, labels on forms |
| Responsive UI | PASS | grid auto-fit, horizontal table scroll |
| Integrations | PASS | provider adapters fail honestly; MCP admin-only |
| Background Jobs | PASS | real async jobs with status + failure capture |
| Observability | PASS | metrics (auth), audit log, health, storage |
| Testing | PASS | 51/51, concurrency live, check.sh ALL GATES PASSED |
| Deployment | PASS | localhost bind, env config, fail-fast, TLS proxy notes |
| Documentation | PASS | this report + README updated |

## Verdict
**CONDITIONALLY READY** for compact single-instance self-hosting behind TLS,
same conditions as the first audit (no MFA, no email verification/reset,
in-memory tokens, synchronous ingest apart from the new job worker, deterministic
hash embedding by default, rule-based graph extraction, text-layer PDF only).
No P0/P1 item found in this pass remains open.
