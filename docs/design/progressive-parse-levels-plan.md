# Progressive parse levels plan

Status: proposal; nothing below is implemented. Written 2026-12-15, revised
2026-12-16 against v1.2.89 (which includes #632). Every "today" statement was
checked in code; file references are to that version. Open questions: none.

## Requirements (user, 2026-12-15)

1. A text PDF or PPTX is searchable as soon as PyMuPDF has extracted its
   text. Page-image vectors and chapters are built afterwards in the
   background.
2. Every progressive document reports one shared status that rises one level
   as each stage finishes:
   - **text**: searchable, lower quality;
   - **vector** (optional): page-image vectors ready;
   - **coarse** (optional): coarse nodes (chapters, sheet groups) built;
   - **fine**: the share of the document already refined, for example 50%.
   A level that a format does not have is reported as `not_applicable`.
3. Fine parsing of a coarse node starts only after more than 2/3 of its
   content has been read. For PDF and PPTX this means more than 2/3 of the
   node's pages. Today a single hit starts it.
4. A later UI shows a ring per file (D). The UI is out of scope; the status
   record must be able to drive it.

## Constraints (user, 2026-12-16)

- Only where and when data is produced may change. The TOC recognition,
  calibration and null-page scan algorithms stay exactly as they are; they
  run later, in the background stage.
- PostgreSQL stays: it is the migration rollback (ADR 0024) and local
  development. Its replace-on-publish path is not removed.
- Both backends run the same parse order. The backend only decides how
  results are written.
- PyMuPDF page text is the content at every level and is never extracted
  again by a model. Coarse rows copy it page by page
  (`build_coarse_dataframe`); Fine rows use it unless a fine text extractor
  is configured, and the default `fine_text_extractor` is `"none"`
  (`page_memory_config.py:41`). The model adds summaries, entities
  and assets, not the text.
- One copy per unit: when a unit's better result is published, that unit's
  older rows are deleted. This holds for every format.
- No work is done twice: every page is rendered once and embedded once, and
  every profile step runs once (A, "Work done once").
- The Demo Catalog is out of scope (2026-12-16). Nothing here changes it.

## Current behavior (verified in code, v1.2.89)

### Two publication paths

The lexical backend is one deployment-wide setting
(`KNOWHERE_LEXICAL_BACKEND`). A namespace uses additive publication when it is
private and the backend is `opensearch`
(`CorpusStorage.usesAdditivePublication`, `corpus_storage.py:25`). Every other
case, including any corpus on PostgreSQL, replaces rows on publish.

| Path | Used by | First published rows | Chapters |
| --- | --- | --- | --- |
| Additive | private corpora on OpenSearch (production) | coarse chapter rows (Phase A) | built **before** the first publication |
| Replace | every corpus on PostgreSQL (local development, rollback) | M0 text rows, one per page | background `structure` stage republishes the whole document (`scope_id="*"`), deleting the M0 rows |

`publish_coarse` in `memory_service.run` (`memory_service.py:158`) selects
the additive order. On that path the `structure` stage returns `skipped`
(`execute_structure_enrichment`, `scope_enrichment_service.py:136`), and
`success_finalizer` writes the scope rows and the initial directory at
baseline (`coarse_initial`).

Before a PDF is searchable on OpenSearch it waits for the sampled-page VLM
profile, the text scan, the asset probe, TOC recognition with calibration
and the null-page scan, Phase A, and rendering every page image
(`toc_before_publication`, `memory_service.py:166`). A scanned PDF also waits
for its page vectors (#632). A text PDF publishes with
`embedding_status: "pending"`, and the sweeper's `vector_repair` embeds it.

### Older rows on OpenSearch are kept

Publication only adds rows (ADR 0030); the replace path deletes the older
rows when it republishes a scope. On OpenSearch a newer result is stored as
an enrichment attempt next to the older rows. Rows of an attempt are served
while it is `writing` and after it is `published`
(`AdditiveVisibility.allowsChunk`, `additivevisibility.py:19`). Retrieval
hides an older row only inside one response (`_select_unreplaced_hits`,
`hydration/result_assembly.py:189`): only a row without an attempt id, only
when published rows of the same scope id are returned in the same response,
and a page row only when those rows cover all its pages. In practice:

- PDF and PPTX: a coarse chapter row is hidden only when the same response
  also returns Fine rows covering every page of the chapter, which is rare.
- Excel: the baseline row is one whole-sheet table and the refined rows are
  split tables, so the content test almost never matches.
- DOCX, Markdown, TXT, audio, video: baseline rows have no scope id (read as
  `"*"`) and the whole-file attempt uses `"whole-document"`, so they are never
  hidden.
- Agent `grep` and `read` by section path apply no hiding at all; both
  copies come back.

### Page vectors in title locating

Since #630 (v1.2.88) TOC anchor search, calibration and the null-page probe
take the union of text hits and page-image vector hits. The vector channel
is on only when `VISUAL_PAGE_QUERY_SETTING` is set:

- the PostgreSQL `structure` stage embeds every page of a PDF not marked
  scanned, then searches the stored vectors (`_visual_page_query`); scanned
  PDFs were embedded at M0;
- on OpenSearch the TOC runs before publication, and only documents without
  a native text layer are embedded first and searched in memory (#632,
  `page_vector_query.py`). A text PDF on OpenSearch runs its TOC on text
  only today (`_ensure_visual_page_query` returns for native text,
  `coordinator.py:122`).

A query-text embedding that still fails after its retries fails the TOC
(`_ensure_toc_profile` re-raises). This was already true of the stored-vector
search before #632 and happens only when the embedding service stays
unavailable. Not in this plan.

### Page images are eager

The first snapshot keeps every page image (decided 2026-10-28). M0 renders
every page once and copies the PNG unchanged into the result as
`page_citation_assets/page-<n>.png` (`_promote_page_citation_asset`,
`node_assembler.py:643`). Before Fine, Ask evidence for an unrefined page is
its text plus the page image (`evidence_compose._compose_unrefined_page_parts`),
`corpus.read` shows the image of a page without text, and Hipo shows the
saved page image.

### Where image and table rows come from

- PDF and PPTX: image and table rows are created only by Fine and full mode
  (`build_node_rows`, `node_assembler.py`), inside the same attempt as the
  page rows that link to them. M0 and coarse publish page rows only
  (`phase_a.py`); page images live in the page row's `page_assets`.
- PPTX video and audio: one row per media item, added at baseline with no
  scope id (`attach_presentation_media`); page rows link to it, and attempt
  rows reach it through the baseline fallback in `_hydrateAdditiveTargets`.
- Excel: the baseline is one table row per sheet with its group's scope id
  (`formats/excel/baseline.py`); refined tables link only to tables of the
  same group, because a group is the sheets that resolved formulas connect
  (`sheet_groups.py`).
- Whole-file tracks: the final parse produces its own image and table rows.

### When Fine starts

`promote_scopes_on_read` runs from `assemble_retrieval_results` (classic and
agent search results) and from the `read` tool. It queues a coarse scope the
first time any of its coarse page rows is returned, and retries a failed
scope with attempts left. Rows in state `text` never queue Fine. Whole-file
tracks (`chunk`, `media`) queue one whole-file final parse when any row is
returned; a DOCX without text queues it at baseline. A sheet group refines
when any of its sheets is returned.

### Background recovery

The sweeper (`sweep_progressive_enrichments_sync`) re-enqueues a structure
stage stuck at `text` only on the replace path (`scope_enrichments.py:837`),
and `execute_progressive_recovery` re-enqueues it only there too
(`scope_enrichment_service.py:1400`). On the additive path recovery looks
only at `vector_repair` (`_needs_progressive_recovery`,
`scope_enrichments.py:763`). Recovery repairs `vector_repair` pending pages
without waiting for the structure stage, so on the replace path a text PDF's
pages can be embedded both by the structure stage and by the repair.

### Existing status fields

- `document_metadata.enrichment_status`: `text | coarse | complete`. On
  OpenSearch a PDF never reaches `complete`: `publish_and_mark_refined`
  returns before the final-package step (`scope_refinement.py:381`).
- `document_metadata.progressive.stages`: `structure`, `vector_repair`,
  `finalization`, each `pending | running | complete | failed`.
- `document_scope_enrichments`: one row per coarse scope with `state`,
  `page_start/page_end` or `sheet_names`, `last_hit_at`, `refined_at`.
- `GET /v2/jobs/{id}` returns `snapshots`, and returns `enhancement` only
  outside private OpenSearch corpora (`result_projection.py:199`).

## Levels per format

| Format (track) | text | vector | coarse | Fine unit | Fine share |
| --- | --- | --- | --- | --- | --- |
| PDF with text layer (`page_memory`) | PyMuPDF page text | background, first step of the structure stage | background, after vectors | coarse page range | refined chapter pages / chapter pages |
| Scanned PDF (`page_memory`) | arrives with vector | before the baseline | background | coarse page range | refined chapter pages / chapter pages |
| PPTX (`page_memory`, via PDF) | slide text | background, first step of the structure stage | background, after vectors | coarse page range | refined chapter slides / chapter slides |
| Excel, CSV (`sheet`) | arrives with coarse | `not_applicable` | at baseline | sheet group | refined sheets / all sheets |
| DOCX (`chunk`) | LibreOffice pages + PyMuPDF text | `not_applicable` | `not_applicable` | whole file | 0% or 100% |
| Markdown, TXT (`chunk`) | regex headings, split text | `not_applicable` | `not_applicable` | whole file | 0% or 100% |
| Audio, video (`media`) | ASR transcript | `not_applicable` | `not_applicable` | whole file | 0% or 100% |

## Proposed changes

### A. Text first on both backends

Order for every progressive PDF and PPTX:

1. **Foreground**, the steps the replace path runs today up to the native
   baseline (`stop_after="native_baseline"`): sampled-page profile, text
   scan, OCR of pages whose native text is corrupt, every page image; a PDF
   without a native text layer also runs the asset probe and embeds every
   page. Publish one M0 text row per page. `job.completed` is sent here. The
   worker already marks this baseline `text` because no Phase A manifest
   exists (`success_finalization.py:385`).
2. **Background `structure` stage**, the existing one, now also on
   OpenSearch: embed the pages that have no vector yet (the vector level),
   then the asset probe, TOC recognition, calibration and the null-page scan
   with text plus the stored page vectors, then Phase A. Upload the Phase B
   inputs, publish the coarse chapter rows, delete the M0 rows (B), write the
   scope rows and the directory, send `job.document.directory_ready`.
3. **Fine**, unchanged except that it deletes the coarse rows it replaces (B).

The algorithms do not change. Their input does for one case: a text PDF on
OpenSearch runs its TOC on text only today (`coordinator.py:122`), and after
this change runs it on text plus stored page vectors, as the replace path
already does. Its TOC result can therefore differ from today's.

What changes:

1. `memory_service.run`: progressive always stops at the native baseline;
   `publish_coarse` and its branch are removed. Removed with it:
   `PageMemoryInput.uses_private_corpus` (`memory_service.py:74`) and its
   caller argument (`parse_execution.py:181`), `_attach_coarse_page_assets`,
   and the `retain_blackboard` parameter of `persist_phase_b_inputs`.
   `toc_before_publication` becomes "not progressive", so the in-memory
   vector search of #632 remains only for full mode.
2. `success_finalizer`: the `coarse_initial` branch is removed and the
   `structure` stage is queued on both paths.
3. `execute_structure_enrichment`: no longer skipped on OpenSearch. There it
   publishes the coarse rows as one additive attempt
   (`AdditivePublication.storeBody`, `writeIndex`, `complete`, as Fine does)
   instead of `ProgressivePublication`, which would rebuild the whole native
   build. The attempt id is the structure claim generation, and the
   publication row's `scope_id` is `"*"`, the scope the replace path uses
   for the same republish (its only reader, `_select_unreplaced_hits`, is
   removed in B). The replace path keeps its `scope_id="*"`
   republish.
4. A coarse attempt that fails is settled like a failed Fine attempt:
   `AdditivePublication.fail`, then `cleanup` of its records. Its rows stay
   in PostgreSQL but are no longer served. The retry claims a new generation
   and writes a new attempt.
5. The additive writer (`append_document_scope_content`) today overwrites
   every row's `scope_id` with the attempt's and marks page rows `refined`
   (`publication_scope_content.py:92`). For the coarse attempt it keeps each
   row's chapter scope id and `coarse` state. Fine attempts are unchanged.
6. Page images and PPTX media markers are inherited by page from the rows
   currently published: the M0 rows for the coarse attempt, the coarse rows
   for a Fine attempt. They are read before the older rows are deleted. This
   is the rule the replace path already uses (`load_revision_page_metadatas`);
   today the additive writer reads baseline rows of the same scope only
   (`publication_scope_content.py:145`), which after A no longer exist.
   "Published" here and below means rows without an attempt id plus rows of
   `published` attempts; rows of `writing` and `failed` attempts are left out.
7. Order inside the structure completion transaction: complete the coarse
   attempt, delete the M0 rows, write the scope rows, recompute
   `vector_repair` pending pages, capture the directory with
   `published_only=True` (M0 sections remain as empty sections, which
   additive reads already hide), send `directory_ready`.
   `write_coarse_scope_enrichments` today reads every page row of the
   revision (`scope_enrichments.py:192`); it reads published rows only, so
   neither M0 rows (one scope per page) nor rows of an earlier failed coarse
   attempt (stale chapters) become scopes.
8. Recovery covers the structure stage on both paths: the sweeper's
   `not additive` gate (`scope_enrichments.py:837`), the one in
   `execute_progressive_recovery` (`scope_enrichment_service.py:1400`) and
   the additive branch of `_needs_progressive_recovery`
   (`scope_enrichments.py:763`) all let a stuck or failed structure stage be
   re-enqueued, within the existing attempt limit. Without this a crashed
   structure stage on OpenSearch leaves the document at `text` for good.

#### Work done once

| Work | Runs | Reused by |
| --- | --- | --- |
| Page render | once, at M0 | the structure stage downloads `page_citation_assets/page-<n>.png` from the serving result prefix instead of rendering again (today `_generate_and_persist_page_embeddings` renders every page a second time) |
| Page embedding | once per page | the structure stage embeds only pages without a stored vector (`load_missing_document_page_embedding_pages`) and adds them with `upsert_document_page_embeddings`; scanned and text-less PDFs embedded at M0 are skipped page by page. Today it checks only `is_scanned`, so a text-less PDF not marked scanned is embedded twice, and it replaces all vectors |
| `vector_repair` | only after the structure stage is complete | `_needs_progressive_recovery` on both paths waits for `stages.structure == complete` before repairing, so the repair never embeds pages the structure stage is about to embed. It then handles only pages whose embedding failed |
| Sampled-page profile, text scan | once, at M0 | the structure stage resumes them from the persisted blackboard (`_resume_profile_from_m0_workspace`) |
| Asset probe | once | at M0 for PDFs without native text, in the structure stage otherwise; the `assets_probed` flag travels in the blackboard (`coordinator.py:184`) |
| TOC, calibration, null-page scan, Phase A | once, in the structure stage | Fine reads the Phase B inputs |

A TOC page that no TOC node claims is left out of every coarse row
(`_skeleton_pages`, `phase_a.py:589`), so its text is gone once the M0 rows
are deleted. The replace path already behaves this way after its republish,
and on OpenSearch such a page is never published today.

Hipo (checked in its repository): it handles `directory_ready` independently
of `job.completed` (`src/application/source-directory.ts`), and its reader
places the page rows of a baseline snapshot under the directory's chapters
by page number (`modules/reader/build-section-tree.ts`).

### B. The newer result replaces the older rows of its unit

When a unit's newer result is published, that unit's older rows are deleted
in the same completion transaction. This applies to the additive path; the
replace path already deletes.

| Format | Older rows | Newer result | Rows deleted |
| --- | --- | --- | --- |
| PDF, PPTX | M0 text rows | coarse attempt (structure stage) | every M0 page row |
| PDF, PPTX | coarse rows of a chapter | Fine attempt of that chapter | coarse page rows with that chapter's scope id |
| Excel, CSV | baseline tables of a group | refined group attempt | baseline table rows with that group's scope id |
| DOCX, Markdown, TXT, audio, video | baseline rows | whole-file attempt | every baseline row of the revision |

Never deleted: section rows (old and new rows share them by path, and
`DocumentChunk.section_id` is `ON DELETE SET NULL`); PPTX video and audio
rows (no scope id; new page rows link to them); Fine rows (the last level).

What changes:

1. **Every completion point deletes.** `AdditiveRetirement.complete` is
   called from `publish_and_mark_refined` (`scope_refinement.py:359`, PDF
   scopes and sheet groups), `_recover_interrupted_scope`
   (`scope_enrichments.py:1052`, sweeper) and `_settle_whole_file`
   (`chunk_enrichment_service.py:319`, normal and recovered whole-file), plus
   the new structure completion (A). The deletion runs before the directory
   is read: before `refresh_published_directory` in the first two, before
   `capture_initial_directory` in the structure completion (A, item 7).
   `_settle_whole_file` reads no directory; whole-file documents have none.
2. **OpenSearch rewrites the older build after a deletion.** Records are one
   per section and build: a section with no child sections is unit
   `<section_id>`, one with children is `<section_id>__self`
   (`score_units.py:147`, `:163`). Deleting rows can therefore change the
   unit of a section that keeps rows, and `writeBuild` only adds records and
   then requires the build's count to equal the new units
   (`opensearch.py:283`). After the deletion commits, the older build's
   units are recomputed from its remaining rows with the same compiler as
   `_prepareUnits`, records whose unit ids are gone are deleted (a new
   delete by build and unit ids through `_deleteMatching`), and the rest are
   written, with the epoch and serving checks `writeIndex` makes. A reader
   meanwhile drops a record whose rows are gone at hydration
   (`AdditiveVisibility.loadRows`). A failed rewrite is retried by the
   additive cleanup (`additivecleanup.py`), which today retries only failed
   attempts and archived documents, each through a `cleanup_after` time, and
   gains this case the same way.
3. **The baseline build's stored facts follow the deletion.** The baseline
   build is checked against four stored facts: the frozen lexical input
   (`JobResult.indexing_input_key`, an object in result storage),
   `LexicalBuild.unitCount`, `DocumentMapUnitIndex.unit_count` and the
   `DocumentMapUnit` rows with their tokens. The backend transition
   (`_verifyNative`, `_backfillNative`), backup (`backup_inventory.py`),
   restore admission (`restore_admission.py`) and the workload probe compare
   them. The new input object is written before the completion transaction,
   and the transaction switches the input key, checksum and size (after
   `LexicalInputRetention.assertRetained` on the new key, as
   `ProgressivePublication._activate` does) and updates the other three; the
   reference-aware `input_collector.py` collects the object no longer
   referenced. Otherwise a transition rewrites the deleted units from the
   frozen input and a restore is refused. A text PDF's baseline build has
   zero units after its M0 rows are deleted; the transition, backup and
   restore checks are tested with a zero-unit baseline. Attempt builds need
   no extra state: `preparePublishedInputs` rebuilds their units from the
   rows that remain, which item 2 keeps equal to their records.
4. **Page vectors keep their owners.** `_build_owner_chunk_by_page` reads
   baseline page rows only on additive publication
   (`page_embedding_index.py:184`); with the older rows gone a page would
   lose its owner, and `_remove_orphan_page_embeddings` deletes the vectors
   of pages without one, all of them when no owner is left
   (`page_embedding_index.py:220`). The owner map reads the published page
   rows (A, item 6). This covers `load_missing_document_page_embedding_pages`,
   `finish_progressive_stage` and `_repair_missing_page_embeddings`.
5. **Hiding code goes.** `_select_unreplaced_hits` and `_is_baseline_replaced`
   have nothing left to hide and are removed.

Behavior change: a caller holding an older row id gets nothing for it, as on
the replace path today: `GET` of one chunk by id returns 404, and an agent
`read` or `query_table` with an id from an earlier search reports an unknown
id.
An agent search is the exception, because it holds the ids it picked for
many seconds and its own read can start the refinement: before it returns,
`follow_replaced_chunks` points each deleted pick at the rows published at the
same section, else on the same pages, and logs a warning when there are none.

Checked and not affected: visual page discovery (joins any served page row by
page number), the small-corpus shortcut and the knowledge graph (read the
rows that exist), build snapshots (captured only for an old build when a
document moves to a new revision or is archived), Hipo citations and
reader (Hipo's own copy of the result package), image and table rows (see
"Where image and table rows come from"), and SAME-AS pointers (a Fine scope
assigns pages only among its own nodes, `run_single_scope_refinement`; coarse
rows' pointers are not resolved, because `read` skips unrefined pages).

### C. Two-thirds read coverage starts Fine

Only the `read` tool counts (decision 3). The count is deliberately simple
(decision 9):

1. **Pages read.** Each `read` records, per revision, the pages whose text it
   returned: for an unrefined page row the lit pages (`matched_page_nums`)
   when the read lit some, otherwise the row's pages (`read.py:268`); for a
   refined or text row its pages; for a sheet-group table its sheet name.
   They go in two tables (Alembic migration `a7c3e9f1b2d4`):
   `document_read_pages` (revision, page) and `document_read_sheets`
   (revision, sheet), keyed on both columns so a repeated read adds nothing. Reads of M0 text rows count too, so reads made before the
   chapters exist count toward them.
2. **Share.** A chapter's share is the read pages inside its range
   `page_start..page_end` divided by the range's length; a sheet group's is
   read sheets over its sheets. A page shared by two chapters counts for
   both. Pages a chapter's rows do not carry (an unclaimed TOC page) stay in
   its range; this is accepted.
3. Queue a scope only when its share exceeds the threshold. The threshold is
   a setting whose value is the approved 2/3. The share is checked on every
   `read` and when the structure stage writes the scope rows.
4. Set `last_hit_at` only when the threshold is crossed, so the recovery
   sweeper does not re-queue scopes below it.
5. After a scope has crossed the threshold, a later read retries a failed
   attempt as today.
6. Whole-file tracks queue their final parse on their first `read`
   (decision 4).
7. Remove Fine bookkeeping from `assemble_retrieval_results`; search results
   and cached responses no longer start Fine or a retry.

Update in the same change: the agent note `format_assets_not_refined_note`
(says `corpus.read` queues refinement), the Excel rule that one sheet hit
refines its group (single-sheet groups behave as before), the living-file
demo (`docs/design/living-file-plan.md`), ADR 0031 ("Retrieval now starts
enrichment for a unit it actually returned") and the acceptance test "the
first Ask hit starts enrichment for its chapter".

### D. One level record per revision

Store under `document_metadata.progressive.levels`, derived from facts that
already exist and updated where each stage settles. One function,
`refresh_progressive_levels`, recomputes the record from the stages and
scope rows; every settle point calls it in its own transaction:

```json
{
  "text": "ready",
  "vector": "ready | pending | not_applicable",
  "coarse": "ready | pending | not_applicable",
  "fine": {"refined_units": 12, "total_units": 30, "unit": "page"},
  "complete": false
}
```

- `vector` follows `stages.vector_repair` for `page_memory`.
- `coarse` follows `stages.structure` for `page_memory`; `ready` at baseline
  for `sheet`.
- `fine` counts the units inside refined scopes over the units inside all
  scopes: pages covered by chapter ranges for `page_memory` (so pages in no
  chapter never hold the share below 100%), sheets for `sheet`, and 0 or 1
  of 1 `file` for whole-file tracks.
- `complete` is true when every unit is refined (`refined_units ==
  total_units`), on both paths. It does not depend on a final snapshot,
  which OpenSearch never commits.

The ring for an end user (decision 10), driven only by this record:

| Ring | Meaning shown to the user | Record |
| --- | --- | --- |
| grey outline | searchable, being organised | `text` ready, `coarse` pending |
| green outline, empty | chapters ready | `coarse` ready (or `not_applicable`), `fine` 0 |
| green, partly filled | that share is refined in detail | fill = `refined_units / total_units` |
| full green with a check | fully refined | `complete` |

`vector` is not shown separately; it is part of "being organised".

Expose the record on `GET /v2/jobs/{id}` as `levels` for every corpus,
including private OpenSearch corpora, where `enhancement` stays hidden; and
in the agent `list_documents` output. `enrichment_status` stays for existing
readers.

## Implementation order

1. B, items 2–4 (OpenSearch rewrite of an older build, baseline build facts,
   page-vector owners) and the inheritance rule of A item 6.
2. A and B item 1 and item 5, together in one release. A alone would make
   coarse rows attempt rows, which `_is_baseline_replaced` never hides
   (`result_assembly.py:205`), so coarse and Fine rows would both be returned
   until the Fine deletion ships.
3. C.
4. D.
5. The documents listed below.

#### Documents to revise with the code

ADR 0030 (publication only adds rows; retrieval hides older rows; "the first
baseline consists of coarse chapter chunks"), ADR 0031 ("Progressive PDF and
PPTX ingestion first publishes coarse chapters"; the retrieval trigger, see
C), `GLOSSARY.md` ("Parsing Completion", "Document Baseline"),
`baseline-enrichment-publication.md` and its acceptance tests ("the first
published chunks are coarse chapter chunks").

## Decisions (user)

1. Page images stay eager (2026-10-28, kept 2026-12-15).
2. The sampled-page profile stays before the baseline (2026-12-15). It is one
   VLM call on at most ten sampled pages that returns `is_scanned` and the
   header/footer bands; M0 uses both.
3. Only `read` counts as "retrieved" for Fine (2026-12-15).
4. Whole-file tracks refine on their first `read`; the 2/3 rule applies only
   to coarse scopes (2026-12-15).
5. Large chapters may stay coarse (2026-12-15).
6. Revise the coarse-first contract documents together with the code
   (2026-12-15).
7. Only data placement and order change; TOC, calibration and null-page
   algorithms stay; PostgreSQL stays (2026-12-16).
8. One copy per unit on every format: a newer result deletes its unit's
   older rows (2026-12-16).
9. The 2/3 count uses the pages each `read` actually returned; it may be
   rough, and pages shared by two chapters need no special handling
   (2026-12-16).
10. Page vectors are computed once; nothing is done twice; the ring is
    designed for end users (2026-12-16).
11. The Demo Catalog is out of scope for now (2026-12-16).
