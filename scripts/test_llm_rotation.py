"""Тесты авто-ротации по бесплатным моделям при лимитах.

Что покрыто:
- каталог: свежие версии выше старых, полные выше lite, Gemma и платные
  модели отсеиваются, лимит и exclude соблюдаются, кеш не дёргает сеть;
- каталог недоступен: берётся статический список, ротация не падает;
- LLMClient: переход после 429, переход когда все штатные модели в паузе,
  исключение моделей в паузе, лимит резервов, одна попытка на резерв;
- пауза ставится только по ошибке самой модели, а не чужой из обёртки;
- ротация не включается при фатальной ошибке (401) и при выключенном флаге;
- агент отдаёт одно notice-событие о переключении и очищает last_switch.

Запуск:  venv\\Scripts\\python.exe scripts/test_llm_rotation.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import nemus.core.llm as llm_module  # noqa: E402
import nemus.core.providers.models as models_module  # noqa: E402
from nemus.config import Config  # noqa: E402
from nemus.core.llm import LLMClient, ProviderError  # noqa: E402
from nemus.core.providers.base import Message  # noqa: E402


def test_rotation_order() -> None:
    """Новее — выше, при равной версии полная модель выше lite, платных нет."""
    catalog = [
        ("gemini/gemini-3.1-flash-lite", True),
        ("gemini/gemini-3.6-flash", True),
        ("gemini/gemini-3.5-flash", True),
        ("gemini/gemini-3.6-flash-lite", True),
        ("gemini/gemini-3.6-pro", False),
        # Gemma не умеет function calling — в ротацию попадать не должна
        ("gemini/gemma-4-31b-it", True),
    ]
    with patch.object(models_module, "list_models", return_value=(catalog, True)):
        models_module._rotation_cache.clear()
        picked = models_module.rotation_candidates(
            "gemini", None, exclude=("gemini/gemini-3.5-flash",), limit=3
        )
    assert picked == [
        "gemini/gemini-3.6-flash",
        "gemini/gemini-3.6-flash-lite",
        "gemini/gemini-3.1-flash-lite",
    ], picked
    print("ok  каталог отдаёт новейшие бесплатные модели, полные выше lite")


def test_rotation_skips_paid_providers() -> None:
    assert models_module.rotation_candidates("openai", None) == []
    assert models_module.rotation_candidates("anthropic", None) == []
    print("ok  платные провайдеры в ротацию не попадают")


def test_rotation_limit_and_exclude() -> None:
    """limit — жёсткий потолок, exclude и повтор не проходят в список."""
    catalog = [
        ("gemini/gemini-3.9-flash", True),
        ("gemini/gemini-3.8-flash", True),
        ("gemini/gemini-3.7-flash", True),
    ]
    with patch.object(models_module, "list_models", return_value=(catalog, True)):
        models_module._rotation_cache.clear()
        one = models_module.rotation_candidates("gemini", None, limit=1)
        excluded = models_module.rotation_candidates(
            "gemini", None, exclude={"gemini/gemini-3.9-flash"}, limit=5
        )
        zero = models_module.rotation_candidates("gemini", None, limit=0)
    assert one == ["gemini/gemini-3.9-flash"], one
    assert excluded == ["gemini/gemini-3.8-flash", "gemini/gemini-3.7-flash"], excluded
    assert zero == [], zero
    print("ok  лимит и exclude соблюдаются, повторов нет")


def test_catalog_failure_falls_back_to_static() -> None:
    """Если живой каталог недоступен, остаётся статический список."""
    with patch.object(
        models_module, "fetch_models", side_effect=OSError("нет сети")
    ):
        models_module._rotation_cache.clear()
        picked = models_module.rotation_candidates("gemini", None, limit=2)
    assert picked and all(name.startswith("gemini/gemini") for name in picked), picked
    print("ok  без сети берётся статический список моделей")


def test_rotation_catalog_is_cached() -> None:
    """Повторные вызовы не ходят в сеть каждую минуту."""
    catalog = [("gemini/gemini-3.9-flash", True)]
    calls: list[str] = []

    def _list(provider: str, cfg: object = None):
        calls.append(provider)
        return catalog, True

    models_module._rotation_cache.clear()
    with patch.object(models_module, "list_models", side_effect=_list):
        models_module.rotation_candidates("gemini", None)
        models_module.rotation_candidates("gemini", None)
    models_module._rotation_cache.clear()
    assert calls == ["gemini"], calls
    print("ok  каталог кешируется на время TTL")


class _FakeStream:
    """Мини-стрим с одной текстовой дельтой и финалом."""

    def __iter__(self):
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="привет", tool_calls=None),
                    finish_reason=None,
                )
            ],
            usage=None,
        )
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=None, tool_calls=None),
                    finish_reason="stop",
                )
            ],
            usage=None,
        )


class _FakeLiteLLM:
    """Первый вызов — лимит, второй — нормальный ответ."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def completion(self, messages: object = None, **kwargs: object) -> object:
        model = str(kwargs.get("model") or "")
        self.calls.append(model)
        if "old-model" in model:
            raise RuntimeError("429 quota exceeded on free tier, retry in 5s")
        if kwargs.get("stream"):
            return _FakeStream()
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="привет", tool_calls=None),
                    finish_reason="stop",
                )
            ],
            usage=None,
            model=model,
        )


