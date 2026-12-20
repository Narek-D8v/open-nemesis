"""Сценарии-команды: триггеры, условия, действия, расписание, хранение."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from nemus.core.scenarios import (
    ScenarioActions,
    ScenarioEngine,
    new_node,
    normalize_scenario,
)


def make_engine(tmp_path, actions: ScenarioActions | None = None) -> ScenarioEngine:
    cfg = SimpleNamespace(
        scenarios=SimpleNamespace(
            enabled=True,
            state_file=str(tmp_path / "scenarios.json"),
            poll_seconds=5,
        )
    )
    return ScenarioEngine(cfg, actions)


def scenario(name: str, nodes: list[dict], edges: list[dict], **extra) -> dict:
    return normalize_scenario(
        {
            "name": name,
            "nodes": nodes,
            "edges": edges,
            **extra,
        }
    )


def test_phrase_trigger_runs_actions(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    trigger = new_node("trigger_phrase", 0, 0)
    trigger["params"]["text"] = "открой ютуб"
    action = new_node("action_notify", 300, 0)
    action["params"]["text"] = "Открываю Ютуб"
    engine.update(
        scenario(
            "Ютуб",
            [trigger, action],
            [{"from": trigger["id"], "to": action["id"]}],
        )
    )

    assert engine.handle_text("Немуся, открой YouTube") == []
    assert seen == []
    assert engine.handle_text("Открой ютуб!") == ["Ютуб"]
    assert seen == ["Открываю Ютуб"]


def test_exact_phrase_mode(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    trigger = new_node("trigger_phrase")
    trigger["params"].update({"text": "стоп", "mode": "exact"})
    action = new_node("action_notify")
    action["params"]["text"] = "ok"
    engine.update(
        scenario(
            "Точная фраза",
            [trigger, action],
            [{"from": trigger["id"], "to": action["id"]}],
        )
    )
    assert engine.handle_text("стоп") == ["Точная фраза"]
    assert engine.handle_text("стоп пожалуйста") == []


def test_condition_branches(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    existing = tmp_path / "flag.txt"
    existing.write_text("x", encoding="utf-8")
    trigger = new_node("trigger_manual")
    cond = new_node("condition")
    cond["params"].update({"check": "file_exists", "value": str(existing)})
    yes = new_node("action_notify")
    yes["params"]["text"] = "есть"
    no = new_node("action_notify")
    no["params"]["text"] = "нет"
    saved = engine.update(
        scenario(
            "Проверка файла",
            [trigger, cond, yes, no],
            [
                {"from": trigger["id"], "to": cond["id"]},
                {"from": cond["id"], "to": yes["id"], "port": "true"},
                {"from": cond["id"], "to": no["id"], "port": "false"},
            ],
        )
    )

    result = engine.run(saved["id"])
    assert result.ok
    assert seen == ["есть"]

    engine.update(
        {**saved, "nodes": [
            {**node, "params": {"check": "file_exists", "value": str(tmp_path / "nope.txt")}}
            if node["id"] == cond["id"] else node
            for node in saved["nodes"]
        ]}
    )
    seen.clear()
    result = engine.run(saved["id"])
    assert result.ok
    assert seen == ["нет"]


def test_run_tool_uses_host_and_stops_on_error(tmp_path):
    calls: list[tuple[str, dict]] = []
    seen: list[str] = []

    def runner(name: str, args: dict) -> str:
        calls.append((name, args))
        if name == "bad_tool":
            raise PermissionError("запрещено")
        return "инструмент выполнен"

    engine = make_engine(
        tmp_path, ScenarioActions(run_tool=runner, notify=seen.append)
    )
    trigger = new_node("trigger_manual")
    tool = new_node("action_run_tool")
    tool["params"].update({"tool": "media_control", "args": '{"action": "play_pause"}'})
    notify = new_node("action_notify")
    notify["params"]["text"] = "после инструмента"
    saved = engine.update(
        scenario(
            "Плеер",
            [trigger, tool, notify],
            [
                {"from": trigger["id"], "to": tool["id"]},
                {"from": tool["id"], "to": notify["id"]},
            ],
        )
    )

    result = engine.run(saved["id"])
    assert result.ok
    assert calls == [("media_control", {"action": "play_pause"})]
    assert seen == ["после инструмента"]

    bad_tool_node = next(n for n in saved["nodes"] if n["id"] == tool["id"])
    bad_tool_node["params"]["tool"] = "bad_tool"
    engine.update(saved)
    seen.clear()
    result = engine.run(saved["id"])
    assert result.ok is False
    assert "запрещено" in result.error
    assert seen == []


def test_tool_without_host_fails_safe(tmp_path):
    engine = make_engine(tmp_path)
    trigger = new_node("trigger_manual")
    tool = new_node("action_run_tool")
    tool["params"]["tool"] = "run_shell"
    saved = engine.update(
        scenario(
            "Опасная",
            [trigger, tool],
            [{"from": trigger["id"], "to": tool["id"]}],
        )
    )
    result = engine.run(saved["id"])
    assert result.ok is False
    assert "не подключён" in result.error


def test_schedule_daily_and_interval(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    daily_trigger = new_node("trigger_schedule")
    daily_trigger["params"].update({"schedule": "daily", "at": "09:30"})
    daily_action = new_node("action_notify")
    daily_action["params"]["text"] = "утренняя сводка"
    # создан заранее, чтобы расписание считалось от 1 января 2026
    created = datetime(2026, 1, 1, 8, 0).timestamp()
    engine.update(
        scenario(
            "Утро",
            [daily_trigger, daily_action],
            [{"from": daily_trigger["id"], "to": daily_action["id"]}],
            created_at=created,
        )
    )
    interval_trigger = new_node("trigger_schedule")
    interval_trigger["params"].update({"schedule": "interval", "every_minutes": 10})
    interval_action = new_node("action_notify")
    interval_action["params"]["text"] = "проверка"
    morning = datetime(2026, 1, 1, 9, 31).timestamp()
    engine.update(
        scenario(
            "Каждые 10 минут",
            [interval_trigger, interval_action],
            [{"from": interval_trigger["id"], "to": interval_action["id"]}],
            created_at=morning - 5 * 60,
        )
    )

    assert len(engine.tick(now=morning)) == 1
    assert seen == ["утренняя сводка"]
    # повторно в тот же день не срабатывает
    assert engine.tick(now=morning + 60) == []

    later = morning + 6 * 60
    assert len(engine.tick(now=later)) == 1
    assert seen[-1] == "проверка"
    assert engine.tick(now=later + 30) == []
    assert len(engine.tick(now=later + 10 * 60)) == 1


def test_hotkey_matching(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    trigger = new_node("trigger_hotkey")
    trigger["params"]["keys"] = "Alt+Y"
    action = new_node("action_notify")
    action["params"]["text"] = "хоткей"
    engine.update(
        scenario(
            "Хоткей",
            [trigger, action],
            [{"from": trigger["id"], "to": action["id"]}],
        )
    )
    assert engine.handle_hotkey("Alt+Z") == []
    assert engine.handle_hotkey("alt + y") == ["Хоткей"]
    assert seen == ["хоткей"]


def test_crud_persists_and_cleans_bad_edges(tmp_path):
    engine = make_engine(tmp_path)
    created = engine.create("Тест", "Мои")
    assert created["name"] == "Тест"
    nodes = created["nodes"]
    trigger = next(n for n in nodes if n["kind"] == "trigger_manual")
    missing = {"from": trigger["id"], "to": "ghost"}
    bad_kind = {"id": "x", "kind": "nope", "params": {}}
    cleaned = normalize_scenario(
        {
            **created,
            "nodes": nodes + [bad_kind],
            "edges": created["edges"] + [missing],
        }
    )
    assert all(node["kind"] != "nope" for node in cleaned["nodes"])
    assert all(edge["to"] in {n["id"] for n in cleaned["nodes"]} for edge in cleaned["edges"])

    engine.update(created)
    assert engine.set_enabled(created["id"], False) is True
    reloaded = make_engine(tmp_path)
    found = reloaded.find(created["id"])
    assert found is not None
    assert found["name"] == "Тест"
    assert found["enabled"] is False
    assert reloaded.delete(created["id"]) is True
    assert reloaded.find(created["id"]) is None


def test_history_and_on_run_callback(tmp_path):
    seen: list[str] = []
    results: list[object] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    engine.on_run = results.append
    trigger = new_node("trigger_phrase")
    trigger["params"]["text"] = "проверка"
    action = new_node("action_notify")
    action["params"]["text"] = "ок"
    saved = engine.update(
        scenario(
            "Журнал",
            [trigger, action],
            [{"from": trigger["id"], "to": action["id"]}],
        )
    )
    engine.handle_text("проверка")
    history = engine.history()
    assert len(history) == 1
    assert history[0]["name"] == "Журнал"
    assert history[0]["ok"] is True
    assert history[0]["steps"] == 1
    assert results and results[0].ok is True

    # упавший сценарий тоже попадает в журнал
    bad_trigger = new_node("trigger_manual")
    tool = new_node("action_run_tool")
    tool["params"]["tool"] = "run_shell"
    bad = engine.update(
        scenario(
            "Сбой",
            [bad_trigger, tool],
            [{"from": bad_trigger["id"], "to": tool["id"]}],
        )
    )
    engine.run(bad["id"])
    history = engine.history()
    assert history[-1]["name"] == "Сбой"
    assert history[-1]["ok"] is False
    # журнал не растёт бесконечно
    for _ in range(30):
        engine.run(bad["id"])
    assert len(engine.history()) == 20


def test_disabled_scenario_does_not_trigger(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    trigger = new_node("trigger_phrase")
    trigger["params"]["text"] = "привет"
    action = new_node("action_notify")
    action["params"]["text"] = "здравствуйте"
    saved = engine.update(
        scenario(
            "Привет",
            [trigger, action],
            [{"from": trigger["id"], "to": action["id"]}],
            enabled=False,
        )
    )
    assert saved["enabled"] is False
    assert engine.handle_text("привет") == []
    assert seen == []
