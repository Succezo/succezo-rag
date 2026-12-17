# Customization — every vertical, no source edit required
Precedence: global < tenant < project < preset < per-request override < security floor.
Per-request: send any of these in a query/ingest body, or a full `config` object with
only known keys (unknown keys are dropped, invalid values are rejected with 400/500).
Persisted: `POST /api/v1/admin/config {scope, scope_id, config}` or
`POST /api/v1/admin/apply-preset {preset, scope, scope_id}`. List presets:
`GET /api/v1/admin/presets` — beginner, power, developer, admin, precision, recall,
speed, privacy, quality, low_resource.

## Retrieval — `retrieval` + `profiles`
strategy (hybrid|lexical|dense|exact|graph), top_k, candidate_multiplier, fusion_method
(rrf|weighted|rrf_weighted), rrf_k, lexical/dense weights, bm25_k1, bm25_b, rerank on/off
+ rerank_base/coverage/freshness weights, freshness_half_life_days, dedup, diversify,
max_per_doc, min_score, graph_enabled, graph_max_hops, query_rewrite, synonyms dict,
decompose, feedback_boost, temporal_ranking, version_aware, exact_first, filters
(doc_id, section, format, date_from, date_to). Domain profiles: general, financial,
technical, business, legal, medical, code, recall, precision — pick via `profile` per query.

## Chunking / Ingestion — `chunking`, `ingestion`
strategy (paragraph|heading|sentence|fixed), max_chars, overlap_chars, min_chars,
preserve_headings, page_size_chars, split_tables; enabled_formats, ocr_enabled,
ocr_language, retry_attempts, backoff_seconds, concurrency, preserve_original,
extract_metadata, dedup_enabled, versioning, max_batch_chars. Per-document chunking
overrides are accepted on ingest (`chunking: {...}`).

## Embedding — `embedding`
provider, model, version, dim (128–1536), precision (fp32|fp16, true float16 quantisation),
batch_size, normalize, ollama_base_url, openai_base_url, truncate_dim. Changing model or
version creates a new embedding space — old chunks are not silently mixed.

## Graph — `graph`
ontology (entity types), relation_types, custom_patterns [{type, regex}],
alias_map, max_hops, max_neighbors, min_confidence, cooccurrence_confidence,
community_algorithm (components|label_propagation), community_min_size,
summary_enabled, summary_max_chars, temporal_enabled, stale_days.
`GET /graph/communities` reports the active algorithm; `POST /graph/cleanup` removes orphans.

## Generation — `generation`, `styles`
style (concise|detailed|bulleted|executive|technical|json), max_tokens, temperature,
top_p, max_citations, citation_format (bracket|footnote|inline), require_citations,
groundedness_threshold, answer_language, structured_json, include_derived,
include_uncertainty, insufficient_evidence_text. Style prompts are also sent to LLMs.

## Routing / Providers — `routing`, `providers`
mode (automatic|local-first|strict_local_only|privacy_first|low-resource|low-latency|
quality-first|cost-controlled|multimodal|manual), role_models {role: model},
role_modes {role: mode}, per_role_timeout, fallback_enabled, max_fallbacks,
circuit_breaker_failures/seconds, timeout_seconds, concurrency, cost_cap_per_query;
allowlist, denylist, default_timeout_seconds, retries, health_check_interval_seconds,
discovery_schedule. Per-query: `mode`, `model` (manual override).

## Security / Storage / Limits — `security`, `storage`, `limits`
allow_remote, local_only_default, max_upload_bytes, require_auth, audit_enabled,
audit_retention_days, password_min_length, token_ttl_seconds, ssrf_allowlist,
injection_strictness (off|balanced|strict), rate_per_role, session_expiry_seconds,
require_acl; total/per-tenant budget, cache_ttl_seconds, cache_max_items,
retain_originals, retention_days_originals/summaries, embedding_precision,
index_concurrency, temp_limit_bytes, cleanup_policy, compression; rate_per_minute,
concurrency, timeout_seconds, max_query_chars, max_results, max_ingest_batch.
Security floor: a tenant/project can never widen allow_remote, raise upload limits,
or disable audit below the global setting.

## Sessions / Review / Workflows / Observability / UI
sessions: memory_enabled_default, memory_retention_days, history_max_messages,
review_threshold, review_required_for, approval_stages. workflows: default_pipeline,
approval_required, max_steps, custom_pipelines — plus `POST /api/v1/workflows`
(named, validated stages only, no arbitrary code). Feedback: `POST /api/v1/feedback
{chunk_id, relevant, comment}` — net score boosts future retrieval by feedback_boost.
observability: metrics_enabled, trace_enabled, log_level, eval_thresholds
(recall_at_5_min, mrr_min, ndcg_at_5_min, citation_correctness_min), alert_latency_ms,
alert_error_rate. ui: theme (auto|light|dark), default_tab, show_scores, show_trace,
density, language — all exposed in the web UI's Beginner/Power/Developer/Admin tabs.

## What is deliberately NOT customizable by config
Arbitrary code, SQL, shell commands, model tool calls, and new provider logic — those
require the plugin interface (`providers/adapters.py`), by design.
