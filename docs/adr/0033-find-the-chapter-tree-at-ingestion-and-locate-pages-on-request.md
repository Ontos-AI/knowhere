# Find the chapter tree at ingestion and locate pages on request

## Status

Accepted on 2026-12-22.

Supersedes the part of
[ADR 0031](0031-use-one-completion-notice-for-ingestion.md) that builds coarse
chapters in the background for progressive PDF and PPTX ingestion. The rest of
ADR 0031 stands: one completion notice, enrichment on demand, one running
enrichment per unit.

## Context

After a progressive PDF or PPTX reached Parsing Complete, a background task
recognised its chapters, located the page of every title, and republished the
whole document as chapter rows that replaced the page rows.

Locating every title is the expensive half of that task. On real documents it
took 45 to 63 model calls for 440 to 580 pages; in production half of the runs
finished within 94 seconds and the slowest reached an hour. Most of those
pages are never read. The republish also rewrote text that was already
searchable page by page, and left a window in which the document had a
directory only once the whole task had finished.

## Decision

- **The page rows stay.** The text baseline's page rows are the document's
  content until a chapter is refined. No task rewrites them into chapter
  rows.
- **Ingestion finds the chapter tree and stops.** The background structure
  task recognises the table of contents and stores the tree. A title keeps a
  page only where finding the tree already gave one: PPTX, a PDF whose
  bookmarks pass the existing check. A document without a table of contents
  gets an empty tree and one unit for the whole file.
- **Pages are located on request.** `POST /v2/documents/{id}/structure/locate`
  locates the titles named by `section_ids`, or every title without one. One
  request runs for a document at a time. `GET` on the same path reports
  whether one is running. A title that three searches did not find is not
  searched again.
- **The directory has versions.** The tree's titles are sections of the
  directory from its first version: a located title lists the pages of its
  range, a title not yet located lists none. A locate request that changes
  the sections stores the next version. Each version sends one
  `job.document.directory_ready`.
- **Fine units follow the tree.** A chapter with a settled page range is a
  unit. Locating a title can divide a unit; a unit that is running or
  refined keeps its pages. Reads recorded against the page rows count toward
  a unit registered later.
- **A refined chapter replaces the page rows it owns.** A page two chapters
  share belongs to the earlier one. The pages a unit owns are computed once,
  when it is refined, and both publication backends delete by that record.
- **The agent tools describe what exists.** The outline lists the tree with
  each title's pages or `unlocated`. A listed title is read, and searched as
  a scope, through the page rows of its unit until that unit is refined: the
  pages from the title to its first subsection, or to the next title when it
  has none. Those reads count toward the unit like any read of its pages.
  A page refined with the chapter before is read through the refined rows that
  hold it, so the later title keeps its first page, given as a shared page
  is below, never with that chapter's text. A document without a
  tree is read by page. The note that told agents not to retry while
  structure was building is gone.
- **Naming a title gives what is its own.** This holds for a read of the
  title alone, a read with the titles below it, and a search inside it:
  - Both ends located: read with the titles below it, all of their pages.
  - No end page: its first page, or its unit when it has one, and a note
    that its end is not located. A later subsection is not added, even when
    it is located or refined: it is read by its own name.
  - First subsection on the title's own page, and no end page: the title is
    read as that subsection would be by its own name, whole with the titles
    below it once the subsection's range is known. Only the first subsection
    counts, not the first one that happens to be located.
  - No first page: not located, whatever is located below it.
- **Page images come for the pages a read names.** The profile judges whether
  a PDF or PPTX is scanned, and a read follows that alone. A title of a scanned
  document gives its summary (once refined) and page numbers, then the tables,
  figures, video and audio on it, and no text. A title of any other document
  gives its own text, its tables, figures, video and audio, and its page
  numbers. Neither attaches page images: a read gives the images of the pages
  its ref names in `pages`. Text never comes from another title: a page
  two titles share gives its own text, cut at the `[PAGE <n>]` line that ends
  each page a refined row owns (an old coarse row keeps it page by page), else
  one line naming the other title. A revision parsed before the profile's answer
  was kept reads as not scanned. One read gives at most 20,000 characters and
  continues with `nextCursor`, and at most 20 page images: the pages left over
  are listed, to be named again.
- **The status levels keep their values.** `coarse` is `pending` until the
  tree is found, `ready` once every title has a page, and `not_applicable`
  while a title waits for one. A revision is `complete` once every unit is
  refined and no title waits.

## Consequences

Ingestion no longer pays for locating titles nobody reads. A caller that needs
a chapter's page range asks for it and waits for the next directory version.

A document's directory can be incomplete indefinitely. Callers must treat a
title without pages as a title to search by name.

A revision whose tree has an unlocated title never reaches `complete` on its
own, even when every unit is refined.

A locate request that fails is not retried automatically; the caller sees the
request stop and no new directory version, and can ask again.

Documents already stored as chapter rows are unchanged: they are read and
refined as before. A revision still at the text baseline when this ships gets
the tree from the existing recovery sweep and never the whole-document
republish.

The whole-document chapter republish, its coarse publication attempt, and the
code that rewrote page rows into chapter rows are deleted.
