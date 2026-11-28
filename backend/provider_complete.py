"""One Gemini attempt, one optional 503 retry, then Groq for transient failures."""

import asyncio
import logging
import os
import re
import time
from typing import Optional, Tuple

from provider_errors import log_provider_failure
from provider_timeout import ProviderTimeout, await_provider
from safety_config import (
    MAX_PROVIDER_PROMPT_CHARS,
    MAX_PROVIDER_TEXT_CHARS,
    gemini_retry_delay_seconds,
    groq_model,
)

logger = logging.getLogger(__name__)

PROMPT_TOO_LARGE = "The request is too large to send to the model."
_REASONING_MARKUP = re.compile(
    r"<think>.*?</think>|<reasoning>.*?</reasoning>|<\|[^|>]+\|>",
    re.DOTALL | re.IGNORECASE,
)

_RETRY_STATUS = frozenset({503})
_FALLBACK_STATUS = frozenset({408, 429, 500, 502, 503, 504})


class CompleteError(Exception):
    """A public provider failure. explanation is safe to return to the client."""

    def __init__(self, explanation: str):
        super().__init__(explanation)
        self.explanation = explanation


def _status_code(exc: BaseException) -> Optional[int]:
    for name in ("code", "status_code"):
        value = getattr(exc, name, None)
        if isinstance(value, int):
            return value
    return None


def _category(exc: BaseException) -> str:
    if isinstance(exc, ProviderTimeout):
        return "timeout"
    code = _status_code(exc)
    if code is not None:
        return f"status_{code}"
    message = str(exc).lower()
    if "429" in message or "quota" in message or "resource_exhausted" in message:
        return "quota"
    return "other"


def should_retry_gemini(exc: BaseException) -> bool:
    """One short Gemini retry. 504 and local timeouts skip this and fall back."""
    if isinstance(exc, ProviderTimeout):
        return False
    return _status_code(exc) in _RETRY_STATUS


def should_fallback_to_groq(exc: BaseException) -> bool:
    if isinstance(exc, ProviderTimeout):
        return True
    code = _status_code(exc)
    if code in _FALLBACK_STATUS:
        return True
    message = str(exc).lower()
    return "429" in message or "quota" in message or "resource_exhausted" in message


def prompt_size_error(prompt: str) -> Optional[str]:
    if len(prompt) > MAX_PROVIDER_PROMPT_CHARS:
        return PROMPT_TOO_LARGE
    return None


def _bounded_text(text: str) -> str:
    if len(text) > MAX_PROVIDER_TEXT_CHARS:
        raise CompleteError("The model response could not be read.")
    return text


def _gemini_text(response) -> str:
    try:
        return (response.text or "").strip()
    except Exception as exc:
        log_provider_failure(logger, "Gemini response text was unreadable", exc)
        raise CompleteError("The model response could not be read.") from None


async def _gemini_once(model, prompt: str, timeout: float) -> str:
    response = await await_provider(
        model.generate_content_async(prompt, request_options={"timeout": timeout}),
        timeout,
    )
    return _bounded_text(_gemini_text(response))


def _visible_completion_text(completion) -> str:
    """Return the user-facing completion only. Reasoning fields are discarded."""
    try:
        choice = completion.choices[0]
    except (AttributeError, IndexError, TypeError):
        raise CompleteError("The model response could not be read.") from None
    if getattr(choice, "finish_reason", None) == "length":
        raise CompleteError("The model response could not be read.")
    message = getattr(choice, "message", None)
    content = getattr(message, "content", None) if message is not None else None
    if not isinstance(content, str):
        content = ""
    text = _REASONING_MARKUP.sub("", content).strip()
    if not text:
        raise CompleteError("The model response could not be read.")
    return _bounded_text(text)


async def _groq_once(prompt: str, timeout: float, max_tokens: int, kind: str) -> str:
    groq_key = os.environ.get("GROQ_API_KEY")
    if not groq_key:
        raise CompleteError(
            _kind_phrase(
                kind,
                "failed because the primary provider was unavailable and no fallback provider is configured.",
            )
        )
    import groq

    try:
        model_id = groq_model()
    except RuntimeError:
        raise CompleteError(
            _kind_phrase(kind, "failed after the fallback provider returned an error.")
        ) from None

    client = groq.AsyncGroq(api_key=groq_key, timeout=timeout)
    completion = await await_provider(
        client.chat.completions.create(
            model=model_id,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2,
            max_completion_tokens=max_tokens,
            timeout=timeout,
            include_reasoning=False,
            reasoning_effort="low",
        ),
        timeout,
    )
    return _visible_completion_text(completion)


