"""Optional live Groq call. Skipped unless GROQ_API_KEY is set. Never prints the key."""

import os

import pytest

from safety_config import DEFAULT_GROQ_MODEL, groq_model


pytestmark = pytest.mark.skipif(
    not os.environ.get("GROQ_API_KEY"),
    reason="live Groq smoke skipped: GROQ_API_KEY is unset",
)


def test_live_groq_gpt_oss_returns_visible_content_only():
    import groq

    model_id = groq_model()
    expected = os.environ.get("GROQ_MODEL", "").strip() or DEFAULT_GROQ_MODEL
    assert model_id == expected
    assert "llama-3.3-70b-versatile" not in model_id
    client = groq.Groq(timeout=20)
    completion = client.chat.completions.create(
        model=model_id,
        messages=[{"role": "user", "content": "Reply with the single word ok"}],
        temperature=0.2,
        max_completion_tokens=64,
        include_reasoning=False,
        reasoning_effort="low",
    )
    choice = completion.choices[0]
    content = (choice.message.content or "").strip()
    reasoning = getattr(choice.message, "reasoning", None)
    assert content
    assert "gsk_" not in content
    assert reasoning in (None, "")
