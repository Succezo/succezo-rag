# Transform ETL — data quality between ingestion and the RAG pipeline (v1.19)

Every document passes through the transform stage after parsing and
before chunking. The stage is deterministic (no model call), so the
same input + profile version always produces the same output — which
is what makes re-running and rolling back sound.

## No-loss contract (unchanged since cleaning v3)

The original artifact (`artifacts/<tenant>/<doc>/original.bin`) is
retained untouched. The transform only affects the retrieval copy
(chunks, embeddings, graph). The full report is stored in the
document's metadata (`cleaning` key) and one row per run in
`transform_history`.

## Stages

Each stage records units in/out, characters in/out, and removals, so
the UI can show exactly what changed and where.

| Stage | What it does |
|---|---|
| normalize | NFKC unicode, common mojibake repair, line-ending normalisation, whitespace collapse (code/table units exempt), plus the opt-in typographic options below (control chars, HTML entities/tags, smart quotes/dashes, bullets, line-break hyphenation, repeated punctuation, URLs, case, accents) |
| structure | Code-fence-aware splitting (fenced blocks stay one verbatim unit when `preserve_code`), consecutive pipe-table rows grouped into one unit (when `group_table_rows`) or linearized to sentences (when `table_linearize`), heading detection (markdown `#`, setext `===`/`---`, ALL-CAPS short lines) building the outline (capped at `outline_max_headings`; `#` markers stripped when `strip_heading_markers`) |
| split | Paragraphs longer than `max_paragraph_chars` cut at sentence boundaries (a single over-long sentence stays whole; off by default) |
| boilerplate | Whole-unit drops plus line-level stripping of nav/cookie/back-to-top lines and page markers inside paragraph units; admin custom regex patterns (case-insensitive) apply to paragraphs and to headings — built-in patterns never touch headings, because a heading that reads "MENU" is content, not chrome |
| filter | Paragraphs shorter than `min_paragraph_chars` / `min_paragraph_words` dropped (code/table/heading exempt; defaults are 0, i.e. off); opt-in drops for code blocks (`strip_code_blocks`), tables (`strip_tables`), and a trailing References/Bibliography section (`remove_reference_section` — only when the heading sits in the last half of the document) |
| dedup | Exact-duplicate units dropped; near-duplicate paragraphs dropped at shingle Jaccard >= `near_dup_threshold` (first occurrence kept; comparison capped at 1000 paragraphs — content past the cap is preserved, dedup just degrades) |
| redact | Opt-in PII handling, selectable per kind (`pii_kinds`: email/phone/ssn/card) and per mode (`pii_mode`: `redact` to a labelled placeholder, or `remove` entirely); counts reported, never silent |

## Enrichment (for better retrieval)

- **Keywords:** top-N terms by frequency (stopwords removed, ties
  broken alphabetically, so the list is stable across runs).
- **Outline:** detected headings with levels, in document order
  (chunking also uses markdown headings for chunk sections).
- **Reading stats:** words, sentences, average sentence/paragraph
  length.
- **Quality score (0-100) + grade (A/B/C/D):** 100 minus repair
  burden (30 × fraction of characters removed), duplication
  (20 × duplicate rate), fragmentation (−10 when the average
  paragraph is under 8 words), redaction (up to −10), plus 5 for a
  detected outline. Every adjustment is listed in
  `quality.factors` with its reason — the score describes the
  retrieval copy ("this document needed heavy repair"), never the
  source's importance.

## Options

All options are validated: unknown keys and wrong types return 400,
never silently become defaults. New in v1.19: every option below is
settable from the Admin UI (see UI section), from a profile, or from
the ingest body's `cleaning` dict. New options default to off (or to
a no-op for plain text) so a v1.18 ingest is unchanged unless an
admin opts in; the two safe exceptions are control-character
stripping and HTML-entity decoding.

