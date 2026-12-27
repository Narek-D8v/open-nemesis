"""Сценарии v3: Switch-хвосты, отмена очереди, экранирование, лог-файл, импорт, шаги."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from nemus.core import scenarios as scenarios_mod
from nemus.core.scenarios import (
    ScenarioActions,
    ScenarioEngine,
    ScenarioImportError,
    new_node,
    normalize_scenario,
    validate_scenario,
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


def auto_edges(nodes, conns):
    edges = []
    for src, port, dst in conns:
        edge = {"from": src["id"], "to": dst["id"]}
        if port:
            edge["port"] = port
        edges.append(edge)
    return edges


def build(name, nodes, conns, **extra):
    return normalize_scenario(
        {
            "name": name,
            "nodes": nodes,
            "edges": auto_edges(nodes, conns),
            **extra,
        }
    )


def test_switch_stale_edge_is_flagged(tmp_path):
    engine = make_engine(tmp_path)
    trigger = new_node("trigger_manual")
    switch = new_node("switch")
    switch["params"].update({"value": "a", "cases": "a | b"})
    notify = new_node("action_notify")
    notify["params"]["text"] = "ok"
    saved = engine.update(
        build(
            "Хвосты",
            [trigger, switch, notify],
            [
                (trigger, "", switch),
                (switch, "case_1", notify),
                (switch, "case_3", notify),  # такого варианта нет
            ],
        )
    )
    issues = validate_scenario(saved)
    stale = [issue for issue in issues if issue["code"] == "commands.err.stale_edge"]
    assert stale and stale[0]["params"]["port"] == "case_3"


def test_cancel_queue_stops_all_and_clears_flags(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    trigger = new_node("trigger_manual")
    delay = new_node("delay")
    delay["params"]["seconds"] = 5.0
    notify = new_node("action_notify")
    notify["params"]["text"] = "не должно"
    saved = engine.update(
        build(
            "Очередь",
            [trigger, delay, notify],
            [(trigger, "", delay), (delay, "", notify)],
            concurrency="queue",
            timeout_sec=30,
        )
    )
    engine.start()
    try:
        first = engine.run_async(saved["id"])
        second = engine.run_async(saved["id"])
        assert first is not None and second is not None
        time.sleep(0.15)
        assert engine.cancel(saved["id"]) is True
        r1 = first.result(timeout=3)
        r2 = second.result(timeout=3)
    finally:
        engine.stop()
    assert r1.ok is False and r2.ok is False
    assert "отменена" in r1.error and "отменена" in r2.error
    assert seen == []
    assert engine._run_count == {}
    assert engine._running == set()
    assert engine._cancel_events == {}


def test_replace_cancels_previous_run(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    trigger = new_node("trigger_manual")
    delay = new_node("delay")
    delay["params"]["seconds"] = 0.4
    notify = new_node("action_notify")
    notify["params"]["text"] = "готово"
    saved = engine.update(
        build(
            "Заменить",
            [trigger, delay, notify],
            [(trigger, "", delay), (delay, "", notify)],
            concurrency="replace",
        )
    )
    engine.start()
    try:
        first = engine.run_async(saved["id"])
        assert first is not None
        time.sleep(0.1)
        second = engine.run_async(saved["id"])
        assert second is not None
        r1 = first.result(timeout=3)
        r2 = second.result(timeout=3)
    finally:
        engine.stop()
    assert r1.ok is False and "отменена" in r1.error
    assert r2.ok is True and seen == ["готово"]
    assert engine._run_count == {}
    assert engine._running == set()


def test_braces_quotes_newlines_survive_templates(tmp_path):
    seen: list[str] = []

    def runner(name: str, args: dict) -> str:
        raise ValueError('сбой {x} "кавычки"\nперенос')

    engine = make_engine(
        tmp_path, ScenarioActions(notify=seen.append, run_tool=runner)
    )
    trigger = new_node("trigger_manual")
    set_var = new_node("action_set_variable")
    set_var["params"].update({"name": "v", "value": 'значение {x} "и" \n строки'})
    tc = new_node("try_catch")
    tool = new_node("action_run_tool")
    tool["params"]["tool"] = "bad"
    notify = new_node("action_notify")
    notify["params"]["text"] = "{v} || {last_error}"
    saved = engine.update(
        build(
            "Экранирование",
            [trigger, set_var, tc, tool, notify],
            [
                (trigger, "", set_var),
                (set_var, "", tc),
                (tc, "try", tool),
                (tc, "catch", notify),
            ],
        )
    )
    result = engine.run(saved["id"])
    assert result.ok, result.error
    assert len(seen) == 1
    assert 'значение {x} "и"' in seen[0]
    assert '{x}' in seen[0] and "перенос" in seen[0]


def test_try_catch_inside_loop_continues(tmp_path):
    seen: list[str] = []

    def runner(name: str, args: dict) -> str:
        raise RuntimeError(f"сбой {args.get('n', '')}")

    engine = make_engine(
        tmp_path, ScenarioActions(notify=seen.append, run_tool=runner)
    )
    trigger = new_node("trigger_manual")
    loop = new_node("loop")
    loop["params"].update({"times": 3, "interval": 0.0})
    tc = new_node("try_catch")
    tool = new_node("action_run_tool")
    tool["params"].update({"tool": "bad", "args": '{"n": "раз"}'})
    catch_notify = new_node("action_notify")
    catch_notify["params"]["text"] = "ошибка: {last_error}"
    done = new_node("action_notify")
    done["params"]["text"] = "конец"
    saved = engine.update(
        build(
            "Цикл с перехватом",
            [trigger, loop, tc, tool, catch_notify, done],
            [
                (trigger, "", loop),
                (loop, "body", tc),
                (tc, "try", tool),
                (tc, "catch", catch_notify),
                (loop, "done", done),
            ],
        )
    )
    result = engine.run(saved["id"])
    assert result.ok, result.error
    assert len(seen) == 4
    assert all("сбой раз" in line for line in seen[:3])
    assert seen[3] == "конец"


def test_recursion_chain_error(tmp_path):
    engine = make_engine(tmp_path)
    # две команды вызывают друг друга: создаём с заранее известными id
    alpha_t = new_node("trigger_manual")
    alpha_call = new_node("action_run_scenario")
    alpha_call["params"]["scenario"] = "Бета"
    alpha = normalize_scenario(
        {
            "id": "alpha",
            "name": "Альфа",
            "nodes": [alpha_t, alpha_call],
            "edges": [{"from": alpha_t["id"], "to": alpha_call["id"]}],
        }
    )
    beta_t = new_node("trigger_manual")
    beta_call = new_node("action_run_scenario")
    beta_call["params"]["scenario"] = "Альфа"
    beta = normalize_scenario(
        {
            "id": "beta",
            "name": "Бета",
            "nodes": [beta_t, beta_call],
            "edges": [{"from": beta_t["id"], "to": beta_call["id"]}],
        }
    )
    engine.update(beta)
    engine.update(alpha)
    result = engine.run("alpha")
    assert result.ok is False
    assert "цикл" in result.error.lower()
    assert "Альфа → Бета → Альфа" in result.error


def test_append_log_sandbox_and_rotation(tmp_path, monkeypatch):
    monkeypatch.setattr(scenarios_mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(scenarios_mod, "LOG_FILE_MAX_BYTES", 18)
    engine = make_engine(tmp_path)
    trigger = new_node("trigger_manual")
    write = new_node("action_append_file")
    write["params"].update({"path": "audit.log", "text": "строка 1"})
    saved = engine.update(
        build(
            "Лог",
            [trigger, write],
            [(trigger, "", write)],
        )
    )
    assert engine.run(saved["id"]).ok
    log_path = tmp_path / scenarios_mod.SCENARIO_LOG_DIR / "audit.log"
    assert log_path.read_text(encoding="utf-8") == "строка 1\n"

    # при превышении лимита старый файл уходит в .1
    saved = engine.update(
        build(
            "Лог",
            [trigger, write],
            [(trigger, "", write)],
        )
    )
    assert engine.run(saved["id"]).ok
    rotated = log_path.with_name("audit.log.1")
    assert rotated.is_file()
    assert log_path.read_text(encoding="utf-8") == "строка 1\n"

    # выход за пределы песочницы запрещён
    write["params"]["path"] = "../evil.log"
    saved = engine.update(
        build(
            "Лог",
            [trigger, write],
            [(trigger, "", write)],
        )
    )
    result = engine.run(saved["id"])
    assert result.ok is False
    assert "запись запрещена" in result.error
    assert not (tmp_path / "evil.log").exists()


def test_export_import_roundtrip_and_validation(tmp_path):
    engine = make_engine(tmp_path)
    trigger = new_node("trigger_manual")
    notify = new_node("action_notify")
    notify["params"]["text"] = "привет"
    saved = engine.update(
        build("Перенос", [trigger, notify], [(trigger, "", notify)])
    )
    exported = engine.export_scenario(saved["id"])
    assert exported["schema_version"] == 2
    assert exported["scenario"]["name"] == "Перенос"

    imported = engine.import_scenario(exported)
    assert imported["id"] != saved["id"]
    assert len(engine.all()) == 2
    assert imported["nodes"][1]["params"]["text"] == "привет"

    # команда без триггера отклоняется проверкой
    bad = {
        "scenario": {
            "name": "Плохая",
            "nodes": [new_node("action_notify")],
            "edges": [],
        }
    }
    with pytest.raises(ScenarioImportError) as info:
        engine.import_scenario(bad)
    assert "commands.err.no_trigger" in [i["code"] for i in info.value.issues]

    # опасный инструмент блокируется CommandGuard
    dangerous = {
        "scenario": {
            "name": "Опасная",
            "nodes": [
                new_node("trigger_manual"),
                {
                    **new_node("action_run_tool"),
                    "params": {
                        "tool": "run_shell",
                        "args": json.dumps({"command": "rm -rf /"}),
                    },
                },
            ],
            "edges": [],
        }
    }
    with pytest.raises(ScenarioImportError) as info2:
        engine.import_scenario(dangerous)
    assert info2.value.blocked
    assert len(engine.all()) == 2


def test_node_trace_events(tmp_path):
    seen: list[str] = []
    events: list[dict] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    engine.on_node = events.append
    trigger = new_node("trigger_manual")
    notify = new_node("action_notify")
    notify["params"]["text"] = "шаг"
    saved = engine.update(
        build("Шаги", [trigger, notify], [(trigger, "", notify)])
    )
    result = engine.run(saved["id"])
    assert result.ok
    enters = [event for event in events if event["phase"] == "enter"]
    exits = [event for event in events if event["phase"] == "exit"]
    assert {event["node_id"] for event in enters} == {
        trigger["id"],
        notify["id"],
    }
    assert exits and all("elapsed_ms" in event for event in exits)
