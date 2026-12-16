"""AI model configuration."""

from pydantic import BaseModel, Field


class AIConfig(BaseModel):
    """AI model configuration."""

    # Provider credentials and primary model selection.
    GLM_API_KEY: str = Field(default="", description="Zhipu GLM API key")
    GLM_URL: str = Field(
        default="https://open.bigmodel.cn/api/paas/v4", description="Zhipu GLM API URL"
    )
    DS_KEY: str = Field(default="", description="DeepSeek API key")
    DS_URL: str = Field(
        default="https://api.deepseek.com/v1", description="DeepSeek API URL"
    )
    GPT_API_KEY: str = Field(default="", description="OpenAI API key")
    # Default behavior: text/table summaries use deepseek-flash. Hierarchy parsing
    # can be overridden independently with HIERARCHY_LLM_MODEL. Existing
    # environment overrides for NORMOL_MODEL / HIERARCHY_LLM_MODEL /
    # IMAGE_MODEL / ASSET_MODEL remain supported.
    NORMOL_MODEL: str = Field(
        default="deepseek-flash",
        description="Default text model for summaries and general text LLM calls",
    )
    HIERARCHY_LLM_MODEL: str = Field(
        default="",
        description="Heading and outline recognition model; falls back to NORMOL_MODEL when empty",
    )
    MANAGED_VISION_MAX_REQUEST_BYTES: int = Field(
        default=0, ge=0, description="Verified provider body budget. Zero adapts only on rejection."
    )
    IMAGE_MODEL: str = Field(
        default="deepseek-flash",
        description=(
            "Default VLM for page tagging, OCR, atlas, image classification, "
            "and chart/table bbox probes unless ASSET_MODEL is set. Official "
            "DeepSeek-V4.1-Flash id is deepseek-flash (native multimodal). "
            "Legacy deepseek-v4-flash-vision-exp is retired and only routed."
        ),
    )
    SPEECH_MODEL: str = Field(
        default="fun-asr",
        description=(
            "DashScope Fun-ASR file transcription model for the media parse "
            "track. Reuses ALI_API_KEYS / ALI_URL; the native async API is "
            "/api/v1/services/audio/asr/transcription."
        ),
    )
    ASSET_MODEL: str = Field(
        default="",
        description=(
            "Optional VLM override for page-memory chart/table bbox detection. "
            "Empty follows IMAGE_MODEL."
        ),
    )
    VERCEL_KEY: str = Field(
        default="",
        description="Vercel AI Gateway API key for page-image and query embeddings.",
    )
    EMBEDDING_MODEL: str = Field(
        default="google/gemini-embedding-2",
        description=(
            "Vercel AI Gateway embedding model producing shared-space "
            "page-image and query vectors for scanned page retrieval."
        ),
    )
    EMBEDDING_DIM: int = Field(
        default=3072,
        description="Dimension of page-image and query embeddings.",
    )
    EMBEDDING_ENDPOINT: str = Field(
        default="https://ai-gateway.vercel.sh/v1/embeddings",
        description="Vercel AI Gateway OpenAI-compatible embeddings endpoint.",
    )
    VISUAL_RETRIEVAL_ENABLED: bool = Field(
        default=True,
        description=(
            "Enable pure-visual M0 page embeddings for scanned progressive "
            "documents and hybrid visual+lexical retrieval."
        ),
    )
    TOC_CANDIDATE_JOIN_SPLIT_LINES: bool = Field(
        default=True,
        description=(
            "TOC candidate scan: rejoin a TOC keyword split across lines "
            "(e.g. 目 + 录) before matching."
        ),
    )
    TOC_CANDIDATE_DROP_REPEATED_LINES: bool = Field(
        default=True,
        description=(
            "TOC candidate scan on born-digital PDFs: drop pages whose keyword "
            "hit repeats at the same position on consecutive pages (running "
            "headers/footers)."
        ),
    )
    TITLE_LOCATE_JOIN_SPLIT_LINES: bool = Field(
        default=True,
        description=(
            "Section-start locate: match a title anywhere in the whole page "
            "text with line breaks collapsed; off matches complete lines only."
        ),
    )
    TITLE_LOCATE_QUERY_REWRITE: bool = Field(
        default=True,
        description=(
            "Section-start locate: let the model rewrite the search query "
            "after every candidate page is rejected."
        ),
    )
    PAGE_MEMORY_EMBED_CONCURRENCY: int = Field(
        default=10,
        description="Local per-job page-image embedding concurrency for progressive M0.",
    )

    # Runtime LLM controls.
    LLM_MOCK_ENABLED: bool = Field(
        default=False,
        description="Short-circuit all OpenAI-compatible LLM calls and return canned mock responses.",
    )
    OPENAI_CLIENT_TIMEOUT: int = Field(
        default=300, description="OpenAI-compatible client timeout in seconds"
    )
    SUMMARY_LLM_MAX_CONCURRENT: int = Field(
        default=8,
        description="Max concurrent gevent greenlets for parallel post-heading summary LLM calls -- image/table/text (Dashscope).",
    )
    DOCX_IMAGE_SUMMARY_MAX_CONCURRENT: int = Field(
        default=4,
        description="Max concurrent local DOCX image summary VLM calls per parse job.",
    )
    PAGE_MEMORY_VLM_MAX_INFLIGHT: int = Field(
        default=16,
        description="Global Redis-backed in-flight limit for page-memory VLM calls.",
    )
    PAGE_MEMORY_VLM_LEASE_TTL_SECONDS: int = Field(
        default=600,
        description="Safety TTL for page-memory VLM in-flight leases.",
    )
    PAGE_MEMORY_VLM_WAIT_TIMEOUT_SECONDS: int = Field(
        default=120,
        description="Max wait before page-memory VLM capacity pressure becomes retryable.",
    )
    PAGE_MEMORY_SCOPE_CONCURRENCY: int = Field(
        default=5,
        description="Local per-job hierarchy scope concurrency for page-memory.",
    )
    PAGE_MEMORY_TAG_CONCURRENCY: int = Field(
        default=4,
        description="Local per-job page tagging concurrency for page-memory.",
    )
    PAGE_MEMORY_TITLE_DETECTION_CONCURRENCY: int = Field(
        default=3,
        description="Local per-job title detection concurrency for page-memory.",
    )
    PAGE_SCREEN_SHEET_COLS: int = Field(
        default=3,
        description=(
            "Columns of the numbered page grid used to screen pages and to fill "
            "slide-structure gaps."
        ),
    )
    PAGE_SCREEN_SHEET_ROWS: int = Field(
        default=3,
        description=(
            "Rows of the numbered page grid used to screen pages and to fill "
            "slide-structure gaps."
        ),
    )
    PAGE_SCREEN_SHEET_THUMB_WIDTH: int = Field(
        default=320,
        description="Pixel width of each page thumbnail in a screening/gap grid.",
    )
    PAGE_SCREEN_VLM_CONCURRENCY: int = Field(
        default=3,
        description="Local per-job concurrency for page-screen VLM calls.",
    )
    PAGE_SCREEN_VLM_MAX_TOKENS: int = Field(
        default=4000,
        description="Completion budget for each page-screen VLM call.",
    )
    TOC_RELATION_VLM_MAX_TOKENS: int = Field(
        default=256,
        description=(
            "Completion budget for each VLM check that compares two TOCs "
            "(paired duplicate check and nesting check)."
        ),
    )
    SLIDE_STRUCTURE_CANDIDATE_COLS: int = Field(
        default=2,
        description="Columns of the grid that shows candidate structural slides.",
    )
    SLIDE_STRUCTURE_CANDIDATE_ROWS: int = Field(
        default=2,
        description="Rows of the grid that shows candidate structural slides.",
    )
    SLIDE_STRUCTURE_CANDIDATE_THUMB_WIDTH: int = Field(
        default=800,
        description="Pixel width of each candidate slide in the structure grid.",
    )
    SLIDE_STRUCTURE_VLM_CONCURRENCY: int = Field(
        default=3,
        description="Local per-job concurrency for slide-structure VLM calls.",
    )
    SLIDE_STRUCTURE_VLM_MAX_TOKENS: int = Field(
        default=4000,
        description="Completion budget for each slide-structure VLM call.",
    )
    PAGE_MEMORY_NODE_ASSEMBLY_CONCURRENCY: int = Field(
        default=3,
        description="Local per-job node OCR and summary concurrency for page-memory.",
    )
    PAGE_MEMORY_FINE_TEXT_EXTRACTOR: str = Field(
        default="none",
        description=(
            "Fine-stage verbatim page-text extractor: none (default, summary only), "
            "vlm (transcribe with OCR fallback on page error), ocr (RapidOCR), "
            "or mineru (with OCR fallback on error). Advanced/opt-in."
        ),
    )
    PAGE_MEMORY_FINE_TEXT_EXTRACTION_CONCURRENCY: int = Field(
        default=4,
        description="Local per-job concurrency for fine-stage VLM page transcription.",
    )
    TOKEN_PRICING_TABLE_JSON: str = Field(
        default="",
        description=(
            "JSON model pricing table for internal token cost estimates. "
            "Rates are USD per 1M tokens, keyed by model name."
        ),
    )

    # Compatibility fields retained during migration.
    ARK_API_KEY: str = Field(
        default="", description="ARK API key (compatibility field)"
    )
    ARK_URL: str = Field(default="", description="ARK URL (compatibility field)")
    ALI_API_KEYS: str = Field(
        default="",
        description="Ali API key pool. Supports JSON array or comma/newline-separated values; entries may use token_id=api_key format.",
    )
    ALI_URL: str = Field(
        default="https://dashscope.aliyuncs.com/compatible-mode/v1",
        description="Aliyun DashScope URL (compatibility field)",
    )
    ALI_TOKEN_RPM_LIMIT: int = Field(
        default=300,
        description="Per-token requests-per-minute limit for Ali API keys.",
    )
    ALI_TOKEN_DAILY_LIMIT: int = Field(
        default=10000,
        description="Per-token daily request limit for Ali API keys.",
    )
    ALI_TOKEN_COOLDOWN_SECONDS: int = Field(
        default=60,
        description="Cooldown seconds after an Ali token receives 429.",
    )
    ALI_INLINE_MAX_RETRIES: int = Field(
        default=3,
        description="Maximum inline retries when an Ali token is rate-limited (429). Each retry acquires the next available token.",
    )
    ALI_SDK_MAX_RETRIES: int = Field(
        default=3,
        description="OpenAI SDK max_retries per token for transient 429s (exponential backoff + jitter).",
    )
    ILOVEAPI_PUBLIC_KEY: str = Field(
        default="", description="iLoveAPI public key (PPTX-to-PDF)"
    )
    ILOVEAPI_SECRET_KEY: str = Field(
        default="", description="iLoveAPI secret key (PPTX-to-PDF)"
    )
    ILOVEAPI_BASE_URL: str = Field(
        default="https://api.ilovepdf.com/v1", description="iLoveAPI base URL"
    )
    ILOVEAPI_TIMEOUT: int = Field(
        default=120, description="iLoveAPI request timeout in seconds"
    )
    ILOVEAPI_KEYS: str = Field(
        default="",
        description="iLoveAPI project pool as a JSON array of objects with public_key and secret_key. Each entry is a separate iLoveAPI project with its own credit quota.",
    )
    ILOVEAPI_TOKEN_RPM_LIMIT: int = Field(
        default=25,
        description="Per-project requests-per-minute burst limit for iLoveAPI. Safety net against 429 throttling.",
    )
    ILOVEAPI_TOKEN_DAILY_LIMIT: int = Field(
        default=250,
        description="Per-project daily file limit for iLoveAPI. The free tier is about 250 files per month for officepdf conversions.",
    )
    ILOVEAPI_MAX_CONCURRENT: int = Field(
        default=5,
        description="Max concurrent in-flight iLoveAPI conversions across all workers. Fail-open to LibreOffice when exceeded.",
    )
    SPLIT_CHAR: str = Field(default="/", description="Path separator")
    ALL_DF_COLS: str = Field(
        default="content,path,type,length,keywords,summary,know_id,tokens,connectto,addtime,page_nums,entities,asset_title",
        description=(
            "All dataframe columns. `entities` (JSON-encoded typed entities, §4.4) "
            "and `asset_title` (asset caption/label, §4.5) are additive trailing "
            "columns; legacy `keywords` is retained transitionally."
        ),
    )
    ENTITY_TYPES: str = Field(
        default="person,location,organization",
        description=(
            "Comma-separated seed list of entity types the summarizer may emit "
            "(§4.4). Extend this to broaden extraction (e.g. product, date, money) "
            "without code changes. Order is not significant; matching is "
            "case-insensitive. An empty value disables type guidance and lets the "
            "model choose, but the seed list keeps cross-document links consistent."
        ),
    )