def _kind_phrase(kind: str, suffix: str) -> str:
    label = "analysis" if kind == "analysis" else "generation"
    return f"AI {label} {suffix}"


def _log_complete(
    kind: str,
    primary_error: str,
    primary_status: Optional[int],
    primary_ms: int,
    fallback_used: bool,
    fallback_ok: Optional[bool],
    fallback_ms: Optional[int],
    total_ms: int,
    source: str,
) -> None:
    logger.info(
        "provider_complete kind=%s primary=gemini fallback=groq "
        "primary_error=%s primary_status=%s primary_ms=%s "
        "fallback_used=%s fallback_ok=%s fallback_ms=%s total_ms=%s source=%s",
        kind,
        primary_error,
        primary_status if primary_status is not None else "-",
        primary_ms,
        fallback_used,
        fallback_ok if fallback_ok is not None else "-",
        fallback_ms if fallback_ms is not None else "-",
        total_ms,
        source,
    )


async def complete_with_fallback(
    prompt: str,
    model,
    timeout: float,
    groq_max_tokens: int,
    kind: str,
) -> Tuple[str, str]:
    """Return (text, source). source is gemini or groq. Failures raise CompleteError."""
    size_error = prompt_size_error(prompt)
    if size_error:
        raise CompleteError(size_error)

    started = time.monotonic()
    primary_error = "none"
    primary_status: Optional[int] = None
    gemini_exc: Optional[BaseException] = None
    text = ""

    gemini_started = time.monotonic()
    try:
        text = await _gemini_once(model, prompt, timeout)
    except Exception as exc:
        gemini_exc = exc
        primary_error = _category(exc)
        primary_status = _status_code(exc)
        if should_retry_gemini(exc):
            logger.warning("Gemini %s retrying once after %s", kind, primary_error)
            await asyncio.sleep(gemini_retry_delay_seconds())
            try:
                text = await _gemini_once(model, prompt, timeout)
                gemini_exc = None
                primary_error = "retried_ok"
            except Exception as retry_exc:
                gemini_exc = retry_exc
                primary_error = _category(retry_exc)
                primary_status = _status_code(retry_exc)
    primary_ms = int((time.monotonic() - gemini_started) * 1000)

    if gemini_exc is None:
        _log_complete(
            kind, primary_error, primary_status, primary_ms, False, None, None,
            int((time.monotonic() - started) * 1000), "gemini",
        )
        return text, "gemini"

    if not should_fallback_to_groq(gemini_exc):
        log_provider_failure(logger, f"Gemini {kind} failed", gemini_exc)
        _log_complete(
            kind, primary_error, primary_status, primary_ms, False, None, None,
            int((time.monotonic() - started) * 1000), "error",
        )
        raise CompleteError(_kind_phrase(kind, "failed."))

    logger.warning("Gemini %s unavailable (%s). Attempting Groq fallback.", kind, primary_error)
    fallback_started = time.monotonic()
    try:
        text = await _groq_once(prompt, timeout, groq_max_tokens, kind)
    except CompleteError:
        fallback_ms = int((time.monotonic() - fallback_started) * 1000)
        _log_complete(
            kind, primary_error, primary_status, primary_ms, True, False, fallback_ms,
            int((time.monotonic() - started) * 1000), "error",
        )
        raise
    except ProviderTimeout:
        logger.warning("Groq %s fallback timed out", kind)
        fallback_ms = int((time.monotonic() - fallback_started) * 1000)
        _log_complete(
            kind, primary_error, primary_status, primary_ms, True, False, fallback_ms,
            int((time.monotonic() - started) * 1000), "error",
        )
        raise CompleteError(_kind_phrase(kind, "timed out.")) from None
    except Exception as groq_exc:
        log_provider_failure(logger, f"Groq {kind} fallback failed", groq_exc)
        fallback_ms = int((time.monotonic() - fallback_started) * 1000)
        _log_complete(
            kind, primary_error, primary_status, primary_ms, True, False, fallback_ms,
            int((time.monotonic() - started) * 1000), "error",
        )
        raise CompleteError(
            _kind_phrase(kind, "failed after the fallback provider returned an error.")
        ) from None

    fallback_ms = int((time.monotonic() - fallback_started) * 1000)
    _log_complete(
        kind, primary_error, primary_status, primary_ms, True, True, fallback_ms,
        int((time.monotonic() - started) * 1000), "groq",
    )
    return text, "groq"
