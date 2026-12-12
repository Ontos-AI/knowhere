"""
Synchronous OpenAI-compatible client for gevent worker tasks.
Uses the official OpenAI SDK with shared httpx connection pooling
and built-in 429 retry with exponential backoff.

For Aliyun (qwen) models, api keys are drawn from the AliQuotaManager
token pool and automatically rotated on 429 RateLimitError.
"""
import os
import threading
import time
from functools import lru_cache
from typing import Any, Dict, List, Optional, Union

import httpx
import openai
from loguru import logger
from openai import OpenAI
from openai.types.chat import ChatCompletion, ChatCompletionMessage, ChatCompletionMessageParam

from shared.core.config import settings
from shared.core.exceptions.domain_exceptions import (
    InvalidByokConfigException,
    LLMServiceException,
)
from shared.core.exceptions.knowhere_exception import KnowhereException
from shared.services.ai.vision_input import create_completion
from shared.services.jobs.parsing_error import ParsingOwnerError
from shared.services.ai.byok_provider_error import classify_byok_provider_error
from shared.services.ai.byok_transport import ByokTransport
from shared.services.http.client_pool import get_sync_client
from shared.services.ai.llm_mock import build_mock_chat_completion_response
from shared.utils.security_utils import mask_api_key
from shared.services.ai.token_tracking import record_provider_usage
from shared.services.ai.page_memory_vlm_limiter import (
    PageMemoryVlmLease,
    get_page_memory_vlm_limiter,
)

LOCAL_DEBUG = os.getenv("LOCAL_DEBUG", "0") == "1"
LLMUsage = dict[str, int]
_BYOK_CLIENT_CACHE_LIMIT: int = 128

_client_cache: Dict[tuple, "OpenAICompatibleClientSync"] = {}
_client_cache_lock = threading.Lock()


def _is_ali_model(model_name: str) -> bool:
    """Check whether a model name routes to Aliyun DashScope."""
    return "qwen" in (model_name or "").lower()


def _should_mock_llm_calls() -> bool:
    """Whether all OpenAI-compatible LLM calls should short-circuit to mock responses."""
    return bool(getattr(settings, "LLM_MOCK_ENABLED", False))


def _is_page_memory_usage_task(usage_task: str | None) -> bool:
    return bool(usage_task and usage_task.startswith("page_memory."))


def _empty_usage() -> LLMUsage:
    return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def _extract_usage(response: Any) -> LLMUsage:
    usage = getattr(response, "usage", None)
    if usage is None:
        return _empty_usage()
    return {
        "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
        "completion_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
        "total_tokens": int(getattr(usage, "total_tokens", 0) or 0),
    }


def _validate_byok_completion(response: object) -> None:
    choices: object = getattr(response, "choices", None)
    if (
        isinstance(response, ChatCompletion)
        and isinstance(choices, list)
        and choices
        and all(
            isinstance(getattr(choice, "message", None), ChatCompletionMessage)
            and isinstance(getattr(choice.message, "content", None), (str, type(None)))
            for choice in choices
        )
    ):
        return
    raise InvalidByokConfigException(
        "The BYOK endpoint did not return a valid OpenAI-compatible chat completion."
    )


def _summarize_exception_chain(exc: Exception, *, max_depth: int = 4) -> str:
    parts: list[str] = []
    current: BaseException | None = exc
    seen: set[int] = set()

    while current is not None and len(parts) < max_depth and id(current) not in seen:
        seen.add(id(current))
        parts.append(f"{type(current).__name__}: {current}")
        current = current.__cause__ or current.__context__

    return " <- ".join(parts)


