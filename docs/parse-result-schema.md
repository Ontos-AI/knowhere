# Parse result schema

For agents that read a document Knowhere parsed: which files it has, what
their fields mean and how to get from one to the next. It covers both forms
of a result:

- the **result package** the cloud delivers as a ZIP;
- the **result folder** of a document parsed on this computer: the same
  package, with `progress.json` and the parser's own files beside it.

Fields a file has beyond the ones here are the parser's own.

## How to read a document

1. `progress.json` (result folder only): how far the parse has come.
2. `doc_nav.json`: the summary, the chapters and their paths. Read this
   before any text.
3. `chunks.json`: the text. Pick chunks by `path` instead of reading the
   whole file; it can be several MB.
4. `images/`, `tables/`: figures and tables the chunks name.

```bash
# chapters with their pages
jq -r '.chunks[] | select(.type=="page" or .type=="text") | "\(.metadata.page_nums | "\(first)-\(last)")\t\(.path)"' chunks.json
# text of one chapter and everything under it
jq -r --arg p "report.pdf/2 Method" '.chunks[] | select(.path==$p or (.path|startswith($p+"/"))) | .content' chunks.json
```

## Files

```text
{result}/
├── chunks.json              text, images and tables, one entry each
├── doc_nav.json             chapter tree and summaries
├── manifest.json            file name, counts, heading tree
├── images/                  figures cut out of the document
├── tables/                  tables as HTML
├── page_citation_assets/    whole-page images (cloud package only)
├── progress.json            result folder only
├── source.pdf               result folder of a PDF or PPTX only
└── published/, phase_b/, …  result folder only: the parser's own files; do not read or change them
```

`images/` and `tables/` exist only when the document has some.

`source.pdf` is a link to the original PDF, or the PDF a presentation was
converted to. A result folder keeps no page images, so its chunks have no
`page_assets`.

## `progress.json`

```json
{
  "track": "page_memory",
  "progressive": {
    "levels": {
      "text": "ready",
      "vector": "not_applicable",
      "coarse": "not_applicable",
      "fine": { "refined_units": 0, "total_units": 4, "unit": "page" },
      "complete": false
    }
  },
  "directory": [
    { "path": "report.pdf/1 Introduction", "title": "1 Introduction", "level": 1,
      "page_start": 7, "page_end": 10, "searched_out": false, "scope_id": "p7-10" },
    { "path": "report.pdf/2 Method", "title": "2 Method", "level": 1,
      "page_start": 10, "page_end": null, "searched_out": false, "scope_id": null },
    { "path": "report.pdf/3 Results", "title": "3 Results", "level": 1,
      "page_start": null, "page_end": null, "searched_out": false, "scope_id": null }
  ],
  "scopes": [
    { "scope_id": "p7-10", "scope_kind": "page_range", "state": "coarse",
      "page_start": 7, "page_end": 10, "sheet_names": null }
  ]
}
```

A document can be read from its first level on; later levels replace parts of
its chunks with better ones.

| `track` | Files | First result | Then | Refined |
|---|---|---|---|---|
| `page_memory` | PDF, PPTX | one chunk per page (`path` ends in `p{n}`) | its chapter tree in `directory`; the page chunks stay | a chapter's page chunks replaced by its subsections, figures, tables and summaries |
| `sheet` | XLSX, XLS, CSV, TSV | one table per sheet | same | tables split, with headers and summaries |
| `chunk` | Markdown, text, DOCX | the text by heading | same | the whole file parsed again, with figures and summaries |

