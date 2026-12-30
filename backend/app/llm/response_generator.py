"""
Response generator — orchestrates retrieval → prompt → LLM → citations.

This is the only module that knows about both the retrieval layer and the LLM layer.
No FastAPI code here.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import AsyncGenerator

from app.core.config import get_settings
from app.llm.models import LLMRequest, LLMResponse, CitationRecord
from app.llm.prompts import get_system_prompt
from app.llm.providers.base import BaseLLMProvider
from app.llm.stream import stream_with_citations
from app.llm.exceptions import NoContextError, RateLimitError
from app.retrieval.retrieval_pipeline import RetrievalResult

logger = logging.getLogger(__name__)

# Rough chars-per-token estimate used for context truncation.
# Accurate enough for English prose; avoids a full tokeniser dependency.
_CHARS_PER_TOKEN = 4

# Wait used when a provider rate limits a request without saying for how long.
_DEFAULT_RATE_LIMIT_WAIT = 3.0


def _truncate_context(context: str, max_tokens: int) -> str:
    """Hard-truncate context to stay within the configured token budget."""
    max_chars = max_tokens * _CHARS_PER_TOKEN
    if len(context) <= max_chars:
        return context
    truncated = context[:max_chars]
    logger.warning("[generator] Context truncated from %d to %d chars", len(context), max_chars)
    return truncated


def _build_citations(result: RetrievalResult) -> list[CitationRecord]:
    document_citations = [
        CitationRecord(
            document_id=c.document_id,
            filename=c.filename,
            page=c.page,
            chunk_index=c.chunk_index,
        )
        for c in result.chunks
    ]
    web_citations = [
        CitationRecord(
            document_id=f"web:{source.url}",
            filename=source.title,
            page=0,
            chunk_index=index,
            source_type="web",
            title=source.title,
            url=source.url,
        )
        for index, source in enumerate(result.web_sources)
    ]
    return document_citations + web_citations


def _build_request(
    message: str,
    context: str,
    system_prompt: str,
    model: str,
    temperature: float,
    max_tokens: int,
) -> LLMRequest:
    prompt_chars = len(system_prompt) + len(context) + len(message)
    logger.info(
        "[generator] prompt_chars=%d context_chars=%d",
        prompt_chars, len(context),
    )
    return LLMRequest(
        system_prompt=system_prompt,
        user_message=message,
        context=context,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
    )


async def _wait_out_rate_limit(exc: RateLimitError) -> bool:
    """Log a provider 429 and sleep if the wait is short. False means do not retry."""
    max_wait = get_settings().llm_rate_limit_max_wait
    wait = _DEFAULT_RATE_LIMIT_WAIT if exc.retry_after is None else exc.retry_after
    retrying = wait <= max_wait
    logger.warning(
        "[generator] provider rate limit  retry_after=%s  retrying=%s  reason=%s",
        exc.retry_after, retrying, exc,
    )
    if retrying:
        await asyncio.sleep(wait)
    return retrying


class ResponseGenerator:
    """
    Stateless orchestrator: retrieval result → LLM response.

    Injected with a provider at construction time — no global state.
    Future phases (memory, reranking) extend this class or wrap it.
    """

    def __init__(self, provider: BaseLLMProvider) -> None:
        self._provider = provider

    async def generate(self, message: str, retrieval_result: RetrievalResult, mode: str = "docuquery") -> LLMResponse:
        """Non-streaming path — returns a complete LLMResponse with citations attached."""
        settings = get_settings()
        context, citations = self._prepare(retrieval_result, settings.llm_max_context_tokens, allow_empty=mode in ("llm", "hybrid"))

        request = _build_request(
            message=message,
            context=context,
            system_prompt=get_system_prompt(mode=mode),
            model=settings.llm_model,
            temperature=settings.llm_temperature,
            max_tokens=settings.llm_max_tokens,
        )

        t0 = time.monotonic()
        try:
            response = await self._provider.generate(request)
        except RateLimitError as exc:
            if not await _wait_out_rate_limit(exc):
                raise
            response = await self._provider.generate(request)
        logger.info(
            "[generator] generate latency=%.2fs provider=%s chunks=%d",
            time.monotonic() - t0, settings.llm_provider, len(retrieval_result.chunks),
        )

        response.citations = citations
        return response

    async def stream(
        self, message: str, retrieval_result: RetrievalResult, mode: str = "docuquery"
    ) -> AsyncGenerator[str, None]:
        """Streaming path — yields SSE-framed tokens then a citations event."""
        settings = get_settings()
        context, citations = self._prepare(retrieval_result, settings.llm_max_context_tokens, allow_empty=mode in ("llm", "hybrid"))

        request = _build_request(
            message=message,
            context=context,
            system_prompt=get_system_prompt(mode=mode),
            model=settings.llm_model,
            temperature=settings.llm_temperature,
            max_tokens=settings.llm_max_tokens,
        )

        t0 = time.monotonic()
        logger.info(
            "[generator] stream start provider=%s chunks=%d",
            settings.llm_provider, len(retrieval_result.chunks),
        )

        token_gen = self._stream_with_retry(request)
        async for event in stream_with_citations(token_gen, citations):
            yield event

        logger.info("[generator] stream end latency=%.2fs", time.monotonic() - t0)

    async def _stream_with_retry(self, request: LLMRequest) -> AsyncGenerator[str, None]:
        """Stream tokens, retrying one rate limit that arrives before the first token."""
        started = False
        try:
            async for token in self._provider.stream(request):
                started = True
                yield token
            return
        except RateLimitError as exc:
            # Once text has been sent, starting over would repeat it.
            if started or not await _wait_out_rate_limit(exc):
                raise
        async for token in self._provider.stream(request):
            yield token

    @staticmethod
    def _prepare(
        result: RetrievalResult, max_context_tokens: int, allow_empty: bool = False
    ) -> tuple[str, list[CitationRecord]]:
        # Guard first — before any work that depends on chunks being present
        if not result.chunks and not allow_empty:
            raise NoContextError("Retrieval returned no chunks — cannot generate answer.")
        # LLM mode skips retrieval, so its result holds nothing to cite.
        citations = _build_citations(result)
        context = _truncate_context(result.context, max_context_tokens)
        return context, citations
