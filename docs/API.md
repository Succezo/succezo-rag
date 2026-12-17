# API reference — Succezo Enterprise RAG OS v1.23

Base: `http://127.0.0.1:8890` by default (binds loopback; a
non-loopback bind without `--https` is refused unless
`--allow-insecure-http` is passed, for the TLS-reverse-proxy case).
JSON everywhere. Errors are flat: `{"error": code, "message": ...}`
plus `request_id` on 500s. `PATCH`/`OPTIONS` → 405, `HEAD` → 405 with
no body. Request bodies must be JSON objects (arrays/scalars → 400),
chunked transfer is rejected, bodies are capped (upload limit +
base64 overhead + 1 MB slack, 25 MB floor) → 413.

Auth: Bearer token (session or API key `sk-ragos-…`) except
register/login/health/ready/help/logo. Per-user per-minute rate
limits by role; login/register/forgot-password have additional IP
throttles. Permissions: `query`, `upload`, `graph`, `review`,
`admin_read`, admin (role `admin`). All retrieval is additionally
filtered by tenant isolation, document ACL, and the caller's effective
access policies (role ∩ user ∩ agent).

Conventions: creates return 201 (document create returns 200 with
`reused: true` on content-hash dedup); lists return
`{items…, total, limit, offset}` with `limit` clamped 1..100
(admin lists 1..200) and non-integer limit/offset → 400; `PUT` is
supported only for kbs/assistants/agents/documents and admin users
(guarded before body parsing); present-but-empty PUT name/title →
400; unknown query `engine` → 400.

## Public

| Route | Notes |
|---|---|
| `GET /`, `GET /assets/succezo-logo.png` | UI + logo |
| `GET /api/v1/health` | DB ping; 503 if down. Reports brand, embedding provider, version |
| `GET /api/v1/ready` | DB gate + configured backends + live-health endpoints |
| `GET /help/<slug>` | Whitelisted help pages, text/plain, no sign-in |
| `POST /mcp` | `initialize`/`ping` accept an anonymous viewer context and return only static protocol metadata; every other method requires Bearer auth |

## Auth

