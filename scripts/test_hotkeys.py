"""Проверки быстрых горячих клавиш без реального нажатия и экрана.

Запуск::

    python scripts/test_hotkeys.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nemus.core import shortcut_actions as sc  # noqa: E402
from nemus.core.hotkeys import parse_hotkey  # noqa: E402
from nemus.core.tools.base import ToolResult  # noqa: E402
from nemus.core.tools.macros import RunMacroTool  # noqa: E402


class _FakeTool:
    def __init__(self, result: ToolResult) -> None:
        self.result = result
        self.calls: list[dict] = []

    def execute(self, **kwargs):
        self.calls.append(kwargs)
        return self.result


class _FakeRegistry:
    def __init__(self, tools: dict[str, object]) -> None:
        self.tools = tools

    def __contains__(self, name: str) -> bool:
        return name in self.tools

    def get(self, name: str):
        return self.tools.get(name)

    def execute(self, name: str, args: dict):
        return self.tools[name].execute(**args)


class _FakeCore:
    def __init__(self, registry: _FakeRegistry, llm=None, config=None) -> None:
        self.registry = registry
        self.llm = llm
        self.config = config


def test_clean_and_parse() -> None:
    assert sc.clean_invocation("$ cd C:/Games/My Folder\n") == "cd C:/Games/My Folder"
    assert sc.clean_invocation('`"C:/Games/save.json"`') == "C:\\Games\\save.json"
    assert sc.extract_path("файл C:\\Games\\save.json тут") == "C:\\Games\\save.json"
    assert parse_hotkey("ctrl+alt+space")[1] == 0x20
    assert parse_hotkey("ctrl+alt+x") is not None


def test_actions() -> None:
    notes = _FakeTool(ToolResult.success("ok"))
    scan = _FakeTool(ToolResult.success("found no threats"))
    registry = _FakeRegistry({"write_note": notes, "scan_file": scan})
    core = _FakeCore(registry)
    events: list[tuple[str, str]] = []
    actions = sc.ShortcutActions(
        core,
        notify=lambda title, msg: events.append((title, msg)),
        ask=lambda prompt: events.append(("ask", prompt)),
    )
    old_selected = sc.selected_text
    old_clip = sc._clipboard_text
    old_set = sc._clipboard_set
    copied: list[str] = []
    try:
        sc.selected_text = lambda: "важный текст"
        sc._clipboard_text = lambda: ""
        sc._clipboard_set = lambda text: copied.append(text) or True
        actions.look()
        assert events[-1][0] == "ask" and "see_screen" in events[-1][1]

        actions.note_selection()
        assert notes.calls and "важный текст" in notes.calls[0]["text"]
        assert "Сохранено" in events[-1][1]

        actions.copy_clean()
        assert copied == ["важный текст"]

        sc.selected_text = lambda: r"C:\Games\save.json"
        actions.scan_file()
        assert scan.calls == [{"path": r"C:\Games\save.json"}]
        assert "Чисто" in events[-1][1]

        # стоп-кран выставляет флаг
        sc.reset_stop()
        assert not sc.stop_requested()
        actions.stop()
        assert sc.stop_requested()
        sc.reset_stop()
    finally:
        sc.selected_text = old_selected
        sc._clipboard_text = old_clip
        sc._clipboard_set = old_set
        sc.reset_stop()


def test_repeat_macro_and_stop() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "macros"
        folder.mkdir(parents=True)
        (folder / "route.json").write_text('{"name":"route","steps":[]}', encoding="utf-8")
        tool = RunMacroTool()
        tool.workspace = tmp
        tool._remember("route")
        registry = _FakeRegistry({"run_macro": tool})
        events: list[tuple[str, str]] = []
        actions = sc.ShortcutActions(
            _FakeCore(registry),
            notify=lambda title, msg: events.append((title, msg)),
        )
        # пустой макрос не должен падать и должен помнить имя
        actions.repeat_macro()
        assert (Path(tmp) / "last_macro.txt").read_text(encoding="utf-8") == "route"
        assert events and events[-1][0] == "Макрос"

    # стоп-кран прерывает паузу макроса
    sc.request_stop()
    try:
        assert sc.wait_stop(0.5) is True
    finally:
        sc.reset_stop()


def main() -> int:
    failed = 0
    for name, func in (
        ("пути и разбор клавиш", test_clean_and_parse),
        ("действия", test_actions),
        ("повтор макроса и стоп-кран", test_repeat_macro_and_stop),
    ):
        try:
            func()
            print(f"OK  {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {exc}")
            import traceback

            traceback.print_exc()
    print("failed:", failed)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
