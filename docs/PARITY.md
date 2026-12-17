# Unified parity — what was built from the 2026-10-28 research blueprint

Built in own stdlib-only code; no RAGFlow, LlamaIndex, LangChain or Haystack
code was vendored or copied. The research page (rag-systems-feature-parity)
is the checklist; this file records what the system now does, per item.

## Tier 1 — implemented (this pass)
- Chunk methods (`indexing/chunking.py`, selectable per document via
  `chunk_method` on ingest, per KB via KB config `chunking.strategy`,
  or globally via config `chunking.strategy`):
  paragraph, heading, sentence, fixed (existing) + recursive (separator
  hierarchy paragraph -> line -> word), markdown (header path, markup
  stripped), html (tags stripped, headers kept as section), table (one
  header-labelled row per chunk), qa (Q&A pairs kept together),
  one (whole document = one chunk), manual (split on `delimiter`).
  The chosen method is stored in the document metadata.
  Caution: table/manual/qa units are deliberate chunks, so they are not
  dropped by `min_chars`; paragraph-family chunking still applies it.
- Index types behave differently (`llamaindex/indexes.py` `query_index`):
  vector = hybrid score order; keyword = BM25 only; list = documents in
  order + sequential summary; tree = per-document summaries + root
  summary; knowledge_graph = graph traversal only, no chunk scores.
  Previously list/tree/kg all just ran the hybrid engine.
