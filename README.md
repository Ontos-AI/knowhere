<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/knowhere-banner-dark.jpg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/knowhere-banner-light.jpg">
    <img width="1000" alt="Knowhere — Prepare unstructured data for AI agents" src="docs/assets/knowhere-banner-light.jpg" />
  </picture>
</p>

<p align="center">
  <a href="https://www.python.org/downloads/">
    <img alt="Python Version" src="https://img.shields.io/badge/Python-%3E%3D%203.11-3776AB.svg?style=for-the-badge&logo=python&logoColor=white&labelColor=000000">
  </a>
  <a href="https://github.com/Ontos-AI/knowhere/stargazers">
    <img alt="GitHub stars" src="https://img.shields.io/github/stars/ontos-ai/knowhere?style=for-the-badge&logo=github&labelColor=000000">
  </a>
  <a href="https://github.com/Ontos-AI/knowhere/actions">
    <img alt="Build Status" src="https://img.shields.io/github/actions/workflow/status/Ontos-AI/knowhere/pr-ci.yml?style=for-the-badge&labelColor=000000">
  </a>
  <br>
  <a href="https://github.com/Ontos-AI/knowhere/discussions">
    <img alt="Join the community on GitHub" src="https://img.shields.io/badge/Join%20the%20community-blueviolet.svg?style=for-the-badge&logo=GitHub&labelColor=000000&logoWidth=20">
  </a>
  <a href="https://ghcr.io/ontos-ai/knowhere">
    <img alt="Container Images" src="https://img.shields.io/badge/CONTAINER%20IMAGES-2496ED.svg?style=for-the-badge&logo=docker&logoColor=white&labelColor=000000">
  </a>
  <a href="https://github.com/Ontos-AI/knowhere/blob/main/LICENSE">
    <img alt="License: Apache 2.0" src="https://img.shields.io/badge/APACHE%202.0-D97706.svg?style=for-the-badge&label=LICENSE&labelColor=000000">
  </a>
</p>

<p align="center">
  🔗 <a href="https://knowhereto.ai">Website</a> |
  📄 <a href="https://docs.knowhereto.ai/">Docs</a> |
  🏠 <a href="https://github.com/Ontos-AI/knowhere-self-hosted">Self-Host</a> |
  🖥️ <a href="https://github.com/Ontos-AI/knowhere-dashboard">Dashboard</a>
</p>

## Overview

**Knowhere parses and indexes documents, images, and recordings so people and AI agents can search them and cite their sources.**

Results can point to a document section, a page or slide, or a time range in a recording. Knowhere keeps those references alongside the content so applications can show readers where the evidence came from.

