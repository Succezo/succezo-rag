# Connected inflow — MCP, business software & databases (v1.22)

Every inflow path in the system is a **connector**: an admin-created,
tenant-scoped source that flows through one incremental sync machine.
A sync ingests new items, supersedes changed items, and soft-deletes
removed items. A failed item never fails the whole sync, and a failed
sync never claims success. All connector management (create, list,
sync, toggle, delete) is admin-only, over REST and over MCP alike.

## The five kinds

| Kind | What it reads | Notes |
|---|---|---|
| `directory` | A server-local folder (recursive, extension filter) | Path traversal impossible by construction (realpath + commonpath per file) |
| `rss` | An RSS/Atom feed URL | Same SSRF guard as `/ingest/url` |
| `rest` | Any REST API described declaratively (below) | Public hosts only (SSRF guard); token from env, never stored |
| `database` | SQLite file or PostgreSQL, one SELECT | SQLite connects read-only; PostgreSQL needs a read-only DB role (deployer-owned) |
| `mcp` | Resources of a registered MCP client | Text resources only; stdio gated by the deployer flag |

All five share: `interval_seconds` (0 = manual only; on success the
next run is enqueued with `next_run_at`, so a restart never loses
the schedule), `kb_id` (optional target knowledge base), `acl_roles`
/ `acl_users` (optional document ACL applied to everything the
connector ingests), and the no-conflict rules below.

## Business-app presets (REST)

A preset is the vendor's real public REST shape — endpoint, pagination
style, field mapping — not an SDK. Pick it in Admin → Connectors and
fill in the credential variable name; the preset fills the rest.
Config values override preset values (base URL, path, params, fields,
pagination), so a preset is a starting point, not a cage.

| Preset | Vendor API | Pagination | Credential variable (example) |
|---|---|---|---|
| `hubspot_contacts/companies/deals/tickets` | HubSpot CRM v3 objects | `after` cursor | `HUBSPOT_API_KEY` |
| `salesforce_contacts/opportunities` | Salesforce REST SOQL (`/query`) | `nextRecordsUrl` | `SALESFORCE_SESSION_TOKEN` |
| `zendesk_tickets` | Zendesk tickets API | `next_page` link | `ZENDESK_API_TOKEN` |
| `jira_issues` | Jira Cloud search (JQL) | `startAt` + total | `JIRA_API_TOKEN` |
| `slack_messages` | Slack `conversations.history` | `response_metadata.next_cursor` | `SLACK_BOT_TOKEN` |
| `notion_pages` | Notion search (POST) | `has_more` + `next_cursor` | `NOTION_API_KEY` |
| `confluence_pages` | Confluence content search (CQL) | `_links.next` | `CONFLUENCE_API_TOKEN` |

`GET /api/v1/connectors/presets` (admin) returns this catalogue for
the UI, including each preset's required parameters (Slack needs a
channel **ID**, Confluence and Jira need a query string) and notes.

### Custom REST sources

Without a preset, describe the source the same way: `base_url`,
`path`, `method` (GET/POST), `params` (query) / `body` (POST),
`headers` (static only — never an Authorization value), `items_path`
(dot path to the list), `fields` (`id` required; `title` a path, a
list of candidate paths, a `{"join": [...], "sep": " "}` object, or
null for a text-derived title; `text` a list of paths rendered as
`last-segment: value` lines), and `pagination` (`none`,
`after_param`, `response_cursor`, `body_cursor`, `next_link`,
`startAt` — each with its `param` / `next_path` / `total_path` /
`body_field`). Syncs are full scans deduplicated by content hash
(the same rule as directory sync); `max_pages` (default 100, cap
1000) bounds a runaway source.

## Credentials: named, never stored

This is the same rule as provider keys everywhere else in the
system, and it is enforced, not just documented:

- A connector config may **not** contain a value under `token`,
  `api_key`, `password`, `secret`, `bearer`, `authorization` (or
  similar) — creation rejects it with 400, even nested inside
  `params`, `body` or `headers`. The GUI has no secret field at all.
- REST connectors name an environment variable (`auth_env`, e.g.
  `HUBSPOT_API_KEY`); database connectors name `password_env` or
  `dsn_env`. The variable is re-read from the environment on every
  sync, so rotating a key needs no config change.