def test_client_switches_after_limit() -> None:
    cfg = Config()
    cfg.llm.default_provider = "gemini"
    cfg.llm.default_model = "gemini/old-model"
    cfg.llm.fallback = []
    cfg.llm.auto_free_fallback = True
    cfg.llm.auto_free_limit = 2
    fake = _FakeLiteLLM()

    def _candidates(
        provider: str, cfg: object = None, *, exclude: object = (), limit: int = 3
    ) -> list[str]:
        if provider == "gemini":
            return ["gemini/new-free-model"][:limit]
        return []

    with (
        patch.object(llm_module, "_import_litellm", return_value=fake),
        patch.object(models_module, "rotation_candidates", side_effect=_candidates),
        # не ждём реальные паузы между попытками: проверяем сам переход
        patch.object(llm_module, "next_delay", return_value=None),
    ):
        client = LLMClient(cfg)
        events = list(client.stream([Message(role="user", content="привет")]))

    final = next(
        event.response for event in events if event.kind == "final"
    )
    assert final is not None and final.content == "привет", final
    assert client.last_switch == ("gemini/old-model", "gemini/new-free-model"), (
        client.last_switch
    )
    assert fake.calls[-1] == "gemini/new-free-model", fake.calls
    assert all("paid" not in name for name in fake.calls), fake.calls
    print("ok  после 429 запрос уходит на бесплатную модель и помечается переход")


def test_foreign_model_error_does_not_pause() -> None:
    """Чужая ошибка из обёртки litellm не сажает модель в суточную паузу."""
    from nemus.core.llm import _is_own_rate_limit

    foreign = (
        "429 quota exceeded, limit: 20, model: gemini-3.6-flash, "
        "Please retry in 18h17m"
    )
    own = "429 quota exceeded, limit: 20, model: gemini-3.5-flash"
    generic = "429 upstream_provider_shared_pool"
    assert _is_own_rate_limit(own, "gemini/gemini-3.5-flash")
    assert not _is_own_rate_limit(foreign, "gemini/gemini-3.5-flash")
    assert not _is_own_rate_limit(
        foreign, "openrouter/google/gemma-4-31b-it:free"
    )
    assert _is_own_rate_limit(generic, "openrouter/google/gemma-4-31b-it:free")
    print("ok  пауза ставится только по ошибке самой модели")


