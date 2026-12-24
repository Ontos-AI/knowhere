# Rank page vectors by an in-row prefix

## Status

Accepted on 2026-12-24.

## Context

The visual channel compared a query with every page vector in its scope. A
3072-dimension half vector takes about 6 KB, so PostgreSQL stores it out of
line and reads it separately for each page. On production, a search over 103
documents and 41,194 page vectors took 37.5 seconds when the database cache was
cold and 1.4 seconds when it was warm. The statement limit is 30 seconds, and a
failed visual search fails the whole request.

The same query also parsed the metadata of every page chunk in scope to learn
which pages were visible. That took 5.4 seconds of the cold run.

The approximate (HNSW) index did not help. PostgreSQL never chose it, because
every search is limited to one owner, namespace and set of documents. Forced to
use it with iterative scans, two trial searches took 18 and 33 seconds and
returned none of the exact top five pages.

## Decision

- Each page vector row also stores the first 768 dimensions, in the row itself
  (`embedding_prefix`, storage `PLAIN`). The embedding model is trained so that
  leading dimensions work alone, and 768 is one of its
  [recommended sizes](https://ai.google.dev/gemini-api/docs/embeddings).
- A search ranks its scope by the prefix, then re-ranks the nearest
  `max(200, 20 × top_k)` pages by their full vectors. This is the re-ranking
  pattern in the [pgvector documentation](https://github.com/pgvector/pgvector#indexing-subvectors).
- Without section filters, chunk visibility is checked only for the documents of
  the nearest pages. If hidden pages leave too few results, the search runs again
  over visible pages only. Section filters still read the page list first,
  because only chunks know their section.
- A database trigger derives the prefix from the full vector. Writers do not set
  it, so no writer can leave the two out of step.
- The approximate index on the full vector is removed.

## Alternatives

- **One bit per dimension.** Smaller, but on production vectors an exact top-5
  page could rank as low as 20,539th, so re-ranking would have to read most of
  the scope.
- **The first 256 or 512 dimensions.** Smaller, but 100 candidates kept only
  61–97% and 89–100% of the exact top five.
- **Vector search in OpenSearch.** It adds a second store of page vectors to keep
  consistent with publication, and self-hosted deployments may run without
  OpenSearch.

## Consequences

- Less is read per search. On a synthetic database of production size (103,200
  vectors, 41,200 in scope, 2 CPU cores), old and new code returned the same
  pages for 12 queries. "Cold" means the database restarted with its files
  evicted from the operating system cache.

  | Top 10 pages | Before | After |
  | --- | ---: | ---: |
  | Cold search | 20.2–21.8 s | 2.0–2.9 s |
  | Blocks read by a cold search | 58,000 | 15,100 |
  | Warm search, median | 1.4 s | 0.35 s |

- Results are no longer guaranteed exact. On copies of production vectors, over
  five scopes of 1,720 to 39,843 pages and 30 queries each, 200 candidates kept
  every exact top-5 page and at least 99.8% of the top 20. The queries were built
  from stored page vectors, not from recorded user questions.
- Work still grows with the number of pages in scope, at about a quarter of the
  bytes per page.
- Changing the embedding model needs a new check that its leading dimensions work
  alone.