| Route | Notes |
|---|---|
| `POST /api/v1/auth/register` | First-ever user is the bootstrap admin. Afterwards: an authenticated admin caller creates users **inside their own tenant only** (body `tenant_id` ignored); a non-admin authenticated caller gets 403; an unauthenticated caller may only found a **new** tenant (existing tenant → 403). 20/IP/hour |
| `POST /api/v1/auth/login`, `/2fa/verify`, `/refresh`, `/logout` | Logout revokes the presented credential: a session logout reports `credential_revoked: "session"`, an API-key logout revokes the key and reports `"api_key"` |
| `POST /api/v1/auth/forgot-password` (10/IP/hour, no user enumeration), `/reset-password/self`, `/reset-password` (admin-only, target must be in caller's tenant), `/change-password` | Reset tokens are verification-only: a rejected (too-short) retry does not burn the token |
| `POST /api/v1/auth/totp/setup|enable|disable|status` | Setup needs the current password or a valid TOTP code; disabled accounts cannot pass TOTP step 2 |
| `POST /api/v1/auth/oidc/login`, `/oidc/callback` | Single-use state, 10-minute expiry; disabled accounts cannot get a session from the callback |

## Documents & ingestion

| Route | Notes |
|---|---|
| `POST /api/v1/documents` | `upload` (via ingest). Types validated up front (title/format/content/metadata/acl_roles/acl_users → 400, not 500). KB existence + KB embedding-model invariant enforced. 201, or 200 `reused` on dedup. Accepts `transform_profile` + `cleaning` (see Transform section); responses carry a compact `transform` block |
| `GET /api/v1/documents` | Tenant-visible only; `search` (title + text, 500-batched), `sort` ∈ created_at/title/size_bytes, `format` exact match, paginated. Server-side listing is in-memory (ACL logic cannot be pushed to SQL without changing visibility semantics); the response projects metadata columns only |
| `GET /api/v1/documents/export` | CSV of visible docs, audited |
| `GET /api/v1/documents/{id}` | Exactly 5 path segments; `doc_visible` (tenant + ACL + policies), else 404 |
| `PUT /api/v1/documents/{id}` | Owner/manager/admin only; validate-before-write in one transaction; ACL changes flush the tenant cache |
| `DELETE /api/v1/documents/{id}` | Owner/manager/admin; full cascade (chunks, embeddings, fact provenance, summaries, links, annotations, feedback, curated answers citing it) + artifact removal + S3 delete (failures logged as orphans) + vector-mirror delete + cache flush |
| `GET /api/v1/documents/{id}/raptor`, `POST /api/v1/documents/{id}/raptor` | Exactly 6 segments; `doc_visible`; build needs `upload` |
| `POST /api/v1/ingest/url` | `upload`; SSRF guard incl. redirect re-check; fetched size capped at max_upload_bytes+1; url/title types validated. Residual risk, documented: DNS-rebinding TOCTOU (the fetch re-resolves after the check; pinning the IP would need a custom resolver) |
| `POST /api/v1/ingest/zip` | `upload`; ≤200 members, per-member ≤ max_upload_bytes, traversal-filtered; **aggregate** decompressed total capped (default 10× max_upload_bytes, configurable via `security.max_zip_total_bytes`), enforced on declared sizes up front and on actual streamed bytes (lying headers cannot smuggle a zip bomb past the cap) |
| `POST /api/v1/ingest/structured` | `upload`; `rows` must be a list of objects |
| `POST /api/v1/transform/preview` | Runs the real transform engine without committing: `{text, transform_profile?, cleaning?, redact_pii?}` → cleaned text, full report, before/after, quality, enrichment, per-stage stats. Unknown profile → 404; bad option → 400 |
| `GET /api/v1/transform/profiles` | Current version of each transform profile + version counts; seeds balanced/strict/minimal on first access |
| `POST /api/v1/transform/profiles/create` | `upload`; `{name, base?, options?}` — base copies a profile's options first; returns the new (appended) version |
| `GET /api/v1/transform/profiles/{name}/versions` | All versions, newest first; unknown profile → 404 |
| `POST /api/v1/transform/profiles/{name}/rollback` | `upload`; `{version}` — appends a new version copying it (history never rewritten) |
| `GET /api/v1/documents/{id}/transform` | `doc_visible`; current report + full history + transform_version |
| `POST /api/v1/documents/{id}/retransform` | `upload` + `doc_visible`; `{transform_profile?, cleaning?, redact_pii?}` — re-runs the stage from the retained original artifact, replaces chunks in one transaction, appends a history version. 409 when feedback/annotations/curated citations/valid summaries reference current chunks |
| `POST /api/v1/documents/{id}/transform/rollback` | `upload` + `doc_visible`; `{version}` — re-runs a recorded history version's options (deterministic, so chunks reproduce); appends a new history version |

Ingest pipeline shape (audit 4): parse/clean/chunk/embed/link-score
run **outside** the store transaction (one large ingest no longer
serializes all tenants); only inserts run inside it; vector mirrors
and artifacts/S3 copies are written **after** commit (a failed mirror
is flagged `vector_mirror_failed` in the response, never silent, and
repaired by Vector sync). Near-duplicate cleaning is capped at 1000
comparison paragraphs (content preserved past the cap). docx/xlsx
member XML reads are capped at 50 MB total (declared + streamed).
JSON content deeper than 100 levels, or malformed JSON, → 400.

Transform stage (v1.19, full detail in docs/TRANSFORM.md): between
parsing and chunking, every document runs a staged ETL pipeline —
normalize, structure (code fences, table grouping, heading outline),
boilerplate (whole-unit + line-level), filter (min paragraph
size), dedup (exact + near-dup), redact (opt-in PII) — plus
deterministic enrichment (keywords, outline, reading stats) and a
transparent 0-100 quality score with per-factor breakdown. Profiles
are tenant-scoped and append-only versioned; every ingest records
its profile name + version and appends transform-history v1; the
original artifact is always retained, so retransform and rollback
re-run from source.

## Query & retrieval

| Route | Notes |
|---|---|
| `POST /api/v1/query` | `query`. Question non-empty, ≤ max_query_chars. Engines: default (standard), `global`, `drift`, `naive`, `local`, `hybrid`, `mix`, `raptor`, `subquestion`, `router`, `summary`, `multi_step`, `fusion`, `agentic`, `corrective`, `adaptive`, `multi_query`, `parent`; postprocessors `mmr` (mmr_lambda must be numeric), `lost_in_the_middle`, `long_context_reorder`; `synthesis` ∈ simple/refine/compact/tree_summarize/accumulate. Unknown `engine` → 400. Per-request config is allowlisted (retrieval/generation/profiles/graph/chunking/routing-narrowing only); security/storage/embedding/providers/limits cannot be overridden per request; `top_k` clamped 1..50, `graph_max_hops` clamped 1..10, `preset` must be a string, `candidate_multiplier` 1..50. Every response is logged to the query log |
| `POST /api/v1/query/stream` | SSE (retrieval → answer → done); disconnects are handled quietly; completed streams are logged to the query log like normal queries |
| `POST /api/v1/query-engines`, `/api/v1/indexes/{id}/query`, `/api/v1/assistants/{id}/chat`, `/api/v1/retrieval/test`, `/retrieval/dual`, `/retrieval/self-query` | `query`; engine/mode validated where applicable |
| `GET /api/v1/graph/neighbors?entity=&hops=` | `hops` int 1..10; results restricted to visible chunk ids |
| `GET /api/v1/graph/reports`, `/communities`, `/visualisation` | ACL-filtered through `visible_graph` (a fact is visible iff ≥1 source chunk is visible; source-less facts never visible). `/consistency` is tenant aggregate counts only (no content) |
| `GET /api/v1/graph/global`, `/graph/drift` (POST forms too) | Same ACL filtering |
| `POST /api/v1/graph/reports/generate`, `/graph/neo4j/sync` | `upload` |
| `POST /api/v1/graph/neo4j/neighbours` | `query`; `name` required, `hops` int 1..10 (validated before the client call); mirror output name-filtered to entities visible via visible source chunks |
| `POST /api/v1/graph/cleanup` | `upload` |

## Knowledge bases, assistants, agents, indexes, workflows

| Route | Notes |
|---|---|
| `POST /api/v1/kbs`, `/assistants`, `/agents` | `upload` enforced in the service layer; fail-fast `upload` check on `/kbs/import` |
| `GET /api/v1/kbs`, `/assistants`, `/indexes`, `/agents`, `/curated`, `/workflows` | Paginated lists. No single-item GETs for kbs/assistants/agents/indexes/workflows (lists + KB export only) — intentional; the UI works from lists |
| `PUT /api/v1/kbs/{id}`, `/assistants/{id}`, `/agents/{id}` | `upload`; validate-before-write in one transaction |
| `DELETE /api/v1/kbs/{id}`, `/assistants/{id}`, `/indexes/{id}`, `/agents/{id}` | Permission checked **before** existence (no existence oracle); KB delete is one transaction (docs unlinked, indexes + assistant refs removed) |
| `DELETE /api/v1/workflows/{id}`, `/curated/{id}` | `upload` / `review` respectively; workflow delete removes its runs in the same transaction |
| `GET /api/v1/kbs/{id}/export`, `POST /api/v1/kbs/import` | Export is tenant-checked + ACL-filtered; import validates KB + every document, per-document results, no-steal on reused docs |
| `POST /api/v1/indexes` | `upload`; name+type required, KB existence checked |
| `POST /api/v1/workflows`, `/api/v1/workflows/{id}/run` | Create needs `upload`, run needs `query`; a failed run returns **422** `workflow_failed` (the run row exists; it never masquerades as 200) |
| `GET /api/v1/workflows/{id}/runs` | Workflow tenant check; output columns whitelisted |
| `POST /api/v1/curated` | `review`; pattern+answer required |
| `POST /api/v1/reviews/{id}/approve|reject` | `review`; atomic pending-only transitions (double-approve → 409) |
| `GET /api/v1/reviews` | `review` permission |
| `GET /api/v1/chunks/{id}/links` | Chunk → document → `doc_visible`, else 404 |
| `POST /api/v1/chunks/{id}/annotate` | Chunk → document → visibility, then `upload`; author-or-admin replace guard |
| `POST /api/v1/feedback`, `POST /api/v1/answers/feedback` | `query`; chunk → document → visibility; comments capped at 100,000 chars; ratings int 1..5 |
| `GET /api/v1/feedback` | Non-admins see only their own feedback; admins see all tenant feedback |
| `POST /api/v1/sessions`, `GET /api/v1/sessions`, `GET /api/v1/sessions/{id}/messages|summary`, `POST /api/v1/sessions/{id}/messages`, `DELETE /api/v1/sessions/{id}` | Owner-or-admin throughout; session delete is transactional (messages + session + summaries). Message text must be a string ≤ 1,000,000 chars |

## Jobs

| Route | Notes |
|---|---|
| `POST /api/v1/jobs` | Per-kind permission (`graph_cleanup`/`retrieval_tune` admin-only, `evals` admin_read, `graph_reports`/`raptor`/`ingest` upload, `kb_export` query). Kind validated; `params` must be an object; ingest params validated incl. base64 + size + KB existence; raptor `doc_id` existence and kb_export `kb_id` existence checked up front (no async failure); retrieval_tune window/min_events must be positive ints. 201 with re-read status; a worker thread claims it atomically |
| `GET /api/v1/jobs` | Admins: all tenant jobs; others: own only. `detail` **and** `params` are stripped of `content_b64`/`content_text` in list output |
| `GET /api/v1/jobs/{id}/result` | Owner-or-admin; status must be `done`; `result_ref` must start `job_`, no `..`, file must exist |
| `POST /api/v1/jobs/{id}/cancel` | Owner-or-admin; `pending` → cancelled, and `running` → force-cancelled (returns `was_running: true`). Force-cancel/timeout verdicts are final: every terminal write in the worker is guarded with `AND status='running'`, so a late completion cannot overwrite them |
| `POST /api/v1/jobs/{id}/retry` | Owner-or-admin; atomic `failed` → `pending`, attempts reset |

Job execution: jobs run as their **creator's live role** (no
system/admin fallback; deleted creator → `creator_not_found` fail;
unknown kind → `unknown_kind` fail). Retries use backoff [10s, 30s]
with fail-fast on permanent errors (400/404/409, Key/Value/Type).
**Timeout:** `jobs.max_job_seconds` (default 1800) bounds one
execution; on timeout the job is marked failed (guarded). Caveat,
stated plainly: Python cannot kill a thread, so a timed-out or
cancelled job's thread keeps running; its intermediate effects may
still land after the verdict. The in-process poller is sequential
(a worker pool would need a multi-job heartbeat + a thread-safety
audit of the single-connection Store); the timeout bounds
head-of-line blocking, and POST /jobs runs one immediate thread
beside the poller. Heartbeat fencing (30s refresh, stale >120s
re-queue) still protects crash recovery.