def test_all_paused_tries_free_rotation() -> None:
    """Все штатные модели в паузе — задача всё равно уходит на резерв."""
    cfg = Config()
    cfg.llm.default_provider = "gemini"
    cfg.llm.default_model = "gemini/old-model"
    cfg.llm.fallback = []
    cfg.llm.auto_free_fallback = True
    fake = _FakeLiteLLM()

    def _candidates(
        provider: str, cfg: object = None, *, exclude: object = (), limit: int = 3
    ) -> list[str]:
        if provider == "gemini":
            return ["gemini/new-free-model"][:limit]
        return []

    with (
        patch.object(llm_module, "_import_litellm", return_value=fake),
        patch.object(models_module, "rotation_candidates", side_effect=_candidates),
        patch.object(llm_module, "next_delay", return_value=None),
    ):
        client = LLMClient(cfg)
        client._cooldowns["gemini/old-model"] = time.monotonic() + 3600
        events = list(client.stream([Message(role="user", content="привет")]))

    final = next(event.response for event in events if event.kind == "final")
    assert final is not None and final.content == "привет", final
    assert fake.calls == ["gemini/new-free-model"], fake.calls
    assert client.last_switch == ("gemini/old-model", "gemini/new-free-model"), (
        client.last_switch
    )
    print("ok  когда все модели в паузе, запрос идёт на бесплатный резерв")


def test_rotation_respects_cooldown_and_limit() -> None:
    """Резерв в паузе не берётся, и резервов не больше auto_free_limit."""
    cfg = Config()
    cfg.llm.default_provider = "gemini"
    cfg.llm.default_model = "gemini/old-model"
    cfg.llm.fallback = []
    cfg.llm.auto_free_fallback = True
    cfg.llm.auto_free_limit = 1
    fake = _FakeLiteLLM()

    def _candidates(
        provider: str, cfg: object = None, *, exclude: object = (), limit: int = 3
    ) -> list[str]:
        # нарочно отдаём больше лимита и модель в паузе
        if provider == "gemini":
            return ["gemini/cooled", "gemini/fresh"]
        return []

    with (
        patch.object(llm_module, "_import_litellm", return_value=fake),
        patch.object(models_module, "rotation_candidates", side_effect=_candidates),
        patch.object(llm_module, "next_delay", return_value=None),
    ):
        client = LLMClient(cfg)
        client._cooldowns["gemini/cooled"] = time.monotonic() + 3600
        events = list(client.stream([Message(role="user", content="привет")]))

    assert any(event.kind == "final" for event in events), events
    assert fake.calls == ["gemini/old-model", "gemini/fresh"], fake.calls
    print("ok  модель в паузе пропущена, резервов не больше лимита")


def test_rotation_model_gets_single_attempt() -> None:
    """Упавший резерв не ретраится по 4 раза — сразу следующий."""
    cfg = Config()
    cfg.llm.default_provider = "gemini"
    cfg.llm.default_model = "gemini/old-model"
    cfg.llm.fallback = []
    cfg.llm.auto_free_fallback = True
    cfg.llm.auto_free_limit = 2

    class _FlakyLiteLLM(_FakeLiteLLM):
        def completion(self, messages: object = None, **kwargs: object) -> object:
            model = str(kwargs.get("model") or "")
            self.calls.append(model)
            if "old-model" in model:
                raise RuntimeError("429 quota exceeded")
            if "flaky" in model:
                raise RuntimeError("503 Service Unavailable")
            if kwargs.get("stream"):
                return _FakeStream()
            raise AssertionError("неожиданный вызов completion")

    fake = _FlakyLiteLLM()

    def _candidates(
        provider: str, cfg: object = None, *, exclude: object = (), limit: int = 3
    ) -> list[str]:
        if provider == "gemini":
            return ["gemini/flaky", "gemini/ok"][:limit]
        return []

    with (
        patch.object(llm_module, "_import_litellm", return_value=fake),
        patch.object(models_module, "rotation_candidates", side_effect=_candidates),
        patch.object(llm_module, "next_delay", return_value=None),
    ):
        client = LLMClient(cfg)
        events = list(client.stream([Message(role="user", content="привет")]))

    assert any(event.kind == "final" for event in events), events
    assert fake.calls == ["gemini/old-model", "gemini/flaky", "gemini/ok"], fake.calls
    assert client.last_switch == ("gemini/old-model", "gemini/ok"), client.last_switch
    print("ok  резерв пробуется один раз, затем берётся следующий")


