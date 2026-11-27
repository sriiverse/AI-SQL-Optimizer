"""Public /analyze and /generate-sql use Gemini when a model is loaded."""

from fastapi.testclient import TestClient

from main import app, read_provider_access_token

client = TestClient(app)

ANALYZE = {"query": "SELECT * FROM users", "dialect": "postgresql"}
GENERATE = {
    "schema_def": "CREATE TABLE users (id INT)",
    "question": "list users",
    "dialect": "postgresql",
}


def test_missing_or_blank_server_token_is_closed(monkeypatch):
    monkeypatch.delenv("PROVIDER_ACCESS_TOKEN", raising=False)
    assert read_provider_access_token() is None
    monkeypatch.setenv("PROVIDER_ACCESS_TOKEN", "   ")
    assert read_provider_access_token() is None
    monkeypatch.setenv("PROVIDER_ACCESS_TOKEN", "server-secret")
    assert read_provider_access_token() == "server-secret"


def test_loaded_model_is_used_without_a_bearer_token(monkeypatch):
    calls = []

    async def analyze(query, dialect, model):
        calls.append(("analyze", query, dialect))
        from analyze import analyze_query_demo

        return analyze_query_demo(query)

    async def generate(schema_def, question, dialect, model):
        calls.append(("generate", question, dialect))
        from generator import generate_sql_demo

        return generate_sql_demo(schema_def, question)

    monkeypatch.setattr("main.get_model", lambda: object())
    monkeypatch.setattr("main.analyze_query_with_gemini", analyze)
    monkeypatch.setattr("main.generate_sql_with_gemini", generate)

    analyzed = client.post("/analyze", json=ANALYZE)
    generated = client.post("/generate-sql", json=GENERATE)

    assert analyzed.status_code == 200
    assert generated.status_code == 200
    assert calls == [
        ("analyze", "SELECT * FROM users", "postgresql"),
        ("generate", "list users", "postgresql"),
    ]


def test_missing_model_stays_on_the_demo_path(monkeypatch):
    calls = []

    async def analyze(*args, **kwargs):
        calls.append(args)
        raise AssertionError("analyze provider called")

    monkeypatch.setattr("main.get_model", lambda: None)
    monkeypatch.setattr("main.analyze_query_with_gemini", analyze)

    response = client.post("/analyze", json=ANALYZE)
    assert response.status_code == 200
    assert response.json()["analysis_source"] == "demo"
    assert calls == []
