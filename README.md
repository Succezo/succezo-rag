# Succezo Enterprise RAG OS v1.23 — Enterprise RAG + GraphRAG + Universal LLM Runtime OS (Master Spec V3)

Built by **Succezo** — *Unlock the future of success*. Brand identity is fixed to Succezo
(see `common/brand.py`, the single source of truth for name, version and palette); the UI
theme around it is fully customizable (dark / light / system, navy / peacock-green /
sunrise-orange accents, density, motion — see `docs/BRAND_THEME.md`).

Original application code (stdlib-only Python, no all-in-one RAG framework, no Google
Workspace/Drive/Search/Gemini/Vertex/Cloud dependencies). Compact deployment runs on
SQLite + local filesystem; PostgreSQL/pgvector, Qdrant, Neo4j, Redis and object storage
are documented scale-out options only, added when scale justifies them — never by default.

v1.18 adds a professional ETL transform stage between ingestion and the RAG pipeline
(see `docs/TRANSFORM.md`): staged cleaning (normalize, structure, boilerplate, filter,
dedup, redact) with per-stage before/after statistics, deterministic enrichment
(keywords, outline, reading stats), a transparent 0-100 quality score, versioned
transform profiles (balanced/strict/minimal + custom), per-document transform
history, and in-place retransform/rollback — with a before/after stats panel in the
Ingest UI and a profile manager in Admin.

v1.19 expands that stage to the full professional option set: typographic
normalisation (control chars, HTML entities/tags, smart quotes, bullets, line-break
hyphenation, repeated punctuation, URLs, case, accents), structural options (table
linearisation, heading-marker stripping, long-paragraph splitting at sentences,
trailing References-section removal, code/table dropping), admin custom boilerplate
regex patterns, per-kind PII handling (email/phone/ssn/card, redact or remove),
keyword/outline limits, and tunable quality-score weights — all settable from one
Admin form with sample-text preview and one-click tenant defaults.

v1.23 is the production-audit release: a full end-to-end audit of
the whole codebase (architecture, every route's authentication and
authorization, tenant isolation at every layer, database integrity,
error handling, XSS, SSRF, uploads, jobs, observability, deployment)
with fixes for what it found — a viewer-role hole that let a demoted
document owner edit or delete their old documents, a SQL-pagination
helper hardened with an allowlist so its interpolated table/order
can never become an injection, token refresh that now rejects API
keys with a clear error instead of "invalid token", and config
validation converted from asserts to ValueError so it fails fast
even under `python -O`. Plus the missing CI: a GitHub Actions
workflow running the suite and the production gate. Full scorecard
and findings: docs/PRODUCTION_AUDIT_V5.md.

v1.22 is the dynamic-scheduling release: connectors now run on a
schedule the admin picks in the GUI — manual, every-N-seconds, or a
cron expression in any timezone (with a next-runs preview before
committing) — and on triggers: a webhook token (hashed at rest,
shown once, cooldown-gated) that lets an external system enqueue a
sync, and run_after chains that sync dependents automatically after
a successful sync. One deduped enqueue path serves the button, the
MCP tool, the webhook, the chain, and the schedule, so a connector
can never run twice at once. A full inflow security audit ships
with it: docs/INFLOW_AUDIT.md (endpoint + validation matrices,
findings fixed, accepted limits). See docs/INTEGRATIONS.md.

