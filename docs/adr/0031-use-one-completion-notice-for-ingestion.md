# Use one completion notice for ingestion

## Status

Accepted on 2026-11-19. Updated on 2026-11-20 to use coarse chapters as the
first published baseline for progressive PDF and PPTX ingestion and
Parsing Complete as the single successful client-visible state in both modes.
Updated on 2026-12-16: progressive PDF and PPTX ingestion publishes page text
first on both backends and builds coarse chapters in the background; a unit
starts enrichment once `corpus.read` has returned more than a configured
share of it ([progressive parse levels](../design/progressive-parse-levels-plan.md)).
Updated on 2026-12-22: the background step finds the chapter tree only and
the page rows stay until a chapter is refined
([ADR 0033](0033-find-the-chapter-tree-at-ingestion-and-locate-pages-on-request.md)
supersedes the coarse-chapter parts of this decision).

Supersedes [ADR 0011](0011-complete-progressive-enrichment-automatically.md)
and [ADR 0014](0014-notify-both-progressive-completion-milestones.md).

This decision also supersedes the separate public completion milestones
in [ADR 0025](0025-separate-parsing-completion-from-search-readiness.md),
[ADR 0026](0026-publish-search-readiness-from-background-tasks.md), and
[ADR 0028](0028-select-webhook-events-on-a-single-callback-url.md).
The terminal initial ingestion failure policy supersedes
[ADR 0029](0029-keep-parsing-charges-and-allow-free-indexing-retries.md).

## Context

Those decisions treated progressive ingestion as one job with two caller-visible
milestones: a baseline, then automatic enrichment of every scope, including
scopes nobody retrieved. The second event, `job.enrichment.completed`, meant
the fully enriched package was ready.

An Agent read now starts enrichment for a unit once it has returned more
than a configured share of the unit's pages or sheets (2/3); a whole-file
unit starts on its first read. A unit read less than that stays on the
baseline. Full
enrichment of the document may never happen, so a second job completion has
nothing definite to announce.

The current PDF and PPTX worker publishes page text before chapter recognition.
A later structure task writes coarse chapters and the initial directory. Hipo
includes a Source in Ask after its initial result has synchronized and the
Source is ready. Waiting for coarse chapters gives the first Ask hit a
defined enrichment unit and makes the first result useful for navigation.

PDF and sheet scope recovery works from prior hits and claims. The current
whole-document path for text, Markdown, Word, and standalone audio and video
also [claims pending work from returned retrieval rows](https://github.com/Ontos-AI/knowhere/blob/51112729e6d1f596f95d4eaf306080b69796722a/packages/shared-python/shared/services/jobs/lifecycle/scope_enrichments.py#L399-L475).
Its [recovery check](https://github.com/Ontos-AI/knowhere/blob/51112729e6d1f596f95d4eaf306080b69796722a/packages/shared-python/shared/services/jobs/lifecycle/scope_enrichments.py#L614-L624)
skips untouched pending work and checks whether an outstanding claim can be
recovered.

## Decision

- **Both ingestion modes have one public success state.** Parsing Complete
  means the initial parsed body and its searchable index are available.
  Full ingestion publishes the full body. Progressive ingestion publishes
  the baseline body. Use `done` and `job.completed` for the outcome.
  Search and on-demand enrichment are ongoing capabilities of that Source.
- **Retry starts a new ingestion job.** Initial indexing must succeed before
  Knowhere reports Parsing Complete. A failure during parsing or initial
  indexing ends the job. Knowhere refunds any charge for an initial indexing
  failure once and withholds generated result files and links, even if storage
  retains the parsing output. Retry submits the original to a new job.
- **Progressive PDF and PPTX ingestion first publishes page text
  (2026-12-16).** Complete ingestion once the PyMuPDF page text and its
  index are searchable. A background structure stage embeds the pages that
  have no vector, recognizes the chapters, and publishes them as one attempt
  that replaces the page rows. Chapter chunks retain physical page or slide
  references. Reads of the page text count toward the chapters.
- **Progressive PDF and PPTX directory readiness has its own event.** Send
  `job.document.directory_ready` when the initial directory has committed.
  Hipo saves the initial directory during initial result synchronization.
  The directory event and the ingestion completion notice can arrive in
  either order.
- **Tree View refreshes its saved directory when opened.** Hipo renders
  the saved directory and checks for a newer version in a background
  request. The endpoint returns its result directly so the open tree can
  display the new directory as soon as Hipo saves it.
- **Brain moves use the synchronized initial result.** Once the Source is
  synchronized and the target Brain permits the move, the Source can move
  independently of any on-demand enrichment attempts.
- **Enrichment is on demand.** An Agent read that brings a unit's read
  share above the configured threshold starts enrichment of that unit;
  search results alone do not. Units read less stay on the baseline. Enrichment
  does not continue the ingestion job and does not emit
  `job.enrichment.completed`.
- **A unit has one running enrichment.** Its baseline remains eligible for
  retrieval during publication. A successful attempt produces one enrichment
  body for that unit. A later retrieval can start a retry while the unit has
  an attempt remaining. A completed attempt deletes the unit's older rows.
- **Different units run together.** Two units of the same document can enrich
  and publish independently. Index records become searchable as described in
  [ADR 0030](0030-search-baseline-and-enrichment-without-a-namespace-lock.md).
- **A quiet job does not start enrichment.** Recovery resolves interrupted
  claims and redelivers work already requested by retrieval. Hipo removes
  its separate enrichment retry action.
- **An interrupted attempt uses one attempt.** Recovery records success if
  the body is stored and the full index is searchable as defined in
  [ADR 0030](0030-search-baseline-and-enrichment-without-a-namespace-lock.md).
  For a confirmed incomplete write, failure cleanup removes the partial
  index records. The next retrieval returning the unit's baseline can start
  another attempt while attempts remain. After three failures and cleanup,
  later retrievals leave the unit on its baseline.
- **Record failed enrichment attempts in Knowhere.** Keep the Source ready
  and the ingestion outcome successful. Deliver `job.enrichment.failed`
  only to jobs that explicitly subscribe to it.

## Consequences

Callers that waited for `job.enrichment.completed` to refresh a final snapshot
no longer receive that event. The package available at the one notice is the
baseline package for progressive ingestion, and the complete package for full
ingestion. That package stays fixed. Later enrichment does not regenerate it.
Enrichment can change what retrieval returns while publication is underway.
The job's completion notice stays as it was.

The baseline remains eligible throughout a failed enrichment and its cleanup.
A later retrieval that returns that baseline can start another enrichment of
the unit while attempts remain.
