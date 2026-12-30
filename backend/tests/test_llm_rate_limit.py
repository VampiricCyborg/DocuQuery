"""What happens when the LLM provider answers 429."""

import logging
from unittest.mock import AsyncMock, patch

import groq
import httpx
import pytest

from app.api.chat import _rate_limit_message
from app.llm.exceptions import RateLimitError
from app.llm.models import LLMRequest, LLMResponse
from app.llm.providers.groq_provider import GroqProvider
from app.llm.response_generator import ResponseGenerator
from app.retrieval.retrieval_pipeline import RetrievalResult

EMPTY = RetrievalResult(query="q", chunks=[], context="", citations=[], total_retrieved=0)


class FlakyProvider:
    """Raises the queued errors one call at a time, then answers."""

    def __init__(self, *errors: Exception, tokens_before_error: int = 0) -> None:
        self.errors = list(errors)
        self.tokens_before_error = tokens_before_error
        self.calls = 0

    async def generate(self, request):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return LLMResponse(answer="ok", citations=[], model=request.model)

    async def stream(self, request):
        self.calls += 1
        if self.errors:
            for _ in range(self.tokens_before_error):
                yield "partial"
            raise self.errors.pop(0)
        yield "ok"


@pytest.fixture
def sleep():
    with patch("app.llm.response_generator.asyncio.sleep", new_callable=AsyncMock) as mock:
        yield mock


async def _stream(provider) -> str:
    return "".join([e async for e in ResponseGenerator(provider).stream("q", EMPTY, mode="llm")])


@pytest.mark.asyncio
async def test_stream_waits_as_told_and_retries_once(sleep, caplog):
    provider = FlakyProvider(RateLimitError("tokens per minute", retry_after=7))
    with caplog.at_level(logging.WARNING):
        out = await _stream(provider)
    assert '"ok"' in out and "[DONE]" in out
    assert provider.calls == 2
    sleep.assert_awaited_once_with(7)
    assert "tokens per minute" in caplog.text  # the provider's reason is recorded


@pytest.mark.asyncio
async def test_generate_retries_once(sleep):
    provider = FlakyProvider(RateLimitError("busy"))
    response = await ResponseGenerator(provider).generate("q", EMPTY, mode="llm")
    assert response.answer == "ok"
    assert provider.calls == 2


@pytest.mark.asyncio
async def test_second_rate_limit_is_reported(sleep):
    provider = FlakyProvider(RateLimitError("busy", 1), RateLimitError("busy", 1))
    with pytest.raises(RateLimitError):
        await _stream(provider)
    assert provider.calls == 2


@pytest.mark.asyncio
async def test_long_wait_is_reported_at_once(sleep):
    provider = FlakyProvider(RateLimitError("requests per day", retry_after=860))
    with pytest.raises(RateLimitError):
        await _stream(provider)
    assert provider.calls == 1
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_retry_once_text_has_been_sent(sleep):
    provider = FlakyProvider(RateLimitError("busy", 1), tokens_before_error=1)
    with pytest.raises(RateLimitError):
        await _stream(provider)
    assert provider.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("header", "expected"), [("12", 12.0), ("soon", None), (None, None)])
async def test_groq_retry_after_header_is_read(header, expected):
    response = httpx.Response(
        429, headers={"retry-after": header} if header else {}, request=httpx.Request("POST", "http://groq")
    )
    provider = GroqProvider(api_key="k")
    provider._client.chat.completions.create = AsyncMock(
        side_effect=groq.RateLimitError("limited", response=response, body=None)
    )
    request = LLMRequest("s", "q", "", "m", 0.1, 10)
    with pytest.raises(RateLimitError) as info:
        await provider.generate(request)
    assert info.value.retry_after == expected


@pytest.mark.parametrize(
    ("retry_after", "text"),
    [(None, "a few seconds"), (0.2, "in 1 second."), (11.3, "in 12 seconds."), (860, "usage limit")],
)
def test_message_says_when_to_retry(retry_after, text):
    message = _rate_limit_message(RateLimitError("org_secret internal wording", retry_after))
    assert text in message
    assert "org_secret" not in message
