# Phase 0 — Repository audit (2026-10-25, observed, not assumed)
- Searched workspace root: no `api/`, `common/`, `deploy/`, `evals/`, `generation/`,
  `graph/`, `ingestion/`, `orchestration/`, `retrieval/`, `security/` or `session/`
  directories existed. Only prior BOS deliverables were present (bos-enterprise-app,
  bos-selfhosted, bos-connectors) — unrelated code, left untouched.
- No existing RAG features, dependencies, tests or bottlenecks to preserve or fix;
  therefore no code was duplicated and no placeholder was substituted for a workflow.
- Highest-priority missing workflow was the end-to-end loop itself (ingest -> hybrid
  retrieve -> graph -> grounded answer with citations, under tenant ACL), so it was
  built first, then discovery/routing, admin, evals and deployment around it.
- Google services: none used anywhere; grep for google/gemini/vertex in this repo
  should return only this audit line and the README exclusion statement.
