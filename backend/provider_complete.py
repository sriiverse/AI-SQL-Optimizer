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
    GROQ_RETRY_MAX_TOKENS,
    MAX_PROVIDER_PROMPT_CHARS,
    MAX_PROVIDER_TEXT_CHARS,
    gemini_retry_delay_seconds,
    groq_model,
)

logger = logging.getLogger(__name__)

PROMPT_TOO_LARGE = "The request is too large to send to the model."
TRUNCATED_RESPONSE = "The model response was truncated."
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


def _choice_message(completion):
    try:
        return completion.choices[0], getattr(completion.choices[0], "message", None)
    except (AttributeError, IndexError, TypeError):
        return None, None


def _completion_usage(completion) -> Optional[int]:
    usage = getattr(completion, "usage", None)
    tokens = getattr(usage, "completion_tokens", None)
    return tokens if isinstance(tokens, int) else None


def _visible_content(message) -> str:
    content = getattr(message, "content", None) if message is not None else None
    if not isinstance(content, str):
        content = ""
    return _REASONING_MARKUP.sub("", content).strip()


def _log_groq_completion(model_id: str, completion, kind: str, attempt: int) -> None:
    choice, message = _choice_message(completion)
    finish = getattr(choice, "finish_reason", None) if choice is not None else None
    content = getattr(message, "content", None) if message is not None else None
    reasoning = getattr(message, "reasoning", None) if message is not None else None
    logger.info(
        "groq_completion provider=groq kind=%s model=%s attempt=%s "
        "finish_reason=%s content_present=%s reasoning_present=%s completion_tokens=%s",
        kind,
        model_id,
        attempt,
        finish if finish else "-",
        "yes" if isinstance(content, str) and content.strip() else "no",
        "yes" if isinstance(reasoning, str) and reasoning.strip() else "no",
        _completion_usage(completion) if _completion_usage(completion) is not None else "-",
    )


def _visible_completion_text(completion) -> str:
    """Return the user-facing completion only. Reasoning fields are discarded."""
    choice, message = _choice_message(completion)
    if choice is None:
        raise CompleteError("The model response could not be read.")
    if getattr(choice, "finish_reason", None) == "length":
        raise CompleteError(TRUNCATED_RESPONSE)
    text = _visible_content(message)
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
    budget = max_tokens
    retried = False
    attempt = 1
    while True:
        completion = await await_provider(
            client.chat.completions.create(
                model=model_id,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.2,
                max_completion_tokens=budget,
                timeout=timeout,
                include_reasoning=False,
                reasoning_effort="low",
            ),
            timeout,
        )
        _log_groq_completion(model_id, completion, kind, attempt)
        choice, _message = _choice_message(completion)
        finish = getattr(choice, "finish_reason", None) if choice is not None else None
        if finish == "length" and not retried:
            nxt = min(budget * 2, GROQ_RETRY_MAX_TOKENS)
            if nxt > budget:
                logger.warning(
                    "Groq %s truncated finish_reason=length retry=1 budget=%s",
                    kind,
                    nxt,
                )
                budget = nxt
                retried = True
                attempt += 1
                continue
        if finish == "length":
            raise CompleteError(TRUNCATED_RESPONSE)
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