def test_no_rotation_on_fatal_error() -> None:
    """401/неверный ключ — не повод менять модель на бесплатную."""
    cfg = Config()
    cfg.llm.default_provider = "gemini"
    cfg.llm.default_model = "gemini/old-model"
    cfg.llm.fallback = []
    cfg.llm.auto_free_fallback = True

    class _AuthFailLiteLLM(_FakeLiteLLM):
        def completion(self, messages: object = None, **kwargs: object) -> object:
            self.calls.append(str(kwargs.get("model") or ""))
            raise RuntimeError("401 invalid api key")

    fake = _AuthFailLiteLLM()
    with (
        patch.object(llm_module, "_import_litellm", return_value=fake),
        patch.object(models_module, "rotation_candidates") as candidates,
        patch.object(llm_module, "next_delay", return_value=None),
    ):
        client = LLMClient(cfg)
        try:
            client.complete([Message(role="user", content="привет")], attempts=1)
        except ProviderError:
            pass
        else:
            raise AssertionError("401 должен давать ProviderError")
    assert fake.calls == ["gemini/old-model"], fake.calls
    candidates.assert_not_called()
    print("ok  фатальная ошибка не запускает ротацию")


def test_agent_emits_switch_notice() -> None:
    """Агент отдаёт одну notice-строку о переключении и чистит last_switch."""
    from nemus.core.agent import Agent
    from nemus.core.llm import StreamEvent
    from nemus.core.providers.base import LLMResponse

    class _FakeLLM:
        last_switch = ("gemini/old-model", "gemini/new-free-model")

        def stream(self, history: object, tools: object = None, **kwargs: object):
            yield StreamEvent(kind="content", text="привет")
            yield StreamEvent(
                kind="final",
                response=LLMResponse(content="привет", model="gemini/new-free-model"),
            )

    llm = _FakeLLM()
    owner = SimpleNamespace(llm=llm, _history_for_model=lambda: [])
    events = list(Agent._stream_response(owner, tools=None))
    kinds = [event.kind for event in events]
    assert kinds == ["assistant_delta", "notice"], kinds
    text = events[-1].text
    assert "old-model" in text and "new-free-model" in text, text
    assert llm.last_switch is None
    print("ok  агент сообщает о переключении и не повторяет плашку")


def test_flag_off_keeps_old_behaviour() -> None:
    cfg = Config()
    cfg.llm.default_provider = "gemini"
    cfg.llm.default_model = "gemini/old-model"
    cfg.llm.fallback = []
    cfg.llm.auto_free_fallback = False
    fake = _FakeLiteLLM()

    with (
        patch.object(llm_module, "_import_litellm", return_value=fake),
        patch.object(llm_module, "next_delay", return_value=None),
    ):
        client = LLMClient(cfg)
        try:
            client.complete([Message(role="user", content="привет")], attempts=1)
        except ProviderError:
            pass
        else:
            raise AssertionError("без ротации должна быть ошибка провайдеров")
    assert all("new-free-model" not in name for name in fake.calls), fake.calls
    assert client.last_switch is None
    print("ok  auto_free_fallback: false отключает ротацию")


def main() -> int:
    test_rotation_order()
    test_rotation_skips_paid_providers()
    test_rotation_limit_and_exclude()
    test_catalog_failure_falls_back_to_static()
    test_rotation_catalog_is_cached()
    test_client_switches_after_limit()
    test_foreign_model_error_does_not_pause()
    test_all_paused_tries_free_rotation()
    test_rotation_respects_cooldown_and_limit()
    test_rotation_model_gets_single_attempt()
    test_no_rotation_on_fatal_error()
    test_agent_emits_switch_notice()
    test_flag_off_keeps_old_behaviour()
    print("\nLLM ROTATION TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
