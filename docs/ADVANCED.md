# v3 — Industry-advanced RAG (checked against current industry practice, 2026-10-25)
Sources consulted (public overviews, not copied code):
- Advanced techniques overview: agentic, GraphRAG, Self-RAG, CRAG, multimodal, contextual retrieval — https://www.datacamp.com/blog/what-is-retrieval-augmented-generation-rag?ref=chitika.com
- 2025-2026 state of the art: agentic RL retrieval, LazyGraphRAG, hybrid routing as standard — https://techwithcolonel.com/artifact/rag-state-of-the-art-2026.html
- Ingestion best practices: parsing as quality gate, provenance per chunk, dedup before indexing, incremental deletion-aware sync, permissions at ingestion — https://forage.ai/blog/rag-data-ingestion-best-practices/
- Preprocessing contract: versioned lineage per stage so a bad answer is diagnosable — https://vertexfrontier.com/rag-data-preprocessing/
- Agentic patterns: Self-RAG / CRAG / Adaptive RAG, hybrid + cross-encoder reranker as the 2026 production stack, human-in-the-loop gates — https://dev.to/saaro_net/agentic-rag-2026-when-the-ai-decides-how-it-searches-9ck

## What was added in v3 (all in our own code)
1. **Any-kind ingestion** — 30 formats now (34 accepted extensions incl. aliases md/markdown, html/htm, yaml/yml, jpg/jpeg): txt, md, html, json, jsonl, csv, pdf, docx, xlsx, pptx, epub, eml, xml, yaml, sql, code (py/js/ts/java/go/rs/sh), log, images (png/jpg/webp), audio (mp3/wav), video (mp4/mov). Plus: ZIP ingestion (safe, traversal-blocked, per-file results), URL ingestion (SSRF-guarded, allowlist-aware), structured-rows ingestion (row keys preserved as `k=v` lines).
2. **Transformation & cleaning, no loss** — `POST /api/v1/transform/preview` shows cleaned text + report before you commit. Cleaning: NFKC unicode, mojibake repair, whitespace, boilerplate stripping, exact + near-duplicate paragraph removal (shingle Jaccard, configurable threshold). The original artifact is ALWAYS retained (`artifacts/<tenant>/<doc>/original.bin`); the report (chars in/out, duplicates removed, language estimate, cleaning version, lineage) is stored in document metadata. Cross-doc exact duplicates are already blocked by content-hash idempotency; retrieval dedup prevents duplicate chunks crowding answers.
3. **Contextual retrieval** — embeddings now embed `title | section | chunk` (config `advanced.contextual_enabled`), while citations still show the original chunk only. This is the Anthropic contextual-retrieval idea, without an LLM call in the default path (LLM-context version is a documented extension: replace the prefix with an LLM-written context).
4. **Parent-document retrieval** — engine `parent`: retrieve small chunks, return the whole parent section as the cited evidence unit.
5. **Semantic chunking** — `advanced.semantic_chunking`: sentence embeddings, break where adjacent similarity drops; falls back to paragraph chunking.
6. **Logical connections** — `chunk_links` table: sequential (same doc, in order), semantic (cosine >= threshold, capped per chunk), plus existing graph entities/relations and KB/doc/section structure. `GET /api/v1/chunks/{id}/links`.
7. **Agentic RAG** — engine `agentic`: bounded plan -> retrieve -> critique -> rewrite -> retrieve loop (max_iterations, full trace, complexity-aware). Tools: retrieval, graph, MCP (registered tools).
8. **Corrective RAG (CRAG)** — engine `corrective`: grade evidence by coverage; below threshold, retry with another strategy + larger top-k, then graph, with an auditable attempts trace; only then admit insufficiency.
9. **Adaptive RAG** — engine `adaptive`: simple queries get cheap lexical top-5 (no graph), moderate get standard hybrid, complex get the full agentic loop. Classification is structural (length, comparatives, multi-part) and logged.
10. **Multi-query** — engine `multi_query`: original + synonym-expanded + entity-focused + HyDE-style variants, RRF-fused.
11. **Reranking** — deterministic evidence rerank (default) + `advanced.reranker_type=llm` interface: if a routed LLM orders candidate ids, that order is applied, otherwise deterministic order stands. A dedicated cross-encoder model is a plug-in via the provider/embedding adapter interface.
12. **Multimodal** — images/audio/video are ingested with modality derived from format, labelled, and findable; with `multimodal.provider` configured (Ollama vision / OpenAI-compatible vision / transcription API), their placeholder text is replaced on re-ingest. Without a provider the system says so explicitly instead of pretending it transcribed anything.
13. **Human + AI-agent retrieval** — agents (`POST /api/v1/agents`, `/run`, tools rag_search/graph/subquestion/summary/mcp, optional human-approval gate that queues the answer in reviews); curated answers (`POST /api/v1/curated`, checked FIRST on every query when `agents.curated_first`, labelled human_curated); review approval promotes an answer to curated (`POST /api/v1/reviews/{id}/approve`); chunk annotations (`POST /api/v1/chunks/{id}/annotate`, returned with query results); answer feedback (`POST /api/v1/answers/feedback`).
14. **LLM connected via API** — provider adapters now include Anthropic Messages API (key from `ANTHROPIC_API_KEY` env, never stored/logged) plus all OpenAI-compatible endpoints. Register any API model manually: `POST /api/v1/models {provider_name, kind, model_id, ...}` (verified=0 until discovery confirms it), then route it by role/mode like any local model. Strict local-only still filters remote models out.

## Data-based options (how to choose)
- Exact identifiers / codes / years -> lexical or exact strategy (vector-only blurs near-identical specifics like 2024 vs 2025).
- Meaning / paraphrase -> dense or hybrid. - Relationships / multi-hop -> graph + agentic.
- Tables / structured rows -> structured ingestion + lexical (row keys are searchable) + parent retrieval.
- Images/audio/video -> multimodal ingestion + vision/transcription provider.
- High-risk (legal/medical/finance) -> corrective + human approval gate + curated answers + citation-required generation.
- Cheap + fast -> adaptive simple path, speed preset. - Best quality -> quality preset + agentic + corrective + graph.

## Honest limits (unchanged)
Default embedding is still deterministic hash (not neural); graph extraction is rule-based; PDF is text-layer only; media placeholders are explicit until a vision/transcription provider is configured. These are labelled in outputs, never hidden.

Document identity: a document is identified by tenant + title + content hash. Ingesting the same title with different content creates a separate document; ingesting identical content under the same title reuses the existing document ("reused": true). The per-document `version` field is a document version counter, not a same-title revision chain.