## Admin & observability

| Route | Notes |
|---|---|
| `GET /api/v1/metrics` | Admin-only, Prometheus text |
| `GET /api/v1/storage` | Any role (used by the Dashboard). Deployment totals (db/artifact bytes) are operational metrics, shown to all roles by design; tenant bytes + budget are the caller's own |
| `GET /api/v1/admin/provider-status` | Admin-only; secret-set flags only, never secrets |
| `GET /api/v1/admin/config` | Admin-only; DSN/URL values masked even for admins. No `scope` param on GET |
| `POST /api/v1/admin/config` | Admin-only; `scope` ∈ tenant/global (no caller `scope_id`); `config` must be an object; merged result validated pre-write. `scope=global` additionally requires the deployer tier when `RAGOS_GLOBAL_ADMIN_TENANT` is set |
| `POST /api/v1/admin/apply-preset` | Admin-only, tenant-scoped, merged result validated pre-write |
| `GET /api/v1/admin/presets` | No admin check — constants only (intentional) |
| `GET /api/v1/admin/users`, `/api/v1/admin/api-keys` | Users admin-only; keys own (admin sees all tenant). User create/update guards: no self-change, never last active admin (checked + written in one transaction), disable revokes sessions + keys |
| `POST /api/v1/admin/users`, `PUT /api/v1/admin/users/{id}`, `POST /api/v1/admin/api-keys`, `DELETE /api/v1/admin/api-keys/{id}` | Own-or-admin revoke for keys |
| `GET /api/v1/admin/query-log`, `/eval-runs`, `/webhook-deliveries` | Admin-only; `limit` clamped 1..200, non-numeric → 400 |
| `GET /api/v1/admin/analytics` | Admin-only; `window_days` clamped 1..365, non-numeric → 400 |
| `GET /api/v1/admin/eval-datasets`, `/webhooks`, `POST /api/v1/admin/eval-datasets`, `POST /api/v1/admin/eval-datasets/{id}/run` (`query`), `DELETE /api/v1/admin/eval-datasets/{id}`, `POST /api/v1/admin/webhooks`, `DELETE /api/v1/admin/webhooks/{id}` | Admin-only except dataset run (query, runs under caller policies) |
| `GET /api/v1/admin/database`, `POST /api/v1/admin/database`, `/admin/database/test` | Admin-only + deployer tier for writes (see config). Connection tested before save; failed test saves nothing; backend/host/database change flags `needs_sync`; status redacted by construction (no secret/full DSN) |
| `POST /api/v1/admin/backup`, `/admin/restore` | Admin-only. Restore: tenant mismatch → 403; malformed backup → 400. Restore returns `needs_vector_sync` (true for non-SQLite backends — restored chunks need Vector sync for dense search). Backup includes `access_policies` + `answer_feedback` + per-table row counts |
| `GET /api/v1/audit` | Admin-only (not `admin_read` as an older doc claimed) |
| `GET /api/v1/access/policies` (admin-only), `/access/effective` (own user access for non-admins), `POST /api/v1/access/policies`, `POST /api/v1/access/policies/{id}/toggle`, `DELETE /api/v1/access/policies/{id}` | Admin-only except effective |
| `GET /api/v1/retrieval/efficiency`, `/retrieval/tuning` | Admin-only; `window_days` guarded → 400 |
| `POST /api/v1/retrieval/tuning/run`, `/retrieval/tuning/{id}/rollback` | Admin-only; window/min_events must be positive ints; rollback ValueError → 409, missing → 404 |
| `GET /api/v1/providers` (admin-only), `GET /api/v1/models` (non-admins get `base_url` popped), `POST /api/v1/providers/discover`, `POST /api/v1/models`, `POST /api/v1/routing/resolve` | Discover/models admin-only; routing fallback `base_url` stripped for non-admins |
| `GET /api/v1/embedding/probe`, `/api/v1/vector/health`, `/api/v1/storage/object/health` | Any role |
| `POST /api/v1/vector/sync` | Admin-only; pages the embedding set by chunk_id keyset (256/page), never materialises it |
| `GET /api/v1/mcp/clients`, `POST /api/v1/mcp/clients`, `POST /api/v1/mcp/clients/{id}/tools|call` | Admin-only; stdio transport gated by deployer flag `security.allow_mcp_stdio_commands` (default off) |
| `POST /api/v1/demo/load`, `DELETE /api/v1/demo/load` | `upload`; load is idempotent via dedup; unload removes exactly marked demos incl. artifacts, S3 objects and vector-mirror points |
| `POST /api/v1/evals/run` (`admin_read`), `POST /api/v1/evals/judge` (`admin_read`) | Judge is admin_read-gated like run |
| `POST /api/v1/admin/eval-datasets/{id}/run` | See eval-datasets row above |
| `GET /api/v1/evals/drift` | Any tenant member; last-two-completed-eval-run aggregate deltas, or a note when fewer than two runs exist |
| `GET /api/v1/admin/usage?days=30` | Admin-only; LLM cost summary by model and purpose + daily series; `basis: estimated (chars/4)` |
| `POST /api/v1/cache/semantic/flush` | Admin-only; empties the tenant's semantic answer cache |