v1.21 is the connected-inflow release: MCP resources as an ingestion source
and MCP tools for agents to drive syncs, declarative REST connectors with
presets for HubSpot, Salesforce, Zendesk, Jira, Slack, Notion and Confluence,
direct SQLite/PostgreSQL inflow, a no-code Admin Connectors card (credentials
named by environment variable, never typed or stored), source-scoped
versioning so sources never corrupt each other, and RBAC hardening
(disabled creators' jobs fail, connector ACLs on every retrieval path).
See docs/INTEGRATIONS.md.

v1.20 is the all-rounder release: retrieval quality (LLM HyDE and LLM query
rewriting with silent deterministic fallback, true MMR diversification, LLM
per-chunk contextual prefixes, and a deterministic sentence-level faithfulness
check on every answer), evaluation (RAGAS-style faithfulness, answer relevancy
and context recall on every eval run, eval drift across runs, and a tenant-scoped
semantic answer cache that only returns answers whose cited chunks are still
live), knowledge ops (same-title document versioning, directory/RSS connectors
with scheduled incremental sync, document-context late-chunk blending, and
per-tenant LLM cost attribution), and performance (gzip JSON responses, hot-path
SQLite indexes; threading and embedding batching were verified already present).
Every new behaviour is gated off by default except additive metadata. See
docs/V120.md.

## Phase 0 audit (actual, 2026-10-25)
The directories named in the spec (`api/ common/ deploy/ evals/ generation/ graph/
ingestion/ orchestration/ retrieval/ security/ session/`) did **not exist** in the
workspace — only prior BOS work did. So this repository was built from scratch in this
workspace, preserving BOS untouched. No existing RAG code was found to preserve, and no
broken integration was carried over. See `AUDIT.md`.

## Quick start (compact)
```bash
python3 -m api.server            # http://127.0.0.1:8890  (RAGOS_PORT, RAGOS_DATA env)
python3 -m unittest discover -s tests -v
python3 scripts/smoke_test.py 8899
```
Open `/` for the Beginner / Power user / Developer / Admin UI. Register, then log in
(the UI prompts on first visit); the token is stored in localStorage.

## Architecture (stable contracts)
| Layer | Module | Contract |
|---|---|---|
| API + ACL | `api/server.py`, `security/auth.py` | Bearer token, RBAC, tenant+doc ACL on every path |
| Ingestion | `ingestion/parsers.py`, `ingestion/pipeline.py` | TXT/MD/HTML/JSON/CSV/PDF/DOCX/XLSX, content-hash idempotency |
| Canonical store | `storage/store.py` | SQLite; one owner per data type; embeddings keyed (chunk,model,version) |
| Indexing | `indexing/chunking.py`, `indexing/embedding.py` | Structure-aware chunks; deterministic hash embedding by default, HTTP adapters for real models |
| Retrieval | `retrieval/engine.py`, `retrieval/bm25.py` | Exact, BM25, dense, hybrid, filters, rewrite, decomposition |
| Ranking | `ranking/fusion.py` | RRF baseline + weighted fusion + domain profiles + evidence rerank + dedup/diversify |
| Graph | `graph/extract.py`, `graph/query.py` | Ontology-constrained extraction, conservative dedup, provenance per fact, BFS, communities, consistency, cleanup |
| Providers | `providers/adapters.py` | Plugin interface: Ollama, LM Studio, llama.cpp, vLLM, SGLang, LocalAI, TGI, MLX, TensorRT-LLM (OpenAI-compat), generic |
| Registry | `model_registry/registry.py` | Discovery steps 1–10; unknown = null, never invented; no downloads/GPU loads/auto-starts |
| Routing | `orchestration/routing.py` | Roles × modes (local-first, strict local-only, privacy-first, low-latency, quality, cost, manual), bounded fallback, circuit breaker |
| Generation | `generation/grounded.py` | Citation-validated answers; deterministic grounded synthesis when no LLM; insufficient-evidence + review queue |
| Admin | `administration/config_api.py` | Versioned profiles, global<tenant<project, security floor always wins |
| Observability | `observability/metrics.py` | Real counters, Prometheus text, recall@K/MRR/nDCG on `evals/golden.json` |
| Workflows | `workflows/pipelines.py` | Named-stage pipelines only — no arbitrary code/SQL/shell from config |

## Definition of done — how each item is demonstrated
1. Discovery: `POST /api/v1/providers/discover` (smoke test shows unreachable Ollama honestly marked unhealthy, not invented).
2. Models/capabilities: `GET /api/v1/models` — unknown capabilities are null.
3. Routing: `POST /api/v1/routing/resolve` with mode/role/manual.
4. Manual override + local-only: routing modes `strict_local_only`/`privacy_first` filter remote out; manual is not overridden unless fallback enabled and the model is down.
5. Ingest without redundant indexing: re-ingest returns `{"reused": true, "chunks": 0}` (unit test + smoke).
6. Hybrid + graph answers: `POST /api/v1/query` returns retrieval + graph neighbours + citations.
7. Authorized citations: every citation maps to a real chunk the caller may see (tests assert this).
8. Security on change: tenant filter + doc ACL on every retrieval/graph/source path; deletion cascades (tests).
9. Stale artifacts removed: `DELETE /api/v1/documents/{id}` cascades chunks/embeddings/fact-provenance/summaries/artifacts.
10. Real storage/health/quality: `GET /api/v1/storage`, `/health`, `/metrics`, `POST /api/v1/evals/run`.
11. Reproducible config: `config/compact.json`, `deploy/Dockerfile` (non-root) + `docker-compose.yml` (compact by default).
12. Extension interfaces: `providers/adapters.py` Adapter plugin, `workflows` stage registry, graph ontology in config.

## Honest limits (do not over-claim)
- Default embedding is a deterministic hash embedding: reproducible and offline, but it is
  **not** a neural semantic model. Swap in Ollama/OpenAI-compatible embeddings via config
  for production semantic quality, and re-embed (versioned) when you do — spaces are never mixed.
- Default graph extraction is rule-based and conservative; it will miss relations a fine-tuned
  extractor would find, but it will not hallucinate facts without a source chunk.
- PDF extraction is text-layer only; scanned PDFs need tesseract or a vision provider
  via the multimodal adapter (see `docs/PROVIDERS.md`).
- Scale-out backends (Postgres/pgvector, Qdrant, Neo4j, Redis, queue, object store) are
  implemented adapters with purpose/cost/backup/migration notes in `docs/DEPLOYMENT.md`
  and `docs/PROVIDERS.md`, but not deployed by default — that is intentional, per the
  spec's low-storage constraint.

## Production audit v2 — complete audit (2026-10-25)
Second full audit pass: see `docs/AUDIT_V2.md`. Fixed a tenant path-traversal,
a security-floor bypass, config scope confinement, concurrent-registration
500s, list-only jobs (now real async jobs), missing update endpoints, foreign
KB links, unvalidated ACLs, title-only search, and added CSV export, password
change/reset, token refresh, register rate limiting and localhost-by-default
binding. Verdict: CONDITIONALLY READY for compact single-instance self-hosting
behind TLS.

## Gap audit — entire flow (2026-10-25)
Every route and every UI tab re-checked live: see `docs/GAP_AUDIT.md`. Fixed
12 gaps (500s on bad input, dead-end sessions, missing jobs list and document
view, unbounded lists, a cross-tenant KB linkage, URL format guessing, and UI
dead ends including prompt-based login). Sessions now have a full create →
message → read → delete flow with their own tab.

## Succezo UI (2026-10-25)
The app is **built by Succezo** and branded as Succezo throughout: the supplied
logo is served at `/assets/succezo-logo.png` (in `static/succezo-logo.png`), the
header carries "Succezo — Enterprise RAG OS — Unlock the future of success",
and the footer states the builder. Brand identity is **hardcoded**: there are no
branding controls anywhere in the UI or config — the Admin tab customizes
retrieval, generation, chunking, routing, agents and workflows, never the brand.
The UI itself (`api/ui.html`, loaded by `api/server.py`) is fully interactive:
Dashboard with live stats, Ask with evidence cards/score bars/copy-answer/
question history, Ingest (text, file, URL, ZIP, structured rows, cleaning
preview), Library with search/filter/delete and chunk links, Knowledge Bases /
assistants / indexes, Agents / curated answers / reviews / annotations, Graph,
Admin & Customization (one-tap presets + grouped controls + full JSON config),
and MCP — every button calls a real API and shows loading, success or error states.

## Production audit (2026-10-25)
Full production-grade audit, fix and validation: see `docs/AUDIT_PRODUCTION.md`
(11 defects fixed, 41/41 tests, quality gate `scripts/check.sh`).
Verdict: **conditionally ready** for compact single-instance self-hosting behind TLS;
remaining gaps (no MFA/password reset, in-memory tokens) are stated there, not hidden.

## Advanced v3 layer (industry advancements)
Agentic / corrective (CRAG) / adaptive / multi-query / parent-document retrieval,
contextual embeddings, semantic chunking, chunk logical links, any-format ingestion
(30 formats + ZIP + URL + structured rows), no-loss cleaning with lineage, multimodal
placeholders with provider hooks, human + AI-agent retrieval (agents, curated answers,
annotations, approval gates), and LLM via API (Anthropic + OpenAI-compatible, manual
model registration). See `docs/ADVANCED.md` for the research sources and data-type guide.

## Unified one-stop layer (v2.1)
RAGFlow-style knowledge bases + assistants, LlamaIndex-style indexes (vector/keyword/
list/tree/knowledge_graph) + query engines (retriever/subquestion/router/summary) +
synthesizers, and MCP both ways: this server is an MCP server (`POST /mcp`, stdio via
`scripts/mcp_server.py`) and an MCP client (`POST /api/v1/mcp/clients`). All implemented
in our own code — feature parity, not a vendored framework. See `docs/UNIFIED.md`.

## Deployment, security, backup
See `docs/API.md`, `docs/DEPLOYMENT.md`, `docs/SECURITY.md`, `docs/CUSTOMIZATION.md`, `docs/UNIFIED.md`. Secrets: passwords are PBKDF2,
tokens are sha256-stored and in-memory only; never put credentials in config files.
Backup = copy `data/ragos.db` + `data/artifacts/`; restore = copy back and restart.
Index/graph recovery = re-run ingestion (idempotent) or `POST /api/v1/graph/cleanup`.