| Option | Type | Default | Notes |
|---|---|---|---|
| normalize_unicode, normalize_whitespace, strip_boilerplate, remove_duplicate_paragraphs, preserve_code, group_table_rows, extract_outline | boolean | true | |
| redact_pii | boolean | false | Master switch for PII handling; see `pii_kinds`/`pii_mode` |
| remove_control_chars, decode_html_entities | boolean | true | Safe no-ops for normal text (drops Cc/Cf chars except newline/tab; `&amp;` → `&`) |
| strip_html_tags, normalize_quotes, normalize_bullets, fix_hyphenation, collapse_repeated_punctuation, strip_urls, lowercase_text, strip_accents, strip_code_blocks, strip_tables, table_linearize, strip_heading_markers, remove_reference_section | boolean | false | See interactions below |
| near_dup_threshold | number 0..1 | 0.9 | |
| min_paragraph_chars, min_paragraph_words, max_paragraph_chars | integer >= 0 | 0 (off) | |
| keyword_count | integer 0..50 | 10 | |
| keyword_min_length | integer 1..20 | 3 | Tokens shorter than this never become keywords |
| outline_max_headings | integer 0..200 | 50 | |
| pii_kinds | list of email/phone/ssn/card | all four | Non-empty; only these kinds are handled |
| pii_mode | redact or remove | redact | `remove` deletes the value (gaps collapsed); `redact` leaves a labelled placeholder |
| custom_boilerplate_patterns | list of regex strings | [] | At most 50, each <= 500 chars, case-insensitive; an invalid regex is a 400 |
| quality_weights | object | {chars_removed 30, duplication 20, fragmentation 10, redaction 10, structure 5} | Partial objects merge over the defaults; each value 0..100 |

Interactions worth knowing before toggling:
- `lowercase_text` disables ALL-CAPS heading detection (the folded
  text has no capitals left); markdown and setext headings still work.
- `fix_hyphenation` drops the line-break hyphen. A true compound
  hyphen that falls on a line break ("well-\nknown") loses its
  hyphen too — the option is off by default for this reason.
- `strip_heading_markers` removes the `#` prefix, which also removes
  the section signal chunking uses (chunks from those headings get
  no section label).
- `table_linearize` turns tables into paragraph units, so they then
  pass through filter/dedup like any paragraph; `strip_tables`
  only affects tables that were not linearized.
- `remove_reference_section` only fires when the heading is in the
  last half of the document, so a mid-document chapter titled
  "References" is safe.
- `strip_html_tags` is best-effort (`<letter…>` shapes only); it
  will not eat a comparison like `a < b`.

Resolution order for an ingest: effective-config `cleaning` section
(which is where tenant defaults saved from the Admin UI land), then
the named profile's full option set, then the request body's
`cleaning` dict, then the legacy `redact_pii` flag. A body with
neither `transform_profile` nor `cleaning` behaves exactly as
before v1.18, plus the two safe defaults above.

## Profiles and version control

Profiles are tenant-scoped, named option sets, stored in
`transform_profiles`. They are **append-only versioned**:

- Creating a profile with an existing name writes a NEW version
  (version = max + 1); nothing is ever overwritten.
- Rolling back a profile writes a NEW version copying an older
  version's options. History is never rewritten.
- Built-ins, seeded lazily on first access: `balanced` (defaults),
  `strict` (min 20 chars / 4 words, near-dup 0.85), `minimal`
  (boilerplate stripping and dedup off, for contracts/code where
  every line is load-bearing).

Every ingest records the profile name + version in the document
metadata and appends transform-history version 1. Re-ingesting the
same content under a *different* profile produces a different
retrieval copy (content hash is over the transformed text), so it
creates a new document row — use **retransform** to rewrite in
place instead.

## Retransform and rollback

- `POST /api/v1/documents/{id}/retransform` re-runs the stage from
  the retained original artifact (falling back to the canonical text
  for media documents whose bytes cannot be re-parsed, flagged as
  `source: "canonical_text"`), replaces chunks/embeddings/links/
  facts in one transaction, mirrors the new vectors, and appends a
  history version. The document's `transform_version` increments.
- `POST /api/v1/documents/{id}/transform/rollback {version}`
  re-runs a recorded history version's options. Because the engine
  is deterministic, the chunks reproduce exactly; the rollback
  itself appends a NEW history version.
