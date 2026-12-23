# pyright: reportArgumentType=false, reportCallIssue=false, reportOptionalSubscript=false
import hashlib
import io
import os
import re
from pathlib import Path

from app.services.document_parser.tables.dataframe_helpers import process_dup_paths_df
from app.services.document_parser.support.identifiers import gen_str_codes, get_str_time
from app.services.document_parser.support.parser_rows import (
    ParsedRow,
    ParsedRowsBuilder,
)
from loguru import logger
from PIL import Image

from shared.core.config import settings
from shared.core.exceptions.domain_exceptions import (
    ImageParsingException,
    LLMServiceException,
)
from shared.core.exceptions.knowhere_exception import KnowhereException
from shared.services.ai.prompt_service import build_output_schema, build_prompt
from shared.utils.chunk_refs import build_chunk_ref
from app.services.common.file_loading import is_remote, load_file_bytes
from app.services.document_parser.assets.asset_file_names import (
    ASSET_KIND_IMAGE,
    build_asset_file_stem,
)
from app.services.document_parser.formats.image.vlm_input import prepare_vlm_image_input
from app.services.document_parser.orchestration.format_router import (
    IMAGE_SOURCE_EXTENSIONS,
)
from shared.services.ai.summary.engine import summarize, transcribe
from shared.services.ai.model_call import (
    ModelImage,
    ModelReplyFormatError,
    ModelRequest,
    call_model,
    parse_json_reply,
)

MD_IMAGE_PATTERN = r"!\[[^\]]*?\]\((.*?\.(?:png|jpe?g|gif))\)"
# ask_image tasks whose reply is parsed as JSON; the others return free text.
_JSON_IMAGE_TASKS = ("judge-image-type",)


def perceptual_hash(data: bytes) -> str:
    """Compute a normalized pixel-data hash for image dedup.

    Word/PDF may embed the same visual image with different compression
    or metadata, making raw-byte SHA256 differ.  This function decodes
    the image, converts to RGBA, and hashes the raw pixel buffer so
    that visually-identical images always produce the same digest.

    Falls back to raw-bytes hash when PIL cannot decode the data.
    """
    try:
        img = Image.open(io.BytesIO(data))
        pixels = img.convert("RGBA").tobytes()
        return hashlib.sha256(pixels).hexdigest()
    except Exception:
        return hashlib.sha256(data).hexdigest()



def load_prompt_image(path: Path, cut: bool = True) -> ModelImage | None:
    """Read a local image for a model prompt; with ``cut``, skip sizes out of range."""
    from shared.core.constants import ProcessingConstants

    if not path.exists():
        logger.warning(f"Image path not found: {path}")
        return None

    if cut:
        file_size = path.stat().st_size  # Bytes.
        if file_size < ProcessingConstants.IMG_MIN_SIZE:
            logger.debug(f"Skipping {path} (too small: {file_size / 1024:.1f} KB)")
            return None
        if file_size >= ProcessingConstants.IMG_MAX_SIZE:
            logger.debug(
                f"Skipping {path} (too large: {file_size / 1024 / 1024:.1f} MB)"
            )
            return None

    return ModelImage.from_path(path)


def process_img_path4read(paths_, image_root_dir, cut) -> list[ModelImage]:
    images: list[ModelImage] = []
    for path_ in paths_:
        if is_remote(path_):
            images.append(ModelImage.from_url(path_))
            continue
        resolved_image_root = Path(image_root_dir).resolve()
        image = load_prompt_image(resolved_image_root / path_, cut)
        if image is not None:
            images.append(image)
    return images


def ask_image(
    image_root_dir,
    paths_,
    title_text="",
    task="summary-images",
    query="",
    max_tokens=None,
    size_cut=True,
    prompt_paras=None,
):
    from shared.core.constants import ProcessingConstants

    if max_tokens is None:
        max_tokens = ProcessingConstants.IMG_MAX_TOKENS

    images = process_img_path4read(paths_, image_root_dir, size_cut)
    if not images:
        return None

    paras = {"max_tokens": max_tokens}
    if prompt_paras:
        paras.update(prompt_paras)
    prompt, temperature, top_p, max_tokens = build_prompt(
        task=task, texts=title_text, query=query, paras=paras
    )
    expects_json = task in _JSON_IMAGE_TASKS
    resp = ""
    try:
        resp = call_model(
            ModelRequest(
                usage_task=f"parser.image.{task}",
                channel="vision",
                prompt=[prompt, *images],
                temperature=temperature,
                max_tokens=max_tokens,
                top_p=top_p,
                output_schema=build_output_schema(task, paras=paras) if expects_json else None,
            )
        ).content
        logger.debug(f"Image understanding response: {resp}")
        if expects_json:
            try:
                return parse_json_reply(resp)
            except ModelReplyFormatError:
                return None
        # Text-output tasks: normalize "null" string → Python None
        if resp.strip().lower() in ("null", "none"):
            return None
        return resp
    except KnowhereException:
        raise
    except Exception as e:
        logger.error(f"Failed to understand image content: {e}\nResponse: {resp}")
        raise LLMServiceException(
            internal_message=f"Understanding image content failed: {str(e)}",
            provider="openai_image",
            original_exception=e,
        )


