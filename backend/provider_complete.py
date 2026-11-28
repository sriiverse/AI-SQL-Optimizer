"""One Gemini attempt, one optional 503 retry, then Groq for transient failures."""

import asyncio
import contextvars
import logging
import os
import re
import time
import uuid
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

PROVIDER_AUTH_ERROR = "PROVIDER_AUTH_ERROR"
PROVIDER_RATE_LIMIT = "PROVIDER_RATE_LIMIT"
PROVIDER_TIMEOUT = "PROVIDER_TIMEOUT"
PROVIDER_API_ERROR = "PROVIDER_API_ERROR"
EMPTY_MODEL_CONTENT = "EMPTY_MODEL_CONTENT"
OUTPUT_TRUNCATED = "OUTPUT_TRUNCATED"
RESPONSE_CONTENT_UNREADABLE = "RESPONSE_CONTENT_UNREADABLE"
RESPONSE_TOO_LARGE = "RESPONSE_TOO_LARGE"
SQL_EXTRACTION_FAILED = "SQL_EXTRACTION_FAILED"
SQL_VALIDATION_FAILED = "SQL_VALIDATION_FAILED"
_RATE_LIMIT_EVIDENCE = re.compile(
    r"(?<!\d)429(?!\d)|resource_exhausted|rate[_ ]?limit|quota[_ ]exceeded",
    re.IGNORECASE,
)

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "provider_request_id", default="-"
)
_REASONING_MARKUP = re.compile(
    r"<think>.*?</think>|<reasoning>.*?</reasoning>|<\|[^|>]+\|>",
    re.DOTALL | re.IGNORECASE,
)

_RETRY_STATUS = frozenset({503})
_FALLBACK_STATUS = frozenset({408, 429, 500, 502, 503, 504})


class CompleteError(Exception):
    """A public provider failure. explanation is safe to return to the client."""

    def __init__(self, explanation: str, category: str = PROVIDER_API_ERROR):
        super().__init__(explanation)
        self.explanation = explanation
        self.category = category


def current_request_id() -> str:
    return request_id_var.get()


def bind_request_id():
    """Reuse an outer ID. Concurrent tasks have separate ContextVars."""
    if request_id_var.get() != "-":
        return None
    return request_id_var.set(uuid.uuid4().hex[:12])


def reset_request_id(token) -> None:
    if token is not None:
        request_id_var.reset(token)


def _diag(event: str, **fields) -> None:
    """Structured diagnostics. Values must be categories, ids, or counts — never payloads."""
    parts = [f"event={event}", f"request_id={current_request_id()}"]
    for key, value in fields.items():
        if value is None or value == "":
            value = "-"
        parts.append(f"{key}={value}")
    logger.info(" ".join(parts))


def classify_provider_exc(exc: BaseException) -> str:
    if isinstance(exc, ProviderTimeout):
        return PROVIDER_TIMEOUT
    code = _status_code(exc)
    if code in (401, 403):
        return PROVIDER_AUTH_ERROR
    if code == 429:
        return PROVIDER_RATE_LIMIT
    if code in (408, 504):
        return PROVIDER_TIMEOUT
    if code is None and _RATE_LIMIT_EVIDENCE.search(str(exc)):
        return PROVIDER_RATE_LIMIT
    return PROVIDER_API_ERROR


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
        _diag("response_too_large", category=RESPONSE_TOO_LARGE)
        raise CompleteError("The model response could not be read.", RESPONSE_TOO_LARGE)
    return text


def _gemini_text(response) -> str:
    try:
        return (response.text or "").strip()
    except Exception as exc:
        log_provider_failure(logger, "Gemini response text was unreadable", exc)
        _diag("response_content_unreadable", category=RESPONSE_CONTENT_UNREADABLE)
        raise CompleteError(
            "The model response could not be read.", RESPONSE_CONTENT_UNREADABLE
        ) from None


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


def _content_kind(content) -> str:
    if content is None:
        return "none"
    if isinstance(content, str):
        return "str"
    if isinstance(content, list):
        return "list"
    return "other"


