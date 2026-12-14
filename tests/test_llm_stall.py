"""Зависший провайдер: жёсткий лимит и порядок резервов.

Регресс к 14.12.2026: Gemini отвечал 503, последний запрос завис и держал
задачу 7,5 минуты — фолбэк не начинался, пользователь не получил ответа.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from nemus.config import Config, FallbackEntry
from nemus.core import llm as llm_module
from nemus.core.llm import (
    ChatTarget,
    LLMClient,
    StalledResponse,
    _is_paid_fallback,
    error_kind,
)


def _response(text: str, model: str) -> SimpleNamespace:
    message = SimpleNamespace(content=text, tool_calls=None)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="stop")],
        model=model,
        usage=None,
    )


def _chunk(text: str | None = None) -> SimpleNamespace:
    delta = SimpleNamespace(
        content=text, tool_calls=None, reasoning=None, reasoning_content=None
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=delta, finish_reason="stop")]
    )


def _client(fallback: list[FallbackEntry]) -> LLMClient:
    config = Config()
    config.llm.default_provider = "gemini"
    config.llm.default_model = "gemini/primary"
    config.llm.fallback = list(fallback)
    config.llm.auto_free_fallback = False
    return LLMClient(config)


def _messages() -> list[llm_module.Message]:
    return [llm_module.Message(role="user", content="привет")]


@pytest.fixture
def fake_litellm(monkeypatch):
    """litellm.completion по описанию: модель → «висеть» или отдать чанки."""
    calls: list[str] = []
    replies: dict[str, object] = {}

    def completion(**kwargs: object) -> object:
        model = str(kwargs["model"])
        calls.append(model)
        reply = replies.get(model)
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            return reply()
        raise RuntimeError(f"нет ответа для {model}")

    monkeypatch.setattr(
        llm_module, "_import_litellm", lambda: SimpleNamespace(completion=completion)
    )
    return calls, replies


def test_silent_provider_is_dropped_quickly(fake_litellm, monkeypatch):
    """Провайдер принял запрос и молчит — уходим к следующей модели."""
    calls, replies = fake_litellm
    monkeypatch.setattr(llm_module, "FIRST_CHUNK_TIMEOUT", 0.2)
    monkeypatch.setattr(llm_module, "STREAM_IDLE_TIMEOUT", 0.2)

    def hang() -> object:
        time.sleep(1.0)
        raise AssertionError("этот ответ не должен использоваться")

    replies["gemini/primary"] = hang
    replies["groq/llama"] = lambda: iter([_chunk("ответ "), _chunk("резерва")])

    client = _client([FallbackEntry(provider="groq", model="groq/llama")])
    started = time.monotonic()
    events = list(client.stream(_messages()))
    elapsed = time.monotonic() - started

    assert elapsed < 0.9, elapsed
    assert calls == ["gemini/primary", "groq/llama"]
    final = [event for event in events if event.kind == "final"]
    assert final and final[-1].response is not None
    assert final[-1].response.content.strip() == "ответ резерва"


def test_stream_that_goes_silent_mid_answer_falls_back(fake_litellm, monkeypatch):
    """Стрим отдал первый чанк и замолчал — не ждём до сторожа."""
    calls, replies = fake_litellm
    monkeypatch.setattr(llm_module, "FIRST_CHUNK_TIMEOUT", 0.2)
    monkeypatch.setattr(llm_module, "STREAM_IDLE_TIMEOUT", 0.2)

    def slow_stream():
        yield _chunk("начало")
        time.sleep(1.0)
        yield _chunk("конец")

    replies["gemini/primary"] = slow_stream
    replies["groq/llama"] = lambda: iter([_chunk("полный ответ")])

    client = _client([FallbackEntry(provider="groq", model="groq/llama")])
    events = list(client.stream(_messages()))

    assert calls == ["gemini/primary", "groq/llama"]
    kinds = [event.kind for event in events]
    assert "reset" in kinds, kinds
    final = [event for event in events if event.kind == "final"]
    assert final and final[-1].response is not None
    assert final[-1].response.content.strip() == "полный ответ"


def test_stall_is_not_retried_on_the_same_model(fake_litellm, monkeypatch):
    """Повтор зависшей модели бессмысленен: сразу следующая в цепочке."""
    calls, replies = fake_litellm
    monkeypatch.setattr(llm_module, "FIRST_CHUNK_TIMEOUT", 0.2)
    monkeypatch.setattr(llm_module, "STREAM_IDLE_TIMEOUT", 0.2)

    def hang() -> object:
        time.sleep(1.0)
        raise AssertionError("не должно дойти")

    replies["gemini/primary"] = hang
    replies["groq/llama"] = lambda: iter([_chunk("ответ")])

    client = _client([FallbackEntry(provider="groq", model="groq/llama")])
    list(client.stream(_messages()))

    assert calls.count("gemini/primary") == 1, calls


def test_error_kind_marks_stall_as_fatal():
    assert error_kind(StalledResponse("нет ответа")) == "fatal"


def test_complete_also_has_deadline(fake_litellm, monkeypatch):
    calls, replies = fake_litellm
    monkeypatch.setattr(llm_module, "FIRST_CHUNK_TIMEOUT", 0.2)

    def hang() -> object:
        time.sleep(1.0)
        raise AssertionError("не должно дойти")

    replies["gemini/primary"] = hang
    replies["groq/llama"] = lambda: _response("готово", "groq/llama")

    client = _client([FallbackEntry(provider="groq", model="groq/llama")])
    assert client.complete(_messages()).content == "готово"
    assert calls == ["gemini/primary", "groq/llama"]


def test_second_model_of_same_provider_is_not_first_fallback():
    """Авария провайдера не лечится второй его моделью."""
    client = _client(
        [
            FallbackEntry(provider="gemini", model="gemini/backup"),
            FallbackEntry(provider="groq", model="groq/llama"),
        ]
    )
    assert [item.model for item in client._fallbacks][0] == "groq/llama"


def test_paid_fallback_still_filtered():
    assert _is_paid_fallback(ChatTarget("openai", "openai/gpt-x"))
    assert not _is_paid_fallback(ChatTarget("openrouter", "x/model:free"))