- Synthesis modes: simple, refine, compact, tree_summarize (existing) +
  accumulate (one short answer per passage, then combined), selectable
  per query via `synthesis`. Query engines: retriever, subquestion,
  router, summary (existing) + multi_step (sequential decomposition,
  each step's synthesis feeds the next retrieval) and fusion
  (multi-query variants + RRF fusion).
- Retrieval testing: `POST /api/v1/retrieval/test` returns chunks,
  scores and the exact config used (strategy, fusion, top_k, min_score,
  rerank) with no answer generated. UI has a "Test retrieval only" button.
- Hybrid knob: per-request `w_vec` (0–1, validated; out of range = 400)
  sets dense weight, lexical = 1 − w_vec, fusion forced to weighted,
  applied to the profile used for that request. `min_score` was already
  a per-request override. UI exposes w_vec, min_score and synthesis.
- Evaluators (`observability/metrics.py`, `POST /api/v1/evals/run`):
  recall@5, MRR, nDCG@5 (existing) + hit_rate@5, MAP, context_precision
  (relevant among retrieved / retrieved) and retrieval exact_match.
  exact_match is null, not 0, when a golden question has no `expected`
  field — the shipped golden set has none, so its aggregate is null.
  faithfulness_proxy (fraction of answer sentences carrying a citation,
  trailing citations attached to their sentence) is a statistical proxy
  only, never a model-based faithfulness claim; it is not in the golden
  aggregate because the golden run retrieves, it does not generate.
- KB embedding invariant (RAGFlow one-model-per-KB rule): a KB whose
  config names an `embedding.model` different from the server's model
  rejects ingest with 400, so retrieval never mixes embedding spaces.
  KB import re-derives embeddings and ignores a foreign model (it is a
  fresh index, not a continuation of the old space).
- Chat memory buffer: session messages are pruned to
  `sessions.history_max_messages` (default 50) on each new message, so a
  long session cannot grow unbounded.
- Document detail now returns stored metadata (including chunk_method).

## Already present before this pass (not re-claimed here)
Hybrid BM25+dense with RRF/weighted fusion, metadata filters
(doc/section/format/date range, plus kb_id), citations, prompt templates
via styles, stuff-style deterministic generation, pipeline DAG stages,
JSON/YAML-style config with per-KB and per-request overrides, statistical
evals, graph extraction/traversal, agents, MCP out/in, workflow APIs.

## Deliberately NOT built (ML / scale-out, pluggable only)
> Correction 2026-10-28: this section describes the state at Tier 1 time and is
> superseded — neural embeddings, cross-encoder reranking, OCR, Leiden, and the
> Qdrant/pgvector/Neo4j/Redis adapters were all implemented later (Tier 3,
> "Blueprint completion", and "Provider completion" sections below). What
> remains deliberately unbuilt is listed at the end of those sections.
Neural embeddings, cross-encoder rerankers, OCR/layout/table ML
(DeepDoc-style), Leiden community detection (components and
label-propagation are implemented instead), a vector database at scale
(Qdrant/pgvector/Neo4j/Redis are documented scale-out options only),
and any claim that the deterministic hash embedding is a neural model.
These stay as provider/plugin boundaries; nothing here simulates them.

## Broken-pieces fixes (2026-10-28 audit)
- Workflow runner: `POST /api/v1/workflows/{id}/run` executes the stored
  stage list (rewrite, retrieve, graph, rerank, generate, review) and
  returns the stage trace, results, graph hits and answer; runs are
  recorded in `workflow_runs` and listed at `GET /workflows/{id}/runs`.
  A review stage stops the pipeline and records a pending review; a
  workflow with approval_required executes but is marked
  pending_approval with a pending review (same pattern as agent approval).
- Agent tools execute: graph_neighbors returns real graph_search hits
  (neighbours + fact paths with sources), subquestion and summary run
  their query engines, rag_search returns real retrieval. MCP runs only
  when the agent config names mcp_client_id + mcp_tool, and its output
  is labelled mcp:<client>:<tool> as untrusted; without config it is an
  honest skip, and a failing server is recorded as an error.
- Deletes: KBs (documents unlinked, KB indexes removed, assistant
  references cleaned), assistants, indexes and agents are all deletable,
  tenant-scoped, second delete 404, cross-tenant run/delete 404.
- KB export/import fidelity: export now carries acl_roles, acl_users
  and chunk_method per document; import restores them, and strips a
  foreign embedding.model from the imported KB config (embeddings are
  re-derived with this server's model).
- Admin customization chunk select now offers all 11 methods, matching
  the Ingest tab; the Admin tab also has a Run workflow control.

## Tier 2 (2026-10-28)
- GraphRAG: community reports stored in summaries (scope='community'),
  generated at POST /api/v1/graph/reports/generate and listed at
  GET /api/v1/graph/reports; global query (map over top reports by token
  overlap, grounded in report source chunks) at POST /api/v1/graph/global
  and engine=global; DRIFT (community primer + local refinement) at
  POST /api/v1/graph/drift and engine=drift. Reports are deterministic
  (entities + facts + first sentences), not LLM-written; regenerate after
  ingest for fresh reports.
- LightRAG dual-level: POST /api/v1/retrieval/dual and engines
  naive/local/global/hybrid/mix. Low keywords = entities named in the
  question; high keywords = theme terms per community report. Each mode
  returns its keywords and sources.
- RAPTOR: POST /api/v1/documents/{id}/raptor builds similarity-clustered
  summaries (labelled similarity_clustered_not_gmm, NOT the original GMM
  clustering) stored in summaries; GET lists them; engine=raptor expands
  matching summaries back into child chunks.
- Postprocessors: postprocessor=mmr (stored-embedding diversity,
  mmr_lambda), lost_in_the_middle and long_context_reorder (strongest
  evidence at start and end, weakest in the middle).
- Self-query: POST /api/v1/retrieval/self-query derives date/section/
  format filters from the question (returned explicitly); query
  self_query=true applies them.
- LLM-judge evals: POST /api/v1/evals/judge scores faithfulness/
  relevancy/correctness via a routed model only; with no model it
  returns not_configured with null scores, and unparseable replies are
  reported, never coerced.
- Memory summarisation: session messages over history_max_messages are
  condensed into a stored session summary before removal (GET
  /api/v1/sessions/{id}/summary), not silently deleted.
- Streaming: POST /api/v1/query/stream sends retrieval, answer and done
  as SSE data events.
- Async ingest: jobs kinds ingest, graph_reports and raptor join
  kb_export/evals/graph_cleanup in the existing job worker.
- Per-KB indexing mode: KB config indexing_mode economy (lexical only,
  no rerank/graph) or high_quality (hybrid + rerank + graph), applied
  on KB-scoped queries.
- Backup/restore: admin-only POST /api/v1/admin/backup (tenant JSON
  dump, embeddings base64) and /restore (INSERT OR IGNORE, tenant must
  match, wrong tenant 403; users/audit/metrics/jobs/config not backed up).
- Canvas: new UI tab builds a pipeline visually (click stages in order,
  diagram rendered, save as workflow, run it); Graph tab adds SVG
  visualisation (GET /api/v1/graph/visualisation) and report generation.
- Bug caught live: GET /api/v1/documents/{id}/raptor was swallowed by
  the single-document GET route; the document route now hands raptor
  paths to the RAPTOR handler.
- Still NOT built (Tier 3 / plug-ins): neural embeddings, cross-encoder
  rerankers, OCR/layout ML, vector DB at scale, MFA/SSO, built-in HTTPS.

## Tier 3 (2026-10-28) — plug-ins implemented as real external calls, gated honestly
- Neural embeddings: embedding.provider ollama/openai_compat with
  ollama_base_url/openai_base_url now actually selects the HTTP embedder
  (previously get_embedder always returned the hash embedder); POST
  /api/v1/embedding/probe reports provider + dimension or fails visibly.
  No provider in this VM, so live runs still use the deterministic
  embedder and say so — neural quality needs a real model endpoint.
- Cross-encoder reranking: ranking/cross.py calls a configured rerank
  service (Cohere/TEI/OpenAI-style response shapes), key from
  RAGOS_RERANKER_API_KEY at call time, never stored. advanced.reranker_type
  cross_encoder applies it after deterministic rerank; the retrieval
  result records reranker: cross_encoder / cross_encoder_not_configured /
  cross_encoder_failed_fallback — un-reranked results are never presented
  as cross-encoder results.
- OCR/layout: ingestion/multimodal.py implements OCR via the local
  tesseract binary (when installed and ocr_enabled), vision via an
  OpenAI-compatible vision endpoint, and transcription via an
  OpenAI-compatible audio endpoint (key from RAGOS_MULTIMODAL_API_KEY).
  The long-missing module the parsers docstring referenced now exists.
  Without a provider, media ingests keep the honest placeholder and the
  document metadata records multimodal.status (no_provider_configured /
  tesseract_not_installed), never invented text.
- Vector DB at scale: storage/vector.py Qdrant adapter (HTTP): ingest
  mirrors vectors to Qdrant inside the same transaction, so a failed
  vector write rolls the ingest back; dense search reads from Qdrant
  with a tenant_id payload filter; POST /api/v1/vector/health and
  /api/v1/vector/sync (re-upsert a tenant's chunks). Key from
  RAGOS_QDRANT_API_KEY. Verified against a Qdrant-shaped fake server
  (mirror 1 point, search returns the chunk, tenant-b gets 0); a real
  Qdrant server was not available in this VM. pgvector remains
  documented-only (needs a psycopg driver, deliberately not bundled).
  [Superseded 2026-10-28 by "Provider completion": pgvector is implemented
  and was live-verified against real PostgreSQL 16 + pgvector 0.6.0.]
- MFA: TOTP (RFC 6238, stdlib, ±1 window) — POST /auth/totp/setup
  (secret returned once + otpauth URL), /enable, /disable (code-checked),
  GET /totp/status; sign-in with TOTP enabled returns need_2fa + a
  5-minute pending token, completed at POST /auth/2fa/verify. Admin UI
  card added. Secrets live in user_security, never in users or logs.
- Password reset: POST /auth/forgot-password always returns a generic
  ok (no account enumeration, no token disclosed); the token is stored
  sha256-hashed, 1-hour, single-use, and emailed only when smtp is
  configured (password from RAGOS_SMTP_PASSWORD); POST
  /auth/reset-password/self consumes it and revokes all sessions.
- SSO/OIDC: discovery, authorization-code flow, RS256 id_token
  verification against JWKS with pure-Python RSA; client secret from
  RAGOS_OIDC_CLIENT_SECRET only, never stored; roles are never taken
  from the id_token (SSO users arrive as contributors). Verified with a
  pure-Python 512-bit RSA key (signature verifies, tampered fails).
  A real IdP was not available in this VM; unconfigured OIDC returns
  400, not a redirect to nowhere.
- Built-in HTTPS: python3 -m api.server --https (or --certfile/--keyfile)
  wraps the server in TLS 1.2+ with a self-signed cert auto-generated
  via OpenSSL into ./certs/ (replace for production), HSTS on, plain
  HTTP to the HTTPS port fails as expected. Live-verified on port 8893.
- Bug caught live: the new TOTP/vector POST branches were first written
  into do_GET instead of do_POST (the same route-placement pattern as
  Tier 1/2) and returned 404 on POST; the block was moved to do_POST
  and a GET-only totp/status branch kept in do_GET.
- Still genuinely external (not code): a neural embedding model, a
  rerank service, tesseract or a vision/transcription provider, a real
  Qdrant server, an SMTP server, and an OIDC IdP. Everything above is
  the wiring and the honest gating for those services.

## Blueprint completion (2026-10-28) — every remaining "not implemented" item closed
- Persistent sessions: auth tokens moved from in-memory dict to an
  auth_tokens DB table (hash, user, role, tenant, expiry); a restart no
  longer logs everyone out, a deleted user keeps no session, and the
  old token-expiry test was updated to the DB form. Only the 5-minute
  2FA pending token stays in memory (it is not a session).
- Persistent job queue: jobs/worker.py — jobs are DB rows, claiming is
  atomic (UPDATE WHERE status='pending', rowcount checked) so two
  workers never double-run a job; server startup re-queues 'running'
  jobs left by a crash; an in-process poller plus scripts/job_worker.py
  (out of process) run pending jobs. Jobs now store their creator
  (jobs.user_id migration) instead of running as a generic system user.
- Leiden: graph/query.py _leiden_groups — real local-moving modularity
  optimisation + a refinement phase that splits weakly-connected
  subcommunities, deterministic fixed order, bounded to 20 rounds.
  Selectable via graph.community_algorithm=leiden (validation updated;
  a missing validation entry initially crashed startup with the new
  algorithm and was fixed). Reports use Leiden groups too.
- GMM RAPTOR: indexing/raptor.py _gmm_clusters — real EM Gaussian
  mixture (diagonal covariance, deterministic k-means++-style seeding,
  k=sqrt(n) capped at 8); advanced.raptor_method=gmm selects it and
  stored summaries are labelled method=gmm, similarity remains default.
- LLM-written community reports: generate_community_reports accepts a
  summarise_fn hook; POST /graph/reports/generate {use_llm: true}
  routes a model and summarises each community from its facts/evidence
  only; with no routed model (or on LLM failure) the report stays
  deterministic and llm_written=false — never a fake LLM summary.
- Neo4j: graph/neo4j.py — HTTP transactional endpoint, basic auth from
  RAGOS_NEO4J_USER/PASSWORD, MERGE-based idempotent sync, Cypher
  neighbours; POST /graph/neo4j/sync and /neighbours, not_configured
  without a URL. SQLite remains the source of truth; Neo4j is a mirror.
- Redis cache: storage/cache.py — raw RESP client (no library), cache
  key binds tenant+user+role+query+filters+config hash so ACLs can
  never leak across users, SCAN+DEL tenant flush on ingest/delete,
  TTL-bounded, unreachable Redis falls back to uncached with
  cache=redis_unavailable. Bug caught by a test hang: _read spun
  forever on empty recv from a closed socket — now raises, and
  scan_delete uses one connection per command.
- S3 object storage: storage/object.py — SigV4 signing in stdlib,
  credentials from RAGOS_S3_ACCESS_KEY/SECRET_KEY only; ingest mirrors
  original.bin to S3 (failure aborts ingest visibly, before any DB
  row) and keeps a local pointer file; delete removes the S3 object;
  POST /storage/object/health reports the endpoint.
- What is still external (not code, by nature): a neural model
  endpoint, a rerank service, tesseract/vision provider, a real Qdrant
  / Neo4j / Redis / S3 server, an SMTP server, a real IdP. Every one
  of those now has a working adapter plus an honest not_configured /
  unreachable state; none is simulated.

## Provider completion (2026-10-28) — "implement and configure all of them"
- pgvector implemented (storage/vector.py PgVectorClient, optional psycopg
  only): CREATE EXTENSION vector, ragos_chunks table, cosine search
  (embedding <=> query, 1-distance as score), tenant-filtered on every
  query, ON CONFLICT upsert, delete_doc. Selectable as
  storage.vector_store=pgvector with DSN from RAGOS_PG_DSN (preferred)
  or storage.pg_dsn. Live-verified against a real PostgreSQL 16 +
  pgvector 0.6.0 cluster (ingest mirrored 1 row, query 1 result,
  tenant-b 0, health reports extension true) — this was a real server,
  not a stub (the stub test also exists for CI without Postgres).
- All providers configurable from the Admin UI (Providers & scale-out,
  global, admin-only): embedding provider/base URL/model, vector store
  + Qdrant/pgvector settings, cross-encoder, Neo4j, Redis cache toggle,
  S3 toggle/endpoint/bucket, SMTP, OIDC, vision/OCR toggles — plus
  Vector sync from the same screen. POST /admin/config now validates
  the merged config BEFORE writing (a bad vector_store/embedding value
  returns 400 and leaves the previous config untouched; earlier it
  silently saved and the health endpoint masked it as "sqlite" — both
  fixed, and vector health/sync now report the real backend name).
- Provider status: GET /api/v1/admin/provider-status (admin-only, 403
  for others) reports each provider's configured/reachable state and
  whether its secret env var is set — never the secret itself.
- Embedding API key: openai_compat embeddings now send Authorization
  from RAGOS_EMBEDDING_API_KEY (previously no key could be sent, so
  hosted OpenAI-compatible endpoints could not be used at all).
- Vector/object endpoints now use the effective (global DB + file)
  config, so Admin-saved provider settings actually take effect there
  instead of only the file config.
- Docs: docs/PROVIDERS.md (every provider, config + env secret + check),
  config/providers.example.json, deploy/docker-compose.yml now lists
  qdrant/neo4j/redis/minio/postgres+pgvector services, and the stale
  "no Postgres backend" wording in DEPLOYMENT.md/compose is corrected.
- Still external by nature: the services themselves (Ollama model,
  Qdrant/Neo4j/Redis/MinIO/Postgres servers, SMTP server, IdP,
  tesseract, rerank service) must be supplied and their URLs entered;
  the app cannot conjure a running server. Everything else — adapters,
  configuration, status checks, and honest not_configured/unreachable
  states — is now in the app.

## Post-completion audit (2026-10-28, evening) — blueprint + configuration re-check
- 83/83 unit tests, check.sh ALL GATES PASSED.
- 38/38 fresh-DB live checks: health, auth negatives, ingest + idempotent
  re-ingest, cited query, retrieval test, dual retrieval, self-query,
  graph neighbours (GET /graph/neighbors), community reports with both
  components and Leiden algorithms, KB create/link-by-ingest/doc_count,
  assistant, index, workflow run, agent, transform preview, embedding
  probe, vector health (sqlite default), object health (local),
  provider-status (admin 200, non-admin 403), cross-tenant 0 with a
  real second tenant, session, evals, LLM-judge honestly
  not_configured, MCP tools, SSE stream, job create/list, KB export,
  admin backup, token surviving restart, document + KB deletes, HTTPS.
- Configuration check: config/compact.json validates; the shipped
  providers.example.json is now a complete standalone-valid config
  (earlier it was sections-only and a shallow merge dropped embedding.dim
  — fixed by generating it from the validated defaults).
- Stale-claim corrections made during this audit (history preserved,
  not rewritten): README honest limits now say the OCR adapter exists
  and scale-out backends are implemented adapters, not just documented
  options; PARITY's Tier-1 "Deliberately NOT built" section and the
  Tier-3 pgvector paragraph carry dated superseded notes; the 2026-10-25
  production audit carries a note that its not-implemented list
  (password reset, MFA, in-memory tokens) is superseded.
- Audit-script mistakes found and fixed (not app bugs): graph route is
  GET /graph/neighbors (US spelling, encoded entity), KB create returns
  kb_id, workflow create returns workflow_id, KB linkage is by kb_id at
  ingest, judge requires question+answer, and a user without an explicit
  tenant_id joins the default tenant.
- Verdict: blueprint completely implemented and properly configured for
  the default (SQLite/local) deployment; every scale-out provider has a
  working adapter, a configuration path, and an honest status check.
  The only remaining externals are the services themselves.
