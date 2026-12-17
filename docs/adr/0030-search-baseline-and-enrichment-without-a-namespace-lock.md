# Search baseline and enrichment without a namespace lock

## Status

Accepted on 2026-11-19. Updated on 2026-11-20 to allow enrichment records
to become searchable as they are written and to define archival and cache
behavior during publication. Both representations retain their index records
and chunks. Retrieval applies best-effort exclusion to the response.
Eligible visual searches run in parallel with text search. Updated on
2026-12-16: a fully published newer result deletes the older rows of its
unit, so each unit keeps one copy and retrieval no longer hides older hits
([progressive parse levels](../design/progressive-parse-levels-plan.md)).

Supersedes the single active version, the namespace build list, and the
activation lock in
[ADR 0023](0023-keep-progressive-retrieval-on-one-published-version.md).
Page citations and retained baseline bodies from that decision still stand.
This decision replaces the publication transaction in
[ADR 0006](0006-atomically-publish-retrieval-serving-index.md) for this serving
path. Full enrichment publication allows result-level baseline hit exclusion.

## Context

Many documents publishing into one namespace contended for the same namespace
index row. Waiters failed after the admission budget, then retried by
rewriting a shared list of build IDs. The list existed so a namespace search
could exclude every record except the selected build of each document.

That protection answered two cases. The first is replacing an existing
document's parsed content. The second is making enrichment searchable while
the baseline is still searchable. The first case is not a supported
operation. The second remains a product requirement: after the baseline index
is written, that document can be retrieved before its enrichment finishes.

## Decision

- **Private ingestion publishes a new document.** The caller adopts the
  synchronized replacement and then archives the previous document.
  Demo Catalog ingestion retains its existing identity rules.
- **A document writes only its own index records.** Publication does not
  rewrite a namespace roster, manifest, or generation. One document's
  publication does not block another document or a retrieval. Retrieval takes
  no lock.
- **Existing and new documents share the same serving and publication paths.**
  Existing documents start with their currently published chunks and index
  records. Subsequent enrichment uses the same additive writer for all
  documents. Retrieval checks candidates against the document's current
  revision. Search uses the authorized namespace and request filters without
  enumerating all builds for that namespace. The two legacy records observed
  during rollout assessment can remain under the current-revision check.
- **Archival governs retrieval through document status.** Retrievals started
  after archival succeeds exclude the document from fresh and cached results.
  A retrieval already in progress may finish using bodies it read before
  archival committed. Maintenance deletes records by the exact `documentId`
  in its namespace index, including any left by concurrent writes. The same
  field identifies records for existing and newly published documents.
  Archival during initial indexing after parsing completes retains the
  existing `ABORTED` failure and `job.failed` event.
- **The baseline is searchable when its index write finishes.** For a new
  progressive PDF or PPTX, the first baseline consists of the PyMuPDF text of
  each page. Coarse chapters follow in the background as one attempt that
  replaces those page rows (2026-12-16).
- **Search both indexes in parallel when visual is eligible.** Text searches
  OpenSearch. Visual searches eligible PostgreSQL page vectors when allowed
  by the feature setting and request. Both channels apply the same visibility
  rules and merge their results regardless of the text hit count.
- **Enrichment is a second body and a second index beside the baseline
  until it completes.** There is no switch that withdraws the baseline index
  before the enrichment index is visible. The transaction that completes the
  enrichment deletes the older rows of its unit (2026-12-16).
- **Enrichment records become searchable as they are written.** Enrichment
  parses the whole unit and stores its body first, then writes its index in
  batches. The baseline stays eligible throughout publication. A PDF or PPTX
  unit is one baseline page range. A spreadsheet unit is one sheet group. Text,
  Markdown, Word, and standalone audio and video use the whole document.
- **Each unit grants publication to one attempt at a time.** Claim the unit
  in a short transaction before parsing and index writes. Publish each
  unit's records independently. Unit state determines eligibility for
  records from a superseded attempt, including writes that arrive after
  recovery has assigned a replacement attempt.
- **Publication keeps each hit's body and attachments stable.** A baseline
  hit and an enrichment hit can share a source path and resolve to different
  bodies. A unit publishes without rewriting its neighbors' chunk and page
  associations.
- **Full enrichment publication invalidates older cached results.** Repeated
  requests can reuse an unexpired result while publication is underway. Once
  the unit is fully published, new requests use a fresh search or a result
  computed with the completed publication available.
- **Cached results respect failed and superseded attempts.** A search or
  Agent read started after the attempt becomes ineligible excludes its
  hits. Late cache writes cannot restore their eligibility.
- **Recovery verifies the publication outcome after an interruption.** For
  an active document, a stored enrichment body and a complete set of
  searchable index records let recovery finish the same attempt and apply
  the cache invalidation. A confirmed incomplete write follows the failure
  path in [ADR 0031](0031-use-one-completion-notice-for-ingestion.md).
- **A completed unit keeps one copy (2026-12-16).** Completion deletes the
  unit's older rows in PostgreSQL, rewrites the native index records of the
  older builds without them, and switches the baseline build's retained
  input so an index rebuild does not restore them. Retrieval no longer omits
  baseline hits from the response. A reference to a deleted row no longer
  opens its body.
- **Baseline and enrichment coexist only while enrichment is written.** The
  chunk list can return both representations for a unit until its
  enrichment completes.

## Considered Options

- Keep a namespace build list and a short lock around changing it. Rejected.
  Documents publishing together still wait on that shared record, which is
  the failure this decision removes. The caller-owned new-document and delete
  path does not need the list, and enrichment is distinguished at assembly.
- Withdraw the baseline index, then make the enrichment index visible.
  Rejected. The gap is unnecessary because the baseline body is kept and both
  indexes can be searched.
- Hide a document until every enrichment unit finishes. Rejected. The
  baseline must be searchable before enrichment finishes.
- Release a whole enrichment unit in one step. Allowing partial enrichment
  hits alongside the baseline lets the existing search units remain
  independently ranked and avoids a separate visibility switch for the
  complete unit.
- Drop a whole baseline hit when any one of its pages has enrichment.
  Rejected. Adjacent units share a boundary page, so that rule removes the
  neighboring unit's remaining pages. Keeping the baseline hit, and showing
  the shared page twice, is the better result for an agent.
- Drop a baseline hit as soon as enrichment covering those pages is
  published. The baseline stays eligible when a query's actual results
  lack the replacement content.
- Clean up covered baseline indexes in the background. Rejected in 2026-11;
  adopted on 2026-12-16, in the completion transaction rather than a separate
  background lifecycle, because duplicate units cost search slots and the
  newer result carries the same page text.

## Consequences

The namespace stores one set of index records per completed unit. While an
enrichment is written, both representations can compete for candidate
slots.

A failed enrichment write leaves the baseline eligible. Failure cleanup
removes the failed attempt's index records. References already returned can
still open the stored bodies.

Index rebuild uses retained publication inputs to restore baseline and
fully published enrichment records; the baseline input holds only the rows
no completed unit replaced. Rollout waits for previous writes to settle.