## v1.20 — connectors, versions, retrieval quality

| Route | Notes |
|---|---|
| `POST /api/v1/connectors` | Admin-only; `{kind: directory\|rss\|rest\|database\|mcp, name, config, interval_seconds >= 0, trigger?: {cooldown_seconds: 0..3600}}`. Config holds `schedule: {mode: manual\|interval\|cron, cron?, timezone?}` and `run_after?: [ids]`; directory path must be absolute and exist; RSS/REST URLs pass the ingest SSRF guard. Returns `connector_id` (+ `trigger_token` once when a trigger was requested) |
| `GET /api/v1/connectors`, `GET /api/v1/connectors/{id}` | Admin-only; includes parsed config + last sync state |
| `POST /api/v1/connectors/{id}/sync` | Admin-only; creates a `connector_sync` job (creator-role execution); returns `job_id` |
| `DELETE /api/v1/connectors/{id}` | Admin-only; stops future syncs, does not delete ingested documents |
| `GET /api/v1/documents/{id}/versions` | Doc-visible; full version chain (root → current) with `superseded_by` and `current` flags |
| `GET /api/v1/connectors/presets` | Admin-only; REST preset catalogue (label, vendor, endpoint, credential-variable hint, required params) — no secrets |
| `POST /api/v1/connectors/{id}/toggle` | Admin-only; `{enabled: bool}` — disable stops syncs and scheduled reruns without deleting |
| `POST /api/v1/connectors/preview-schedule` | Admin-only; `{mode: manual\|interval\|cron, interval_seconds, cron, timezone}` — returns the next three run times, no side effects, for verifying a schedule before creating it |
| `GET /api/v1/connectors/{id}/next-runs` | Admin-only; the connector's schedule + next three runs |
| `POST /api/v1/connectors/{id}/trigger-token` | Admin-only; (re)generates the webhook trigger token — returns the raw token exactly once + the trigger URL; `{cooldown_seconds: 0..3600}` |
| `GET /api/v1/connectors/{id}/trigger` | Admin-only; trigger status (enabled, cooldown, last triggered, URL) — never a token |
| `DELETE /api/v1/connectors/{id}/trigger-token` | Admin-only; disables webhook triggering for the connector |
| `POST /api/v1/connectors/{id}/trigger` | Token-only (no user login); header `X-Connector-Trigger: <token>` enqueues a sync under the connector creator's role (201 created, 200 already_pending, 401 bad/missing token, 404 unknown connector, 429 inside cooldown, 400 disabled connector) |
| `POST /mcp` tools `list_connectors`, `connector_status`, `sync_connector` | Admin-only MCP equivalents of the connector routes; `sync_connector` returns a `job_id` that runs under the caller's role |