| Field | Meaning |
|---|---|
| `directory[]` | PDF and PPTX: every title of the table of contents, in reading order. Empty before the tree is found and for a file without one. |
| `directory[].page_start`, `page_end` | The chapter's pages, subsections included. `null` until they are located: a printed table of contents gives the titles, and a title's page is searched for when someone asks. Slides and PDF bookmarks have their pages at once. |
| `directory[].searched_out` | `true` for a title without a page that several searches did not find: it is not searched again. |
| `directory[].scope_id` | The scope to refine for this chapter. `null` until its page and the page of the next title of its level are located. While no subsection of such a chapter has a page, the chapter and its subsections share one `scope_id`; locating a subsection divides it into smaller scopes, unless it is already refined. |
| `levels.coarse` | PDF and PPTX: `pending` before the chapter tree is found; `ready` when no title waits for its page; `not_applicable` while some do. A title inside a chapter whose range is known does not wait, and none does after `locate` has run over every title: the ones not found stay without pages, inside the scope before them. |
| `levels.fine` | How many pages, sheets or files are refined, out of those in `scopes`. |
| `levels.complete` | Everything is refined; nothing will change any more. |
| `scopes[]` | The parts that can be refined one at a time. Empty for `chunk` files. For a PDF it grows as chapters are located. |
| `scopes[].state` | `refined`, or `coarse` while it is not. |

**Finding a chapter's text.** Once refined, its chunks have `path`s under the
chapter's. Before that, by what `directory` says of it:

- `page_start` and `page_end`: read the page chunks from the first to the last.
- `page_start` only: where it ends is not known. Only its first page is known
  to be its own; it may go on after that, so say so when you use it.
- No pages, but a `scope_id`: a subsection inside its chapter's range.
- Neither: it is not located. Search the page chunks for its title.

A chapter whose first subsection starts on the same `page_start` has no text
of its own before it, and no `scope_id`: read it as that subsection.

To read one page, take every chunk whose `metadata.page_nums` has it, whatever
its `path`:

```bash
jq -r --argjson n 7 '.chunks[] | select((.type=="page") and (.metadata.page_nums | index($n))) | "\(.path)\n\(.content)"' chunks.json
```

**The scope of a chunk.** A refined chunk names it in `metadata.scope_id`. A
sheet's chunk matches its `metadata.sheet_name` against `sheet_names`. A
`chunk` file has the single scope `*`.

**Two chapters on one page.** The page belongs to the earlier chapter: its
page chunk stays until that chapter is refined, even when the later one
already is, so for a while the page's text is in both. Once the earlier
chapter is refined the page chunk is gone, and the page's text is in that
chapter's chunks, before their `[PAGE {N}]` line: a later chapter not refined
yet has its first page there.

**When to ask for refinement.** The page chunks have the full text, so they
answer most questions. Refine a chapter when you need its subsections, or
what is in its figures or tables.

## `chunks.json`

```json
{ "chunks": [ { "chunk_id": "…", "type": "page", "content": "…", "path": "…", "metadata": {} } ] }
```

