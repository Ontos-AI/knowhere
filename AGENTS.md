# Repository Instructions

## Branch Naming

Codex agents and contributors must create branches with this format:

```text
<type>/<user>/<description>
```

- `type` should be lowercase and should normally be one of:
  `feat`, `fix`, `refactor`, `chore`, `docs`, `test`, `perf`, `ci`, `build`,
  or `revert`.
- `user` should identify the human owner of the work, usually their GitHub
  username. Do not use a generic tool name such as `codex`.
- `description` should be short, lowercase, and kebab-case.

Examples:

```text
feat/alice/add-document-preview
fix/bob/chunk-position-range
refactor/chris/extract-chunk-converter
```

---

## Project Structure

```text
knowhereapi-main/
├── apps/
│   ├── api/          # FastAPI REST API (port 5005)
│   │   ├── app/
│   │   │   ├── api/v1/routes/   # Endpoint handlers
│   │   │   ├── services/        # Business logic (auth, ingestion, billing)
│   │   │   └── repositories/    # Data access layer
│   │   └── main.py              # Entrypoint, runs migrations on start
│   ├── worker/       # Celery worker for async document processing
│   │   ├── app/
│   │   │   ├── services/document_parser/  # All parser modules
│   │   │   └── services/workload/         # Celery task handlers
│   │   └── worker.py                      # Celery entrypoint
│   ├── web/          # Frontend (separate repo: knowhere-dashboard)
│   └── docs/         # Internal documentation
├── packages/
│   └── shared-python/shared/    # Shared library (pip: knowhere-shared)
│       ├── models/database/     # SQLAlchemy ORM models
│       ├── models/schemas/      # Pydantic request/response schemas
│       ├── services/retrieval/  # Core retrieval engine
│       ├── services/chunks/     # DataFrame → ChunkPayload conversion
│       ├── services/ai/         # LLM prompt service & AI client
│       ├── services/http/       # Public URL validation and outbound HTTP
│       ├── services/redis/      # Redis state, key language, and retry policy
│       ├── services/quota/      # Shared token-pool quota primitives
│       └── utils/               # Generic text, chunk, and API helpers
└── deploy/                      # Docker Compose & deployment scripts
```