def _text_from_part(part) -> str:
    if isinstance(part, str):
        return part
    if isinstance(part, dict):
        text = part.get("text")
        return text if isinstance(text, str) else ""
    text = getattr(part, "text", None)
    return text if isinstance(text, str) else ""


def _coerce_message_text(content) -> str:
    """Groq types content as Optional[str]. Also accept a list of text parts."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(_text_from_part(part) for part in content)
    return _text_from_part(content)


def _visible_content(message) -> str:
    content = getattr(message, "content", None) if message is not None else None
    return _REASONING_MARKUP.sub("", _coerce_message_text(content)).strip()


def _log_groq_completion(model_id: str, completion, kind: str, attempt: int) -> None:
    choice, message = _choice_message(completion)
    finish = getattr(choice, "finish_reason", None) if choice is not None else None
    raw = getattr(message, "content", None) if message is not None else None
    reasoning = getattr(message, "reasoning", None) if message is not None else None
    visible = _visible_content(message)
    _diag(
        "groq_api_request_succeeded",
        provider="groq",
        model=model_id,
        kind=kind,
        attempt=attempt,
        finish_reason=finish,
        content_kind=_content_kind(raw),
        content_present="yes" if visible else "no",
        reasoning_present="yes" if isinstance(reasoning, str) and reasoning.strip() else "no",
        completion_tokens=_completion_usage(completion),
    )
    if visible:
        _diag("groq_response_has_visible_content", provider="groq", model=model_id, kind=kind)
    else:
        _diag(
            "groq_response_has_no_visible_content",
            provider="groq",
            model=model_id,
            kind=kind,
            category=EMPTY_MODEL_CONTENT,
        )


def _visible_completion_text(completion) -> str:
    """Return the user-facing completion only. Reasoning fields are discarded."""
    choice, message = _choice_message(completion)
    if choice is None:
        raise CompleteError("The model response could not be read.", RESPONSE_CONTENT_UNREADABLE)
    if getattr(choice, "finish_reason", None) == "length":
        raise CompleteError(TRUNCATED_RESPONSE, OUTPUT_TRUNCATED)
    text = _visible_content(message)
    if not text:
        raise CompleteError("The model response could not be read.", EMPTY_MODEL_CONTENT)
    return _bounded_text(text)


async def _groq_once(prompt: str, timeout: float, max_tokens: int, kind: str) -> str:
    groq_key = os.environ.get("GROQ_API_KEY")
    if not groq_key:
        raise CompleteError(
            _kind_phrase(
                kind,
                "failed because the primary provider was unavailable and no fallback provider is configured.",
            ),
            PROVIDER_API_ERROR,
        )
    import groq

    try:
        model_id = groq_model()
    except RuntimeError:
        raise CompleteError(
            _kind_phrase(kind, "failed after the fallback provider returned an error."),
            PROVIDER_API_ERROR,
        ) from None

    client = groq.AsyncGroq(api_key=groq_key, timeout=timeout)
    budget = max_tokens
    retried = False
    attempt = 1
    while True:
        _diag(
            "groq_request_started",
            provider="groq",
            model=model_id,
            kind=kind,
            attempt=attempt,
        )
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
                _diag(
                    "groq_response_was_truncated",
                    provider="groq",
                    model=model_id,
                    kind=kind,
                    category=OUTPUT_TRUNCATED,
                    retry="1",
                )
                budget = nxt
                retried = True
                attempt += 1
                continue
        if finish == "length":
            _diag(
                "groq_response_was_truncated",
                provider="groq",
                model=model_id,
                kind=kind,
                category=OUTPUT_TRUNCATED,
                retry="0",
            )
            raise CompleteError(TRUNCATED_RESPONSE, OUTPUT_TRUNCATED)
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
    token = bind_request_id()
    try:
        return await _complete_with_fallback(
            prompt, model, timeout, groq_max_tokens, kind
        )
    finally:
        reset_request_id(token)


async def _complete_with_fallback(
    prompt: str,
    model,
    timeout: float,
    groq_max_tokens: int,
    kind: str,
) -> Tuple[str, str]:
    size_error = prompt_size_error(prompt)
    if size_error:
        raise CompleteError(size_error, PROVIDER_API_ERROR)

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
        _diag(
            "gemini_attempt_failure",
            provider="gemini",
            kind=kind,
            category=classify_provider_exc(exc),
            http_status=primary_status,
        )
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
                _diag(
                    "gemini_attempt_failure",
                    provider="gemini",
                    kind=kind,
                    category=classify_provider_exc(retry_exc),
                    http_status=primary_status,
                    attempt=2,
                )
    primary_ms = int((time.monotonic() - gemini_started) * 1000)

    if gemini_exc is None:
        _log_complete(
            kind, primary_error, primary_status, primary_ms, False, None, None,
            int((time.monotonic() - started) * 1000), "gemini",
        )
        _diag(
            "provider_completion_returned_successfully",
            provider="gemini",
            kind=kind,
            source="gemini",
        )
        return text, "gemini"

    if not should_fallback_to_groq(gemini_exc):
        log_provider_failure(logger, f"Gemini {kind} failed", gemini_exc)
        _log_complete(
            kind, primary_error, primary_status, primary_ms, False, None, None,
            int((time.monotonic() - started) * 1000), "error",
        )
        raise CompleteError(
            _kind_phrase(kind, "failed."),
            classify_provider_exc(gemini_exc),
        )

    logger.warning("Gemini %s unavailable (%s). Attempting Groq fallback.", kind, primary_error)
    fallback_started = time.monotonic()
    try:
        text = await _groq_once(prompt, timeout, groq_max_tokens, kind)
    except CompleteError as exc:
        fallback_ms = int((time.monotonic() - fallback_started) * 1000)
        if exc.category not in {EMPTY_MODEL_CONTENT, OUTPUT_TRUNCATED}:
            _diag(
                "groq_api_request_failed",
                provider="groq",
                kind=kind,
                category=exc.category,
                fallback_ms=fallback_ms,
            )
        _log_complete(
            kind, primary_error, primary_status, primary_ms, True, False, fallback_ms,
            int((time.monotonic() - started) * 1000), "error",
        )
        raise
    except ProviderTimeout:
        fallback_ms = int((time.monotonic() - fallback_started) * 1000)
        _diag(
            "groq_api_request_failed",
            provider="groq",
            kind=kind,
            category=PROVIDER_TIMEOUT,
            fallback_ms=fallback_ms,
        )
        logger.warning("Groq %s fallback timed out", kind)
        _log_complete(
            kind, primary_error, primary_status, primary_ms, True, False, fallback_ms,
            int((time.monotonic() - started) * 1000), "error",
        )
        raise CompleteError(_kind_phrase(kind, "timed out."), PROVIDER_TIMEOUT) from None
    except Exception as groq_exc:
        fallback_ms = int((time.monotonic() - fallback_started) * 1000)
        category = classify_provider_exc(groq_exc)
        _diag(
            "groq_api_request_failed",
            provider="groq",
            kind=kind,
            category=category,
            http_status=_status_code(groq_exc),
            fallback_ms=fallback_ms,
        )
        log_provider_failure(logger, f"Groq {kind} fallback failed", groq_exc)
        _log_complete(
            kind, primary_error, primary_status, primary_ms, True, False, fallback_ms,
            int((time.monotonic() - started) * 1000), "error",
        )
        raise CompleteError(
            _kind_phrase(kind, "failed after the fallback provider returned an error."),
            category,
        ) from None

    fallback_ms = int((time.monotonic() - fallback_started) * 1000)
    _log_complete(
        kind, primary_error, primary_status, primary_ms, True, True, fallback_ms,
        int((time.monotonic() - started) * 1000), "groq",
    )
    _diag(
        "provider_completion_returned_successfully",
        provider="groq",
        kind=kind,
        source="groq",
        fallback_ms=fallback_ms,
    )
    return text, "groq"