| Field | Meaning |
|---|---|
| `chunk_id` | Identifies the chunk; `connect_to` names it. A refined part gets new ids. |
| `type` | `page` (PDF, PPTX) and `text` (other files) hold the document's text; handle them alike. `image`, `table`, and in presentations `video` and `audio`, hold one asset. |
| `content` | See below. |
| `path` | Where the chunk belongs. See [Paths](#paths). |
| `metadata` | See below. |

What `content` holds:

- `text`: the text of the section. `[images/…]` and `[tables/…]` in it mark
  where an asset stands.
- `page`: the text of the section's pages, without such marks. `connect_to`
  names the assets on them. Each page the chunk owns ends with a `[PAGE {N}]`
  line, also a page without text.
- `page` starting with `[SAME-AS {path} p{N}]`: two chapters meet on page N,
  and its text is in the chunk at `{path}`.
- `image`: title, description and `[images/…]`.
- `table`: the path of its HTML file, not its cells. Open `metadata.file_path`
  for the cells.

### `metadata`

Every chunk:

| Field | Meaning |
|---|---|
| `length` | Characters in `content` |
| `summary` | Summary; often empty before refinement. An empty summary does not mean empty content. |
| `page_nums` | Pages, counted from 1 from the start of the file, not the numbers printed on them. `[]` for files without pages. |
| `connect_to` | Links to other chunks |

Where they apply:

| Field | On | Meaning |
|---|---|---|
| `entities` | any | `[{ "text": "…", "type": "…" }]`: names and terms; for a table, its column headers with type `column` |
| `asset_title` | assets | Title of the figure or table |
| `file_path` | `image`, `table` | The asset's file, relative to the result |
| `original_name` | `image` | File name the image had in the source document |
| `asset` | assets | The same facts in one form for every kind of asset: `kind`, `title`, `summary`, `page_nums`, `region`, `ref` |
| `asset_region` | `image` | Where the figure stands on the page image, in pixels from the top left |
| `body_text_preview` | `page` | Start of the text without headers and footers |
| `page_assets` | `page` | Whole-page images (cloud package only): `page_num`, `artifact_ref` |
| `assets`, `hidden_page_nums` | `page` | Recordings on the slides; slides hidden in the presentation |
| `sheet_name`, `excel_range` | spreadsheet `table` | Where the table stands in the workbook |
| `column_headers`, `header_row_count`, `row_header_col_count`, `caption`, `satellites` | spreadsheet `table` | Its headers, and text found around it |

When the parser detects a single header row at the top of a flat CSV
with distinct, nonempty field names,
`row_header_col_count` is zero. `corpus.query_table` exposes each field separately
and leaves `row_header` empty. On older indexed copies, check for `header_row_count = 1`
and a positive `row_header_col_count`. That many leading fields are combined in
`row_header`. Reparse the original CSV and reindex it before filtering those
fields by name.

### `connect_to`

```json
{ "target": "chunk_id", "relation": "embeds", "ref": "[images/…]", "position": { "start": 0, "end": 0 } }
```

| `relation` | From → to |
|---|---|
| `embeds` | text → an asset that stands in it; `ref` is its mark. `position` says where the mark stands in `content`; `page` chunks have none |
| `related` | text → an asset on the same page |
| `embedded_by` | asset → the text it stands in |
| `derived_from` | table → a table its formulas read; `ref` is the formula |
| `derives` | table → a table whose formulas read it |

To get a section's assets, follow `embeds` and `related`.

## `doc_nav.json`

```json
{
  "file_name": "report.pdf",
  "top_summary": "…",
  "stats": { "total_chunks": 69, "page_chunks": 69, "max_depth": 2 },
  "sections": [
    { "title": "2 Method", "path": "report.pdf/2 Method", "level": 1,
      "summary": "…", "chunk_count": 4, "children": [] }
  ],
  "resources": { "images": [ { "path": "images/…", "summary": "…" } ], "tables": [] }
}
```

- `sections[].path` is the `path` of the chunks of that section. A section
  whose text is all in its children has no chunk of its own.
- `level` is the depth in the tree, not the printed heading number.
- `chunk_count` includes the sections below. A `page` chunk counts as its
  number of pages, so in a PDF or PPTX this is about how long the section is.
- A section titled `Root` holds what stands before the first chapter; `TOC`
  holds the pages of a table of contents.
- Images and tables are listed in `resources`, not in the tree.

## `manifest.json`

`source_file_name`, `processing_date`, `statistics` (the counts of
`doc_nav.json`) and `HIERARCHY`, the heading tree with titles only. Use
`doc_nav.json` to find your way. `processing` is about the parse, not the
document.

## Paths

```text
{file name}/{chapter}/{section}/…     page and text chunks, doc_nav sections
images/{name}                         image chunks
tables/{name}.html                    table chunks of PDF, PPTX, DOCX and Markdown
{file name}/{sheet}/{table title}     table chunks of a spreadsheet; the file is metadata.file_path
```

- A `/` inside a heading is written `∕`, so `/` always separates levels.
- A section and everything below it: `path` equals the section's, or starts
  with it followed by `/`.
- `chunks.json` is not always in the order of the tree. Sort by `page_nums`,
  or go by `path`.
