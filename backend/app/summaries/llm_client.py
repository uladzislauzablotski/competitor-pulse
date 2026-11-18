"""OpenAI-compatible Chat Completions call + plain-text validation (architecture §9.1, §9.3)."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from enum import StrEnum

import httpx

from app.source.client import parse_retry_after

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
MAX_RETRY_AFTER = 120.0


class LlmResultKind(StrEnum):
    OK = "ok"
    RETRYABLE = "retryable"  # timeout, network, 5xx, 429
    UNUSABLE = "unusable"  # answered, but rejected by validation — retryable, final state "unusable"
    FATAL = "fatal"  # other 4xx, invalid response shape — no retry


@dataclass(frozen=True, slots=True)
class LlmResult:
    kind: LlmResultKind
    text: str | None = None
    error: str | None = None  # summary_error enum
    retry_after: float | None = None


def _content_and_finish(payload: object) -> tuple[str, object] | None:
    """Extract (content, finish_reason) from a Chat Completions payload; None if the shape is invalid."""
    if not isinstance(payload, dict):
        return None
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if not isinstance(content, str):  # null content = refusal / tool call: not a usable summary shape
        return None
    return content, choices[0].get("finish_reason")


def validate_completion(payload: object, max_chars: int) -> LlmResult:
    """Plain-text validation: the bundled mock cannot return JSON, so we never ask for it."""
    extracted = _content_and_finish(payload)
    if extracted is None:
        return LlmResult(LlmResultKind.FATAL, error="invalid_response")
    content, finish_reason = extracted
    if finish_reason != "stop":
        return LlmResult(LlmResultKind.UNUSABLE, error="truncated")
    text = _CONTROL.sub("", content).strip()
    if not text:
        return LlmResult(LlmResultKind.UNUSABLE, error="empty")
    if len(text) > max_chars:
        return LlmResult(LlmResultKind.UNUSABLE, error="too_long")
    return LlmResult(LlmResultKind.OK, text=text)


async def complete(
    http: httpx.AsyncClient,
    *,
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    timeout_seconds: float,
    max_chars: int,
) -> LlmResult:
    try:
        async with asyncio.timeout(timeout_seconds):  # total budget; httpx.Timeout limits each phase only
            response = await http.post(
                f"{base_url}/chat/completions",
                json={"model": model, "messages": messages, "temperature": 0.2, "max_tokens": 300},
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=httpx.Timeout(timeout_seconds),
            )
    except (TimeoutError, httpx.TimeoutException):
        return LlmResult(LlmResultKind.RETRYABLE, error="timeout")
    except httpx.HTTPError:  # transport, decoding, protocol errors
        return LlmResult(LlmResultKind.RETRYABLE, error="network")

    status = response.status_code
    if status == 429:
        retry_after = parse_retry_after(response.headers.get("retry-after"))
        capped = min(retry_after, MAX_RETRY_AFTER) if retry_after is not None else None
        return LlmResult(LlmResultKind.RETRYABLE, error="http_4xx", retry_after=capped)
    if status >= 500:
        return LlmResult(LlmResultKind.RETRYABLE, error="http_5xx")
    if status >= 400:
        return LlmResult(LlmResultKind.FATAL, error="http_4xx")
    try:
        payload = response.json()
    except ValueError:
        return LlmResult(LlmResultKind.FATAL, error="invalid_response")
    return validate_completion(payload, max_chars)