- **Guard (409):** retransform refuses when feedback, annotations,
  curated citations, or valid summaries reference the current
  chunks — replacing chunk ids would orphan that content. The
  error names the blockers and counts. Delete the blocking content
  first, or ingest a fresh copy instead.
- Semantic cross-document links to the document are re-scored
  (same candidate cap as ingest); sequential links are rebuilt.

## API

| Route | Auth | Notes |
|---|---|---|
| GET /api/v1/transform/profiles | any role | Current version of each profile + version counts; seeds built-ins |
| POST /api/v1/transform/profiles/create | upload | `{name, base?, options?}` — base copies a profile's options first; returns the new version |
| GET /api/v1/transform/profiles/{name}/versions | any role | All versions, newest first |
| POST /api/v1/transform/profiles/{name}/rollback | upload | `{version}` — appends a new version copying it |
| POST /api/v1/transform/preview | any role | `{text, transform_profile?, cleaning?, redact_pii?}` — runs the real engine without committing; returns cleaned text, full report, before/after, quality, enrichment, stages |
| GET /api/v1/documents/{id}/transform | doc-visible | Current report + full history + transform_version |
| POST /api/v1/documents/{id}/retransform | upload + doc-visible | `{transform_profile?, cleaning?, redact_pii?}` |
| POST /api/v1/documents/{id}/transform/rollback | upload + doc-visible | `{version}` — re-runs a recorded history version |
| Ingest routes (`/documents`, `/ingest/url`, `/ingest/zip`, `/ingest/structured`, `/kbs/import`, jobs kind `ingest`) | upload | Accept `transform_profile` + `cleaning`; responses carry a compact `transform` block (profile, quality, before/after, removals, redactions, keywords, stages) |

## UI

- **Ingest tab:** profile dropdown (balanced/strict/minimal +
  custom profiles via Refresh), min-paragraph-chars, duplicate
  toggle, PII toggle. Every ingest shows a before/after panel:
  characters/words/paragraphs, per-stage units in/out/removed,
  quality score + grade + factors, keywords, redactions.
- **Cleaning preview:** same panel plus the cleaned text, outline,
  and reading stats — without committing anything.
- **Library → document → Transform history & re-run:** current
  report, full history table, retransform with a profile dropdown,
  per-version rollback buttons.
- **Admin → Transform profiles & cleaning defaults:** the full
  setup form — every option above as a checkbox, number, select, or
  textarea (custom patterns one regex per line). From this one card
  an admin can: load a built-in profile's settings into the form
  (Base profile dropdown), **Preview these settings** on sample
  text (before/after stats + cleaned text, nothing saved),
  **Create new version** (saves the form as a profile version),
  **Save as tenant defaults** (writes the form into the tenant's
  `cleaning` config section, so every ingest without a named
  profile uses it), and **Load tenant defaults** (fills the form
  from the saved tenant section for editing). A bad value is
  rejected with a 400 and nothing is saved.

## Backups

`transform_profiles` (tenant-scoped) and `transform_history`
(doc-scoped) are included in tenant backup/restore. On restore,
history rows are accepted only when their document is in the same
backup, so a crafted backup cannot plant history for another
tenant's documents.

## Honest limits

- The quality score is a heuristic about repair burden, not a
  judgement of content value; a dense, technical document can score
  lower than a clean memo and still retrieve perfectly.
- Heading detection is structural (markers, setext, ALL-CAPS), not
  semantic: a document without heading markers has an empty outline
  but is otherwise unaffected.
- Language guess is a script heuristic, labelled as an estimate.
- Retransform re-embeds the whole document; for very large
  documents it costs one full embedding pass, like a fresh ingest.
- Same-title versioning is still deferred: re-ingesting identical
  content under a different profile creates a new document row;
  retransform is the in-place path.
- Custom boilerplate patterns are admin-supplied regexes and run
  against every paragraph and heading. A broad pattern (e.g. `.*`)
  can delete real content — preview the settings on sample text
  before saving them as defaults, and prefer anchored patterns
  (`^Page \d+$`) over bare words when the word could appear in
  body text.
