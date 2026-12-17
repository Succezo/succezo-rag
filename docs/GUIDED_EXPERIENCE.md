# Guided experience — from basic to advanced

The product used to drop a new user onto a dashboard with fifteen Ask
controls, no sample data and no next step. This document describes the
guided path that now runs from first sign-in to advanced use, and the
gaps it deliberately leaves for the administrator.

## The gaps that were found

| Gap | What a new user saw | Fix |
|---|---|---|
| No first step | Dashboard stats, no guidance | "Get started" checklist on the Dashboard (below) |
| No sample data | "No documents yet" with nothing to try | One-tap demo documents, removable again |
| Everything at once | 15+ Ask controls on first visit | Simple mode (question box only) / Advanced mode |
| Dead ends | Empty library, empty evidence, no next action | Every empty state now carries its next-step buttons |
| Docs outside the product | Guides lived only in the repository | In-product Help viewer (`/help/<topic>`) |
| Admin as a wall | One long Admin page, no order | Guided admin path: Database → Access → Providers → Tuning |
| No keyboard path | Mouse-only navigation | `/` jumps to the question box from anywhere |

## 1. Get started checklist (Dashboard)

Five steps, checked live from real state — not from a script:

1. **Sign in** — first account becomes admin (unchanged behaviour).
2. **Ingest a document — or load the demo set** — true once the
   tenant has any document.
3. **Ask your first question with citations** — true once a question
   is in this browser's recent history.
4. **Switch to Advanced mode** — true once Advanced is chosen.
5. **Visit Admin & customization** — true once the Admin tab opens.

Progress is stored in this browser only (`localStorage`:
`succezo_onboard`, `succezo_hist`, `succezo_admin_visited`). The
"Dismiss this guide" button hides the card in that browser; nothing
is stored server-side, so no user is tracked.

## 2. Demo documents

`POST /api/v1/demo/load` (any user with upload permission) ingests
three small, clearly-titled documents — the standard Acme corpus
(revenue of 42 million in 2024, the Nova launch, the Beta Ltd
acquisition). Loading is **idempotent**: a second load reports the
three as `reused`, never duplicates them. `DELETE /api/v1/demo/load`
removes exactly the demo documents (they carry
`metadata.demo == True`) and nothing else — a real document in the
same tenant survives, as the regression test proves. Both actions are
audited (`demo_load`, `demo_unload`) and flush the retrieval cache.

Demo documents are tenant data like any other: they obey document ACL
and access policies, and they are visible in the Library.

## 3. Simple / Advanced mode

The Mode control sits in the appearance bar (next to Theme, Accent,
Density, Motion) and persists per browser in `succezo_uimode`.

* **Simple (default):** the Ask tab shows the question box, Top-K,
  KB ID and the graph/rerank/confidential toggles — enough to ask
  well-grounded questions. Everything else is hidden, not removed.
* **Advanced:** engines (agentic, corrective, adaptive, …), presets,
  strategies, profiles, answer styles, routing modes, temperature,
  citations, vector weight, min score, synthesis, postprocessors,
  retrieval testing and streaming all appear, plus a "Show advanced
  options" button in the Ask tab that switches modes in one tap.

The mode hides controls only; it never changes what the server
accepts, and an API caller is unaffected.

## 4. Help viewer (Dashboard)

Seven shipped guides are readable inside the product:
Brand & theme, Access control, Database setup, Deployment, Providers,
Customization, API reference. They are served by `GET /help/<slug>`
as `text/plain` (never HTML, so a guide can never execute in the
browser). The slug maps through a fixed whitelist in
`administration/guidance.py` — there is no path parameter that can
reach outside `docs/`, and unknown or traversal slugs return 404.
The guides were checked to contain no secrets (environment-variable
names and placeholders only), which is why this route needs no
sign-in. Tenant data is never involved.

## 5. Guided admin path

The top of the Admin tab now carries four jump buttons, in the order
an administrator actually sets a deployment up:

1. **Database** — which backend the deployment uses (see
   `docs/DATABASE_SETUP.md`).
2. **Access control** — who may retrieve what, and how far back (see
   `docs/ACCESS_CONTROL.md`).
3. **Providers** — embedding, vector store, graph, SMTP, OIDC.
4. **Retrieval tuning** — measure efficiency, apply bounded tuning,
   roll back.

Each button scrolls to its section; nothing about the sections
themselves changed.

## 6. Small usability fixes in the same pass

* After ingesting text or a file, the result now offers **"Ask about
  it →"**, which switches to the Ask tab — previously the user had
  to find their own way there.
* **Empty evidence** after a question now explains the likely cause
  (empty library) and offers Ingest / Load demo buttons.
* **Library empty state** likewise offers Ingest / Load demo.
* **`/` keyboard shortcut** focuses the question box from anywhere
  (except while typing in a field); Ctrl+Enter already asked.

## What this does not do

* It does not change any retrieval, security or tenant behaviour —
  this is a guidance layer over the same engine.
* It does not auto-load demo data: the user chooses it, and can
  remove it with one tap.
* It does not track onboarding server-side, and it does not hide
  features from API or MCP callers — only the web UI's presentation
  changes with the mode.