- List/detail responses and the GUI show only `secret_env` (the
  name) and `secret_set` (whether it is currently non-empty). The
  value is never read into a response, a log, or the config.
- The one standing exception remains the RAG store's own database
  credentials (setup wizard / Admin Database card). Connector
  credentials do **not** share that exception: if you want keys
  typed into the GUI and stored, that is a deliberate third
  exception to authorize explicitly — it is not in this build.

## No-conflict rules (why sources can't corrupt each other)

1. **Versioning is source-scoped.** A new version chains only onto
   a previous document from the same source (same `connector_id` +
   `connector_key`), or, for a manual ingest, onto a document with
   no connector owner. HubSpot "Acme" and Salesforce "Acme" never
   become versions of each other.
2. **Byte-identical content is one row — by schema design.**
   `UNIQUE(tenant_id, title, content_hash)` makes identical bytes
   deduplicate across sources. That is the same content no matter
   who delivered it, and scoping dedup by source would 409 on the
   insert instead of reusing (caught by test during development).
3. **Shared rows are never silently superseded.** When a source
   changes an item whose previous row is still referenced by another
   connector's sync state, the old row stays live and the sync
   result carries a `notes` entry explaining the divergence.
   Retrieval then shows both versions; nothing disappears.
4. **Removed items soft-delete** (`connector_deleted`), excluded
   from retrieval and lists, still servable by id for audit. Only
   the hard document DELETE purges rows.
5. **One validation, two call sites.** `validate_connector_config`
   runs at creation and its KB check re-runs at sync time (the KB
   can change after creation). A connector that passes creation
   cannot fail sync for a reason creation would have caught.

## MCP, both directions

- **MCP IN (ingestion source):** a connector of kind `mcp` names a
  registered MCP client (`mcp_client_id`) and optionally a resource
  URI prefix. `resources/list` + `resources/read` run through the
  existing MCP client; stdio servers need the deployer's
  `security.allow_mcp_stdio_commands` flag (default off, file-config
  floor — the same gate as `/mcp/clients/.../call`). Binary
  resources are per-item failures, never ingested as blobs.
- **MCP OUT (agents driving inflow):** three new tools, all
  admin-only like the REST routes: `list_connectors` (with
  secret-set flags, never values), `connector_status`, and
  `sync_connector` (creates a job that runs under the caller's
  role, like every other job). The existing `rag_ingest` tool
  already enforces the caller's `upload` permission inside
  `ingest()`; `rag_query`/`rag_search` enforce tenant isolation,
  document ACL and access policies through `retrieve()`.

## RBAC matrix for inflow

| Surface | Who | Enforced where |
|---|---|---|
| Connector CRUD, sync, toggle, presets | Admin only | REST routes + MCP tools |
| MCP client register/call | Admin only; stdio additionally deployer-gated | Routes + sync reader |
| Sync job execution | Creator's role (`upload`); a disabled creator's jobs fail with `creator_disabled` | `jobs/worker.py` |
| Connector documents in retrieval | Tenant + document ACL (`acl_roles`/`acl_users`) + role/user/agent access policies, on every path (query engines, agents, assistants, MCP, graph) | `retrieve()` / `doc_visible` |
| Connector secrets | Nobody reads values; only set/not-set flags | `secret_status()` |

Retrieval for people and agents is unchanged by inflow: a connector
document is a document. An agent's query intersects the agent's
policies with the user's (see `docs/ACCESS_CONTROL.md`); a viewer
never sees an `acl_roles: ["admin"]` connector document, whether
they ask over REST, over MCP, or through an agent.

## Scheduling & triggers (v1.22) — when a sync runs

A connector runs on a **schedule**, on a **trigger**, or both —
all configured in the same Admin → Connectors card, no code.

**Schedules** (`When should this sync run?`):

- **Manual only** — Sync now, an MCP `sync_connector` call, a
  webhook trigger, or a chain. Nothing runs by itself.
- **Every N seconds** — the old `interval_seconds` behaviour.
  The next run is anchored at sync completion, so a triggered
  run resets the interval clock.
