"""Сценарии v2: условия ALL/ANY/NOT, Switch, цикл, Try/Catch, отмена, schema v2."""

from __future__ import annotations

import json
import time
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


def auto_edges(nodes, conns):
    """conns: [(src_node, port, dst_node)]"""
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


def test_schema_version_and_v1_migration(tmp_path):
    path = tmp_path / "scenarios.json"
    legacy = {
        "scenarios": [
            {
                "id": "old1",
                "name": "Старая",
                "nodes": [new_node("trigger_manual"), new_node("action_notify")],
                "edges": [],
            }
        ]
    }
    path.write_text(json.dumps(legacy), encoding="utf-8")
    engine = make_engine(tmp_path)
    loaded = engine.find("old1")
    assert loaded is not None
    assert loaded["concurrency"] == "skip"
    assert loaded["max_steps"] == 64
    assert loaded["timeout_sec"] == 120.0
    engine.set_enabled("old1", True)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["schema_version"] == 2
    assert saved["scenarios"][0]["nodes"]


def test_condition_group_all_any_not(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    trigger = new_node("trigger_manual")
    set_one = new_node("action_set_variable")
    set_one["params"].update({"name": "one", "value": "1"})
    set_two = new_node("action_set_variable")
    set_two["params"].update({"name": "two", "value": "no"})
    group = new_node("condition_group")
    group["params"]["op"] = "all"
    group["params"]["rules"] = [
        {"kind": "rule", "check": "variable_equals", "value": "one", "expected": "1"},
        {
            "kind": "group",
            "op": "any",
            "rules": [
                {"kind": "rule", "check": "variable_equals", "value": "two", "expected": "yes"},
                {
                    "kind": "rule",
                    "check": "variable_equals",
                    "value": "two",
                    "expected": "nope",
                    "negate": True,
                },
            ],
        },
    ]
    yes = new_node("action_notify")
    yes["params"]["text"] = "да"
    no = new_node("action_notify")
    no["params"]["text"] = "нет"
    saved = engine.update(
        build(
            "Логика",
            [trigger, set_one, set_two, group, yes, no],
            [
                (trigger, "", set_one),
                (set_one, "", set_two),
                (set_two, "", group),
                (group, "true", yes),
                (group, "false", no),
            ],
        )
    )
    result = engine.run(saved["id"])
    assert result.ok, result.error
    assert seen == ["да"]

    # NOT на группе переворачивает результат
    saved["nodes"] = [
        {**node, "params": {**node["params"], "rules": [
            {"kind": "group", "op": "all", "negate": True, "rules": [
                {"kind": "rule", "check": "variable_equals", "value": "one", "expected": "1"},
            ]}
        ]}}
        if node["id"] == group["id"] else node
        for node in saved["nodes"]
    ]
    engine.update(saved)
    seen.clear()
    result = engine.run(saved["id"])
    assert result.ok, result.error
    assert seen == ["нет"]


def test_switch_branch(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    trigger = new_node("trigger_manual")
    set_var = new_node("action_set_variable")
    set_var["params"].update({"name": "mode", "value": "game"})
    switch = new_node("switch")
    switch["params"].update({"value": "{mode}", "cases": "work | game | rest"})
    case_action = new_node("action_notify")
    case_action["params"]["text"] = "игра"
    default_action = new_node("action_notify")
    default_action["params"]["text"] = "другое"
    saved = engine.update(
        build(
            "Выбор",
            [trigger, set_var, switch, case_action, default_action],
            [
                (trigger, "", set_var),
                (set_var, "", switch),
                (switch, "case_1", case_action),
                (switch, "default", default_action),
            ],
        )
    )
    result = engine.run(saved["id"])
    assert result.ok, result.error
    assert seen == ["игра"]


def test_loop_and_stop(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    trigger = new_node("trigger_manual")
    loop = new_node("loop")
    loop["params"].update({"times": 5, "interval": 0.0})
    body = new_node("action_notify")
    body["params"]["text"] = "раз"
    done = new_node("action_notify")
    done["params"]["text"] = "готово"
    saved = engine.update(
        build(
            "Цикл",
            [trigger, loop, body, done],
            [
                (trigger, "", loop),
                (loop, "body", body),
                (loop, "done", done),
            ],
        )
    )
    result = engine.run(saved["id"])
    assert result.ok, result.error
    assert seen == ["раз"] * 5 + ["готово"]

    # «Остановить команду» внутри тела прерывает цикл и не запускает done
    stop = new_node("action_stop")
    saved2 = engine.update(
        build(
            "Стоп",
            [trigger, loop, body, stop, done],
            [
                (trigger, "", loop),
                (loop, "body", body),
                (body, "", stop),
                (loop, "done", done),
            ],
        )
    )
    seen.clear()
    result2 = engine.run(saved2["id"])
    assert result2.ok, result2.error
    assert seen == ["раз"]


def test_try_catch_sets_last_error(tmp_path):
    seen: list[str] = []

    def runner(name: str, args: dict) -> str:
        raise PermissionError("нельзя")

    engine = make_engine(
        tmp_path, ScenarioActions(notify=seen.append, run_tool=runner)
    )
    trigger = new_node("trigger_manual")
    tc = new_node("try_catch")
    tool = new_node("action_run_tool")
    tool["params"]["tool"] = "bad_tool"
    catch_notify = new_node("action_notify")
    catch_notify["params"]["text"] = "ошибка: {last_error}"
    after = new_node("action_notify")
    after["params"]["text"] = "после"
    saved = engine.update(
        build(
            "Перехват",
            [trigger, tc, tool, catch_notify, after],
            [
                (trigger, "", tc),
                (tc, "try", tool),
                (tc, "catch", catch_notify),
                (catch_notify, "", after),
            ],
        )
    )
    result = engine.run(saved["id"])
    assert result.ok, result.error
    assert len(seen) == 2
    assert "нельзя" in seen[0]
    assert seen[1] == "после"


def test_tool_json_substitution_is_safe(tmp_path):
    calls: list[tuple[str, dict]] = []
    engine = make_engine(
        tmp_path, ScenarioActions(run_tool=lambda name, args: calls.append((name, args)) or "ок")
    )
    trigger = new_node("trigger_manual")
    set_var = new_node("action_set_variable")
    set_var["params"].update({"name": "msg", "value": 'цитата " и перенос\nстроки'})
    tool = new_node("action_run_tool")
    tool["params"].update({"tool": "echo", "args": '{"text": "{msg}"}'})
    saved = engine.update(
        build(
            "JSON",
            [trigger, set_var, tool],
            [(trigger, "", set_var), (set_var, "", tool)],
        )
    )
    result = engine.run(saved["id"])
    assert result.ok, result.error
    assert calls == [("echo", {"text": 'цитата " и перенос\nстроки'})]


def test_timeout_and_cancel(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    trigger = new_node("trigger_manual")
    delay = new_node("delay")
    delay["params"]["seconds"] = 5.0
    after = new_node("action_notify")
    after["params"]["text"] = "не должно"
    saved = engine.update(
        build(
            "Долгая",
            [trigger, delay, after],
            [(trigger, "", delay), (delay, "", after)],
            timeout_sec=0.2,
        )
    )
    started = time.perf_counter()
    result = engine.run(saved["id"])
    elapsed = time.perf_counter() - started
    assert result.ok is False
    assert "Превышено время" in result.error
    assert elapsed < 2.0
    assert seen == []

    # отмена через пул
    saved = engine.update(
        build(
            "Отмена",
            [trigger, delay, after],
            [(trigger, "", delay), (delay, "", after)],
            timeout_sec=60,
        )
    )
    engine.start()
    try:
        future = engine.run_async(saved["id"])
        assert future is not None
        time.sleep(0.15)
        assert engine.cancel(saved["id"]) is True
        result = future.result(timeout=3)
    finally:
        engine.stop()
    assert result.ok is False
    assert "отменена" in result.error
    assert seen == []


def test_concurrency_skip_and_queue(tmp_path):
    seen: list[str] = []
    engine = make_engine(tmp_path, ScenarioActions(notify=seen.append))
    trigger = new_node("trigger_manual")
    delay = new_node("delay")
    delay["params"]["seconds"] = 0.2
    notify = new_node("action_notify")
    notify["params"]["text"] = "ок"
    skip_saved = engine.update(
        build(
            "Пропуск",
            [trigger, delay, notify],
            [(trigger, "", delay), (delay, "", notify)],
            concurrency="skip",
        )
    )
    queue_saved = engine.update(
        build(
            "Очередь",
            [trigger, delay, notify],
            [(trigger, "", delay), (delay, "", notify)],
            concurrency="queue",
        )
    )
    engine.start()
    try:
        first = engine.run_async(skip_saved["id"])
        second = engine.run_async(skip_saved["id"])
        assert first is not None and second is None
        first.result(timeout=3)

        q1 = engine.run_async(queue_saved["id"])
        q2 = engine.run_async(queue_saved["id"])
        assert q1 is not None and q2 is not None
        q1.result(timeout=3)
        q2.result(timeout=3)
    finally:
        engine.stop()
    assert seen.count("ок") == 3
