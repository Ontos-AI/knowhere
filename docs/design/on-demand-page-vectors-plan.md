# On-demand page vectors for electronic PDFs

## Problem

Every progressive PDF gets one image vector per page. A scanned or text-less
PDF is embedded at M0 (its baseline waits for it). Every other PDF and PPTX
is embedded by the `structure` stage before its TOC runs
(`_embed_pages_without_vectors`), and `vector_repair` embeds whatever that
left. The vectors serve two readers:

1. user retrieval: the visual channel of `hybrid_discovery`
   (`visual_discovery.py`) matches the query text against page images;
2. title locating since #630: TOC anchor search, calibration, recalibration
   and the null-page probe add the nearest page images to their text hits.

For a PDF with a text layer the whole-document embedding is the largest
per-page model cost of the structure stage, and the text layer already
finds most titles.

## Decision

- An **electronic PDF** (progressive, not scanned, has a native text layer,
  not converted from PPTX) keeps no page vectors: no M0 embedding, no
  structure-stage embedding, no `vector_repair`. User retrieval loses the
  visual channel for it (accepted, 2026-12-17). Its `vector` level is
  `not_applicable`.
- Scanned and text-less PDFs and PPTX keep every page embedded, as today.
- Title locating on an electronic PDF embeds pages **on demand**, from
  the page images M0 already stored:
  - TOC anchor search: the text scan still covers every page; the visual
    channel searches only the front window, pages
    `1 .. max(30, ceil(page_count * 10%))`.
  - Calibration, recalibration and the null-page probe: each round checks
    its text candidates first; only when none is left unrejected does it
    embed the pages of its own search scope and add their nearest pages.
  - The vectors are kept in the working file `phase_b/title_page_vectors.npz`
    with their model, so the next run that locates titles embeds only pages
    without one. They are not published and user retrieval does not read
    them. A page whose embedding failed is tried again by the next run.
  - A page is embedded at most once per run; concurrent callers reuse it. Embedding runs under one lock per document with the existing
    `PAGE_MEMORY_EMBED_CONCURRENCY`, so concurrent title searches never
    multiply the embedding concurrency.
- Full ingestion mode is unchanged: it never embeds a PDF with a text layer.

## Changes

| Place | Change |
| --- | --- |
| `shared/models/schemas/progressive_ingestion.py` | `PageVectorPlan = Literal["every_page", "on_demand"]`; `ProgressiveIngestionState.page_vectors: PageVectorPlan = "every_page"` (older revisions read as today). |
| `shared/services/jobs/progressive_ingestion.py` | `initialize_baseline_state(..., page_vectors)` stores the plan; `on_demand` starts `vector_repair` complete with no pending pages. |
| `shared/services/jobs/lifecycle/success_finalizer.py` | reads `progressive_page_vectors` from the job metadata and passes it on. |
| `shared/services/jobs/progressive_levels.py` | `vector` is `not_applicable` for `on_demand`. |
| `worker/page_memory/memory_service.py` | `_prepare_progressive_pages` decides the plan (`presentation_source` passed in) and returns it; `run` hands it to `build_coarse_text_dataframe`. |
| `worker/page_memory/phase_a.py` | `build_coarse_text_dataframe(page_vectors=...)`: rows of an `on_demand` document carry `embedding_status: "on_demand"` instead of `"pending"`. |
| `worker/document_ingestion/success_finalization.py` | writes `progressive_page_vectors` (`on_demand` when the page rows say so); missing pages ignore `on_demand` rows as before. |
| `worker/page_memory/scope_enrichment_service.py` | `_ClaimedScopeTarget.page_vectors` from the revision state; `execute_structure_enrichment` calls `_embed_pages_without_vectors` only for `every_page`; `_resume_profile_from_m0_workspace` takes the visual query and plan from the caller (`every_page`: stored-vector search; `on_demand`: the on-demand query plus `PAGE_VECTORS_ON_DEMAND_SETTING`); `_settle_coarse_structure` leaves `vector_repair` untouched for `on_demand`. |
| `worker/page_memory/page_vector_query.py` | shared nearest-page ranking; new `on_demand_visual_page_query`: downloads and embeds missing pages of the asked range under a gevent lock, then ranks in memory. |
| `worker/document_agent/manifest.py` | `PAGE_VECTORS_ON_DEMAND_SETTING`; comments of the visual settings updated. |
| `worker/document_agent/tools/find_toc_anchor_pages.py` | with the on-demand flag, the visual channel searches `[1, toc_visual_end_page(page_count)]`. |
| `worker/document_agent/structure/null_page_react.py` | `locate_title_start`: each round checks up to K text hits first; the page vectors are queried only when they are all rejected or there is none (see `toc-title-locate-unified-plan.md` section 4). |
| `worker/document_agent/coordinator.py` | docstring of `_ensure_visual_page_query`. |

## Upstream and downstream

- **Plan source.** Decided once at M0 from facts M0 has (`is_scanned`, text
  layer, presentation source); carried by the page rows to finalization,
  stored in the revision state, read back by the structure stage. Nothing
  re-derives it later, so M0 and structure cannot disagree.
- **Stages.** `vector_repair` of an `on_demand` revision is complete at
  baseline with no pending pages. The OpenSearch sweeper selects only
  pending/running/failed repairs and repairs only listed pending pages; the
  PostgreSQL recovery skips a complete repair; finalization's required
  stages are satisfied. The structure settle no longer recomputes coverage
  for it, so the empty table never turns into pending pages.
- **Retrieval.** Revisions without page vectors are skipped by the visual
  channel (`_has_visual_embeddings`); page-vector rebinding on publication
  finds no rows. No retrieval change.
- **Concurrency.** Pending TOC calibrations share `ctx.settings`, so they
  share one on-demand query and its cache. The lock bounds embedding to one
  batch per document at a time; ranking runs outside the lock.
- **Failures.** A page whose embedding fails after the provider retries is
  remembered as tried and left out of ranking, as M0 does. A download error
  raises, failing the stage like any storage error.
- **Unchanged.** Scanned, text-less and PPTX documents; full mode; the
  algorithms' order for documents with stored vectors; the text channel.

## Verification

- Contract tests: plan through finalization and state; levels; structure
  wiring for both plans; on-demand query (range, single embedding, lock,
  failure); TOC front window; text-first candidate order; settle keeps the
  repair complete.
- `make check`, worker and shared test suites.
- One real electronic PDF locally to coarse: TOC/sections as before, pages
  embedded only in the front window and searched scopes, `vector` level
  `not_applicable`, no rows in `document_page_embeddings`.

### Result (2026-12-17, local)

Electronic PDF: 154-page standard with a printed TOC (`job_d5d80875e5c8`).

- One on-demand embedding batch of 30 pages (the front window), 9 s. TOC
  anchor search: 2 text hits, 7 vector hits, anchors on pages 1-11.
- Calibration (offset 12, one recalibration) and title locating resolved every
  title from text, so no further page was embedded: 30 of 154 pages in all.
- The 124 coarse sections and their page ranges are identical to the earlier
  run that searched a vector for every page.
- Revision state: `page_vectors` `on_demand`, `vector_repair` complete with no
  pending pages, public `levels.vector` `not_applicable`. The worker wrote no
  `document_page_embeddings` rows (the local test DB's seeding trigger is the
  only writer there).
- Not exercised by this file: the vector fallback inside a calibration or
  null-page scope after all text candidates are rejected; covered by contract
  tests only.