- **On a cron schedule** — a 5-field cron expression
  (`minute hour day-of-month month day-of-week`, e.g. `0 2 * * *`
  for 02:00 daily) in a named timezone (default UTC, e.g.
  `Asia/Kolkata`). `Preview next runs` shows the next three run
  times before you commit. A triggered run never shifts a cron
  schedule: the next run is always the next cron occurrence.
  Cron is minute-precision; the job loop picks runs up within
  seconds of their minute, never before it.

A failed sync schedules nothing and chains nothing — the
operator re-runs it after fixing the source. The list shows each
connector's schedule mode and its next scheduled run.

**Triggers:**

- **Webhook** — tick `Also allow an external webhook to trigger
  this sync` (or the list's Trigger panel afterwards) and the
  server generates a token, shown **once**. An external system
  (Zapier, a CRM workflow, a script) then POSTs to
  `/api/v1/connectors/{id}/trigger` with header
  `X-Connector-Trigger: <token>`. The token is stored hashed,
  compared in constant time, and subject to a cooldown (default
  60 s, 0–3600 s) — a second trigger inside the window gets 429.
  Triggering only *enqueues* a sync; the job runs under the
  connector creator's role, so a disabled creator's triggered
  syncs fail like any other job. Rotating (generating a new
  token) kills the old one immediately; deleting the connector
  deletes its token. The API never returns a token after its one
  display — if you lose it, generate a new one.
- **Chain** — `Run these connectors after this one succeeds`
  takes a comma list of connector ids. After a successful sync,
  each dependent is enqueued automatically (missing or disabled
  dependents are noted in the sync result, never fatal). Chains
  cannot cycle: a connector can only reference connectors that
  already exist, so every edge points to an older connector.

**Dedup across all of it:** the Sync button, the MCP tool, the
webhook, the chain, and the schedule all enqueue through one
path. If a sync is already running, or pending and due, for a
connector, a second trigger returns the existing job
(`already_pending`) instead of starting a second, racing sync.
A run scheduled for the future does not block an immediate
trigger — the trigger runs now, and the future run stays
scheduled (it is not duplicated by the recurrence that follows).

## GUI guide (Admin → Connectors)

Pick a kind, pick a preset for business apps (or Custom REST),
fill the boxes, pick a schedule (or leave Manual), optionally
tick the webhook trigger, press Create, then Sync now. The list
shows each connector's on/off state, credential state
(`✓ NAME set` / `✗ NAME NOT SET` / `—`), tracked-item count,
last sync time, schedule mode + next run, and webhook on/off.
A NOT SET credential fails the sync visibly — the job result says
which variable is empty — and nothing secret is ever displayed.
Disabling a connector stops its syncs, its already-queued jobs,
and its scheduled reruns; deleting it stops future syncs but
keeps already-ingested documents.

## Honest limits

- **No vendor SDKs, no live-vendor proof in this environment.**
  Presets are real endpoint shapes, tested against stub servers
  shaped like the vendor APIs (the SSRF guard blocks loopback
  hosts, so a live local fake server cannot pass the same guard
  production traffic passes). A preset works when the deployer
  supplies a real token in the named env var; token refresh flows
  (Salesforce sessions, OAuth) are the deployer's job.
- **MySQL / SQL Server are not supported.** No stdlib driver
  exists; claiming otherwise would be fake. SQLite (read-only
  connection) and PostgreSQL (optional `psycopg`, same pattern as
  the pgvector driver) are real. PostgreSQL users should be
  read-only roles — the query guard (single SELECT, no `;`) is
  not a sandbox.
- **Notion search returns page metadata + properties, not block
  content** (block content needs one call per page).
- **REST syncs are full scans** deduplicated by hash, not
  webhooks or vendor change feeds. For high-churn sources, prefer
  a small `interval_seconds` and a scoped query (JQL/CQL/filters).
- **Inbound webhook ingestion is not in this build.** Push inflow
  today is the authenticated documents API and MCP `rag_ingest`.
- **DNS caveat:** the SSRF guard resolves hostnames and blocks
  private resolutions. A deployment whose DNS resolves vendor
  hosts to private addresses (corporate proxy) will see syncs
  blocked by design — the same rule as `/ingest/url`.
