"""Быстрый путь сценариев: синонимы, cooldown, квитанции, Telegram, новые действия."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from nemus.core.scenarios import (
    ScenarioActions,
    ScenarioEngine,
    new_node,
    normalize_scenario,
)
from nemus.core.telegram_bot.messaging import MessagingMixin


def make_engine(tmp_path, actions: ScenarioActions | None = None) -> ScenarioEngine:
    cfg = SimpleNamespace(
        scenarios=SimpleNamespace(
            enabled=True,
            state_file=str(tmp_path / "scenarios.json"),
            poll_seconds=5,
        )
    )
    return ScenarioEngine(cfg, actions)


def make_phrase_scenario(name: str, text: str, **params) -> dict:
    trigger = new_node("trigger_phrase")
    trigger["params"].update({"text": text, **params})
    action = new_node("action_notify")
    action["params"]["text"] = name
    return normalize_scenario(
        {
            "name": name,
            "nodes": [trigger, action],
            "edges": [{"from": trigger["id"], "to": action["id"]}],
        }
    )


def test_aliases_trigger_without_llm(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    engine.update(
        make_phrase_scenario(
            "Прятки",
            "время прятаться",
            aliases="прячь всё | шухер\nтревога",
        )
    )
    assert engine.match_text("Немуся, шухер!") == ["Прятки"]
    routed = engine.route_text("Немуся, короче прячь всё, заходит мама")
    assert routed["matched"] == ["Прятки"]
    assert routed["launched"] == ["Прятки"]
    assert seen == ["Прятки"]
    receipt = routed["runs"][0]["result"].receipt()
    assert "Прятки" in receipt and "id " in receipt


def test_cooldown_suppresses_repeat_but_marks_matched(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    engine.update(make_phrase_scenario("Прятки", "прятаться", cooldown=60))
    first = engine.route_text("прятаться")
    second = engine.route_text("прятаться")
    assert first["launched"] == ["Прятки"]
    assert second["matched"] == ["Прятки"]
    assert second["launched"] == []
    assert second["suppressed"] == ["Прятки"]
    assert seen == ["Прятки"]
    assert engine.handle_text("прятаться") == []


def test_zero_cooldown_allows_repeat(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    engine.update(make_phrase_scenario("Прятки", "прятаться", cooldown=0))
    assert engine.handle_text("прятаться") == ["Прятки"]
    assert engine.handle_text("прятаться") == ["Прятки"]
    assert seen == ["Прятки", "Прятки"]


def test_nemoguard_action_bypasses_manual_debounce(tmp_path, monkeypatch):
    from nemus.core import scenarios as scenarios_mod

    captured: dict = {}

    def fake_request(source, reason="", *, min_interval=5.0):
        captured["source"] = source
        captured["min_interval"] = min_interval
        return True, "ок"

    from types import SimpleNamespace as _SN

    import nemoguard

    monkeypatch.setattr(
        nemoguard, "client", _SN(request_lock=fake_request), raising=False
    )
    assert scenarios_mod._default_nemoguard_lock()
    assert captured["source"] == "scenario"
    assert captured["min_interval"] == 0.0


def test_nemoguard_and_minimize_actions(tmp_path):
    calls: list[str] = []
    engine = make_engine(
        tmp_path,
        ScenarioActions(
            nemoguard_lock=lambda: calls.append("lock") or "экран заблокирован",
            minimize_windows=lambda: calls.append("minimize"),
        ),
    )
    trigger = new_node("trigger_phrase")
    trigger["params"]["text"] = "прятки"
    minimize = new_node("action_minimize_windows")
    log = new_node("action_append_file")
    log["params"].update({"path": "panic.log", "text": "прятки"})
    lock = new_node("action_nemoguard_lock")
    engine.update(
        normalize_scenario(
            {
                "name": "Прятки",
                "nodes": [trigger, minimize, log, lock],
                "edges": [
                    {"from": trigger["id"], "to": minimize["id"]},
                    {"from": minimize["id"], "to": log["id"]},
                    {"from": log["id"], "to": lock["id"]},
                ],
            }
        )
    )
    routed = engine.route_text("прятки")
    assert calls == ["minimize", "lock"]
    result = routed["runs"][0]["result"]
    assert result.ok is True
    assert any("NemoGuard" in step for step in result.steps)


class _FakeMessage:
    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply_text(self, text: str, **_kwargs) -> None:
        self.replies.append(text)


class _FakeTelegram(MessagingMixin):
    SCENARIO_MSG_MAX_AGE = 120.0

    def __init__(self, engine: ScenarioEngine, allowed: list[int]) -> None:
        self.cfg = SimpleNamespace(allowed_users=allowed)
        self.core = SimpleNamespace(scenarios=engine)
        self._scenario_receipt_tasks: set = set()

    def _lock_owner_id(self):
        return self.cfg.allowed_users[0] if self.cfg.allowed_users else None

    async def _scenario_reply(self, reply, text: str) -> None:
        if reply is not None:
            await reply.reply_text(text)

    async def _delayed_scenario_receipt(self, reply, run) -> None:  # pragma: no cover
        return None


def _update(user_id: int, *, forwarded: bool = False, age: float = 0.0):
    now = datetime.now(timezone.utc).timestamp()
    message = _FakeMessage()
    message.message_id = 1
    message.date = datetime.fromtimestamp(now - age, tz=timezone.utc)
    if forwarded:
        message.forward_date = message.date
    return (
        SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id),
            effective_message=message,
            message=message,
        ),
        message,
    )


def test_telegram_fast_path_short_circuits_and_replies(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    engine.update(make_phrase_scenario("Прятки", "время прятаться", aliases="шухер"))
    bot = _FakeTelegram(engine, allowed=[42])

    async def run():
        update, message = _update(42)
        handled = await bot._maybe_scenario_command(update, "Немуся, шухер")
        assert handled is True
        assert seen == ["Прятки"]
        assert len(message.replies) == 1
        assert "выполнен" in message.replies[0]
        assert "id " in message.replies[0]
        # не та фраза — уходит дальше (LLM)
        update2, _ = _update(42)
        assert await bot._maybe_scenario_command(update2, "просто поболтаем") is False

    asyncio.run(run())


def test_voice_receipt_is_silent_after_guard_lock(tmp_path):
    from nemus.core.scenarios import RunResult
    from nemus.voice.daemon import DaemonVoice

    engine = make_engine(tmp_path)
    engine.update(
        normalize_scenario(
            {
                "name": "Прятки",
                "nodes": [
                    new_node("trigger_phrase"),
                    new_node("action_nemoguard_lock"),
                ],
                "edges": [],
            }
        )
    )
    sid = engine.scenarios[0]["id"]
    voice = DaemonVoice.__new__(DaemonVoice)
    voice.core = SimpleNamespace(scenarios=engine)
    ok = RunResult(
        scenario_id=sid,
        scenario_name="Прятки",
        ok=True,
        steps=["окна свёрнуты", "NemoGuard: экран заблокирован"],
        duration=0.2,
    )
    routed = {"launched": ["Прятки"], "runs": [{"name": "Прятки", "id": sid, "result": ok}]}
    info = voice._scenario_voice_receipt(routed)
    assert info["locked"] is True
    assert info["receipt"] == ""
    failed = RunResult(
        scenario_id=sid,
        scenario_name="Прятки",
        ok=False,
        error="NemoGuard не настроен",
        duration=0.1,
    )
    routed2 = {"launched": ["Прятки"], "runs": [{"name": "Прятки", "id": sid, "result": failed}]}
    info2 = voice._scenario_voice_receipt(routed2)
    assert info2["locked"] is False
    assert "NemoGuard не настроен" in info2["receipt"]


def test_telegram_timeout_receipt_order(tmp_path, monkeypatch):
    from concurrent.futures import Future

    from nemus.core.telegram_bot import messaging as messaging_mod

    engine = make_engine(tmp_path, ScenarioActions(notify=lambda _t: None))
    engine.update(make_phrase_scenario("Долгая", "долгая команда"))
    bot = _FakeTelegram(engine, allowed=[42])
    order: list[str] = []

    async def fake_reply(reply, text):
        order.append(text)

    async def fake_delayed(reply, run):
        order.append("FINAL")

    bot._scenario_reply = fake_reply
    bot._delayed_scenario_receipt = fake_delayed

    async def fake_route(text):
        fut: Future = Future()
        return {
            "matched": ["Долгая"],
            "launched": ["Долгая"],
            "suppressed": [],
            "runs": [{"name": "Долгая", "id": "x", "future": fut}],
        }

    async def fake_wait_for(awaitable, timeout):
        # не ждём 5 с в тесте
        if hasattr(awaitable, "cancel"):
            awaitable.cancel()
        raise asyncio.TimeoutError

    import asyncio as _asyncio

    # route_text вызывается через asyncio.to_thread; подменяем на async-обёртку
    orig_to_thread = _asyncio.to_thread

    async def fake_to_thread(fn, *args, **kwargs):
        return await fake_route(*args, **kwargs)

    monkeypatch.setattr(messaging_mod.asyncio, "wait_for", fake_wait_for)
    monkeypatch.setattr(messaging_mod.asyncio, "to_thread", fake_to_thread)
    try:
        update, message = _update(42)

        async def run():
            assert await bot._maybe_scenario_command(update, "долгая команда") is True
            await _asyncio.sleep(0)

        _asyncio.run(run())
    finally:
        monkeypatch.setattr(messaging_mod.asyncio, "to_thread", orig_to_thread)
    assert order[0].startswith("▶ Сценарий «Долгая» выполняется…")
    assert order[1] == "FINAL"


def test_telegram_critical_scenario_owner_only(tmp_path):
    seen: list[str] = []
    engine = make_engine(
        tmp_path, ScenarioActions(notify=seen.append, nemoguard_lock=lambda: "ок")
    )
    trigger = new_node("trigger_phrase")
    trigger["params"]["text"] = "прятки"
    lock = new_node("action_nemoguard_lock")
    engine.update(
        normalize_scenario(
            {
                "name": "Прятки",
                "nodes": [trigger, lock],
                "edges": [{"from": trigger["id"], "to": lock["id"]}],
            }
        )
    )
    bot = _FakeTelegram(engine, allowed=[42, 43])
    bot.SCENARIO_REQUEST_INTERVAL = 0.0

    async def run():
        update, message = _update(43)
        assert await bot._maybe_scenario_command(update, "прятки") is True
        assert "только владелец" in message.replies[0]
        update, message = _update(42)
        assert await bot._maybe_scenario_command(update, "прятки") is True
        assert message.replies and "выполнен" in message.replies[0]

    asyncio.run(run())
    assert seen == []  # notify не вызывался, только nemoguard_lock


def test_telegram_scenario_rate_limit(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    engine.update(make_phrase_scenario("Первая", "первая", cooldown=0))
    engine.update(make_phrase_scenario("Вторая", "вторая", cooldown=0))
    bot = _FakeTelegram(engine, allowed=[42])

    async def run():
        update, message = _update(42)
        assert await bot._maybe_scenario_command(update, "первая") is True
        assert seen == ["Первая"]
        update, message = _update(42)
        assert await bot._maybe_scenario_command(update, "вторая") is True
        assert "слишком часто" in message.replies[0]
        assert seen == ["Первая"]

    asyncio.run(run())


def test_voice_double_start_guard_and_avatar_sync(monkeypatch):
    from types import SimpleNamespace as _SN

    import nemus.voice.daemon as daemon_mod
    import nemus.voice.manager as manager_mod
    import nemus.voice.wake_skills as wake_mod
    from nemus.voice.daemon import DaemonVoice

    started: list[object] = []

    class FakeManager:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            started.append(self)
            return True

        def stop(self):
            pass

    monkeypatch.setattr(manager_mod, "VoiceManager", FakeManager)
    monkeypatch.setattr(wake_mod, "build_skills", lambda _cfg: [])
    cfg = _SN(voice=_SN(wake_word=_SN(words=["Немуся"])))
    states: list[str] = []
    voice = DaemonVoice(cfg, object(), on_state=states.append)
    assert voice.start() is True
    assert voice.start() is True
    assert len(started) == 1

    # реальный лок NemoGuard перекрывает запоздавшие статусы голоса
    monkeypatch.setattr(DaemonVoice, "_guard_locked", staticmethod(lambda: True))
    voice._emit("idle")
    voice._emit("speaking")
    assert states[-1] == "locked"
    assert voice.listen_now() is False

    # авто-возврат после разблокировки не поднимает второй manager
    voice._manager = None
    monkeypatch.setattr(DaemonVoice, "_guard_locked", staticmethod(lambda: False))
    voice._resume_after_unlock()
    voice._resume_after_unlock()
    assert len(started) == 2
    assert voice._manager is started[-1]


def test_telegram_anti_replay_and_foreign_user(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    engine.update(make_phrase_scenario("Прятки", "прятаться", cooldown=60))
    bot = _FakeTelegram(engine, allowed=[42])
    bot.SCENARIO_REQUEST_INTERVAL = 0.0

    async def run():
        update, message = _update(42, forwarded=True)
        assert await bot._maybe_scenario_command(update, "прятаться") is True
        assert seen == []
        assert "пересланное" in message.replies[0]

        update, message = _update(42, age=500)
        assert await bot._maybe_scenario_command(update, "прятаться") is True
        assert seen == []
        assert "старое" in message.replies[0]

        update, message = _update(7)
        assert await bot._maybe_scenario_command(update, "прятаться") is True
        assert seen == []
        assert message.replies == []

        # первый настоящий запуск и короткий отказ на cooldown
        update, message = _update(42)
        assert await bot._maybe_scenario_command(update, "прятаться") is True
        assert seen == ["Прятки"]
        update, message = _update(42)
        assert await bot._maybe_scenario_command(update, "прятаться") is True
        assert "уже выполнялась" in message.replies[0]
        assert seen == ["Прятки"]

    asyncio.run(run())
