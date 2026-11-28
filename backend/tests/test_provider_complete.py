"""Gemini stays primary. Groq covers 503/504/timeout/429. Auth failures do not fall back."""

import asyncio
import logging
from types import SimpleNamespace

from analyze import analyze_query_with_gemini
from generator import generate_sql_with_gemini
from provider_complete import (
    CompleteError,
    complete_with_fallback,
    prompt_size_error,
    should_fallback_to_groq,
    should_retry_gemini,
)
from provider_errors import is_quota_error
from provider_timeout import ProviderTimeout
from safety_config import MAX_PROVIDER_PROMPT_CHARS


class _StatusError(Exception):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


class _Gemini:
    def __init__(self, *, text=None, error=None, errors=None):
        self._text = text
        self._errors = list(errors or ([] if error is None else [error]))
        self.calls = 0

    async def generate_content_async(self, prompt, request_options=None):
        self.calls += 1
        if self._errors:
            raise self._errors.pop(0)
        return SimpleNamespace(text=self._text)


def _install_groq(monkeypatch, content=None, error=None, hang=False):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    creates = {"n": 0}

    class _Completions:
        async def create(self, **kwargs):
            creates["n"] += 1
            if hang:
                await asyncio.sleep(5)
            if error is not None:
                raise error
            message = SimpleNamespace(content=content)
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    class _Groq:
        def __init__(self, api_key=None, timeout=None):
            self.chat = SimpleNamespace(completions=_Completions())

    monkeypatch.setitem(__import__("sys").modules, "groq", SimpleNamespace(AsyncGroq=_Groq))
    return creates


def test_fallback_rules_skip_auth_and_retry_only_503():
    assert should_fallback_to_groq(ProviderTimeout()) is True
    assert should_fallback_to_groq(_StatusError("gateway", 504)) is True
    assert should_fallback_to_groq(_StatusError("unavailable", 503)) is True
    assert should_fallback_to_groq(_StatusError("quota", 429)) is True
    assert is_quota_error(_StatusError("quota", 429)) is True
    assert should_fallback_to_groq(_StatusError("forbidden", 403)) is False
    assert should_retry_gemini(_StatusError("unavailable", 503)) is True
    assert should_retry_gemini(_StatusError("gateway", 504)) is False
    assert should_retry_gemini(ProviderTimeout()) is False


def test_oversized_prompt_is_rejected_without_truncation():
    blob = "x" * (MAX_PROVIDER_PROMPT_CHARS + 1)
    assert prompt_size_error(blob) == "The request is too large to send to the model."
    assert blob.startswith("x")
    assert len(blob) == MAX_PROVIDER_PROMPT_CHARS + 1


def test_gemini_504_falls_back_to_groq_for_generation(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    _install_groq(monkeypatch, content="SQL: SELECT id FROM users\nExplanation: groq path")
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(
        generate_sql_with_gemini(
            "CREATE TABLE users (id INT)",
            "list ids",
            "postgresql",
            model,
        )
    )
    assert model.calls == 1
    assert result.analysis_source == "groq"
    assert "SELECT id FROM users" in result.query
    assert result.query != "ERROR"


def test_gemini_timeout_falls_back_to_groq_for_generation(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    _install_groq(monkeypatch, content="SQL: SELECT id FROM users\nExplanation: groq timeout path")

    class Hanging:
        async def generate_content_async(self, prompt, request_options=None):
            await asyncio.sleep(5)

    monkeypatch.setattr("generator.generation_timeout_seconds", lambda: 0.05)
    result = asyncio.run(
        generate_sql_with_gemini(
            "CREATE TABLE users (id INT)",
            "list ids",
            "postgresql",
            Hanging(),
        )
    )
    assert result.analysis_source == "groq"
    assert "SELECT id FROM users" in result.query


def test_gemini_403_does_not_call_groq(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    creates = _install_groq(monkeypatch, content="SQL: SELECT 1\nExplanation: should not run")
    model = _Gemini(error=_StatusError("403 forbidden", 403))
    result = asyncio.run(
        generate_sql_with_gemini(
            "CREATE TABLE users (id INT)",
            "list ids",
            "postgresql",
            model,
        )
    )
    assert creates["n"] == 0
    assert result.analysis_source == "error"
    assert result.query == "ERROR"
    assert result.explanation == "AI generation failed."


def test_both_providers_fail_gracefully(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    _install_groq(monkeypatch, error=_StatusError("groq down", 500))
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(
        generate_sql_with_gemini(
            "CREATE TABLE users (id INT)",
            "list ids",
            "postgresql",
            model,
        )
    )
    assert result.analysis_source == "error"
    assert result.query == "ERROR"
    assert "fallback provider returned an error" in result.explanation


def test_gemini_503_retries_once_then_succeeds(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    creates = _install_groq(monkeypatch, content="should not be used")
    model = _Gemini(
        text="SQL: SELECT id FROM users\nExplanation: retried",
        errors=[_StatusError("unavailable", 503)],
    )
    result = asyncio.run(
        generate_sql_with_gemini(
            "CREATE TABLE users (id INT)",
            "list ids",
            "postgresql",
            model,
        )
    )
    assert model.calls == 2
    assert creates["n"] == 0
    assert result.analysis_source == "gemini"
    assert "SELECT id FROM users" in result.query


def test_analyze_504_falls_back_to_groq(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    payload = (
        '{"execution_plan_summary": {"node_type": "Seq Scan", "cost": 1, "rows": 1},'
        '"suggestions": [], "optimized_query": "SELECT 1", "explanation": "ok"}'
    )
    _install_groq(monkeypatch, content=payload)
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(analyze_query_with_gemini("SELECT 1", "postgresql", model))
    assert result.analysis_source == "groq"
    assert result.optimized_query == "SELECT 1"


def test_complete_rejects_prompt_before_providers(monkeypatch):
    monkeypatch.setattr("provider_complete.MAX_PROVIDER_PROMPT_CHARS", 8)

    async def boom(*args, **kwargs):
        raise AssertionError("gemini called")

    model = SimpleNamespace(generate_content_async=boom)
    try:
        asyncio.run(complete_with_fallback("0123456789", model, 1, 10, "generation"))
        assert False
    except CompleteError as exc:
        assert exc.explanation == "The request is too large to send to the model."