> [!NOTE]
> Try the [managed API](https://knowhereto.ai) or run Knowhere with the [self-hosted Docker Compose stack](https://github.com/Ontos-AI/knowhere-self-hosted).

## 📢 News

- **November 2026** **Audio and video transcription.** Speech becomes searchable transcript text with timestamp citations and speaker labels when available. Video transcription uses the audio track. [Audio and video guide](https://docs.knowhereto.ai/guides/audio-and-video)
- **November 2026** **Word and spreadsheet parsing.** DOCX parsing accepts tracked changes, converts supported equations to LaTeX, and can render embedded objects as images. Spreadsheet enrichment follows cross-sheet formulas.
- **November 2026** **Retrieval ranking uses recorded usage and upload freshness.** These signals age on UTC days with qualifying retrieval activity in the namespace.
- **November 2026** **PowerPoint sections and recordings.** Agendas and divider slides can help define sections. Speech in embedded recordings becomes searchable alongside the associated slides.
- **November 2026** **Progressive ingestion.** Supported formats can publish a searchable initial result before enrichment. [Progressive ingestion guide](https://docs.knowhereto.ai/concepts/progressive-ingestion)
- **November 2026**: 🧰 **Agent retrieval tools exposed through the API.** Corpus navigation tools are exposed to built-in and external agents alike.
- **November 2026**: 🖼️ **More image formats.** `.gif`, `.webp`, `.bmp`, `.tif`/`.tiff`, and `.heic`/`.heif` are now supported.
- **September 8, 2026**: 🧭 **Introducing agent-native Retrieval 2.0.** Agents explore the corpus with hierarchy-aware tools (recall, grep, outline, read) and cite resolvable evidence.
- **June 1, 2026** **Long PDFs and technical atlases.** Knowhere supports long PDFs within the configured page limit and can use layout-aware parsing for technical drawing collections.
- **May 7, 2026** **Knowhere became open source.** The API and worker are available under [Apache 2.0](LICENSE). See [Contributing](CONTRIBUTING.md) to get involved.

## Document Parsing: By Format, Progressively

Knowhere uses the source format to choose how to extract content. For PDFs and slides, it combines available text with page images and preserves references to the source pages. For recordings, it extracts speech and preserves time ranges.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/step-1-parse-and-publish-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/step-1-parse-and-publish.png">
    <img alt="Documents are routed by format, published progressively, and converge into one navigable memory" src="docs/assets/step-1-parse-and-publish.png" width="1000">
  </picture>
</p>

- **Searchable initial results.** For [supported formats](https://docs.knowhereto.ai/concepts/supported-formats), send `ingestion_mode: "progressive"` to `POST /v2/jobs`. The initial result can contain page groups, a table per sheet, or timestamped transcript segments.
- **Format-specific enrichment.** Later reads can request more detail for supported formats. Full ingestion is the default and prepares the full parse before initial publication.

## How it Works

Knowhere runs in two steps: build memory from documents, then let agents retrieve from it.

### Step 1: Parse and Build Memory

Parse the input with the format-specific parser, then publish chunks and index them for retrieval. Depending on the input, chunks can include source locations, links to assets, or a place in the document outline.

### Step 2: Agentic Retrieval

Query a collection of published documents or let an agent navigate it directly with search and reading tools.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/step-2-routed-retrieval-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/step-2-routed-retrieval.png">
    <img alt="Knowhere routes queries to classic or agent retrieval and exposes corpus tools for direct calls" src="docs/assets/step-2-routed-retrieval.png" width="1000">
  </picture>
</p>

- **Choose a retrieval mode.** Set `use_agentic` to `false` for classic retrieval or `true` for agent retrieval. If the field is omitted, Knowhere chooses the route.
- **Call tools directly.** External agents can use `POST /v2/retrieval/tools/invoke` to search, inspect outlines, read sections, query tables, or resolve assets. The [MCP integration](https://docs.knowhereto.ai/mcp) also provides tools for navigating published documents.
- **Read the evidence.** The `evidence` array contains ordered text and image parts. The `referenced_chunks` array contains source citations, which can include page numbers or transcript time ranges. [Retrieval API reference](https://docs.knowhereto.ai/api-reference/retrieval-query)

## FAQ

**Q: What is Knowhere's relationship with MinerU?**

A: Knowhere uses page rendering and document structure for PDF and PowerPoint parsing. MinerU can be enabled to extract page text during detailed parsing. It is off by default.

**Q: Which models should I configure?**

A: Configure a text model for tasks such as summarization and a vision-capable model for tasks that use page images. See the [worker environment example](apps/worker/.env.example) for provider settings. The worker uses DashScope Fun-ASR for speech transcription by default.

**Q: What does agent retrieval do?**

A: Agent retrieval uses search and reading tools to find relevant sections and assemble evidence with source references. Applications can use that evidence to build their own answers.

**Q: Does it handle images and tables?**

A: Depending on the format, Knowhere can extract images and tables, describe them, and link them to related sections. PDF and PowerPoint results can also include rendered page or slide images.

## Performance Benchmark

This figure reports an internal evaluation of agents on search, editing, and question-answering tasks. The measurements apply to the tasks and baselines shown.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/benchmark-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/benchmark-light.png">
    <img alt="Internal benchmark comparing agents using Knowhere, raw documents, and other parser outputs" src="docs/assets/benchmark-light.png" width="900">
  </picture>
</p>

[Benchmark figure sources](docs/assets/source/README.md)

## Ecosystem

| Repository | Description |
|---|---|
| [knowhere](https://github.com/Ontos-AI/knowhere) | **This repo.** Backend API and worker: document ingestion, parsing, graph construction, and retrieval. |
| 🖥️ [knowhere-dashboard](https://github.com/Ontos-AI/knowhere-dashboard) | The web UI. Connects to the API for the full product experience. |
| 🐳 [knowhere-self-hosted](https://github.com/Ontos-AI/knowhere-self-hosted) | Docker Compose stack for self-hosted deployments. Packages the API, worker, and dashboard together. |
| 🐍 [knowhere-python-sdk](https://github.com/Ontos-AI/knowhere-python-sdk) | Official Python SDK for the Knowhere Cloud API. |
| 🦕 [knowhere-node-sdk](https://github.com/Ontos-AI/knowhere-node-sdk) | Official Node.js SDK for the Knowhere Cloud API. |

The [public documentation site](https://docs.knowhereto.ai/) has the API reference and integration guides.

## Features

- **Document outlines** organize chunks by section where the parser can recover document structure.
- **Linked assets** connect extracted tables, images, and embedded recordings to their source content when available.
- **Source citations** can include document identifiers, section paths, page or slide numbers, and recording time ranges.

## Supported Formats

| Format | Extensions |
|---|---|
| Pages and slides | `.pdf`, `.pptx` |
| Word and spreadsheets | `.doc`, `.docx`, `.xls`, `.xlsx`, `.csv`, `.tsv` |
| Images | `.jpg`, `.jpeg`, `.png`, `.gif`, `.webp`, `.bmp`, `.tif`, `.tiff`, `.heic`, `.heif` |
| Text and HTML | `.md`, `.txt`, `.html`, `.htm` |
| Audio | `.mp3`, `.wav`, `.m4a`, `.aac`, `.flac`, `.ogg`, `.opus` |
| Video (speech from the audio track) | `.mp4`, `.mov`, `.webm`, `.mkv` |

See [supported formats](https://docs.knowhereto.ai/concepts/supported-formats) for details by format and [limits](https://docs.knowhereto.ai/pricing#file-and-format-limits) for Knowhere Cloud. To request another format, [open an issue](https://github.com/Ontos-AI/knowhere/issues) with an example you can share.

## Prerequisites

- Python 3.11+
- `uv`
- Docker with `docker compose`

## Quick Start

1. Sync the workspace dependencies:

```bash
uv sync --all-packages
```

2. Copy the environment examples:

```bash
cp apps/api/.env.example apps/api/.env
cp apps/worker/.env.example apps/worker/.env
```

3. Update the copied `.env` files with the values you need for local work:

- database and Redis connection settings
- S3-compatible storage credentials
- at least one LLM provider key: `DS_KEY`, `ALI_API_KEYS`, `GPT_API_KEY`, or `GLM_API_KEY`
- `VERCEL_KEY` for page-image and query embeddings
- `ALI_API_KEYS` for DashScope Fun-ASR when transcribing standalone audio or video and recordings embedded in presentations. If you run the worker directly, install `ffmpeg` and `ffprobe`. The worker image includes both.
- a vision-capable model provider for PDF/PowerPoint parsing, page understanding, image summaries, OCR, atlas classification, or image-aware retrieval
- `MINERU_API_KEYS` only if you turn on the optional MinerU fine-stage page-text extractor
- any optional billing or webhook providers you want to enable

Most parser and retrieval tuning values have code defaults. Start with the
required external services first, then override model names, provider URLs,
budgets, or concurrency limits only when your deployment needs different
behavior.

4. Start the local infrastructure stack:

```bash
./deploy/local-dev/start-dev.sh
```

5. Run migrations with the local management role. The infrastructure script
provisions `knowhere_runtime`; the API/Worker environment examples use that
non-superuser role so shared demo row-level security is enforced.

```bash
cd apps/api
MIGRATION_DATABASE_URL=postgresql+asyncpg://root:root123@localhost:5432/Knowhere \
  uv run alembic upgrade heads
```

6. Start the API and worker in separate terminals:

```bash
cd apps/api && uv run main.py
cd apps/worker && uv run worker.py
```

For API-only development without the dashboard, create an API-only user/key
after the API service starts:

```bash
cd apps/api
uv run scripts/init_user.py --email you@example.com
```

If you plan to use the dashboard, register through the dashboard instead of
using `scripts/init_user.py`.

The API is now running at `http://localhost:5005`. If you want the full product experience with a UI, run the [knowhere-dashboard](https://github.com/Ontos-AI/knowhere-dashboard) alongside it; it connects to this API out of the box.

## Quality Checks

Run lint checks from the repository root:

```bash
make lint
```

Apply safe Ruff fixes:

```bash
make lint-fix
```

Run type checks across the API, worker, and shared source code:

```bash
make typecheck
```

Run both lint and type checks:

```bash
make check
```

## Local Endpoints

- API: `http://localhost:5005`
- OpenAPI docs: `http://localhost:5005/docs`
- LocalStack: `http://localhost:4566`
- PostgreSQL: `localhost:5432`
- Redis: `localhost:6379`

## Additional Guides

- Retrieval document scope:
  [docs/retrieval-document-scope.md](docs/retrieval-document-scope.md)
- Architecture decisions:
  [docs/adr/README.md](docs/adr/README.md)

## Telemetry

Self-hosted Knowhere emits **anonymous** product telemetry to PostHog so Ontos
operators can understand OSS adoption (install liveness, usage aggregates,
client/document mix). Events never include filenames, prompts, emails, IPs, or
geo. Schema and allowlists are locked in
[ADR-0004](docs/adr/0004-anonymous-self-hosted-telemetry.md).

Telemetry is **default-on**. To opt out, set:

```bash
TELEMETRY_ENABLED=false
```

Related settings live in `apps/api/.env.example` under `TELEMETRY_*`.

## Citation

If you use Knowhere in your research, please cite it as:

```bibtex
@software{knowhere2026,
  author       = {Ontos AI},
  title        = {Knowhere: Prepare Unstructured Data for AI Agents},
  year         = {2026},
  publisher    = {GitHub},
  url          = {https://github.com/Ontos-AI/knowhere},
  version      = {1.2.51},
  license      = {Apache-2.0}
}
```

## Communication

- [GitHub Discussions](https://github.com/Ontos-AI/knowhere/discussions) for questions, ideas, and general conversation.
- [GitHub Issues](https://github.com/Ontos-AI/knowhere/issues) for bug reports and feature requests.

## Contribution

Any contributions to Knowhere are more than welcome!

If you are new to the project, check out the [good first issues](https://github.com/Ontos-AI/knowhere/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22). They are well-defined, relatively simple, and a great way to get familiar with the codebase and the contribution workflow.

For general guidelines on branching, commit conventions, and the review process, take a look at [CONTRIBUTING.md](CONTRIBUTING.md).

Other useful references:

- [SECURITY.md](SECURITY.md): how to report vulnerabilities responsibly.
- [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md): community behavior expectations.
- [LICENSE](LICENSE) and [NOTICE](NOTICE): Apache 2.0.

## 👋 We're Hiring!

We're building the knowledge layer for the Agent era. If that sounds like work you want to do, reach out. Decode the address below and drop us a line:

```bash
echo 'dGVhbUBrbm93aGVyZXRvLmFp' | base64 --decode
```
