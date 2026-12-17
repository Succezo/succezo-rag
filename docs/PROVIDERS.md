# Providers & scale-out — configuring everything properly

The app runs fully on SQLite + local files with every provider disabled.
Each provider below is optional, configured in the Admin UI under
"Providers & scale-out" (saved globally, admin-only) or in `config/*.json`,
and checked at `GET /api/v1/admin/provider-status` (admin-only). Secrets
(API keys, passwords, client secrets) are NEVER entered in the UI or a
config file — they come from environment variables only, and the status
endpoint reports only whether one is set, never its value.

| Provider | Config (UI / file) | Secret (env only) | Check |
|---|---|---|---|
| Neural embeddings (Ollama) | embedding.provider=ollama, ollama_base_url, model | — | POST /embedding/probe |
| Neural embeddings (OpenAI-compatible) | embedding.provider=openai_compat, openai_base_url, model | RAGOS_EMBEDDING_API_KEY | POST /embedding/probe |
| Cross-encoder rerank | advanced.cross_encoder_url, cross_encoder_model, reranker_type=cross_encoder | RAGOS_RERANKER_API_KEY | retrieval result `reranker` field |
| OCR | multimodal.ocr_enabled=true | — (needs tesseract binary) | document metadata multimodal.status |
| Vision / transcription | multimodal.provider, model, vision_enabled / transcription_enabled | RAGOS_MULTIMODAL_API_KEY | document metadata multimodal.status |
| Vector store: Qdrant | storage.vector_store=qdrant, qdrant_url, qdrant_collection | RAGOS_QDRANT_API_KEY | POST /vector/health, POST /vector/sync |
| Vector store: pgvector | storage.vector_store=pgvector, pg_dsn (or env) | RAGOS_PG_DSN (used only when no config DSN is set; a saved config DSN wins) | POST /vector/health, POST /vector/sync |
| Graph store: Neo4j | graph.neo4j_url, neo4j_database | RAGOS_NEO4J_USER, RAGOS_NEO4J_PASSWORD | POST /graph/neo4j/sync |
| Cache: Redis | storage.cache_enabled=true, redis_url | redis_url may embed a password (redis://:pass@host) — prefer a private network | provider-status cache |
| Object storage: S3/MinIO | storage.object_store=true, s3_endpoint, s3_bucket, s3_region | RAGOS_S3_ACCESS_KEY, RAGOS_S3_SECRET_KEY | POST /storage/object/health |
| Email (password reset) | smtp.host, port, tls, username, from | RAGOS_SMTP_PASSWORD | forgot-password sends only when configured |
| SSO / OIDC | oidc.issuer, client_id, redirect_uri, tenant | RAGOS_OIDC_CLIENT_SECRET | POST /auth/oidc/login (400 when unconfigured) |
| LLM (answers, reports, judge) | providers/models via POST /api/v1/models + routing | ANTHROPIC_API_KEY (Anthropic) / provider keys per adapter | POST /routing/resolve |

## Installing the external services (examples)

```bash
# Tesseract OCR (Debian/Ubuntu)
sudo apt-get install -y tesseract-ocr
# Ollama embeddings
ollama pull nomic-embed-text   # then embedding.provider=ollama, base_url http://127.0.0.1:11434
# Qdrant / Neo4j / Redis / MinIO / Postgres+pgvector — see deploy/docker-compose.yml
# (commented services; uncomment only the ones you use)
docker compose -f deploy/docker-compose.yml --profile scale-out up -d
# pgvector Python driver (optional, only for the pgvector backend)
pip install "psycopg[binary]"
```

## Switching vector stores properly

1. Set the new store in Admin → Providers (or config), then restart.
2. Run `POST /api/v1/vector/sync` — it re-upserts the tenant's chunks.
3. Verify with `POST /api/v1/vector/health` and a test query.
4. Switching does NOT migrate or delete the old store's data; the old
   SQLite embeddings remain the fallback if you switch back. Ingest
   mirrors to the active store only, inside the same transaction, so a
   failed mirror rolls the ingest back instead of recording success.

## What stays local no matter what

Passwords (PBKDF2), session tokens (sha256 hashes in the DB), TOTP
secrets, and audit logs never leave this server. Provider API keys are
read from the process environment at call time and never written to
config files, the database, logs, or API responses.
