# Flow enhancements — v1.16

The v1.15 enterprise pack shipped the features; v1.16 removes the
friction in using them. Nothing here changes retrieval, security or
tenant behaviour — every item is a UI/flow change on top of the same
endpoints, verified by UI contract tests plus the full suite.

## What changed, by flow

**Secrets you only see once (API keys, webhook secrets).**
Creation now shows a **Copy** button next to the key/secret, so it can
be pasted into a vault without retyping a long token. Safety detail:
the copy button reads the value from a JavaScript variable, never from
HTML built around the value — a user-supplied webhook secret could
contain quotes and would otherwise break the markup (or worse). The
once-shown rule is unchanged: list views still show only a set flag.

**Observability.**
Analytics was a raw JSON dump; it now renders as a readable summary
— queries in the window, average latency, zero-result rate, error
rate, citation coverage — plus by-engine counts and top questions,
with the full JSON kept underneath. The query log gains filters for
status (ok/error) and user ID, so an admin can actually find the
query they care about instead of paging a table.

**Quality gates.**
Creating a dataset required hand-written JSON. There is now a
question builder: type a question and its `must_contain` terms,
click **Add question**, and the dataset is built from the list
(the JSON box stays for power users, and the builder wins when it
has questions). Run results render as a per-question table
(hit@5, recall@5, retrieved/relevant) instead of a JSON dump, so a
failing gate points at the question that failed.

**Webhooks.**
Events were a free-text box that silently failed validation on a
typo. They are now checkboxes for the four real events
(`document_ingested`, `job_completed`, `eval_completed`,
`tuning_applied`) — an invalid event can no longer be typed in.

**Cleaning preview.**
The Ingest cleaning preview gains a **Redact PII in preview**
checkbox, so the redaction feature can be tried on real text before
it is turned on for an entire knowledge base.

**Feedback at the point of reading.**
Ask results used to show evidence with no way to react to it; the
feedback form lived on a different tab and needed a hand-copied
chunk ID. Every evidence chunk now has **Relevant / Not relevant**
buttons that post feedback directly — the same feedback that drives
the retrieval-efficiency loop (recency-weighted rerank scores and
auto-tuning), so the loop is fed by normal reading instead of a
separate chore.

**Guided onboarding.**
When all five checklist steps are done, the card stops listing steps
and shows a completion state with a **Hide this guide** button, so
the guide gets out of the way instead of lingering as a to-do list.

**Ingest → next step.**
After an ingest (text or file), the success message already offered
**Ask about it →**; it now also offers **View in Library**, so the
two natural next steps are both one click away.

## Caught during this pass

A first edit to the file-ingest success message used unescaped quotes
in the new button (`show('lib')` inside a single-quoted JS string).
The `node --check` UI pass caught it before shipping; the fixed
button uses the same escaped form as the text-ingest path, and a
contract test now asserts both ingest paths carry the library
shortcut.