> **SDKs live in standalone repos:**
> - Python SDK → [`Ontos-AI/knowhere-python-sdk`](https://github.com/Ontos-AI/knowhere-python-sdk)
> - Node SDK → [`Ontos-AI/knowhere-node-sdk`](https://github.com/Ontos-AI/knowhere-node-sdk)

---

## End-to-End Pipeline Overview

```mermaid
flowchart TB
    subgraph INGEST["① Document Ingestion (API)"]
        Upload["POST /v1/documents"] --> Job["Create Job + S3 Upload"]
        Job --> Queue["Celery Task Queue"]
    end

    subgraph PARSE["② Document Parsing (Worker)"]
        Queue --> Dispatch["parse_execution.execute_document_parse"]
        Dispatch -->|".pdf / .pptx"| PDF["page_memory.memory_service.run"]
        Dispatch -->|"other files"| Router["parse_service.checkerboard_parse_output"]
        Router --> DOCX["formats.docx.parser.parse_docx"]
        Router --> XLSX["formats.excel.table_parser.parse_xlsx"]
        Router --> MD["formats.markdown.parser.parse_md"]
        Router --> IMG["formats.image.parser.parse_image"]
        PDF --> DF["pd.DataFrame (PARSER_DF_COLUMNS)"]
        DOCX --> DF
        XLSX --> DF
        MD --> DF
        IMG --> DF
    end

    subgraph CONVERT["③ Chunk Conversion"]
        DF --> Converter["dataframe_chunk_converter.dataframe_to_chunks"]
        Converter --> Chunks["list[ChunkPayload]"]
    end

    subgraph PUBLISH["④ Publication (shared)"]
        Chunks --> Dedup["RetrievalPublicationService._dedup_chunks_by_content"]
        Dedup --> DocState["publish_document_state → Documents/Sections/Chunks"]
        DocState --> Graph["publish_document_graph → GraphNodes/GraphEdges"]
    end

    subgraph RETRIEVE["⑤ Retrieval (shared)"]
        Query["POST /v1|/v2 retrieval/query"] --> Pipeline["run_retrieval_query"]
        Pipeline --> Classic["classic_topk / small_corpus"]
        Pipeline --> Explore["agent_explore"]
        Explore --> Cursor["AGENT_EXPLORE_HARNESS=cursor_sdk"]
        Explore --> Own["AGENT_EXPLORE_HARNESS=openai"]
        Classic --> Channels["map_unit_discovery: path+content BM25 -> RRF (OpenSearch; PostgreSQL when self-hosted)"]
        Channels --> Rank["rank_retrieval_candidates"]
        Cursor --> Tools["corpus.* tools + harness.run_episode"]
        Own --> Tools
        Rank --> Assemble["assemble_retrieval_results"]
        Tools --> Assemble
        Assemble --> Results["Cited Evidence Results"]
    end
```

---

## Stage ②: Document Parsing Pipeline

### Entry Point

`apps/worker/app/services/document_ingestion/parse_execution.py` →
`execute_document_parse()` picks the parser by `parse_track` and ingestion mode:

1. **page_memory** (`.pdf`, `.pptx`, both modes) → `page_memory.memory_service.run`.
   It profiles the PDF via `profiling.doc_profiler.profile_document()`, which uses
   `document_agent` as the single PyMuPDF feature source, then runs VLM coarse
   classification with three fields: `category` (IPTC Media Topics top-level codes
   from the numbered list in `profiling/domain_taxonomy.py`, multiple allowed),
   `category_label` (open short phrase, for example `Financial Prospectus`), and
   routing-only `routing_category` (`atlas/scanned/slides/generic`). Slide decks
   first run `document_agent.page_screen`, which screens every page image for
   TOC and divider pages (`blackboard.page_screen`), then take the
   slide-structure route, which uses those pages as its candidates. Other PDFs
   are not screened; they take TOC extraction, which finds TOC pages by page
   text keywords and page-image vectors.
2. **Progressive baselines** for sheet, chunk (`.docx/.md/.txt`) and media.
3. **Everything else** → `document_parser/parse_service.checkerboard_parse_output()`,
   which routes by file extension, post-processes images (cleans unreferenced
   images, compresses PNG→JPG) and returns typed parse output with task-local
   artifact paths.

The page-memory page limit (`page_memory_config.max_pages`) is checked at worker
admission, before billing; a file whose page count cannot be read is rejected
there too.

### Parser Routing Table

| Extension | Parser Module | Strategy |
|:---|:---|:---|
| `.pdf` | `page_memory.memory_service.run` | v1/v2 both use the page-memory pipeline (M0 → coarse → fine). MinerU is an optional fine-stage text extractor, default off. |
| `.docx` | `formats.docx.parser.parse_docx` + `convert_doc2dics` | OXML iteration → heading detection → hierarchical tree |
| `.doc` | `conversion.legacy_converter.doc_to_docx` → `.docx` pipeline | LibreOffice headless conversion first |
| `.pptx` | `page_memory.presentation_media.separate_presentation_media` → `page_memory.normalizer.normalize_to_pdf` → page-memory | Embedded audio/video is separated first (transition and animation sounds are not media and are left alone): each distinct recording is transcribed (Fun-ASR) when it has audio; media bytes and `embedded_media/manifest.json` go to `results/{job_id}/embedded_media/`, hidden slides are made visible, and the slim package converts to PDF. Then the same page-memory pipeline as PDF, plus one `video`/`audio` chunk per media item. Billed as slides plus each distinct recording at the audio/video rate; each recording is checked against the tier duration cap. |
| `.xlsx` | `formats.excel.table_parser.parse_xlsx` | `parse_track=sheet`. Sheets are grouped by resolved cross-sheet formulas; each group is LUNA-split, header-detected and formula-linked as one unit. Progressive: `formats.excel.baseline` publishes one coarse table per sheet (no LLM) and a retrieval hit refines its whole sheet group (`enrich_sheet_group_scope`) |
| `.xls` / `.csv` / `.tsv` | `formats.excel.normalize.normalize_table_source` → `.xlsx` pipeline | LibreOffice / delimited-text conversion first |
| `.md` | `formats.markdown.parser.parse_md` | Markdown heading parsing + LLM summaries |
| `.txt` | `formats.text.parser.parse_texts` → Markdown parser | Read lines then route to MD parser |
| `.png/.jpg` | `formats.image.parser.parse_image` | VLM image description + OCR |
| audio / video (`MEDIA_SOURCE_EXTENSIONS`) | `formats.media.parser.parse_media` | Fun-ASR transcript split into timestamped, speaker-labelled text chunks, then chapters. A recording with no speech (music, silence, or no audio track) is one text chunk over its whole length: `[video\|audio: file name · mm:ss · no speech]`. Presentation recordings are transcribed by the same `formats.media.speech.transcribe_media_file` |

### Heading Detection: `structure.layout_parser.pred_titles()`

The core hierarchical recognition module. Determines heading levels using:

1. **TOC-first**: If a DOCX TOC exists (`structure.toc_parser.build_docx_toc_hierarchies`),
   use it as ground truth for heading levels.
2. **Regex patterns**: Match numbered headings like `1.2.3`, `第X章`, `（一）`.
3. **LLM smart parse**: When `smart_title_parse=True`, send candidate headings
   to the hierarchy model (`HIERARCHY_LLM_MODEL` or `NORMOL_MODEL`) for level
   assignment.
4. **Font clustering (optional `layout.json`)**: K-means on span heights from
   a nearby `layout.json` to group headings into 5 discrete tiers.

### DOCX Parsing Deep Dive: `formats/docx/parser.py`

```mermaid
flowchart LR
    A[load_file_bytes] --> B[iter_block_items]
    B --> C{Element Type}
    C -->|CT_P| D[Paragraph + Images]
    C -->|CT_Tbl| E[Table + Cell Images]
    C -->|sdt| F[TOC Detection]
    D --> G[pred_titles → heading levels]
    G --> H[Build hierarchical tree]
    E --> I[table2html → HTML]
    H --> J[get_leaf_dics → flatten]
    J --> K[postprocess_leaf_dics → LLM summaries]
    K --> L[convert_doc2dics → DataFrame]
```

Key logic in `parse_docx()`:

- **`iter_block_items()`**: Iterates OXML body elements, yielding
  `(ele_num, content, label, meta)` tuples. Labels: `PTXT`, `TABLE`,
  `IMAGE`, `TOC-AREA`.
- **Heading stack**: Maintains `headings_stack` with `{heading, content[], level}` 
  dicts. New headings pop the stack to their parent level.
- **Image dedup**: Uses `perceptual_hash()` for document-level visual dedup.
  Cached in `_seen_images` dict.
- **Table handling**: `table2html()` converts python-docx Table to HTML with
  accurate `rowspan`/`colspan` via direct OXML inspection.

### PDF Parsing: page-memory pipeline

```mermaid
flowchart LR
    PDF[normalize_to_pdf] --> Profile["profile_document stop_after=native_baseline"]
    Profile --> M0[M0 text or visual baseline]
    M0 --> Coarse["coarse: TOC + calibration + skeleton"]
    Coarse --> Fine["fine per scope: summary + M0 text"]
    Fine -.->|"fine_text_extractor on"| Extract["vlm transcribe, rapidocr or mineru"]
    Extract -.-> Overwrite[overwrite M0 page content]
```

### LLM Models Used

| Task | Config Key | Default Model |
|:---|:---|:---|
| Text/table summarization | `NORMOL_MODEL` | `deepseek-flash` |
| Heading hierarchy recognition | `HIERARCHY_LLM_MODEL` | Falls back to `NORMOL_MODEL` |
| Image description / OCR / classification (VLM) | `IMAGE_MODEL` | `deepseek-flash` |
| Page-memory chart/table bbox (VLM) | `ASSET_MODEL` | Follows `IMAGE_MODEL` when empty |
| PDF coarse classification | `IMAGE_MODEL` | `deepseek-flash` |

---

## Persisted Document Corpus Schema (On-Disk Output)

After parsing and chunk conversion, results are persisted to `~/.knowhere/{corpus_name}/`.
This on-disk structure is the **authoritative persisted format** — the intermediate
DataFrame is an internal detail. Below is the complete schema.

### Corpus-Level Directory Layout

```text
~/.knowhere/{corpus_name}/
├── knowledge_graph.json           # corpus-wide graph: file metadata + cross-doc edges
├── {source_file_name}/            # One directory per ingested document
│   ├── chunks.json                # All parsed chunks for this document
│   ├── doc_nav.json               # Hierarchical navigation tree for agentic retrieval
│   ├── manifest.json              # Parse metadata + full heading hierarchy
│   ├── {source_file_name}.zip     # Archived original + parsed assets
│   ├── images/                    # Extracted image assets (PNG/JPG)
│   ├── tables/                    # Extracted table assets (HTML)
│   ├── preds_3_llm_base.csv       # Debug: heading predictions (base LLM pass)
│   ├── preds_4_llm_final.csv      # Debug: heading predictions (final LLM pass)
│   ├── preds_5_final_output.csv   # Debug: final parser DataFrame output
│   └── toc_hierarchies.json       # Debug: extracted TOC structure (DOCX only)
```

### `knowledge_graph.json` — Corpus-Wide Graph

```json
{
  "version": "2.0",
  "corpus_id": "test-corpus",
  "stats": { "total_files": 3, "total_chunks": 364, "total_cross_file_edges": 0 },
  "files": {
    "AI_Security_Report.docx": {
      "chunks_count": 155,
      "types": { "image": 13, "table": 1, "text": 141 },
      "top_entities": ["organization:openai", "person:sam altman", "location:san francisco"],
      "top_summary": "This document includes: Legal Notice, Foreword, 1. Overview, ...",
      "created_at": "2026-05-09T09:14:12.422208+00:00"
    }
  },
  "edges": []
}
```

| Field | Description |
|:---|:---|
| `files.{name}.top_entities` | Distinct typed entities across all chunks as `type:text` (used for cross-doc edge scoring) |
| `files.{name}.top_summary` | Auto-generated outline of top-level headings (injected by `load_nav_top_summary()`) |
| `edges[]` | Cross-document edges with `{source, target, weight, shared_entities}` when entity overlap ≥ 0.8 |

### `chunks.json` — Per-Document Chunk Records

The core persisted data. Contains `{"chunks": [...]}` — an ordered array of
chunk objects. Three chunk types exist:

#### Text Chunk

```json
{
  "chunk_id": "d88e4c47-3c48-5bdf-b849-693c00453021",
  "type": "text",
  "content": "AI Security Report\n\nThe image displays a tech theme...\n[images/image-1 ai_model.png]\n",
  "path": "test_kb/AI_Security_Report.docx/1. Overview/1.1 Key Findings",
  "metadata": {
    "length": 220,
    "summary": "",
    "page_nums": [],
    "entities": [{ "text": "AI Security Report", "type": "organization" }],
    "connect_to": [
      {
        "target": "2e2beffc-90b2-5429-8ee7-3c49260a1204",
        "relation": "embeds",
        "ref": "[images/image-1 ai_model.png]",
        "position": { "start": 109, "end": 135 }
      }
    ]
  }
}
```

#### Image Chunk

```json
{
  "chunk_id": "2e2beffc-90b2-5429-8ee7-3c49260a1204",
  "type": "image",
  "content": "\nThe image displays a tech theme...\n[images/image-1 ai_model.png]\n",
  "path": "images/image-1 ai_model.png",
  "metadata": {
    "length": 121,
    "summary": "image-1\nThe image displays a tech theme...",
    "page_nums": [],
    "file_path": "images/image-1 ai_model.png",
    "connect_to": [
      { "target": "d88e4c47-3c48-5bdf-b849-693c00453021", "relation": "embedded_by" }
    ]
  }
}
```

#### Table Chunk

```json
{
  "chunk_id": "a5c3d644-479a-51f9-9a54-ff6789c1f6e8",
  "type": "table",
  "content": "<table border='1'><tr><td>Architecture Layer</td><td>AI Capabilities</td></tr>...</table>",
  "path": "tables/table-1 ai_architecture.html",
  "metadata": {
    "length": 488,
    "summary": "table-1\nThe table shows the architecture layers...",
    "page_nums": [],
    "file_path": "tables/table-1 ai_architecture.html",
    "entities": [
      { "text": "Architecture Layer", "type": "column" },
      { "text": "AI Capabilities", "type": "column" }
    ]
  }
}
```

#### Chunk Field Reference

| Field | Type | Description |
|:---|:---|:---|
| `chunk_id` | `str` | Deterministic UUID5 hash; see [Deterministic Chunk IDs](#deterministic-chunk-ids) |
| `type` | `str` | `"text"` / `"image"` / `"table"` / `"page"` / `"video"` / `"audio"` |
| `content` | `str` | Raw text, VLM description + asset ref, or HTML `<table>`. A refined `page` chunk ends each page it owns with a `[PAGE <n>]` line (also a page without text), after that page's video/audio lines, so one page can be cut out; search text drops these lines |
| `path` | `str` | Hierarchical path: `{kb}/{file}/{section1}/{section2}/...` for text; `images/...` or `tables/...` for assets |
| `metadata.length` | `int` | Character count of content |
| `metadata.summary` | `str` | LLM summary (images/tables: `"image-N\n{description}"`) |
| `metadata.entities` | `list[{text, type}]` | Typed entities extracted from content or asset VLM/LLM analysis; Excel tables without LLM entities use their column headers (`type: "column"`) |
| `metadata.page_nums` | `list[int]` | Source page numbers (PDF only) |
| `metadata.file_path` | `str` | Relative asset path for images/tables |
| `metadata.connect_to` | `list[ConnectionValue]` | Cross-chunk relations (body↔image/table embeddings) |
| `metadata.connect_to[].target` | `str` | Target chunk_id |
| `metadata.connect_to[].target_document_id` | `str` | Reserved for cross-document targets; omitted for same-document edges |
| `metadata.connect_to[].relation` | `str` | `"embeds"` (body → inline asset), `"embedded_by"` (asset → owning body), `"related"` (same-page body → asset); `"cross_doc_entity"` / `"intra_doc_ref"` are reserved and not generated yet |
| `metadata.connect_to[].ref` | `str` | Original reference string: `"[images/image-1.png]"` |
| `metadata.connect_to[].position` | `{start, end}` | Character offset of the reference in content |
| `metadata.asset` | `AssetDescriptor` | Image/table: derived when served (`origin` `extracted`, `ref` `{kind: artifact, path}`). Video/audio: stored on the chunk, the same descriptor its page carries. Fields: `asset_id`, `kind`, `origin`, `title`, `summary`, `page_nums`, `region`, `content_type`, `size_bytes`, `checksum_sha256`, `duration_ms`, `ref` |
| `metadata.assets` | `list[AssetDescriptor]` | Page chunks only: the page's video/audio separated from a presentation (`origin` `embedded` or `linked`, `title` = the shape name or alt text, usually the inserted file name and possibly empty or meaningless, `summary` empty, `duration_ms`, `ref` `{kind: artifact, path: embedded_media/...}` or `{kind: external, url}`). The content has one `[video\|audio: title · mm:ss · asset:{asset_id}]` line per item, just before the `[PAGE <n>]` line of the first page it is on (at the end of a row without page lines), and `connect_to` has an `embeds` edge to each item's chunk. Inherited by restructured page chunks like `page_assets`; signed as `url` with `include_asset_urls` |
| `metadata.page_texts` | `list[{page_num, text}]` | Old coarse page chunks only (written before chapters were refined on request): each page's text in page order. A page shared with an earlier skeleton holds a `[SAME-AS <owner path> p<page>]` pointer, as refined nodes do, and the content repeats that pointer. Retrieval narrows a coarse hit to the pages the query lit (`matched_page_nums`): their images, their text with each page's media marker after it, and their media |
| video/audio chunks | — | One per presentation media item: `chunk_id` = `asset_id`, `path` `embedded_media/{asset_id}` (parked at Root, placed by the embedding page), content = marker line (title, duration, asset id), then the timestamped speaker-labelled transcript (`[00:00:00–00:00:04] S1: …`; none when the track is music or silence, which Fun-ASR reports as `ASR_RESPONSE_HAVE_NO_WORDS`); `connect_to` has one `embedded_by` edge per embedding body chunk, rebuilt after each scope publish. They have no `scope_id`, survive scope and whole-document republishes, and are not `chunk_types` retrieval filter values. The map-unit index counts their text with the embedding page, as it does Root-parked images and tables. Retrieval returns them with their page: the page's evidence replaces each marker line with marker, signed link and transcript, and `results` lists the media rows after the page, scored as the page. Retrieval hits and document chunks carry `asset_url` from `metadata.asset.ref` (signed embedded copy, or the external link) |
| `metadata.hidden_page_nums` | `list[int]` | Page chunks only: pages that were hidden slides in the source presentation |

### `doc_nav.json` — Hierarchical Navigation Tree

Used by agentic retrieval for 2-level section browsing. Structure:

```json
{
  "version": "1.0",
  "file_name": "AI_Security_Report.docx",
  "stats": { "total_chunks": 155, "text_chunks": 141, "image_chunks": 13, "table_chunks": 1, "max_depth": 4 },
  "sections": [
    {
      "title": "1. Overview",
      "path": "test_kb/AI_Security_Report.docx/1. Overview",
      "level": 1,
      "summary": "This section covers: 1.1 Key Findings, 1.2 Recommendations",
      "chunk_count": 6,
      "children": [
        {
          "title": "1.1 Key Findings",
          "path": "test_kb/.../1. Overview/1.1 Key Findings",
          "level": 2,
          "summary": "This section covers: Supply Side Perspective, Demand Side Perspective...",
          "chunk_count": 4,
          "children": [...]
        }
      ]
    }
  ],
  "resources": {
    "images": [{ "path": "images/image-1 ai_model.png", "summary": "image-1 The image displays a tech theme..." }],
    "tables": [{ "path": "tables/table-1 ai_architecture.html", "summary": "table-1 The table shows..." }]
  }
}
```

### `manifest.json` — Parse Metadata & Heading Hierarchy

```json
{
  "version": "2.0",
  "job_id": "AI_Security_Report.docx",
  "source_file_name": "AI_Security_Report.docx",
  "processing_date": "2026-05-09T07:46:00.395048Z",
  "statistics": { "total_chunks": 155, "text_chunks": 141, "image_chunks": 13, "table_chunks": 1 },
  "HIERARCHY": {
    "Root": {},
    "1. Overview": {
      "1.1 Key Findings": { "Supply Side Perspective": {}, "Demand Side Perspective": {} },
      "1.2 Recommendations": {}
    },
    "2. History of AI in Cybersecurity": { "...": {} }
  }
}
```

The `HIERARCHY` field is a nested dict representing the full heading tree
discovered by `structure.layout_parser.pred_titles()`. Each key is a heading title;
its value is a dict of child headings (empty `{}` for leaf nodes).

### Intermediate DataFrame (`PARSER_DF_COLUMNS`)

Parsers internally produce a `pd.DataFrame` with the columns defined in
`document_parser/support/parser_rows.py`:
`content, path, type, length, summary, know_id, tokens, connectto, addtime, page_nums, entities, asset_title, extra_metadata`.
This is converted to `ChunkPayload` objects via `dataframe_chunk_converter.dataframe_to_chunks()`
before persisting to `chunks.json`. The DataFrame is a transient internal format;
debug CSVs (`preds_*.csv`) are saved alongside for troubleshooting.

---

## Stage ④: Publication — Database Schema

### Core Tables

#### `documents`

| Column | Type | Description |
|:---|:---|:---|
| `document_id` | `String(36)` PK | `doc_{uuid_hex[:12]}` |
| `user_id` | `Text` FK → `user.id` | Owner |
| `namespace` | `String(255)` | Isolation scope (default: `"default"`) |
| `status` | `String(32)` | `active` / `archived` |
| `current_job_result_id` | `String(36)` FK | Points to active revision |
| `source_file_name` | `Text` | Original filename |

#### `document_sections`

| Column | Type | Description |
|:---|:---|:---|
| `section_id` | `String(36)` PK | `sec_{uuid_hex[:12]}` |
| `document_id` | FK → `documents` | Parent document |
| `job_result_id` | FK → `job_results` | Revision |
| `parent_section_id` | FK → self | Parent section (tree structure) |
| `section_path` | `Text` UNIQUE(doc+rev+path) | `"file.docx / Chapter 1 / Section 1.1"` |
| `section_title` | `Text` | Heading text |
| `section_level` | `Integer` | Depth in hierarchy (1-based) |
| `summary` | `Text` | Section summary |
| `sort_order` | `Integer` | Display order |

#### `document_chunks`

| Column | Type | Description |
|:---|:---|:---|
| `id` | `String(36)` PK | `dchk_{uuid_hex[:12]}` |
| `chunk_id` | `String(64)` | Deterministic hash; a refined scope of a document uses its own row id |
| `document_id` | FK → `documents` | Parent document |
| `section_id` | FK → `document_sections` | Parent section |
| `chunk_type` | `String(64)` | `text` / `image` / `table` / `page` / `video` / `audio` |
| `content` | `Text` | Chunk content (text/HTML) |
| `content_search_text` | `Text` | Pre-tokenized for BM25 content channel |
| `path_search_text` | `Text` | Pre-tokenized for BM25 path channel |
| `term_search_text` | `Text` | Pre-tokenized for term/grep channel |
| `source_chunk_path` | `Text` | Original parser path |
| `file_path` | `Text` | Asset reference (`images/x.jpg`) |
| `chunk_metadata` | `JSON` | Summary, entities, connect_to, etc. |
| `sort_order` | `Integer` | Display order |

#### `graph_nodes`

| Column | Type | Description |
|:---|:---|:---|
| `node_id` | `String(128)` PK | `doc:{document_id}` |
| `node_kind` | `String(32)` | `document` (only doc-level nodes) |
| `owner_document_id` | FK → `documents` | Source document |
| `properties` | `JSON` | `{source_file_name, top_entities, chunks_count, types, top_summary}` |

#### `graph_edges`

| Column | Type | Description |
|:---|:---|:---|
| `edge_id` | `String(160)` PK | `related:{doc_a}<->{doc_b}` (sorted pair) |
| `edge_kind` | `String(32)` | `related` |
| `source_node_id` / `target_node_id` | FK → `graph_nodes` | Connected docs |
| `weight` | `Float` | Typed-entity overlap score (≥ 0.8 threshold) |
| `properties` | `JSON` | `{edge_basis, shared_entities, connection_count}` |
| `is_directed` | `Boolean` | Always `False` for related edges |

### Publication Logic

`RetrievalPublicationService.publish_document_state()`:

1. **Dedup**: Cross-document content-hash dedup via `_dedup_chunks_by_content`.
2. **Section tree**: Builds `DocumentSection` tree from chunk paths, creating
   ancestor sections top-down.
3. **Search text**: Generates 3 search text channels per chunk:
   - `content_search_text`: Tokenized content + summary
   - `path_search_text`: Tokenized file name + section path + summary
   - `term_search_text`: Raw content + path for substring grep
   The scored index is built separately by `services/retrieval/lexical/`, in the
   selected search backend (see [Search Backend](#search-backend)).
4. **Graph**: `DocumentGraphService.publish_document_graph()` creates doc-level
   `GraphNode` with its typed entities, then entity-overlap `GraphEdge`s to peer
   documents (min 2 shared entities, score ≥ 0.8).

---

## Stage ⑤: Retrieval Engine

### Search Backend

`KNOWHERE_LEXICAL_BACKEND` selects the service that holds the lexical index:

- **OpenSearch** (`opensearch`) is the default here and what the hosted service
  (staging and production) runs. Develop and test on it first.
- **PostgreSQL** (`postgresql`) is the default of `knowhere-self-hosted`, where
  OpenSearch is optional. It is supported, so do not break it. A feature that
  needs OpenSearch must return a clear validation error on PostgreSQL, as
  document replacement does.

The `lexical_backend_control` row records a database's backend on first use.
Changing the setting does not move an index: search and indexing fail until the
two match. Never branch on the environment; only the value of the setting
differs. See
[ADR 0032](docs/adr/0032-use-opensearch-by-default-and-support-postgresql-for-self-hosting.md).

### Entry Point

`shared/services/retrieval/app_service.py` → `run_retrieval_query()`

Core retrieval internals are grouped by ownership:

- `execution/`: request shaping, route selection (classic / agent_explore / small_corpus), and public response projection.
- `lexical/`: the OpenSearch index (publication, reads, cleanup, backups) and backend control.
- `search/`: `map_unit_discovery` (map-unit BM25 discovery on the selected backend; incomplete or incompatible PostgreSQL indexes raise), scoring, section filters, candidate ranking.
- `hydration/`: row/path/reference hydration, inline assets, and result assembly.
- `agent_explore/` + `agent_tools/`: agent retrieval when `use_agentic` is on. Harness is `cursor_sdk` (Cursor) or `openai` (Knowhere's own).
- `trace/`: `DecisionTraceStep` mapping and `TraceRecorder`.
- `graph/`: document graph publication/query support.
- `stats/`: retrieval hit recording.

### Retrieval Switch and Agent Modes

Per-request `use_agentic`: `False` → classic top-K (map-unit BM25); `True` → agent_explore; unset (`None`) → a query router chooses classic or agent. When agent retrieval is on, `AGENT_EXPLORE_HARNESS` selects Cursor (`cursor_sdk`) or Knowhere's own harness (`openai`).

#### Classic Mode (map-unit BM25)

Primary path is `search.map_unit_discovery.map_unit_discovery`. It scores the
path and content channels only and fuses them by RRF:

- **OpenSearch**: `lexical.discovery.discoverOpenSearch` searches the
  namespace's OpenSearch index, one query per channel.
- **PostgreSQL**: Python BM25Okapi over the persisted `document_map_unit_tokens`
  index. An incomplete or incompatible map-unit index raises.

```mermaid
flowchart LR
    Q[Query] --> P["Path channel: BM25 on the search backend"]
    Q --> C["Content channel: BM25 on the search backend"]
    P --> RRF["RRF Fusion (k=60)"]
    C --> RRF
    RRF --> Rank[rank_retrieval_candidates]
    Rank --> Assemble[hydration.result_assembly]
```

**Channel weights** (default): path=1.0, content=2.0. **RRF formula**:
`score = weight / (k + rank + 1)` per channel, summed across channels, `k=60`.

There is no scored term channel in this primary path. Chunk
`term_search_text` is persisted at publish time and is read by
`corpus.grep`, not by classic discovery.

#### Agent-explore Mode (default)

Default agentic path is `agent_explore`: a `corpus.*` tool loop run by the
resolved harness (`AGENT_EXPLORE_HARNESS`, default `cursor_sdk`). Finish refs
are resolved to chunks, then assembled like classic.

### Result Assembly

`hydration.result_assembly.assemble_retrieval_results()`:

1. Filters by `exclude_document_ids` and `exclude_sections`
2. Hydrates `connect_to` targets
3. Filters by `allowed_chunk_types` while retaining body chunks connected to a requested image/table
4. Cleans asset path references from content
5. Public projection builds `source`: `{document_id, source_file_name, section_path}` plus `page_nums` for `chunk_type=page` when present

### Small Corpus Optimization

When `total_chunks <= top_k`, skips the full pipeline and returns all chunks
directly (router: `small_corpus_all`).

### Caching

Results are cached per `(user_id, namespace, query, top_k, filters)` via
`cache_service`. Cache version is checked before execution; cache is written
after successful retrieval.

---

## Analytics Tables

#### `retrieval_hit_stats`

Tracks per-chunk and per-document retrieval usage. `hit_count` and `last_hit_at`
feed into `compute_importance_score()` for ranking boost.

#### `retrieval_active_days`

The UTC days each caller searched each namespace (explicit or automatic
retrieval, or a corpus tool call). Importance ages by these days, so documents
in a namespace nobody searches do not grow older.

#### `retrieval_runs` / `retrieval_steps`

Append-only agentic retrieval analytics. One `retrieval_runs` row per query,
with child `retrieval_steps` rows recording each agent action, its input/output,
latency, and token usage.

---

## Key Implementation Patterns

### Deterministic Chunk IDs

Every id is a UUID5 hash, so parsing the same file again gives the same ids.

- Text rows (Word, Markdown, TXT, HTML): the path, which starts with the file
  name, and the text without image/table refs. Two sections with the same text
  get different ids.
- Page rows (PDF, PPTX, the Word baseline): the file name and the path.
- Images and tables: their own content.

### Plan-then-Act DOM Mutation

When splitting tables or modifying document structure:
1. **Pass 1 (Investigate)**: Collect mutation targets into a static plan
2. **Pass 2 (Execute)**: Apply mutations in **reverse order** to avoid index shifting

### Image Dedup: Perceptual Hash

`perceptual_hash()` computes a visual fingerprint. Images with identical
hashes are deduplicated within a document, with cached metadata reused.

### Asset Lifecycle (Deterministic UIDs)

`IMAGE_[hash(content+seq)]_IMAGE` — identical images at different positions
receive unique IDs. Context chaining prevention scans backward past binary
identifiers to find the nearest valid text.

### LLM Constraints

- **DeepSeek JSON mode**: Requires the word "json" in the prompt when
  `response_format` is `json_object`
- **Streaming robustness**: Concatenate `delta.content` only if `not None`
- **Token pool rotation**: Ali API keys support per-token RPM limits,
  cooldown, and inline retry with next available token

---

## Development & Debugging

### Local Setup

```bash
uv sync --all-packages
cp apps/api/.env.example apps/api/.env
cp apps/worker/.env.example apps/worker/.env
./deploy/local-dev/start-dev.sh        # PostgreSQL, Redis, OpenSearch, LocalStack
cd apps/api && uv run main.py          # API on :5005
cd apps/worker && uv run worker.py     # Celery worker
```

### Debug Scripts (Worker)

PDF/PPT debug is track-split (not a single all-format one-shot):

| Script | Purpose |
|:---|:---|
| `page_memory/debug_pm_stage0..5.py` | PAGE-TRACK (`page_memory`) staged debug (bootstrap → finalize); shared `--clean` wipes output dir |
| `debug_retrieval.py` | Retrieval debug |
| `_debug_publish.py` | Optional `--run-db` publish helper for the scripts above |

### Quality Checks

```bash
make lint          # Ruff lint
make lint-fix      # Auto-fix safe issues
make typecheck     # Pyright across api, worker, shared
make check         # Both lint + typecheck
```

### Local Endpoints

| Service | URL |
|:---|:---|
| API | `http://localhost:5005` |
| OpenAPI docs | `http://localhost:5005/docs` |
| PostgreSQL | `localhost:5432` |
| Redis | `localhost:6379` |
| OpenSearch | `http://127.0.0.1:9200` |
| LocalStack (S3) | `http://localhost:4566` |
