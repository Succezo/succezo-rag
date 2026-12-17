# Gap audit — entire flow re-checked (2026-10-25)

Method: every route exercised live with valid, missing, malformed and
cross-tenant inputs; every UI tab inspected for dead buttons and dead-end flows.

## Gaps found and fixed
1. **500 on `hops=abc`** (graph neighbours) → 400 with a range check (1–10).
2. **500 on missing question** (query-engines, assistant chat, index query) → 400
   via `_require`; unknown query engine → 400.
3. **500 on malformed KB import** → 400 validation (kb.name, documents list,
   each document's title + text).
4. **500 on invalid ZIP** → 400 (`BadZipFile` mapped in `ingest_zip`).
5. **500/accept-anything on answer feedback** → rating must be int 1–5, else 400.
6. **Sessions were a dead end** (create only) → full flow added: list my sessions,
   get messages, add message (role validated), delete session + messages,
   owner-or-admin access. New UI Sessions tab covers all of it.
7. **No jobs list** → `GET /api/v1/jobs` (tenant-scoped, paginated).
8. **No single-document view** → `GET /api/v1/documents/{id}` (ACL-checked,
   metadata + canonical text + chunk count). Library now has a View button.
9. **Unbounded lists** → pagination (limit ≤100, offset, total) added to KBs,
   assistants, indexes, agents, curated, workflows, MCP clients, feedback
   (documents, reviews, audit, jobs, sessions already paginated).
10. **Cross-tenant KB linkage** (root cause, not just a symptom): KB export and
    router doc lookup queried documents by `kb_id` without a tenant filter, and
    ingest let a user tag a document with another tenant's KB id. Fixed at all
    three points: export + router + KB list counts now tenant-filtered, and
    ingest (documents + ZIP) rejects a foreign `kb_id` with 404.
11. **URL ingest format guessing** → now uses the response Content-Type
    (pdf/docx/xlsx/json/csv) before the old extension/html heuristic.
12. **UI dead ends** → proper sign-in card replaces `prompt()` login (no browser
    prompts anywhere); List assistants, List indexes, MCP call-tool form, Jobs /
    Discover / Routing buttons added; dashboard sizes now human-readable
    (KB/MB) instead of raw bytes.

## Verified after fixes (live, port 8894)
All former 500s return 400/404 as listed above; sessions create → message →
read → delete → 404; doc view 200 with 1 chunk; foreign KB tag 404; config
save-back (full effective config) 200 and a subsequent query 200; UI 200 with
Sessions tab, login card, and no `prompt(` left. Unit tests: 45/45.
