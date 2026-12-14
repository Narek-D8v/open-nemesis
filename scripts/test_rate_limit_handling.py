"""Регресс лимитов провайдеров: общий пул 429, cooldown и понятная ошибка.

Проверяет четыре сломанных места:
- 429 OpenRouter с ``upstream_provider_shared_pool`` ретраился как временный;
- после исчерпания лимитов агент повторял шаг и снова долбил те же модели;
- ``ProviderError(retryable=False)`` всё равно считался повторяемым из-за «429»
  в тексте;
- пользователю показывалась только последняя строка сводки (gemma), а не
  настоящая причина — исчерпанная квота Gemini.

Запуск:  venv\\Scripts\\python.exe scripts\\test_rate_limit_handling.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import litellm  # noqa: E402

from nemus.config import get_config  # noqa: E402
from nemus.core.agent import _is_retryable_provider_error  # noqa: E402
from nemus.core.llm import ChatTarget, LLMClient, error_kind  # noqa: E402
from nemus.core.providers import Message, ProviderError  # noqa: E402
from nemus.core.telegram_ux import error_text  # noqa: E402

_DAILY_QUOTA = (
    '429 RESOURCE_EXHAUSTED: You exceeded your current quota, '
    '"retryDelay": "70101s"'
)
_SHARED_POOL = (
    '429 Provider returned error: "limit_source":"upstream_provider_shared_pool", '
    '"is_byok":false, "remedy_hint":"add your own provider key to use your own limits"'
)


def _client() -> LLMClient:
    cfg = get_config()
    cfg.llm.default_provider = "gemini"
    cfg.llm.default_model = "gemini/primary"
    cfg.llm.fallback = []
    # Здесь проверяется именно пауза по лимиту; автоподбор новых бесплатных
    # моделей имеет отдельный тест (test_llm_rotation.py) и здесь мешает.
    cfg.llm.auto_free_fallback = False
    client = LLMClient(cfg)
    client._fallbacks = [
        ChatTarget("openrouter", "openrouter/google/gemma-4-31b-it:free")
    ]
    return client


def _messages() -> list[Message]:
    return [Message(role="system", content="s"), Message(role="user", content="задача")]


def test_shared_pool_rate_limit_is_not_transient() -> None:
    """Общий пул free-модели — это лимит, а не секундный сбой."""
    assert error_kind(RuntimeError(_DAILY_QUOTA)) == "limit"
    assert error_kind(RuntimeError(_SHARED_POOL)) == "limit", (
        "429 upstream_provider_shared_pool не должен ретраиться как transient"
    )
    print("ok  общий пул OpenRouter и дневная квота -> limit, без ретраев")


def test_cooldown_stops_repeated_provider_hammering() -> None:
    """Второй запрос после исчерпания лимитов не должен дёргать провайдеров."""
    calls: list[str] = []
    original = litellm.completion

    def fake_completion(**kwargs):
        model = kwargs["model"]
        calls.append(model)
        if model == "gemini/primary":
            raise RuntimeError(_DAILY_QUOTA)
        raise RuntimeError(_SHARED_POOL)

    litellm.completion = fake_completion
    client = _client()
    try:
        with mock.patch("nemus.core.llm.time.sleep"):
            try:
                list(client.stream(_messages()))
                raise AssertionError("первый запрос должен был упасть")
            except ProviderError as exc:
                assert exc.retryable is False, exc.retryable

            try:
                list(client.stream(_messages()))
                raise AssertionError("второй запрос должен был упасть")
            except ProviderError as exc:
                assert exc.retryable is False, exc.retryable
                assert "паузе" in str(exc), exc
    finally:
        litellm.completion = original

    assert calls == ["gemini/primary", "openrouter/google/gemma-4-31b-it:free"], calls
    print("ok  после лимита провайдеры в паузе: второй запрос - 0 сетевых вызовов")


def test_non_retryable_provider_error_is_not_retried_by_agent() -> None:
    """Агент доверяет флагу ProviderError, а не слову «429» в тексте."""
    exc = ProviderError(
        "Все провайдеры на паузе:\n"
        "openrouter/google/gemma-4-31b-it:free: 429 upstream pool",
        retryable=False,
    )
    assert _is_retryable_provider_error(exc) is False
    print("ok  ProviderError(retryable=False) не запускает 10/30/60 повторов")


def test_error_text_shows_both_failed_providers() -> None:
    """В сообщении видны все провайдеры, а не только последний в цепочке."""
    text = error_text(
        "Все провайдеры недоступны:\n"
        "gemini/gemini-3.5-flash: 429 RESOURCE_EXHAUSTED: дневная квота\n"
        "openrouter/google/gemma-4-31b-it:free: 429 Provider returned error: "
        '"limit_source":"upstream_provider_shared_pool"'
    )
    assert "gemini/gemini-3.5-flash" in text, text
    assert "openrouter/google/gemma-4-31b-it:free" in text, text
    assert "пул" in text or "upstream_provider_shared_pool" in text, text
    print("ok  ошибка показывает Gemini и OpenRouter, а не только gemma")


def test_error_text_does_not_advise_retry_on_limit() -> None:
    """Исчерпанный лимит: совет «повтори» только сбивает с толку."""
    text = error_text(f"openrouter/google/gemma-4-31b-it:free: {_SHARED_POOL}")
    assert "Попробуй повторить" not in text, text
    assert "ключ" in text or "другую модель" in text, text
    print("ok  при лимите вместо «повтори» советуют ключ или другую модель")


_MIXED_LIMITS = (
    "gemini/gemini-3.5-flash-lite: пауза после лимита ещё 13 с\n"
    "gemini/gemini-3.5-flash: 429 RESOURCE_EXHAUSTED: "
    '"retryDelay": "49558s"\n'
    "openrouter/google/gemma-4-31b-it:free: пауза после лимита ещё 150 с"
)


def test_error_text_distinguishes_short_and_long_limits() -> None:
    """Смешанный 429: короткие паузы и дневной лимит одного маршрута."""
    text = error_text(_MIXED_LIMITS)
    assert "13 с" in text, text
    assert "150 с" in text, text
    assert "~13 ч" in text, text
    assert "повтор не поможет" not in text, text
    assert "не поломка Немуси" in text, text
    assert "Короткие паузы" in text, text
    assert "ключ" in text or "другую модель" in text, text
    print("ok  смешанный 429 показывает короткие паузы и лимит одного маршрута")


def test_error_text_normalizes_compressed_retry_delay() -> None:
    """Уже сжатая строка «пауза после лимита ещё N с» тоже даёт часы."""
    text = error_text("gemini/gemini-3.5-flash: пауза после лимита ещё 49558 с")
    assert "~13 ч" in text, text
    assert "неизвестная ошибка" not in text.lower(), text
    print("ok  сжатая пауза 49558 с превращается в ~13 ч")


def main() -> int:
    test_shared_pool_rate_limit_is_not_transient()
    test_cooldown_stops_repeated_provider_hammering()
    test_non_retryable_provider_error_is_not_retried_by_agent()
    test_error_text_shows_both_failed_providers()
    test_error_text_does_not_advise_retry_on_limit()
    test_error_text_distinguishes_short_and_long_limits()
    test_error_text_normalizes_compressed_retry_delay()
    print("\nВСЕ ТЕСТЫ ПРОШЛИ")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
