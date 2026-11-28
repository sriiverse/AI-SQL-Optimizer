"""Gemini stays primary. Groq covers 503/504/timeout/429. Auth failures do not fall back."""

import asyncio
import logging
from types import SimpleNamespace

from analyze import analyze_query_with_gemini
from generator import generate_sql_with_gemini
from fastapi.testclient import TestClient

from generator import _extract_generated
from main import app
from provider_complete import (
    CompleteError,
    EMPTY_MODEL_CONTENT,
    OUTPUT_TRUNCATED,
    PROVIDER_API_ERROR,
    PROVIDER_AUTH_ERROR,
    PROVIDER_RATE_LIMIT,
    PROVIDER_TIMEOUT,
    RESPONSE_CONTENT_UNREADABLE,
    RESPONSE_TOO_LARGE,
    SQL_EXTRACTION_FAILED,
    SQL_VALIDATION_FAILED,
    TRUNCATED_RESPONSE,
    _bounded_text,
    _coerce_message_text,
    _visible_completion_text,
    classify_provider_exc,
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
    finishes = list(finish_reason) if isinstance(finish_reason, (list, tuple)) else None
    bodies = list(content) if isinstance(content, list) else None

    class _Completions:
        async def create(self, **kwargs):
            index = creates["n"]
            creates["n"] += 1
            creates["kwargs"] = kwargs
            if hang:
                await asyncio.sleep(5)
            if error is not None:
                raise error
            body = bodies[min(index, len(bodies) - 1)] if bodies is not None else content
            reason = finishes[min(index, len(finishes) - 1)] if finishes is not None else finish_reason
            message = SimpleNamespace(content=body, reasoning=reasoning)
            choice = SimpleNamespace(message=message, finish_reason=reason)
            usage = SimpleNamespace(completion_tokens=8, prompt_tokens=4)
            return SimpleNamespace(choices=[choice], usage=usage)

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


def test_truncated_groq_completion_is_identified(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    creates = _install_groq(
        monkeypatch,
        content="SQL: SELECT",
        finish_reason="length",
    )
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(
        generate_sql_with_gemini("CREATE TABLE users (id INT)", "list ids", "postgresql", model)
    )
    assert creates["n"] == 2
    assert result.analysis_source == "error"
    assert result.query == "ERROR"
    assert result.explanation == TRUNCATED_RESPONSE


def test_truncated_groq_retries_once_then_succeeds(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    creates = _install_groq(
        monkeypatch,
        content=["SQL: SELECT", "SQL: SELECT id FROM users\nExplanation: ids"],
        finish_reason=["length", "stop"],
    )
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(
        generate_sql_with_gemini("CREATE TABLE users (id INT)", "list ids", "postgresql", model)
    )
    assert creates["n"] == 2
    assert result.analysis_source == "groq"
    assert result.query == "SELECT id FROM users"


def test_empty_groq_content_is_unreadable(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    _install_groq(monkeypatch, content="   ")
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(
        generate_sql_with_gemini("CREATE TABLE users (id INT)", "list ids", "postgresql", model)
    )
    assert result.analysis_source == "error"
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


COMPLEX_PG = """WITH monthly AS (
    SELECT o.user_id, date_trunc('month', o.created_at) AS month, SUM(o.amount) AS revenue
    FROM orders o
    JOIN users u ON u.id = o.user_id
    JOIN payments p ON p.order_id = o.id
    GROUP BY o.user_id, date_trunc('month', o.created_at)
)
SELECT u.name, m.month, m.revenue,
       SUM(m.revenue) OVER (PARTITION BY m.user_id ORDER BY m.month) AS running_revenue
FROM monthly m
JOIN users u ON u.id = m.user_id
WHERE m.revenue > (SELECT AVG(revenue) FROM monthly)
"""


def test_extract_gpt_oss_introductory_prose_before_sql_label():
    body = "Here is a PostgreSQL query that covers the report.\nSQL: SELECT id FROM users\nExplanation: ids"
    extracted, reject = _extract_generated(body, "postgresql")
    assert reject is None
    assert extracted[0] == "SELECT id FROM users"


def test_extract_sql_label_without_preamble():
    extracted, reject = _extract_generated(
        "SQL: SELECT id FROM users\nExplanation: ids", "postgresql"
    )
    assert reject is None
    assert extracted[0] == "SELECT id FROM users"


def test_extract_markdown_fence_with_surrounding_prose():
    body = "Sure.\n```sql\nSELECT id FROM users\n```\nHope that helps."
    extracted, reject = _extract_generated(body, "postgresql")
    assert reject is None
    assert extracted[0] == "SELECT id FROM users"


def test_extract_plain_select():
    extracted, reject = _extract_generated("SELECT id FROM users", "postgresql")
    assert reject is None
    assert extracted[0] == "SELECT id FROM users"


def test_extract_complex_cte_joins_windows_subquery_date_trunc():
    extracted, reject = _extract_generated("SQL:\n" + COMPLEX_PG + "\nExplanation: report", "postgresql")
    assert reject is None
    query = extracted[0]
    assert "date_trunc" in query
    assert "JOIN payments" in query
    assert "OVER (PARTITION BY" in query
    assert "SELECT AVG(revenue)" in query
    assert query.lstrip().upper().startswith("WITH")


def test_extract_old_logic_rejected_preamble_now_accepted():
    body = "I'll write this with a CTE.\nSQL:\n" + COMPLEX_PG + "\nExplanation: cte"
    extracted, reject = _extract_generated(body, "postgresql")
    assert reject is None
    assert "WITH monthly" in extracted[0]


def test_extract_rejects_malformed_non_sql():
    extracted, reject = _extract_generated(
        "SQL: this is not a statement\nExplanation: nope", "postgresql"
    )
    assert extracted is None
    assert reject == "invalid_query"


def test_extract_rejects_mixed_prose_without_label_or_fence():
    extracted, reject = _extract_generated(
        "Here is a guess: SELECT id FROM orders", "postgresql"
    )
    assert extracted is None
    assert reject == "no_statement"


def _labeled(sql: str, explanation: str = "notes") -> str:
    return f"SQL:\n{sql}\nExplanation: {explanation}"


def test_extract_nested_coalesce_sum_and_round_avg():
    coalesce, reject = _extract_generated(
        _labeled("SELECT COALESCE(SUM(amount), 0) AS total FROM orders"),
        "postgresql",
    )
    assert reject is None
    assert "COALESCE(SUM(amount), 0)" in coalesce[0]
    compact, reject = _extract_generated(
        _labeled("SELECT COALESCE(SUM(amount),0) AS total FROM orders"),
        "postgresql",
    )
    assert reject is None
    assert "COALESCE(SUM(amount),0)" in compact[0]
    rounded, reject = _extract_generated(
        _labeled("SELECT ROUND(AVG(amount), 2) AS avg_amount FROM orders"),
        "postgresql",
    )
    assert reject is None
    assert "ROUND(AVG(amount), 2)" in rounded[0]


def test_extract_nested_sum_case_when():
    extracted, reject = _extract_generated(
        _labeled(
            "SELECT SUM(CASE WHEN status = 'open' THEN amount ELSE 0 END) AS open_amount FROM orders"
        ),
        "postgresql",
    )
    assert reject is None
    assert "SUM(CASE WHEN" in extracted[0]


def test_extract_postgres_casts_and_json_operators():
    cast_op, reject = _extract_generated(
        _labeled("SELECT created_at::date AS day, amount::numeric FROM orders"),
        "postgresql",
    )
    assert reject is None
    assert "created_at::date" in cast_op[0]
    cast_fn, reject = _extract_generated(
        _labeled("SELECT CAST(amount AS NUMERIC) AS amount FROM orders"),
        "postgresql",
    )
    assert reject is None
    assert "CAST(amount AS NUMERIC)" in cast_fn[0]
    json_ops, reject = _extract_generated(
        _labeled(
            "SELECT payload->>'name' AS name, payload->'meta', payload#>'{a}', payload#>>'{a,b}' FROM events"
        ),
        "postgresql",
    )
    assert reject is None
    assert "payload->>'name'" in json_ops[0]
    assert "payload#>>'{a,b}'" in json_ops[0]


def test_extract_multiline_cte_and_window_with_nested_aggregates():
    sql = """WITH monthly AS (
    SELECT o.user_id, date_trunc('month', o.created_at) AS month,
           COALESCE(SUM(o.amount), 0) AS revenue
    FROM orders o
    JOIN users u ON u.id = o.user_id
    GROUP BY o.user_id, date_trunc('month', o.created_at)
)
SELECT u.name, m.month, m.revenue,
       ROUND(AVG(m.revenue) OVER (PARTITION BY m.user_id), 2) AS avg_revenue,
       SUM(m.revenue) OVER (PARTITION BY m.user_id ORDER BY m.month) AS running_revenue
FROM monthly m
JOIN users u ON u.id = m.user_id
WHERE m.revenue > (SELECT AVG(revenue) FROM monthly)"""
    extracted, reject = _extract_generated(_labeled(sql, "CTE/window monthly report"), "postgresql")
    assert reject is None
    assert extracted[0].lstrip().upper().startswith("WITH")
    assert "COALESCE(SUM(o.amount), 0)" in extracted[0]
    assert "ROUND(AVG(m.revenue) OVER (PARTITION BY m.user_id), 2)" in extracted[0]
    assert extracted[1] == "CTE/window monthly report"


def test_extract_explanation_allows_harmless_slashes():
    extracted, reject = _extract_generated(
        _labeled(
            "SELECT 1",
            "Uses CTE/window functions and reports kg/day plus a ratio of units.",
        ),
        "postgresql",
    )
    assert reject is None
    assert "CTE/window" in extracted[1]
    assert "kg/day" in extracted[1]


def test_extract_rejects_unbalanced_parentheses_and_malformed_sql():
    unbalanced, reject = _extract_generated(
        _labeled("SELECT COALESCE(SUM(amount), 0 FROM orders"),
        "postgresql",
    )
    assert unbalanced is None
    assert reject == "invalid_query"
    malformed, reject = _extract_generated(
        "SQL: this is not a statement\nExplanation: nope", "postgresql"
    )
    assert malformed is None
    assert reject == "invalid_query"


def test_extract_rejects_path_like_tokens_and_compact_assignment():
    sql_path, reject = _extract_generated(
        _labeled("SELECT * FROM ../etc/passwd"),
        "postgresql",
    )
    assert sql_path is None
    assert reject == "invalid_query"
    sql_assign, reject = _extract_generated(
        "SQL: SELECT id FROM users\nkey=AIzaSYFAKEKEYFORTESTONLY000000\nExplanation: ids",
        "postgresql",
    )
    assert sql_assign is None
    assert reject == "invalid_query"
    path_expl, reject = _extract_generated(
        _labeled("SELECT 1", "see /etc/passwd and docs/sql/guide.md"),
        "postgresql",
    )
    assert path_expl is None
    assert reject == "invalid_explanation"
    etc_expl, reject = _extract_generated(
        _labeled("SELECT 1", "read etc/passwd for context"),
        "postgresql",
    )
    assert etc_expl is None
    assert reject == "invalid_explanation"
    assign_expl, reject = _extract_generated(
        _labeled("SELECT 1", "n=1 as a sentinel"),
        "postgresql",
    )
    assert assign_expl is None
    assert reject == "invalid_explanation"


def test_gemini_504_groq_preamble_sql_succeeds(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    body = (
        "Here is the query you asked for.\n"
        "SQL:\n" + COMPLEX_PG + "\n"
        "Explanation: CTE, joins, windows, nested average."
    )
    _install_groq(monkeypatch, content=body)
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(
        generate_sql_with_gemini(
            "CREATE TABLE users (id INT, name TEXT); CREATE TABLE orders (user_id INT, amount NUMERIC, created_at TIMESTAMPTZ); CREATE TABLE payments (order_id INT);",
            "monthly revenue",
            "postgresql",
            model,
        )
    )
    assert result.analysis_source == "groq"
    assert "date_trunc" in result.query
    assert result.query != "ERROR"


def test_analysis_json_with_gpt_oss_preamble(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    payload = (
        'Here is the analysis JSON.\n```json\n'
        '{"execution_plan_summary": {"node_type": "Seq Scan", "cost": 1, "rows": 1},'
        '"suggestions": [], "optimized_query": "SELECT 1", "explanation": "ok"}'
        "\n```"
    )
    _install_groq(monkeypatch, content=payload)
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(analyze_query_with_gemini("SELECT 1", "postgresql", model))
    assert result.analysis_source == "groq"
    assert result.optimized_query == "SELECT 1"


def _request_ids(caplog_text: str, event: str):
    found = []
    for line in caplog_text.splitlines():
        if f"event={event}" not in line:
            continue
        for part in line.split():
            if part.startswith("request_id="):
                found.append(part.split("=", 1)[1])
    return found


def test_failure_categories_are_distinct():
    assert classify_provider_exc(_StatusError("no", 403)) == PROVIDER_AUTH_ERROR
    assert classify_provider_exc(_StatusError("no", 429)) == PROVIDER_RATE_LIMIT
    assert classify_provider_exc(ProviderTimeout()) == PROVIDER_TIMEOUT
    assert classify_provider_exc(_StatusError("gateway", 504)) == PROVIDER_TIMEOUT
    assert classify_provider_exc(_StatusError("no", 500)) == PROVIDER_API_ERROR
    assert len({
        PROVIDER_AUTH_ERROR,
        PROVIDER_RATE_LIMIT,
        PROVIDER_TIMEOUT,
        PROVIDER_API_ERROR,
        EMPTY_MODEL_CONTENT,
        OUTPUT_TRUNCATED,
        RESPONSE_CONTENT_UNREADABLE,
        RESPONSE_TOO_LARGE,
        SQL_EXTRACTION_FAILED,
        SQL_VALIDATION_FAILED,
    }) == 10


def test_groq_content_blocks_are_joined_as_visible_text():
    blocks = [
        {"type": "text", "text": "SQL: SELECT id FROM users\n"},
        SimpleNamespace(text="Explanation: ids"),
    ]
    assert "SELECT id FROM users" in _coerce_message_text(blocks)
    message = SimpleNamespace(content=blocks, reasoning="hidden")
    text = _visible_completion_text(
        SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")])
    )
    assert text.startswith("SQL:")
    assert "hidden" not in text


def test_gemini_504_empty_groq_content_category(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    _install_groq(monkeypatch, content="   ")
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(
        generate_sql_with_gemini("CREATE TABLE users (id INT)", "list ids", "postgresql", model)
    )
    assert result.analysis_source == "error"
    assert result.explanation == "The model response could not be read."
    assert "event=gemini_attempt_failure" in caplog.text
    assert "event=groq_request_started" in caplog.text
    assert "event=groq_response_has_no_visible_content" in caplog.text
    assert EMPTY_MODEL_CONTENT in caplog.text
    assert "test-key" not in caplog.text


def test_gemini_504_truncated_groq_category(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    _install_groq(monkeypatch, content="SQL: SELECT", finish_reason="length")
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(
        generate_sql_with_gemini("CREATE TABLE users (id INT)", "list ids", "postgresql", model)
    )
    assert result.explanation == TRUNCATED_RESPONSE
    assert "event=groq_response_was_truncated" in caplog.text
    assert OUTPUT_TRUNCATED in caplog.text


def test_gemini_504_groq_api_error_category(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    _install_groq(monkeypatch, error=_StatusError("groq down", 500))
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(
        generate_sql_with_gemini("CREATE TABLE users (id INT)", "list ids", "postgresql", model)
    )
    assert "fallback provider returned an error" in result.explanation
    assert "event=groq_api_request_failed" in caplog.text
    assert PROVIDER_API_ERROR in caplog.text
    assert "groq down" not in caplog.text


def test_sql_extraction_and_validation_categories(caplog):
    caplog.set_level(logging.INFO)
    mixed = asyncio.run(
        generate_sql_with_gemini(
            "CREATE TABLE users (id INT)",
            "list ids",
            "postgresql",
            _Gemini(text="Here is a guess: SELECT id FROM orders"),
        )
    )
    assert mixed.analysis_source == "error"
    assert SQL_EXTRACTION_FAILED in caplog.text
    caplog.clear()
    bad = asyncio.run(
        generate_sql_with_gemini(
            "CREATE TABLE users (id INT)",
            "list ids",
            "postgresql",
            _Gemini(text="SQL: this is not a statement\nExplanation: nope"),
        )
    )
    assert bad.analysis_source == "error"
    assert SQL_VALIDATION_FAILED in caplog.text


def test_generate_sql_endpoint_504_then_groq_is_http_200(monkeypatch):
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    _install_groq(monkeypatch, content="SQL: SELECT id FROM users\nExplanation: ids")
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    monkeypatch.setattr("main.get_model", lambda: model)
    response = TestClient(app).post(
        "/generate-sql",
        json={
            "schema_def": "CREATE TABLE users (id INT)",
            "question": "list ids",
            "dialect": "postgresql",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["analysis_source"] == "groq"
    assert "SELECT id FROM users" in body["query"]


def test_generate_sql_endpoint_empty_groq_is_http_502(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    _install_groq(monkeypatch, content="")
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    monkeypatch.setattr("main.get_model", lambda: model)
    response = TestClient(app).post(
        "/generate-sql",
        json={
            "schema_def": "CREATE TABLE users (id INT)",
            "question": "list ids",
            "dialect": "postgresql",
        },
    )
    assert response.status_code == 502
    assert response.json()["detail"] == "The model response could not be read."
    assert EMPTY_MODEL_CONTENT in caplog.text


def test_groq_success_and_sql_extract_failure_share_request_id(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    _install_groq(monkeypatch, content="Here is a guess: SELECT id FROM orders")
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    result = asyncio.run(
        generate_sql_with_gemini("CREATE TABLE users (id INT)", "list ids", "postgresql", model)
    )
    assert result.analysis_source == "error"
    groq_ids = _request_ids(caplog.text, "groq_api_request_succeeded")
    extract_ids = _request_ids(caplog.text, "generation_extract")
    assert groq_ids and extract_ids
    assert groq_ids[0] == extract_ids[0]
    assert groq_ids[0] != "-"
    assert "request_id" not in result.model_dump_json()


def test_oversized_content_is_not_empty_category(monkeypatch):
    monkeypatch.setattr("provider_complete.MAX_PROVIDER_TEXT_CHARS", 8)
    try:
        _bounded_text("0123456789")
        assert False
    except CompleteError as exc:
        assert exc.category == RESPONSE_TOO_LARGE
        assert exc.explanation == "The model response could not be read."


def test_unreadable_gemini_text_logs_unreadable_category(caplog):
    caplog.set_level(logging.INFO)

    class _Broken:
        @property
        def text(self):
            raise RuntimeError("blocked")

    class _Model:
        async def generate_content_async(self, prompt, request_options=None):
            return _Broken()

    result = asyncio.run(
        generate_sql_with_gemini("CREATE TABLE users (id INT)", "list ids", "postgresql", _Model())
    )
    assert result.analysis_source == "error"
    assert RESPONSE_CONTENT_UNREADABLE in caplog.text
    assert EMPTY_MODEL_CONTENT not in caplog.text
    assert "blocked" not in caplog.text


def test_empty_groq_content_stays_empty_category(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr("provider_complete.gemini_retry_delay_seconds", lambda: 0)
    _install_groq(monkeypatch, content="")
    model = _Gemini(error=_StatusError("gateway timeout", 504))
    asyncio.run(
        generate_sql_with_gemini("CREATE TABLE users (id INT)", "list ids", "postgresql", model)
    )
    assert EMPTY_MODEL_CONTENT in caplog.text
    assert RESPONSE_TOO_LARGE not in caplog.text


def test_classify_http_504_as_timeout():
    assert classify_provider_exc(_StatusError("gateway", 504)) == PROVIDER_TIMEOUT


def test_classify_quota_without_status_conservatively():
    assert classify_provider_exc(RuntimeError("429 quota exceeded")) == PROVIDER_RATE_LIMIT
    assert classify_provider_exc(RuntimeError("resource_exhausted")) == PROVIDER_RATE_LIMIT
    assert classify_provider_exc(RuntimeError("rate limit hit")) == PROVIDER_RATE_LIMIT
    assert classify_provider_exc(RuntimeError("monthly quota plan description")) == PROVIDER_API_ERROR
    assert should_fallback_to_groq(RuntimeError("429 quota exceeded")) is True
    assert should_fallback_to_groq(_StatusError("gateway", 504)) is True