Connector kinds are now `directory`, `rss`, `rest`, `database`,
`mcp` (see `docs/INTEGRATIONS.md`). Connector configs may name a
target `kb_id` and `acl_roles`/`acl_users` for everything the
connector ingests, and may never contain a secret value (creation
rejects `token`/`api_key`/`password`/etc. anywhere in the config —
credentials live in environment variables named by `auth_env`,
`password_env` or `dsn_env`). List/detail responses add
`secret_env` + `secret_set` (flag only, never the value). Versioning
is source-scoped: a new version chains only onto a previous
document from the same source; byte-identical content is one row by
the `UNIQUE(tenant_id, title, content_hash)` schema rule, and a
sync never supersedes a row another connector still references
(it notes the divergence instead).
| `POST /api/v1/query` response additions | `cache: semantic_hit\|semantic_miss` when the semantic cache is on; `answer.faithfulness` (score, supported/total, unsupported sentences) on every answer; `retrieval.hyde`, `retrieval.hyde_text`, `retrieval.llm_rewritten`, `retrieval.diversify_mode` |

New config keys (all validated at load; all off by default except the
faithfulness report): `retrieval.hyde_enabled`, `retrieval.hyde_max_tokens`,
`retrieval.llm_rewrite_enabled`, `retrieval.diversify_mode` (`cap`/`mmr`),
`retrieval.mmr_lambda`, `retrieval.semantic_cache_enabled`,
`retrieval.semantic_cache_threshold`, `retrieval.semantic_cache_ttl_seconds`,
`advanced.contextual_llm_enabled`, `advanced.contextual_llm_max_chunks`,
`advanced.contextual_llm_max_tokens`, `advanced.late_blend_weight`,
`generation.faithfulness_threshold`, `ingestion.doc_versioning_enabled`,
`llm_pricing` (`{model: {input_per_1m, output_per_1m}}` USD per 1M tokens).
Full behaviour notes: `docs/V120.md`.

## Intentionally absent (documented, not defects)

- No DELETE for reviews (audit records), feedback, MCP clients, providers/models — admin-managed objects with no UI affordance; deleting a review would erase the approval trail.
- No single-item GET for kbs/assistants/agents/indexes/workflows — lists + KB export cover the UI's needs.
- `GET /api/v1/storage` walks the artifact tree on every call (a diagnostic stat, single-instance; capping it would report wrong totals).
- `GET /api/v1/documents/export` builds the full tenant CSV in memory (admin/owner-scoped, single-instance; streaming would need a response-path change).
- `GET /api/v1/jobs/{id}/result` loads a server-generated artifact (bounded by job output).

## Provider kinds & routing modes

Provider kinds: ollama, lm_studio, llama.cpp, vllm, sglang, localai,
tgi, mlx, tensorrt_llm, openai_compat, generic.
Routing modes: automatic, local-first, strict_local_only,
privacy_first, low-resource, low-latency, quality-first,
cost-controlled, multimodal, manual (via model field).
