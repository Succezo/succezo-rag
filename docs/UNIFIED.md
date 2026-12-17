# Unified one-stop RAG — RAGFlow + LlamaIndex features, MCP in and out
Important honesty note: this is feature parity implemented in our own stdlib code,
not a vendored RAGFlow or LlamaIndex dependency. The core therefore stays independent
(as the original spec required), while you get the workflows those tools are known for.
No proprietary code was copied; concepts are re-implemented from their public behaviour.

## RAGFlow-style (knowledge_bases/)
- Knowledge bases: POST /api/v1/kbs {name, description, config} — per-KB chunking,
  retrieval and embedding profile, status, doc/chunk counts (GET /api/v1/kbs).
- KB-scoped ingest: POST /api/v1/documents {kb_id} — the KB's chunking config applies.
- KB-scoped query: POST /api/v1/query {kb_id} or filters.kb_id.
- Assistants: POST /api/v1/assistants {name, system_prompt, kb_ids, config};
  POST /api/v1/assistants/{id}/chat {question} merges evidence across its KBs, citations intact.
- KB export/import: GET /api/v1/kbs/{id}/export (metadata + canonical texts, no embeddings),
  POST /api/v1/kbs/import (re-ingests, embeddings re-derived — incompatible spaces never imported).
- Document status, parsing and chunking per KB are in the KB config; deletion still cascades.

## LlamaIndex-style (llamaindex/)
- Indexes (all views over the same canonical chunks, no duplicated text):
  vector, keyword, list, tree, knowledge_graph — POST /api/v1/indexes, GET /api/v1/indexes,
  POST /api/v1/indexes/{id}/query.
- Query engines: POST /api/v1/query-engines {engine, question, index_id?} or
  POST /api/v1/query {engine} — retriever (default), subquestion (decompose -> answer each ->
  combined cited synthesis), router (picks the KB whose name/description best matches the
  question, falls back to tenant-wide), summary (tree/list summarisation).
- Response synthesizers: simple, refine, compact, tree_summarize (see llamaindex/indexes.py).
- Transforms: HyDE (hypothetical-document expansion — LLM text if supplied, otherwise keyword
  expansion; hypothetical text is never cited as evidence), query rewrite, decomposition.

## MCP OUT (this system as a server)
- HTTP: POST /mcp — JSON-RPC 2.0: initialize, ping, tools/list, tools/call, resources/list,
  prompts/list. Tools: rag_query, rag_search, rag_ingest, graph_neighbors, list_documents,
  list_models, evaluate. tools/call requires a Bearer token (tenant ACL applies);
  initialize/ping do not.
- Stdio (local only, do not network-expose): python3 scripts/mcp_server.py
  Configure it in Claude Desktop / any MCP client as a stdio server with that command.
- Tool results are labelled by source; MCP never bypasses tenant isolation.

## MCP IN (this system as a client)
- Register: POST /api/v1/mcp/clients {name, transport: stdio|http, command: [exe, args...], url?}
- List tools: POST /api/v1/mcp/clients/{id}/tools
- Call: POST /api/v1/mcp/clients/{id}/call {tool, arguments} — returns {source: "mcp:<server>:<tool>"}.
  External output is untrusted data: it is labelled, never auto-cited as a document, never
  executed, and a failing external server never breaks the core query pipeline.
- Pipeline use: call an external tool first, then pass its labelled output as extra context
  to a query, or use it as a standalone evidence source alongside rag_search results.

## One-stop checklist (single server, single DB, single UI)
Ingest (9 formats) -> KBs -> indexes -> hybrid/graph retrieval -> query engines ->
grounded answers -> assistants -> feedback -> evals -> MCP out/in -> admin/config ->
storage/metrics/audit. UI tabs: Beginner, Power, Developer, Admin, Knowledge Bases, MCP.
Run: python3 -m api.server (8890) · tests: python3 -m unittest discover -s tests -v
