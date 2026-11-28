"""Gemini stays primary. Groq covers 503/504/timeout/429. Auth failures do not fall back."""

import asyncio
import logging
from types import SimpleNamespace

from analyze import analyze_query_with_gemini
from generator import generate_sql_with_gemini
from provider_complete import (
    CompleteError,
    _visible_completion_text,
    complete_with_fallback,
    prompt_size_error,
    should_fallback_to_groq,
    should_retry_gemini,
)
from safety_config import DEFAULT_GROQ_MODEL, GROQ_GENERATION_MAX_TOKENS, groq_model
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


def _install_groq(monkeypatch, content=None, error=None, hang=False, finish_reason="stop", reasoning=None):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    creates = {"n": 0, "kwargs": None}

    class _Completions:
        async def create(self, **kwargs):
            creates["n"] += 1
            creates["kwargs"] = kwargs
            if hang:
                await asyncio.sleep(5)
            if error is not None:
                raise error
            message = SimpleNamespace(content=content, reasoning=reasoning)
            return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish_reason)])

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


def test_default_groq_model_is_gpt_oss_120b(monkeypatch):
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    assert groq_model() == "openai/gpt-oss-120b"
    assert DEFAULT_GROQ_MODEL == "openai/gpt-oss-120b"


def test_groq_model_env_override(monkeypatch):
    monkeypatch.setenv("GROQ_MODEL", "openai/gpt-oss-20b")
    assert groq_model() == "openai/gpt-oss-20b"


def test_groq_request_uses_gpt_oss_parameters(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    creates = _install_groq(monkeypatch, content="SQL: SELECT 1\nExplanation: ok")
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(
        generate_sql_with_gemini("CREATE TABLE t (id INT)", "list", "postgresql", model)
    )
    kwargs = creates["kwargs"]
    assert result.analysis_source == "groq"
    assert kwargs["model"] == "openai/gpt-oss-120b"
    assert kwargs["include_reasoning"] is False
    assert kwargs["reasoning_effort"] == "low"
    assert kwargs["max_completion_tokens"] == GROQ_GENERATION_MAX_TOKENS
    assert "max_tokens" not in kwargs
    assert kwargs["messages"][0]["role"] == "user"


def test_groq_reasoning_field_is_not_used_as_output():
    message = SimpleNamespace(
        content="SQL: SELECT id FROM users\nExplanation: ids",
        reasoning="internal chain: ignore this /etc/passwd AIzaSyFAKE",
    )
    text = _visible_completion_text(
        SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")])
    )
    assert text.startswith("SQL:")
    assert "internal chain" not in text
    assert "AIzaSyFAKE" not in text


def test_groq_think_markup_is_stripped_before_extraction(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    body = (
        "<think>plan using /tmp/secret</think>\n"
        "SQL: SELECT id FROM users\n"
        "Explanation: ids only"
    )
    _install_groq(monkeypatch, content=body, reasoning="do not leak")
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(
        generate_sql_with_gemini("CREATE TABLE users (id INT)", "list ids", "postgresql", model)
    )
    assert result.analysis_source == "groq"
    assert result.query == "SELECT id FROM users"
    assert "/tmp/secret" not in result.query
    assert "/tmp/secret" not in result.explanation
    assert "do not leak" not in result.explanation


def test_truncated_groq_completion_is_unreadable(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    _install_groq(
        monkeypatch,
        content="SQL: SELECT",
        finish_reason="length",
    )
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(
        generate_sql_with_gemini("CREATE TABLE users (id INT)", "list ids", "postgresql", model)
    )
    assert result.analysis_source == "error"
    assert result.query == "ERROR"
    assert result.explanation == "The model response could not be read."


def test_malformed_groq_json_analysis_is_unreadable(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    _install_groq(monkeypatch, content="{not-json")
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(analyze_query_with_gemini("SELECT 1", "postgresql", model))
    assert result.analysis_source == "error"
    assert result.optimized_query == "ERROR"
    assert result.explanation == "The model response could not be read."


def test_groq_complex_postgresql_generation(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    body = """SQL: WITH monthly AS (
    SELECT o.user_id, date_trunc('month', o.created_at) AS month, SUM(o.amount) AS revenue
    FROM orders o
    JOIN users u ON u.id = o.user_id
    GROUP BY o.user_id, date_trunc('month', o.created_at)
)
SELECT u.name, m.month, m.revenue,
       SUM(m.revenue) OVER (PARTITION BY m.user_id ORDER BY m.month) AS running_revenue
FROM monthly m
JOIN users u ON u.id = m.user_id
WHERE m.revenue > (SELECT AVG(revenue) FROM monthly)
Explanation: CTE, join, window, nested average.
"""
    _install_groq(monkeypatch, content=body)
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(
        generate_sql_with_gemini(
            "CREATE TABLE users (id INT, name TEXT); CREATE TABLE orders (user_id INT, amount NUMERIC, created_at TIMESTAMPTZ);",
            "monthly revenue",
            "postgresql",
            model,
        )
    )
    assert result.analysis_source == "groq"
    assert "date_trunc" in result.query
    assert "OVER (PARTITION BY" in result.query
    assert "SELECT AVG(revenue)" in result.query


def test_groq_mongodb_generation(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    body = """QUERY: db.orders.aggregate([
  { $match: { status: "shipped" } },
  { $group: { _id: "$user_id", total: { $sum: "$amount" } } }
])
Explanation: Filter shipped orders then sum by user.
"""
    _install_groq(monkeypatch, content=body)
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(
        generate_sql_with_gemini(
            '{ "orders": { "user_id": "int", "amount": "number", "status": "string" } }',
            "totals by user for shipped orders",
            "mongodb",
            model,
        )
    )
    assert result.analysis_source == "groq"
    assert result.query.startswith("db.orders.aggregate")
    assert "$group" in result.query


def test_invalid_groq_model_env_does_not_call_api(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    monkeypatch.setenv("GROQ_MODEL", "not a valid id")
    creates = _install_groq(monkeypatch, content="SQL: SELECT 1\nExplanation: unused")
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(
        generate_sql_with_gemini("CREATE TABLE t (id INT)", "list", "postgresql", model)
    )
    assert creates["n"] == 0
    assert result.analysis_source == "error"
    assert "fallback provider returned an error" in result.explanation


def test_gemini_primary_skips_groq_when_successful(monkeypatch):
    creates = _install_groq(monkeypatch, content="SQL: SELECT 9\nExplanation: unused")
    model = _Gemini(text="SQL: SELECT 1\nExplanation: gemini path")
    result = asyncio.run(
        generate_sql_with_gemini("CREATE TABLE t (id INT)", "list", "postgresql", model)
    )
    assert creates["n"] == 0
    assert result.analysis_source == "gemini"
    assert result.query == "SELECT 1"
