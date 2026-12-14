"""Реестр инструментов: регистрация, поиск, выполнения и плагины."""

from __future__ import annotations

from pathlib import Path

import pytest

from nemus.core.tools.base import RiskLevel, Tool, ToolResult
from nemus.core.tools.registry import ToolRegistry


class EchoTool(Tool):
    name = "echo"
    description = "возвращает текст"
    risk = RiskLevel.SAFE

    def execute(self, text: str = "") -> ToolResult:
        return ToolResult.success(text)


class BoomTool(Tool):
    name = "boom"
    description = "падает"
    risk = RiskLevel.MEDIUM

    def execute(self, **kwargs: object) -> ToolResult:
        raise RuntimeError("сломалось")


class ExitTool(Tool):
    name = "exit_tool"
    description = "выходит через sys.exit"
    risk = RiskLevel.DANGEROUS

    def execute(self, **kwargs: object) -> ToolResult:
        raise SystemExit(1)


def test_register_and_lookup():
    registry = ToolRegistry()
    tool = EchoTool()
    registry.register(tool)
    assert registry.get("echo") is tool
    assert "echo" in registry
    assert registry.names == ["echo"]
    assert len(registry) == 1
    assert [item.name for item in registry] == ["echo"]
    assert registry.schemas()[0]["function"]["name"] == "echo"


def test_register_rejects_empty_name():
    class Nameless(Tool):
        name = ""

        def execute(self, **kwargs: object) -> ToolResult:  # pragma: no cover
            return ToolResult.success("")

    registry = ToolRegistry()
    with pytest.raises(ValueError):
        registry.register(Nameless())


def test_register_twice_keeps_last_and_unregister():
    registry = ToolRegistry()
    first, second = EchoTool(), EchoTool()
    registry.register(first)
    registry.register(second)
    assert registry.get("echo") is second
    registry.unregister("echo")
    assert registry.get("echo") is None
    registry.unregister("echo")  # повторное удаление не падает


def test_filtered_keeps_only_prefix():
    registry = ToolRegistry()
    registry.register_many([EchoTool(), BoomTool()])
    scoped = registry.filtered("ec")
    assert scoped.names == ["echo"]
    assert registry.names == ["boom", "echo"], "исходный реестр не меняется"


def test_execute_unknown_tool_returns_failure():
    result = ToolRegistry().execute("nope", {})
    assert not result.ok
    assert "не найден" in result.content


def test_execute_bad_arguments_returns_failure():
    registry = ToolRegistry()
    registry.register(EchoTool())
    result = registry.execute("echo", {"missing": 1})
    assert not result.ok
    assert "аргументы" in result.content


def test_execute_catches_exceptions_and_system_exit():
    registry = ToolRegistry()
    registry.register_many([BoomTool(), ExitTool()])
    boom = registry.execute("boom", {})
    assert not boom.ok and "сломалось" in boom.content
    exit_result = registry.execute("exit_tool", {})
    assert not exit_result.ok


def test_load_plugins_registers_function_and_class(tmp_path: Path):
    (tmp_path / "tool_via_function.py").write_text(
        "from nemus.core.tools.base import RiskLevel, Tool, ToolResult\n"
        "class PluginTool(Tool):\n"
        "    name = 'plugin_tool'\n"
        "    description = 'из плагина'\n"
        "    risk = RiskLevel.SAFE\n"
        "    def execute(self, **kwargs):\n"
        "        return ToolResult.success('ok')\n"
        "def register(registry):\n"
        "    registry.register(PluginTool())\n",
        encoding="utf-8",
    )
    (tmp_path / "_private.py").write_text("raise RuntimeError('не должен грузиться')\n", encoding="utf-8")

    registry = ToolRegistry()
    loaded = registry.load_plugins(tmp_path)
    assert loaded >= 1
    assert "plugin_tool" in registry


def test_broken_plugin_is_skipped(tmp_path: Path):
    (tmp_path / "tool_broken.py").write_text("raise RuntimeError('битый плагин')\n", encoding="utf-8")
    (tmp_path / "tool_good.py").write_text(
        "from nemus.core.tools.base import Tool, ToolResult\n"
        "class GoodTool(Tool):\n"
        "    name = 'good_tool'\n"
        "    def execute(self, **kwargs):\n"
        "        return ToolResult.success('ok')\n"
        "def register(registry):\n"
        "    registry.register(GoodTool())\n",
        encoding="utf-8",
    )
    registry = ToolRegistry()
    registry.load_plugins(tmp_path)
    assert "good_tool" in registry
    assert "broken" not in " ".join(registry.names)


def test_missing_plugin_directory_returns_zero(tmp_path: Path):
    assert ToolRegistry().load_plugins(tmp_path / "нет-такой-папки") == 0
