"""Fallback-цепочка LLM без сети: подмена litellm и проверка поведения.

Живой прогон на настоящих провайдерах — ``scripts/test_llm_fallback.py``.
Здесь проверяется логика: платные резервы отбрасываются, при ошибке одной
модели запрос уходит к следующей, а пустой ответ не зацикливает повторы.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nemus.config import Config, FallbackEntry
from nemus.core import llm as llm_module
from nemus.core.llm import (
    ChatTarget,
    LLMClient,
    _is_paid_fallback,
    error_kind,
    rate_limit_cooldown,
    retry_after_seconds,
)
from nemus.core.providers import Message, ProviderError


def _response(text: str, model: str = "groq/llama") -> SimpleNamespace:
    message = SimpleNamespace(content=text, tool_calls=None)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="stop")],
        model=model,
        usage=None,
    )


def _client(*, fallback: list[FallbackEntry] | None = None) -> LLMClient:
    config = Config()
    config.llm.default_provider = "gemini"
    config.llm.default_model = "gemini/primary"
    config.llm.fallback = list(fallback or [])
    config.llm.auto_free_fallback = False
    return LLMClient(config)


def _messages() -> list[Message]:
    return [Message(role="user", content="привет")]


@pytest.fixture
def fake_litellm(monkeypatch):
    """Подменяет litellm заглушкой; возвращает список запрошенных моделей."""
    calls: list[str] = []
    replies: dict[str, object] = {}

    def completion(**kwargs: object) -> object:
        model = str(kwargs["model"])
        calls.append(model)
        reply = replies.get(model)
        if isinstance(reply, Exception):
            raise reply
        if reply is None:
            raise RuntimeError("нет ответа для модели")
        return reply

    fake = SimpleNamespace(completion=completion)
    monkeypatch.setattr(llm_module, "_import_litellm", lambda: fake)
    monkeypatch.setattr(llm_module.time, "sleep", lambda _seconds: None)
    return calls, replies


def test_successful_first_target_does_not_touch_fallback(fake_litellm):
    calls, replies = fake_litellm
    replies["gemini/primary"] = _response("готово", model="gemini/primary")
    client = _client(fallback=[FallbackEntry(provider="groq", model="groq/llama")])

    result = client.complete(_messages())

    assert result.content == "готово"
    assert calls == ["gemini/primary"]


def test_error_on_first_target_switches_to_fallback(fake_litellm):
    calls, replies = fake_litellm
    replies["gemini/primary"] = RuntimeError("401 invalid api key")
    replies["groq/llama"] = _response("ответ резерва")
    client = _client(fallback=[FallbackEntry(provider="groq", model="groq/llama")])

    result = client.complete(_messages())

    assert result.content == "ответ резерва"
    assert calls == ["gemini/primary", "groq/llama"]


def test_empty_answer_does_not_retry_same_model(fake_litellm):
    calls, replies = fake_litellm
    replies["gemini/primary"] = _response("   ", model="gemini/primary")
    replies["groq/llama"] = _response("ответ резерва")
    client = _client(fallback=[FallbackEntry(provider="groq", model="groq/llama")])

    assert client.complete(_messages()).content == "ответ резерва"
    assert calls == ["gemini/primary", "groq/llama"]


def test_all_targets_failing_raises_provider_error(fake_litellm):
    calls, replies = fake_litellm
    replies["gemini/primary"] = RuntimeError("401 invalid api key")
    replies["groq/llama"] = RuntimeError("401 invalid api key")
    client = _client(fallback=[FallbackEntry(provider="groq", model="groq/llama")])

    with pytest.raises(ProviderError) as info:
        client.complete(_messages())

    assert "Все провайдеры недоступны" in str(info.value)
    assert calls == ["gemini/primary", "groq/llama"]


def test_no_fallback_flag_stops_after_first_target(fake_litellm):
    calls, replies = fake_litellm
    replies["gemini/primary"] = RuntimeError("401 invalid api key")
    client = _client(fallback=[FallbackEntry(provider="groq", model="groq/llama")])

    with pytest.raises(ProviderError):
        client.complete(_messages(), fallback=False)

    assert calls == ["gemini/primary"]


def test_paid_fallbacks_are_dropped(monkeypatch):
    client = _client(
        fallback=[
            FallbackEntry(provider="openai", model="openai/gpt-x"),
            FallbackEntry(provider="anthropic", model="anthropic/claude"),
            FallbackEntry(provider="openrouter", model="openrouter/paid-model"),
            FallbackEntry(provider="openrouter", model="openrouter/model:free"),
        ]
    )
    assert [item.model for item in client._fallbacks] == ["openrouter/model:free"]
    assert _is_paid_fallback(ChatTarget("openai", "openai/gpt-x"))
    assert not _is_paid_fallback(ChatTarget("openrouter", "x/model:free"))


def test_set_model_clears_cooldown_and_targets_dedupe():
    client = _client(fallback=[FallbackEntry(provider="groq", model="groq/llama")])
    client._cooldowns["groq/llama"] = 1.0
    client.set_model("groq", "groq/llama")
    assert "groq/llama" not in client._cooldowns
    assert [item.model for item in client._targets()] == ["groq/llama"]


def test_error_kind_and_retry_hints():
    assert error_kind(RuntimeError("401 invalid api key")) == "fatal"
    assert error_kind(RuntimeError("429 rate limit exceeded")) == "transient"
    assert error_kind(RuntimeError("429 no credits left on this key")) == "limit"
    assert retry_after_seconds("please retry in 37.4s") == pytest.approx(37.4)
    assert retry_after_seconds("no hint here") == 0.0
    assert rate_limit_cooldown("429 without hint") > 0
