# Enterprise gap analysis — what top-tier offerings have, and what this system now has

Grounding: the categories below are the ones top-tier enterprise RAG
offerings compete on — Dify (workflows, logs, analytics, published
APIs), RAGFlow (retrieval depth, evaluation, citations), Onyx
(50+ connectors and sync), and Cohere-style enterprise tiers (API key
management with expiry, SSO/SAML, RBAC, audit trails, usage
dashboards, webhooks). This document maps each category to this
system honestly: what already existed, what v1.15 added, and what is
still deliberately not built.

## Already existed before v1.15 (verified, not re-claimed)

| Category | State |
|---|---|
| Role-based access control (data + retrieval, time windows) | Yes — v1.13 access policies, enforced on every retrieval path |
| SSO (OIDC) + TOTP MFA, password rules, lockout | Yes |
| Audit trail (hash-chained ledger in BOS lineage; audit log here) | Yes — audit table + Audit log UI |
| Human approval gates for agents/workflows | Yes |
| Hybrid retrieval, GraphRAG, reranking, tuning loop | Yes |
| Multi-backend vectors (SQLite / pgvector / Qdrant), backups | Yes |
| MCP in/out, assistants, workflows, Canvas builder | Yes |
| Guided Simple→Advanced UI, brand + themes | Yes — v1.13/v1.14 |

## Added in v1.15 (the gap that was actually open)

| Gap (what was missing) | What was built | Where it lives |
|---|---|---|
| **API keys** — every enterprise tier has scoped, expiring, revocable programmatic keys; this system had only session tokens and one env key | Per-user keys: `sk-ragos-…`, SHA-256 at rest, scopes ⊆ owner's permissions (`*` admin-only), optional expiry, shown once, list masked, revoke own-or-admin. Keys authenticate through the same `authenticate()` path with their scopes, so a key can never exceed its owner. Disabled owners' keys stop working. | `administration/enterprise.py`, `security/auth.py` (scoped `AuthContext`), Admin → API keys card |
| **User management** — no way to list users, change roles or disable accounts from the product | Admin list (no credential material), create with role, role change, disable/enable. Guards: never change yourself, never leave the tenant without an active admin. Disabling revokes sessions + keys immediately, and disabled accounts cannot sign in (both the session and TOTP paths). | `administration/enterprise.py`, Admin → Users card |
| **Observability** — Dify-style per-conversation logs and analytics dashboards; this system had retrieval-efficiency events but no query log | Every `/query` request logged (question, engine, evidence/citation counts, coverage, latency, ok/error) via the `_send` choke point, so all engines are covered without touching engine branches. Admin query-log list + analytics: volume, avg latency, zero-result rate, error rate, per-engine/per-user counts, top questions, avg citation coverage. Dashboard shows a 30-day strip for admins. | `administration/enterprise.py`, `api/server.py` (`_log_query`), Admin → Observability card |
| **Evaluation as a managed quality gate** — the shipped golden set was a static 3-question file with no dataset management or stored runs | Named datasets (questions + `must_contain` + optional `expected`), validated at creation, runnable by any user with query permission under their own access policies, using the existing `observability.run_evals` (recall@5, MRR, nDCG, hit rate, MAP, context precision, exact match). Runs are stored and listable; a run fires `eval_completed`. | `administration/enterprise.py`, Admin → Quality gates card |
| **Webhooks** — the standard enterprise integration surface; this system had none | Tenant subscriptions (URL + event set + secret) for `document_ingested`, `job_completed`, `eval_completed`, `tuning_applied`. HMAC-SHA256 signed delivery (`X-Succezo-Signature`) in background threads; attempts recorded; a failed delivery never fails the triggering event. http allowed only for loopback; https otherwise. | `administration/enterprise.py`, dispatch from `ingestion/pipeline.py`, `jobs/worker.py`, eval/tuning routes; Admin → Webhooks card |
| **PII handling** — enterprise deployments need a redaction story for sensitive documents | Opt-in `ingestion.redact_pii` (tenant/global config + preview flag): emails, phone-like, SSN-shaped and card-shaped sequences become labelled placeholders (`[REDACTED:EMAIL]` …) with counts in the cleaning report. Original artifacts are always retained untouched; redaction affects only the retrieval copy. Conservative patterns, documented limits. | `ingestion/cleaning.py`, `ingestion/pipeline.py`, Admin → customization checkbox |
| **Grounding signal per answer** — vendors report citation coverage; answers here showed citations but no summary measure | Measured citation coverage (citations / evidence) shown on every Ask answer ("Grounding: X of Y evidence chunks cited"), recorded per query, averaged in analytics. It is a ratio, never presented as a "confidence score". | Ask UI, query log, analytics |

## Customization accumulated with the system

Every v1.15 feature rides the existing customization flows rather
than adding a parallel admin surface: API keys and users live in the
Admin tab next to access policies; eval datasets reuse the existing
evaluator; webhooks reuse the audit + background-job patterns; PII
redaction is one checkbox in the existing customization save (tenant
config, `ingestion.redact_pii`) plus the existing transform preview;
the grounding line extends the existing Ask result. No retrieval,
security or tenant behaviour changed: keys narrow permissions, never
widen them; policies still apply on top of everything; demo data,
guided mode and themes are untouched.

## Deliberately NOT built (honest next steps, not hidden gaps)

| Item | Why not, and what would be needed |
|---|---|
| SCIM provisioning | Needs an IdP that speaks SCIM; OIDC login already exists. Would be a new provisioning endpoint + IdP configuration, not a code-only feature. |
| SAML | Same reason: OIDC covers SSO today; SAML is a second protocol, not a gap in capability. |
| Customer-managed encryption keys | Needs a KMS integration and a storage re-encryption path; SQLite/pgvector content is not envelope-encrypted today. |
| Scheduled connector sync (SharePoint/Confluence/Slack-style) | Needs vendor connectors + a scheduler. URL/ZIP/structured ingest, MCP-in and one-shot jobs exist; recurring sync is the next data-plane feature. |
| Document versioning (same-title versions) | Deferred since audit 3: needs a version model on top of the hash-dedup store, not a flag. |
| Multi-region / HA deployment | Operational topology (load balancer, shared vector store, Postgres), not application code; pgvector/Qdrant adapters already allow shared backends. |
| Compliance certifications (SOC 2, ISO) | Process audits of a deployment, not shippable code. The audit trail, access control, MFA, SSO and redaction features above are the technical prerequisites. |

## Secrets note (second deliberate exception)

Provider API keys remain environment-only. Database passwords were
the first deliberate stored-secret exception (setup wizard / Admin
Database card). Webhook signing secrets are the second: a signing
secret must be readable to sign, so it is stored and shown only once
at creation; list responses carry only a set flag. Both exceptions
are documented here and in their own docs, and neither changes the
rule for provider keys.
