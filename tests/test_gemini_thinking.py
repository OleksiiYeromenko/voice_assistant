"""Gemini 3.5+ rejects the old ``thinking_budget=0`` with a 400; it takes a thinking level."""

import pytest
from google.genai import types

from src.llm.backends import GeminiBackend


@pytest.mark.parametrize(
    ("kwargs", "level"),
    [({}, types.ThinkingLevel.MINIMAL), ({"thinking_level": "low"}, types.ThinkingLevel.LOW)],
)
def test_request_uses_thinking_level(monkeypatch, kwargs, level):
    monkeypatch.setenv("GOOGLE_API_KEY", "test")
    backend = GeminiBackend(**kwargs)
    sent = {}
    monkeypatch.setattr(
        backend._client.models, "generate_content_stream", lambda **kw: sent.update(kw) or []
    )
    list(backend.stream([{"role": "user", "content": "hi"}]))
    thinking = sent["config"].thinking_config
    assert thinking.thinking_level == level
    assert thinking.thinking_budget is None
