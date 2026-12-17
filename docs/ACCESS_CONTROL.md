# Access control — role-based data & retrieval access

## Layers (in order, each one only narrows)

1. **Tenant isolation** — a tenant never sees another tenant's data.
   Unchanged, always on.
2. **Document ACL** — each document's `acl_roles` / `acl_users`, enforced
   by the single `doc_visible_for` predicate on every retrieval, graph
   and export path. Unchanged.
3. **Access policies** (this feature) — role / user / agent policies
   that further restrict scope and time window. A policy can never
   widen access past layers 1–2.

## Policies

A policy binds a **subject**, a **scope** and a **time window**:

| Field | Values |
|---|---|
| `subject_type` / `subject_id` | `user` + user id, `agent` + agent id, `role` + role name (`admin`, `executive`, `chief`, `manager`, `contributor`, `viewer`) |
| `scope_type` / `scope_id` | `all` (every KB), or `kb` + a KB id |
| `window_mode` | `full` (all history), `last_3_months`, `last_6_months`, `last_9_months`, `last_12_months`, `custom` |
| `date_from` / `date_to` | Only for `custom` (ISO dates; `from` must not be after `to`) |

Policies are created, listed, enabled/disabled and deleted by admins
only (Admin tab → Access control, or the API below). Creation validates
against live tenant data: an unknown user, agent, KB or role is a 404 /
400, never a silently useless policy.

## Effective access = intersection

The access a request actually gets is the intersection of every
applicable policy:

* the subject's **role** policies,
* the **user's** own policies,
* and, for agent runs, the **agent's** policies.

Windows intersect by taking the latest start and the earliest end; KB
scopes intersect by set intersection. If the intersection is empty, the
request retrieves nothing — and the response's policy listing shows
why. An agent can therefore never retrieve more than the user running
it, nor more than its own policy allows.

The window applies to a document's `updated_at` timestamp — the same
field the existing `date_from` / `date_to` retrieval filters use — so
a user filter and a policy window compose by intersection as well.

With **no policies** in a tenant, access is exactly as before: full
history, all KBs. Policies are purely additive restriction.

## Performance (why this stays fast)

* The policy lookup is one indexed query per request
  (`idx_access_policies_subject`).
* With policies, the window and KB scope become **SQL filters** on the
  joined documents table (`idx_documents_updated`), so excluded chunks
  are never loaded — there is no Python-side filtering pass to pay
  for.
* The cache key includes the merged policy filters, so two callers
  with different access can never share a cached result.
* Retrieval events are one cheap INSERT per retrieval operation, and
  tuning prunes events older than 90 days.

## "What can X see?" — the effective-access view

`GET /api/v1/access/effective?subject_type=user&subject_id=USR-...`
returns the intersected window, the KB allowlist (or unrestricted),
the applied policies, and a document count that passes **both** the
policy and the document ACL (`visible_documents` vs
`total_documents`). Admins may view any subject; anyone else may only
view their own user access. Add `agent_id=` to preview a user+agent
intersection.

## Retrieval efficiency — the loop that keeps reranking honest

Retrieval quality rots quietly as the corpus grows. The loop:

1. **Measure.** Every retrieval records an event: strategy, profile,
   top_k, returned count, result chunk ids, latency, cache hit/miss.
   Events are tenant data, kept 90 days.
2. **Report.** `GET /api/v1/retrieval/efficiency?window_days=30` gives
   volume, cache-hit rate, zero-result rate, average and p95 latency,
   per-strategy and per-profile breakdowns, chunk/answer feedback in
   the window, feedback coverage, and the recommendations the tuning
   rules *would* make — without applying anything.
3. **Tune.** `POST /api/v1/retrieval/tuning/run` (or the
   `retrieval_tune` job kind, admin-only) applies bounded rules, only
   with a big enough sample (default ≥ 30 events):
   * zero-result rate > 25% → top_k +2 (cap 20),
     candidate_multiplier +1 (cap 6);
   * average latency > 1500 ms → candidate_multiplier −1 (floor 1);
   * chunk-feedback net ≤ −10 → min_score +0.05 (cap 0.30).
   A run that changes nothing records `no_change`; a run with too
   little data records `insufficient_data`. Neither is a failure.
4. **Roll back.** `POST /api/v1/retrieval/tuning/<id>/rollback`
   restores the run's before-config. Only applied runs can be rolled
   back, and only once.

**Reranking also evolves on its own:** chunk-feedback scores are now
recency-weighted (≤30 days: full weight, ≤90 days: half, older:
quarter), so what users endorse *now* outranks what they endorsed a
year ago. Fresh feedback scores exactly as before.

## API summary (all access/efficiency routes are admin-only except the
own-access effective view)

* `POST /api/v1/access/policies` — create (201).
* `GET /api/v1/access/policies?subject_type=&subject_id=` — list.
* `POST /api/v1/access/policies/<id>/toggle` `{enabled}` — enable/disable.
* `DELETE /api/v1/access/policies/<id>` — delete.
* `GET /api/v1/access/effective?subject_type=&subject_id=&agent_id=` — view.
* `GET /api/v1/retrieval/efficiency?window_days=30` — report.
* `POST /api/v1/retrieval/tuning/run` `{window_days, min_events}` — tune now.
* `GET /api/v1/retrieval/tuning` — list runs.
* `POST /api/v1/retrieval/tuning/<id>/rollback` — undo a run.
* `POST /api/v1/jobs` `{kind: "retrieval_tune", params}` — tune async.

## Honest limits

* The window is over document `updated_at` (ingest/update time), not
  over any date mentioned inside the document text. A document
  *about* 2019 but ingested today is "recent" for window purposes.
* Policies restrict retrieval, graph neighbours (via the visible
  chunk set) and KB export (via the document ACL + visibility) — but
  a document's metadata (title in a session summary, a curated answer
  quoting it) is not retroactively hidden. If a document must never
  be seen by someone, its document ACL — not a policy — is the control.
* Tuning adjusts tenant retrieval knobs only. It never changes
  embeddings, models, or document content, and it never runs without
  an admin asking (endpoint or job).