class OpenAICompatibleClientSync:
    """Sync OpenAI-compatible client backed by the official OpenAI SDK."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        api_url: Optional[str] = None,
        default_model: Optional[str] = None,
        timeout: int = 300,
        max_retries: int = 2,
    ):
        self.default_model = default_model or getattr(settings, "NORMOL_MODEL", "deepseek-flash")
        self._explicit_api_key = api_key
        self._explicit_api_url = api_url
        self._uses_byok: bool = api_url is not None
        if self._uses_byok:
            # A custom endpoint must never inherit a platform key.
            if not api_key:
                raise InvalidByokConfigException("BYOK requires an API key.")
            if not api_url:
                raise InvalidByokConfigException("BYOK requires a base URL.")
        self._max_retries = max_retries
        self._base_url: Optional[str] = self._resolve_base_url(
            model_name=self.default_model,
            api_url=api_url,
        )

        self.timeout = (
            getattr(settings, "OPENAI_CLIENT_TIMEOUT", 300)
            if timeout is None
            else timeout
        )
        self._client: Optional[OpenAI] = None
        if _should_mock_llm_calls():
            return
        if not self._should_use_ali_pool():
            resolved_key: Optional[str] = self._resolve_direct_api_key(
                model_name=self.default_model,
                api_key=api_key,
            )
            self._client = self._build_client(
                api_key=resolved_key,
                base_url=self._base_url,
                max_retries=max_retries,
            )

    def _build_client(
        self,
        api_key: Optional[str],
        base_url: Optional[str],
        max_retries: int,
    ) -> OpenAI:
        """Build a direct OpenAI-compatible SDK client."""
        if self._uses_byok:
            http_client: httpx.Client = httpx.Client(
                transport=ByokTransport(
                    trust_env=False,
                    limits=httpx.Limits(max_keepalive_connections=0),
                ),
                follow_redirects=False,
                trust_env=False,
            )
        else:
            http_client = get_sync_client()

        try:
            return OpenAI(
                api_key=api_key,
                base_url=base_url,
                http_client=http_client,
                max_retries=0 if self._uses_byok else max_retries,
                timeout=self.timeout,
            )
        except httpx.InvalidURL:
            if not self._uses_byok:
                raise
            http_client.close()
            raise InvalidByokConfigException("The BYOK base URL is invalid.") from None

    @staticmethod
    def _strip_chat_completions(url: Optional[str]) -> Optional[str]:
        """Strip /chat/completions suffix so the OpenAI SDK can append it."""
        if url and url.rstrip("/").endswith("/chat/completions"):
            return url.rstrip("/").removesuffix("/chat/completions")
        return url

    def _resolve_base_url(
        self,
        model_name: str,
        api_url: Optional[str],
    ) -> Optional[str]:
        if api_url:
            return self._strip_chat_completions(api_url)

        model_lower = (model_name or "").lower()
        if "qwen" in model_lower:
            ali_base = getattr(settings, "ALI_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
            return self._strip_chat_completions(ali_base)

        if "glm" in model_lower:
            glm_base = getattr(settings, "GLM_URL", "https://open.bigmodel.cn/api/paas/v4")
            return self._strip_chat_completions(glm_base)

        if "doubao" in model_lower or model_lower.startswith("ep-"):
            return self._strip_chat_completions(getattr(settings, "ARK_URL", None))

        return self._strip_chat_completions(settings.DS_URL)

    def _resolve_direct_api_key(
        self,
        model_name: str,
        api_key: Optional[str],
    ) -> Optional[str]:
        if api_key:
            return api_key

        model_lower = (model_name or "").lower()
        if "glm" in model_lower:
            return getattr(settings, "GLM_API_KEY", None)

        if "doubao" in model_lower or model_lower.startswith("ep-"):
            return getattr(settings, "ARK_API_KEY", None)

        return settings.DS_KEY

    # ------------------------------------------------------------------
    # Ali token-pool helpers
    # ------------------------------------------------------------------

    def _acquire_page_memory_vlm_lease(
        self, *, usage_task: str | None
    ) -> PageMemoryVlmLease | None:
        if not _is_page_memory_usage_task(usage_task):
            return None
        return get_page_memory_vlm_limiter().acquire(usage_task=usage_task or "")

    def _release_page_memory_vlm_lease(
        self, lease: PageMemoryVlmLease | None
    ) -> None:
        if lease is not None:
            get_page_memory_vlm_limiter().release(lease)

    def _should_use_ali_pool(self) -> bool:
        """Whether to route through the AliQuotaManager instead of a fixed key."""
        if self._explicit_api_key:
            return False
        return _is_ali_model(self.default_model)

    def _make_ali_pool_raw_call(
        self,
        model: str,
        all_messages: List[ChatCompletionMessageParam],
        temperature: float,
        max_tokens: int,
        api_kwargs: Dict[str, Any],
        usage_task: str | None = None,
    ) -> tuple[Any, LLMUsage]:
        """Acquire a token, make the call, and retry inline on 429."""
        from shared.services.ai.ali_quota_manager import get_ali_quota_manager

        quota_manager = get_ali_quota_manager()
        base_url: Optional[str] = self._base_url

        max_retries = settings.ALI_INLINE_MAX_RETRIES
        for attempt in range(max_retries):
            lease = quota_manager.acquire_request(operation="chat_completion")
            try:
                # Hybrid rate-limit control: SDK handles per-key backoff (exp. backoff + jitter),
                # outer loop handles token rotation across the pool on persistent 429s.
                client = self._build_client(
                    api_key=lease.api_key,
                    base_url=base_url,
                    max_retries=settings.ALI_SDK_MAX_RETRIES,
                )
                started_at = time.monotonic()
                response = create_completion(client.chat.completions.create, byok=self._uses_byok,
                    model=model,
                    messages=all_messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    **api_kwargs,
                )
                duration_ms = max(int((time.monotonic() - started_at) * 1000), 0)
                if not response.choices:
                    raise LLMServiceException(
                        internal_message="AI returned empty result",
                        provider=self.default_model,
                    )
                usage = _extract_usage(response)
                record_provider_usage(
                    usage,
                    model=model,
                    task=usage_task,
                    duration_ms=duration_ms,
                )
                return response, usage
            except openai.RateLimitError as exc:
                retry_after = _parse_retry_after(exc)
                quota_manager.mark_rate_limited(lease.token_id, retry_after)
                logger.warning(
                    f"Ali token {lease.token_id} rate-limited (attempt {attempt + 1}/{max_retries}), "
                    f"cooling down {retry_after}s and retrying with next token"
                )
                if attempt == max_retries - 1:
                    raise LLMServiceException(
                        internal_message=f"All Ali tokens exhausted after {max_retries} retries: {exc}",
                        provider=self.default_model,
                        original_exception=exc,
                    ) from exc
            except (KnowhereException, ParsingOwnerError):
                raise
            except Exception as exc:
                masked_api_key = mask_api_key(lease.api_key)
                logger.error(
                    "LLM request failed (Ali pool): model={model}, token_id={token_id}, api_key={api_key}, error={error}",
                    model=model,
                    token_id=lease.token_id,
                    api_key=masked_api_key,
                    error=exc,
                )
                raise LLMServiceException(
                    internal_message=(
                        "API request failed "
                        f"(Ali pool, token_id={lease.token_id}, api_key={masked_api_key}): {exc}"
                    ),
                    provider=self.default_model,
                    original_exception=exc,
                ) from exc
        # unreachable but satisfies the type checker
        raise LLMServiceException(
            internal_message="Ali token pool retry loop exited unexpectedly",
            provider=self.default_model,
        )

    def _make_ali_pool_call(
        self,
        model: str,
        all_messages: List[ChatCompletionMessageParam],
        temperature: float,
        max_tokens: int,
        api_kwargs: Dict[str, Any],
        usage_task: str | None = None,
    ) -> tuple[str, LLMUsage]:
        response, usage = self._make_ali_pool_raw_call(
            model=model,
            all_messages=all_messages,
            temperature=temperature,
            max_tokens=max_tokens,
            api_kwargs=api_kwargs,
            usage_task=usage_task,
        )
        return response.choices[0].message.content or "", usage

    # ------------------------------------------------------------------

    def chat_completion_raw_with_usage(
        self,
        messages: Union[str, List[ChatCompletionMessageParam]],
        model: Optional[str] = None,
        temperature: float = 0.1,
        max_tokens: int = 4096,
        top_p: Optional[float] = None,
        timeout: Optional[int] = None,
        **kwargs,
    ) -> tuple[Any, LLMUsage]:
        all_messages: List[ChatCompletionMessageParam]
        if isinstance(messages, list):
            all_messages = messages  # type: ignore[assignment]
        else:
            all_messages = [{"role": "user", "content": str(messages)}]

        usage_task = str(kwargs.pop("usage_task", "") or "") or None
        api_kwargs: Dict[str, Any] = {}
        if top_p is not None:
            api_kwargs["top_p"] = top_p
        if timeout is not None:
            api_kwargs["timeout"] = timeout
        allowed_api_params = {
            "n", "stop", "presence_penalty", "frequency_penalty",
            "logit_bias", "user", "seed", "tools", "tool_choice",
            "response_format", "logprobs", "top_logprobs", "extra_body",
        }
        for key, value in kwargs.items():
            if key in allowed_api_params:
                api_kwargs[key] = value

        if "extra_body" not in api_kwargs:
            api_kwargs["extra_body"] = {
                "enable_thinking": False,
                "thinking": {"type": "disabled"},
            }
        else:
            extra_body = api_kwargs["extra_body"]
            if isinstance(extra_body, dict):
                extra_body.setdefault("enable_thinking", False)
                extra_body.setdefault("thinking", {"type": "disabled"})

        effective_model = model or self.default_model
        if _should_mock_llm_calls():
            content = build_mock_chat_completion_response(
                messages=all_messages,
                model_name=effective_model,
            )
            return {"mock_content": content}, _empty_usage()

        lease = self._acquire_page_memory_vlm_lease(usage_task=usage_task)
        try:
            if self._should_use_ali_pool():
                return self._make_ali_pool_raw_call(
                    model=effective_model,
                    all_messages=all_messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    api_kwargs=api_kwargs,
                    usage_task=usage_task,
                )

            client = self._client
            if client is None:
                raise LLMServiceException(
                    internal_message="OpenAI client is not initialized for direct provider requests",
                    provider=self.default_model,
                )
            started_at = time.monotonic()
            response = create_completion(client.chat.completions.create, byok=self._uses_byok,
                model=effective_model,
                messages=all_messages,
                temperature=temperature,
                max_tokens=max_tokens,
                **api_kwargs,
            )
            duration_ms = max(int((time.monotonic() - started_at) * 1000), 0)
            if self._uses_byok:
                _validate_byok_completion(response)
            if not response.choices:
                raise LLMServiceException(
                    internal_message="AI returned empty result",
                    provider=self.default_model,
                )
            usage = _extract_usage(response)
            record_provider_usage(
                usage,
                model=effective_model,
                task=usage_task,
                duration_ms=duration_ms,
            )
            return response, usage
        except (KnowhereException, ParsingOwnerError):
            raise
        except Exception as exc:
            if self._uses_byok:
                raise classify_byok_provider_error(exc) from None
            base_url = getattr(self._client, "base_url", None)
            logger.error(
                "LLM raw request failed: model={model}, base_url={base_url}, error_chain={error_chain}",
                model=effective_model,
                base_url=base_url,
                error_chain=_summarize_exception_chain(exc),
            )
            raise LLMServiceException(
                internal_message=f"API request failed: {_summarize_exception_chain(exc)}",
                provider=self.default_model,
                original_exception=exc,
            ) from exc
        finally:
            self._release_page_memory_vlm_lease(lease)

    def chat_completion_with_usage(
        self,
        messages: Union[str, List[ChatCompletionMessageParam]],
        model: Optional[str] = None,
        temperature: float = 0.1,
        max_tokens: int = 4096,
        top_p: Optional[float] = None,
        timeout: Optional[int] = None,
        **kwargs,
    ) -> tuple[str, LLMUsage]:
        all_messages: List[ChatCompletionMessageParam]
        if isinstance(messages, list):
            all_messages = messages  # type: ignore[assignment]
        else:
            all_messages = [{"role": "user", "content": str(messages)}]

        usage_task = str(kwargs.pop("usage_task", "") or "") or None
        api_kwargs: Dict[str, Any] = {}
        if top_p is not None:
            api_kwargs["top_p"] = top_p
        if timeout is not None:
            api_kwargs["timeout"] = timeout

        allowed_api_params = {
            "n", "stop", "presence_penalty", "frequency_penalty",
            "logit_bias", "user", "seed", "tools", "tool_choice",
            "response_format", "logprobs", "top_logprobs", "extra_body",
        }
        for key, value in kwargs.items():
            if key in allowed_api_params:
                api_kwargs[key] = value

        # ── disable thinking mode (Qwen default) ──
        # Qwen3.5 by default enables thinking mode, which wastes tokens by outputting <think>...</think>
        # Only inject the disable flag when the caller hasn't already set extra_body
        # (e.g. DeepSeek thinking mode explicitly passes its own extra_body).
        if "extra_body" not in api_kwargs:
            api_kwargs["extra_body"] = {
                "enable_thinking": False,
                "thinking": {"type": "disabled"},
            }
        else:
            extra_body = api_kwargs["extra_body"]
            if isinstance(extra_body, dict):
                extra_body.setdefault("enable_thinking", False)
                extra_body.setdefault("thinking", {"type": "disabled"})

        effective_model = model or self.default_model
        if _should_mock_llm_calls():
            return build_mock_chat_completion_response(
                messages=all_messages,
                model_name=effective_model,
            ), _empty_usage()

        lease = self._acquire_page_memory_vlm_lease(usage_task=usage_task)
        try:
            # Route through Ali token pool when applicable
            if self._should_use_ali_pool():
                return self._make_ali_pool_call(
                    model=effective_model,
                    all_messages=all_messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    api_kwargs=api_kwargs,
                    usage_task=usage_task,
                )

            # Non-Ali path: use the single pre-configured client
            client = self._client
            if client is None:
                raise LLMServiceException(
                    internal_message="OpenAI client is not initialized for direct provider requests",
                    provider=self.default_model,
                )
            started_at = time.monotonic()
            response = create_completion(client.chat.completions.create, byok=self._uses_byok,
                model=effective_model,
                messages=all_messages,
                temperature=temperature,
                max_tokens=max_tokens,
                **api_kwargs,
            )
            duration_ms = max(int((time.monotonic() - started_at) * 1000), 0)

            if self._uses_byok:
                _validate_byok_completion(response)
            choices = response.choices
            if not choices:
                raise LLMServiceException(
                    internal_message="AI returned empty result",
                    provider=self.default_model,
                )

            content = choices[0].message.content or ""
            usage = _extract_usage(response)
            record_provider_usage(
                usage,
                model=effective_model,
                task=usage_task,
                duration_ms=duration_ms,
            )
            return content, usage
        except (KnowhereException, ParsingOwnerError):
            raise
        except Exception as exc:
            if self._uses_byok:
                raise classify_byok_provider_error(exc) from None
            base_url = getattr(self._client, "base_url", None)
            logger.error(
                "LLM request failed: model={model}, base_url={base_url}, error_chain={error_chain}",
                model=effective_model,
                base_url=base_url,
                error_chain=_summarize_exception_chain(exc),
            )
            raise LLMServiceException(
                internal_message=f"API request failed: {_summarize_exception_chain(exc)}",
                provider=self.default_model,
                original_exception=exc,
            ) from exc
        finally:
            self._release_page_memory_vlm_lease(lease)

    def chat_completion(
        self,
        messages: Union[str, List[ChatCompletionMessageParam]],
        model: Optional[str] = None,
        temperature: float = 0.1,
        max_tokens: int = 4096,
        top_p: Optional[float] = None,
        timeout: Optional[int] = None,
        **kwargs,
    ) -> str:
        content, _usage = self.chat_completion_with_usage(
            messages=messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            top_p=top_p,
            timeout=timeout,
            **kwargs,
        )
        return content


def _parse_retry_after(exc: openai.RateLimitError) -> int:
    """Extract Retry-After seconds from a RateLimitError, with sane bounds."""
    try:
        if hasattr(exc, "response") and exc.response is not None:
            header_value = exc.response.headers.get(
                "retry-after"
            ) or exc.response.headers.get("Retry-After")
            if header_value:
                return max(1, min(int(header_value), 120))
    except (ValueError, TypeError, AttributeError) as parse_error:
        logger.debug(f"Could not parse retry-after header: {parse_error}")
    return settings.ALI_TOKEN_COOLDOWN_SECONDS


@lru_cache(maxsize=_BYOK_CLIENT_CACHE_LIMIT)
def _get_byok_client(
    model: str | None, api_key: str | None, api_url: str, timeout: int
) -> OpenAICompatibleClientSync:
    return OpenAICompatibleClientSync(
        api_key=api_key, api_url=api_url, default_model=model, timeout=timeout,
    )


def get_openai_client(
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    timeout: int = 300,
    max_retries: int = 2,
) -> OpenAICompatibleClientSync:
    """Return a cached OpenAICompatibleClientSync instance keyed by config."""
    if api_url is not None:
        return _get_byok_client(model, api_key, api_url, timeout)
    cache_key = (model, api_key, timeout, max_retries)
    client = _client_cache.get(cache_key)
    if client is not None:
        return client
    with _client_cache_lock:
        client = _client_cache.get(cache_key)
        if client is not None:
            return client
        client = OpenAICompatibleClientSync(
            api_key=api_key,
            api_url=api_url,
            default_model=model,
            timeout=timeout,
            max_retries=max_retries,
        )
        _client_cache[cache_key] = client
        return client
