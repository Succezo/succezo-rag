# Verified outcomes (observed, 2026-10-25)
- Unit tests: 8/8 pass (`python3 -m unittest discover -s tests -v`). 3 bugs found by tests
  and fixed before delivery: sqlite Row `.get`, nDCG idcg off-by-one, deprecated utcnow.
- Live smoke (port 8899, `scripts/smoke_test.py`): health 200, register/login 200,
  ingest 1 chunk, re-ingest `reused:true, chunks:0`, query cites 1 real chunk with
  "42 million" in the answer, graph neighbours Priya Sharma + Beta Ltd with chunk
  sources on every fact, Ollama discovery honestly `healthy:false, Connection refused`
  (no invented models), routing `No verified model in registry` (no silent fallback to
  a fake model), storage db 184,320 bytes / artifacts 134 bytes, cross-tenant query 0 results.
- Evals on the 3-question golden set in `evals/golden.json`: recall@5 1.0, MRR 1.0,
  nDCG@5 1.0. This is a tiny demo golden set, NOT a production benchmark claim.
- Test DBs/artifacts removed after the smoke run; the shipped tree contains no user data.

## Enhancement pass (2026-10-25, v2 config)
- Unit tests: 20/20 pass (8 original + 4 new customization tests, run under both classes).
- Live smoke (8899): 10 presets listed; per-request lexical+bulleted query returned
  strategy=lexical, 1 result; feedback net_feedback=1; custom workflow WFL created;
  apply-preset speed saved tenant config (lexical, top_k 5, rerank off, graph off,
  low-latency); cross-tenant query still 0 results; evals still 1.0 on the demo golden set.
- New docs: docs/CUSTOMIZATION.md lists every knob per vertical, its precedence, and
  what is deliberately not configurable (arbitrary code/SQL/shell).

## Unified pass (2026-10-25, v2.1 — RAGFlow + LlamaIndex features, MCP in/out)
- Unit tests: 24/24 pass (20 previous + 4 unified: KB scope/export, indexes/engines,
  MCP out tools/list+call+unknown-tool error, MCP in against a fake stdio server).
  One real bug caught: adding kb_id as a migration column broke positional INSERTs
  (13 vs 14 values) — fixed by putting kb_id in the schema and in ingest().
- Live smoke (8899): KB created, doc in KB, KB-scoped query 200, assistant + chat 200,
  keyword index + query 200, subquestion engine 200, MCP tools/list + rag_search 200,
  KB export 200, cross-tenant still 0. Docs: docs/UNIFIED.md maps every RAGFlow /
  LlamaIndex / MCP capability to its endpoint and states the parity-vs-vendoring note.

## Advanced v3 pass (2026-10-25, config v3)
- Research: web search on agentic/contextual/GraphRAG/CRAG/Self-RAG/multimodal,
  ingestion cleaning/dedup/contextual/parent-document, and enterprise multi-agent/
  human-in-the-loop practice; implemented patterns are listed in docs/ADVANCED.md with sources.
- Unit tests: 30/30 pass (24 previous + 6 advanced: cleaning no-loss, all-format parsers,
  zip + structured ingest, contextual + chunk links, agentic/corrective/adaptive/multi/parent,
  agents + curated, Anthropic adapter). One test failure fixed honestly: sequential-link
  test needed a multi-chunk doc, not a single-chunk doc.
- Live smoke (8899): transform preview removed exactly 1 duplicate paragraph (3->2 paras,
  44->30 chars); agentic, corrective, adaptive engines 200; agent created; structured
  ingest 1 row; cross-tenant still 0.

## Succezo UI pass (2026-10-25)
- UI served 200 text/html (38,814 bytes), logo 200 image/png with valid PNG header,
  JS syntax checked with node --check, full API journey through the new UI's calls
  (register, ingest, agentic query with 1 citation, docs list, presets, save
  customization) all 200; 41/41 tests still pass. Brand is hardcoded — no branding
  controls exist in UI or config.

## Production audit pass (2026-10-25)
- 41/41 tests (11 new production regressions), live smoke all 200s, live negative
  HTTP checks (403/400/401/409 as expected), quality gate scripts/check.sh
  (compile + security grep + tests + fresh-DB migration + smoke) ALL GATES PASSED.
  Full defect list, scorecard and remaining gaps: docs/AUDIT_PRODUCTION.md.
