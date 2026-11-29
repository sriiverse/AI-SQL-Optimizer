"""Diagnostic INFO events are visible without duplicating Uvicorn access logs."""

import asyncio
import logging
from types import SimpleNamespace

from app_logging import APP_LOGGER_NAMES, configure_app_logging, _HANDLER_NAME
from generator import generate_sql_with_gemini
from provider_complete import _diag


class _StatusError(Exception):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


class _Gemini:
    def __init__(self, error):
        self._error = error

    async def generate_content_async(self, prompt, request_options=None):
        raise self._error


def _install_groq(monkeypatch, content="", error=None):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")

    class _Completions:
        async def create(self, **kwargs):
            if error is not None:
                raise error
            message = SimpleNamespace(content=content, reasoning=None)
            choice = SimpleNamespace(message=message, finish_reason="stop")
            usage = SimpleNamespace(completion_tokens=8, prompt_tokens=4)
            return SimpleNamespace(choices=[choice], usage=usage)

    class _Chat:
        def __init__(self):
            self.completions = _Completions()

    class _Client:
        def __init__(self, api_key=None, timeout=None):
            self.chat = _Chat()

    class _Module:
        AsyncGroq = _Client

    monkeypatch.setitem(__import__("sys").modules, "groq", _Module())


def _named_handlers(logger):
    return [item for item in logger.handlers if getattr(item, "name", None) == _HANDLER_NAME]


def test_configure_app_logging_is_idempotent_and_sets_info():
    configure_app_logging()
    configure_app_logging()
    for name in APP_LOGGER_NAMES:
        log = logging.getLogger(name)
        assert log.level == logging.INFO
        assert log.getEffectiveLevel() == logging.INFO
        assert len(_named_handlers(log)) == 1
        assert log.propagate is True


def test_configure_does_not_change_uvicorn_access():
    access = logging.getLogger("uvicorn.access")
    prior_level = access.level
    prior_propagate = access.propagate
    prior_handlers = list(access.handlers)
    configure_app_logging()
    assert access.level == prior_level
    assert access.propagate is prior_propagate
    assert list(access.handlers) == prior_handlers
    assert not any(getattr(item, "name", None) == _HANDLER_NAME for item in access.handlers)


def test_diag_info_is_emitted_on_configured_logger(caplog):
    configure_app_logging()
    caplog.set_level(logging.INFO, logger="provider_complete")
    _diag("groq_request_started", provider="groq", kind="generation")
    assert "event=groq_request_started" in caplog.text
    assert "kind=generation" in caplog.text


def test_groq_and_extract_events_are_info_without_secrets_or_sql(monkeypatch, caplog):
    configure_app_logging()
    caplog.set_level(logging.INFO, logger="provider_complete")
    caplog.set_level(logging.INFO, logger="generator")
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    secret = "gsk_FAKEGROQKEY999"
    sql = "SELECT COALESCE(SUM(amount), 0) FROM orders WHERE email = 'hidden@example.com'"
    _install_groq(monkeypatch, content=f"Here is a guess: {sql} key={secret}")
    monkeypatch.setenv("GROQ_API_KEY", secret)
    result = asyncio.run(
        generate_sql_with_gemini(
            "CREATE TABLE orders (id INT, amount NUMERIC, email TEXT)",
            "monthly totals",
            "postgresql",
            _Gemini(_StatusError("gateway timeout", 504)),
        )
    )
    assert result.analysis_source == "error"
    text = caplog.text
    assert "event=groq_request_started" in text
    assert "event=groq_api_request_succeeded" in text
    assert "event=generation_extract" in text
    assert secret not in text
    assert "hidden@example.com" not in text
    assert "COALESCE(SUM(amount)" not in text
    assert "CREATE TABLE" not in text


def test_groq_api_request_failed_is_info(monkeypatch, caplog):
    configure_app_logging()
    caplog.set_level(logging.INFO, logger="provider_complete")
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    _install_groq(monkeypatch, error=_StatusError("groq down", 500))
    result = asyncio.run(
        generate_sql_with_gemini(
            "CREATE TABLE users (id INT)",
            "list ids",
            "postgresql",
            _Gemini(_StatusError("gateway timeout", 504)),
        )
    )
    assert "fallback provider returned an error" in result.explanation
    assert "event=groq_request_started" in caplog.text
    assert "event=groq_api_request_failed" in caplog.text
    assert "groq down" not in caplog.text
    assert "test-key" not in caplog.text
