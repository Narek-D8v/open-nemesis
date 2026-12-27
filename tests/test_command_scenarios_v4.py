"""Сценарии v4: ротация логов под потоками, импорт ссылок, высота карточек, подсветка."""

from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from nemus.core import scenarios as scenarios_mod
from nemus.core.scenarios import (
    ScenarioEngine,
    new_node,
    normalize_scenario,
    validate_scenario,
)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def make_engine(tmp_path) -> ScenarioEngine:
    cfg = SimpleNamespace(
        scenarios=SimpleNamespace(
            enabled=True,
            state_file=str(tmp_path / "scenarios.json"),
            poll_seconds=5,
        )
    )
    return ScenarioEngine(cfg)


def test_parallel_log_rotation_is_safe(tmp_path, monkeypatch):
    monkeypatch.setattr(scenarios_mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(scenarios_mod, "LOG_FILE_MAX_BYTES", 80)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        for step in range(5):
            try:
                scenarios_mod.append_log_line(
                    "shared.log", f"поток {index} шаг {step} текст"
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(8)))
    assert errors == []
    log_path = tmp_path / scenarios_mod.SCENARIO_LOG_DIR / "shared.log"
    assert log_path.is_file()
    assert log_path.with_name("shared.log.1").is_file()
    data = log_path.read_bytes()
    assert len(data) <= 80 + len("поток 0 шаг 0 текст\n".encode("utf-8"))
    # файл дописан честно: нет оборванных строк
    text = log_path.read_text(encoding="utf-8")
    assert text == "" or text.endswith("\n")


def test_import_remaps_self_links_and_keeps_foreign(tmp_path):
    engine = make_engine(tmp_path)
    trigger = new_node("trigger_manual")
    notify = new_node("action_notify")
    notify["params"]["text"] = "цель"
    target = engine.update(
        normalize_scenario(
            {
                "id": "targetcmd",
                "name": "Цель",
                "nodes": [trigger, notify],
                "edges": [{"from": trigger["id"], "to": notify["id"]}],
            }
        )
    )
    assert target["id"] == "targetcmd"

    t2 = new_node("trigger_manual")
    call_id = new_node("action_run_scenario")
    call_id["params"]["scenario"] = "selfcmd"
    call_other = new_node("action_run_scenario")
    call_other["params"]["scenario"] = "Цель"
    call_name = new_node("action_run_scenario")
    call_name["params"]["scenario"] = "Сама"
    source = normalize_scenario(
        {
            "id": "selfcmd",
            "name": "Сама",
            "nodes": [t2, call_id, call_other, call_name],
            "edges": [
                {"from": t2["id"], "to": call_id["id"]},
                {"from": call_id["id"], "to": call_other["id"]},
                {"from": call_other["id"], "to": call_name["id"]},
            ],
        }
    )
    engine.update(source)
    exported = engine.export_scenario("selfcmd")

    imported = engine.import_scenario(exported)
    assert imported["id"] != "selfcmd"
    assert imported["name"] == "Сама (2)"
    by_kind = {}
    for node in imported["nodes"]:
        if node["kind"] == "action_run_scenario":
            by_kind[id(node)] = node["params"]["scenario"]
    values = list(by_kind.values())
    assert imported["id"] in values, values  # ссылка на себя по старому id
    assert "Сама (2)" in values, values  # ссылка на себя по старому имени
    assert "Цель" in values, values  # чужая ссылка не тронута
    issues = validate_scenario(imported, known_scenarios={"Цель", "Сама (2)", imported["id"]})
    assert not [i for i in issues if i["code"] == "commands.err.unknown_scenario"]


def test_card_height_keeps_port_labels_apart(tmp_path):
    pytest.importorskip("PySide6")
    from nemus.gui.widgets.command_editor import (
        HEADER_H,
        NODE_W,
        CommandEditorDialog,
        NodeItem,
    )

    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    engine = make_engine(tmp_path)
    dialog = CommandEditorDialog(engine)
    scene = dialog.scene

    def check(node_kind, params, expected_ports):
        node = new_node(node_kind)
        node["params"].update(params)
        item = NodeItem(scene, node)
        assert len(item.output_ports) == expected_ports, (node_kind, len(item.output_ports))
        ys = sorted(port.pos().y() for port in item.output_ports.values())
        for first, second in zip(ys, ys[1:]):
            assert second - first >= 18.0, (node_kind, ys)
        assert ys[0] - 7 >= HEADER_H
        assert ys[-1] + 7 <= item.card_h
        # подписи шириной 80 не выходят за карточку
        assert NODE_W - 92 >= 100

    check("switch", {"cases": "a|b|c|d|e|f|g|h"}, 9)
    check("try_catch", {}, 2)
    check("loop", {}, 2)
    check("condition", {}, 2)
    dialog.close()
    assert app is not None


def test_fast_step_highlight_stays_visible():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    from nemus.gui.widgets.command_editor import CommandEditorDialog

    from pathlib import Path
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    engine = make_engine(tmp)
    trigger = new_node("trigger_manual")
    notify = new_node("action_notify")
    notify["params"]["text"] = "быстро"
    saved = engine.update(
        normalize_scenario(
            {
                "name": "Быстро",
                "nodes": [trigger, notify],
                "edges": [{"from": trigger["id"], "to": notify["id"]}],
            }
        )
    )
    dialog = CommandEditorDialog(engine)
    dialog.show()
    dialog._open_scenario(saved["id"])
    app.processEvents()
    item = dialog.scene.node_items[notify["id"]]
    dialog._on_node_event(
        {
            "scenario_id": saved["id"],
            "node_id": notify["id"],
            "kind": "action_notify",
            "phase": "enter",
        }
    )
    dialog._on_node_event(
        {
            "scenario_id": saved["id"],
            "node_id": notify["id"],
            "kind": "action_notify",
            "phase": "exit",
            "elapsed_ms": 0.1,
        }
    )
    assert item.active is True, "быстрый шаг не должен гаснуть сразу"
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline and item.active:
        app.processEvents()
        time.sleep(0.02)
    assert item.active is False, "подсветка должна гаснуть сама"
    assert "мс" in dialog.status.text() or "ms" in dialog.status.text()
    dialog.close()