def detect_summary_img_md(line, last_context, image_root_dir):
    """Collect markdown image refs with a placeholder summary.

    The actual per-image summary is produced later by the deferred task path
    (``ImageDeferredSummaryTask`` → unified summary engine), so here we only emit
    a positional placeholder derived from the surrounding context.
    """
    imgs = []
    img_paths = re.findall(MD_IMAGE_PATTERN, line, flags=re.IGNORECASE)
    for i, ip in enumerate(img_paths):
        image_summary = last_context + str(i)
        imgs.append((ip, None, image_summary))
    return imgs


def parse_image(
    image_path,
    filename=None,
    output_dir=None,
    base_llm_paras=None,
    auto_rename=True,
    relative_root=None,
):
    split_char = settings.SPLIT_CHAR or "/"
    time_stamp = get_str_time()
    os.makedirs(output_dir, exist_ok=True)
    img_dir = os.path.join(output_dir, "images")
    os.makedirs(img_dir, exist_ok=True)

    vlm_input = None
    try:
        # Store standalone image uploads under images/ so downstream packaging
        # can collect them with the same convention as document-extracted images.
        img_path = os.path.join(img_dir, filename)
        img_bytes = load_file_bytes(image_path)
        with open(img_path, "wb") as image_file:
            image_file.write(img_bytes)

        from shared.core.constants import ProcessingConstants

        vlm_input = prepare_vlm_image_input(source_path=img_path, filename=filename)
        working_paths = list(vlm_input.working_paths)
        sequence_paras = vlm_input.prompt_paras()

        ## Classify the image so text-heavy scans go through OCR (§4.2) and
        ## everything else through the asset summary contract (§4.1).
        img_context = f"{filename}\n{base_llm_paras['frag_desc']}"
        type_resp = ask_image(
            output_dir,
            paths_=working_paths,
            title_text=img_context,
            task="judge-image-type",
            size_cut=False,
            prompt_paras=sequence_paras,
        )
        is_text_image = bool(
            isinstance(type_resp, dict) and type_resp.get("answer") == "text"
        )

        if not base_llm_paras["summary_image"]:
            img_title = None
            image_summary = filename
            image_content = filename
        elif is_text_image:
            # Text scan: transcribe the body (→ content) and summarize for title.
            transcribed = transcribe(
                image_paths=working_paths,
                max_tokens=ProcessingConstants.IMG_OCR_MAX_TOKENS,
                usage_task="parser.image.transcribe",
                prompt_paras=sequence_paras,
            )
            image_content = transcribed or filename
            asset = summarize(
                mode="asset",
                image_paths=working_paths,
                text=filename,
                summary_len=ProcessingConstants.IMG_MAX_TOKENS,
                usage_task="parser.image.summary",
                prompt_paras=sequence_paras,
            )
            img_title = asset.title or None
            image_summary = asset.summary or image_content
        else:
            # Figure/chart/diagram: asset summary provides title + summary, and
            # the summary doubles as the chunk content.
            asset = summarize(
                mode="asset",
                image_paths=working_paths,
                text=img_context,
                summary_len=ProcessingConstants.IMG_MAX_TOKENS,
                usage_task="parser.image.summary",
                prompt_paras=sequence_paras,
            )
            img_title = asset.title or None
            image_summary = asset.summary or filename
            image_content = asset.summary or filename

        # 2. Decide whether to rename based on image title and filename
        img_name = build_asset_file_stem(
            ASSET_KIND_IMAGE, 1, img_title or image_summary or ""
        )
        img_suffix = os.path.splitext(img_path)[-1]
        img_stem, inferred_suffix = os.path.splitext(img_name)
        if inferred_suffix.lower() in IMAGE_SOURCE_EXTENSIONS:
            img_name = img_stem or img_name
        if auto_rename:
            target_img_path = os.path.join(img_dir, f"{img_name}{img_suffix}")
            if os.path.exists(img_path):
                if img_path != target_img_path:
                    os.rename(img_path, target_img_path)
                # Store the relative filename for path construction
                final_img_name = f"{img_name}{img_suffix}"
            else:
                logger.warning(
                    f"Image file missing before rename, keeping original name: {filename}"
                )
                final_img_name = filename
        else:
            final_img_name = filename
    except KnowhereException:
        raise
    except Exception as e:
        logger.error(f"Failed to save image: {e}...")
        raise ImageParsingException(
            user_message="Failed to process the image file",
            reason="IMAGE_STORAGE_FAILED",
            internal_message=f"Storage error: {str(e)}",
            original_exception=e,
        )
    finally:
        if vlm_input is not None:
            vlm_input.cleanup()

    # Deterministic know_id: use image binary hash
    temp_uid = gen_str_codes(hashlib.sha256(img_bytes).hexdigest())
    # Use relative path with relative_root prefix
    relative_img_path = (
        f"{relative_root}{split_char}{final_img_name}"
        if relative_root
        else final_img_name
    )
    img_ref = build_chunk_ref(relative_img_path)
    img_bottom_content = f"{img_ref}\nImage Content:\n{image_content}"
    rows_builder = ParsedRowsBuilder()
    rows_builder.append(
        ParsedRow(
            content=img_bottom_content,
            path=relative_img_path,
            type="image",
            summary=image_summary,
            know_id=temp_uid,
            addtime=time_stamp,
        )
    )

    img_df = rows_builder.to_dataframe()
    img_df = process_dup_paths_df(img_df)

    return img_df
