"""Простой режим: маленькая модель, короткий промпт, вызовы из текста.

Цель — чтобы модель на несколько миллионов параметров смогла сделать
простое действие (прочитать файл, посчитать) без JSON-tool-calls и без
12k токенов правил.
"""

from __future__ import annotations

import os
from pathlib import Path

from nemus.config import Config
from nemus.core import simple_mode
from nemus.core.agent import Agent
from nemus.core.permissions import PermissionManager
from nemus.core.tools.base import Tool, ToolResult
from tests.test_scenarios import ScriptedLLM, Turn, make_config, make_registry


class _NamedTool(Tool):
    """Заглушка инструмента с нужным именем."""

    def __init__(self, name: str) -> None:
        self.name = name

    def execute(self, **kwargs: object) -> ToolResult:
        return ToolResult.success("ok")


class SmallLLM(ScriptedLLM):
    """Заглушка маленькой модели: умеет только текст."""

    model = "llama_cpp/smollm-135m"
    provider = "llama_cpp"


def _agent(tmp_path: Path, turns: list[Turn], model: str = "smollm-135m") -> Agent:
    config = make_config(tmp_path)
    config.assistant.simple_mode = "on"
    llm = ScriptedLLM(turns)
    llm.model = model
    return Agent(
        config,
        llm,  # type: ignore[arg-type]
        make_registry(tmp_path),
        PermissionManager(config),
        memory=None,
    )


def test_detect_small_model_by_name():
    assert simple_mode.detect_small_model("llama_cpp/smollm-135m")
    assert simple_mode.detect_small_model("qwen2.5-0.5b")
    assert simple_mode.detect_small_model("tinyllama-1.1b")
    assert not simple_mode.detect_small_model("gpt-oss-20b")
    assert not simple_mode.detect_small_model("gemini/gemini-3.5-flash")
    assert not simple_mode.detect_small_model("")


def test_mode_switch_on_off_auto():
    config = Config()
    config.assistant.simple_mode = "on"
    assert simple_mode.is_enabled(config, "gpt-4o")
    config.assistant.simple_mode = "off"
    assert not simple_mode.is_enabled(config, "smollm-135m")
    config.assistant.simple_mode = "auto"
    assert simple_mode.is_enabled(config, "smollm-135m")
    assert not simple_mode.is_enabled(config, "gpt-oss-20b")


def test_prompt_is_short_and_shows_protocol(tmp_path):
    config = Config()
    tools = simple_mode.select_tools(make_registry(tmp_path), simple_mode.SIMPLE_TOOL_NAMES)
    prompt = simple_mode.build_simple_prompt(config, tools)
    assert len(prompt) < 2000, len(prompt)
    assert "ВЫЗОВ:" in prompt
    assert "read_file" in prompt
    assert "calculate" in prompt


def test_tool_subset_is_small(tmp_path):
    registry = make_registry(tmp_path)
    picked = simple_mode.select_tools(registry, simple_mode.SIMPLE_TOOL_NAMES)
    assert 1 <= len(picked) <= simple_mode.SIMPLE_TOOL_LIMIT
    assert {"read_file", "write_file", "calculate", "get_time"} <= {
        tool.name for tool in picked
    }


def test_parse_text_call_json():
    calls = simple_mode.parse_text_calls(
        'ВЫЗОВ: read_file {"path": "data/notes.md"}', {"read_file"}
    )
    assert len(calls) == 1
    assert calls[0].name == "read_file"
    assert calls[0].arguments == {"path": "data/notes.md"}


def test_parse_text_call_key_value_and_alternatives():
    text = 'CALL: calculate expression="2+2"'
    calls = simple_mode.parse_text_calls(text, {"calculate"})
    assert calls[0].arguments == {"expression": "2+2"}
    assert simple_mode.parse_text_calls("вызов: calculate 2+2", {"calculate"}) == []


def test_parse_skips_unknown_and_limits_count():
    text = "\n".join(
        [
            "ВЫЗОВ: read_file {}",
            "ВЫЗОВ: no_such_tool {}",
            "ВЫЗОВ: read_file {}",
            "ВЫЗОВ: read_file {}",
            "ВЫЗОВ: read_file {}",
        ]
    )
    calls = simple_mode.parse_text_calls(text, {"read_file"}, limit=3)
    assert [call.name for call in calls] == ["read_file"] * 3


def test_parse_llama_tool_call_block():
    # так отвечает шаблон чата llama.cpp: вызов внутри тегов, а не строкой
    text = (
        'Сейчас посмотрю.\n<tool_call>\n{"name": "write_file", '
        '"arguments": {"path": "итог.txt", "content": "раз\\nдва"}}\n</tool_call>'
    )
    calls, leftover = simple_mode.parse_and_strip(text, {"write_file"})
    assert len(calls) == 1
    assert calls[0].name == "write_file"
    assert calls[0].arguments["path"] == "итог.txt"
    assert "содержимое" not in leftover
    assert "tool_call" not in leftover
    assert leftover == "Сейчас посмотрю."


def test_parse_arguments_as_escaped_string():
    text = (
        '<tool_call>{"name": "write_file", "arguments": '
        '"{\\"path\\": \\"a.txt\\", \\"content\\": \\"привет\\"}"}'
        "</tool_call>"
    )
    calls = simple_mode.parse_text_calls(text, {"write_file"})
    assert len(calls) == 1
    assert calls[0].arguments == {"path": "a.txt", "content": "привет"}


def test_parse_broken_json_is_salvaged():
    # незакрытые скобки и лишняя обёртка: вызов всё равно должен выполниться
    text = (
        '<tool_call>\n{{"name": "append_file", "arguments": "{\\"path\\": '
        '\\"итог.txt\\", \\"content\\": \\"список\\n"}\n</tool_call>'
    )
    calls = simple_mode.parse_text_calls(text, {"append_file"})
    assert len(calls) == 1
    assert calls[0].name == "append_file"
    assert calls[0].arguments["path"] == "итог.txt"
    assert calls[0].arguments["content"].startswith("список")
    assert simple_mode.looks_like_call_attempt(text)
    assert "tool_call" not in simple_mode.strip_call_attempt(text)


def test_plain_answer_is_not_a_call():
    text = "Готово: файл лежит в рабочей папке."
    assert simple_mode.parse_text_calls(text, {"write_file"}) == []
    assert not simple_mode.looks_like_call_attempt(text)


def test_paths_are_moved_into_workspace(tmp_path):
    # модель склеила корень проекта с именем файла: D:\\Nemesis\\itog.txt
    root = tmp_path / "data" / "workspace"
    root.mkdir(parents=True)
    lost = tmp_path / "itog.txt"
    calls, _ = simple_mode.parse_and_strip(
        f'ВЫЗОВ: write_file {{"path": "{lost.as_posix()}", "content": "x"}}',
        {"write_file"},
        workspace=root,
    )
    assert calls[0].arguments["path"] == "itog.txt"


def test_paths_outside_project_are_kept(tmp_path):
    root = tmp_path / "data" / "workspace"
    root.mkdir(parents=True)
    other = tmp_path.parent / f"{tmp_path.name}_outside" / "file.txt"
    other.parent.mkdir()
    calls, _ = simple_mode.parse_and_strip(
        f'ВЫЗОВ: read_file {{"path": "{other.as_posix()}"}}',
        {"read_file"},
        workspace=root,
    )
    assert calls[0].arguments["path"] == other.as_posix()


def test_strip_text_calls_keeps_answer():
    text = 'Нашла.\nВЫЗОВ: read_file {"path": "a.txt"}\nГотово.'
    stripped = simple_mode.strip_text_calls(text)
    assert "ВЫЗОВ" not in stripped
    assert "Нашла." in stripped
    assert "Готово." in stripped


def test_prompt_file_reloads_on_change(tmp_path):
    path = tmp_path / "extra_prompt.md"
    path.write_text("Первая версия", encoding="utf-8")
    assert simple_mode.read_prompt_file(path) == "Первая версия"
    path.write_text("Вторая версия", encoding="utf-8")
    stat = path.stat()
    os.utime(path, (stat.st_atime + 1, stat.st_mtime + 1))
    assert simple_mode.read_prompt_file(path) == "Вторая версия"
    assert simple_mode.read_prompt_file(str(tmp_path / "нет.md")) == ""


def test_agent_uses_short_prompt_and_simple_tools(tmp_path):
    agent = _agent(tmp_path, [Turn(content="ответ")])
    events = list(agent.run("привет", observe=False))
    assert events[-1].kind == "final"
    system = agent.history[0].content
    assert isinstance(system, str)
    assert len(system) < 3000, len(system)
    assert "ВЫЗОВ:" in system
    assert "QUALITY GATE" not in system
    schemas = agent._schemas_for("привет") or []
    assert len(schemas) <= simple_mode.SIMPLE_TOOL_LIMIT


def test_agent_executes_tool_from_text(tmp_path):
    target = (tmp_path / "note.txt").resolve()
    target.write_text("внутри", encoding="utf-8")
    agent = _agent(
        tmp_path,
        [
            Turn(content=f'ВЫЗОВ: read_file {{"path": "{target.as_posix()}"}}'),
            Turn(content="Файл прочитан."),
        ],
    )
    events = list(agent.run("прочитай note.txt", observe=False))
    tool_results = [event for event in events if event.kind == "tool_result"]
    assert tool_results, [event.kind for event in events]
    assert tool_results[0].result is not None and tool_results[0].result.ok
    assert events[-1].kind == "final"
    assert "прочитан" in (events[-1].text or "").lower()


def _gate_registry(tmp_path: Path):
    registry = make_registry(tmp_path)
    registry.register_many([_NamedTool("find_skills"), _NamedTool("todo_write")])
    return registry


def test_agent_skips_quality_gate_for_code_in_simple_mode(tmp_path):
    config = make_config(tmp_path)
    config.assistant.simple_mode = "on"
    agent = Agent(
        config,
        ScriptedLLM([Turn(content="Готово.")]),  # type: ignore[arg-type]
        _gate_registry(tmp_path),
        PermissionManager(config),
        memory=None,
    )
    list(agent.run("напиши сайт на python", observe=False))
    assert agent._quality_gate is None


def test_small_model_self_checks_creation_task(tmp_path):
    # после первого ответа модель получает шанс проверить и исправить работу
    agent = _agent(
        tmp_path,
        [
            Turn(content="Первый ответ."),
            Turn(content="Второй ответ после проверки."),
        ],
    )
    events = list(agent.run("напиши сайт на python", observe=False))
    assert events[-1].kind == "final"
    assert "после проверки" in (events[-1].text or "")


def test_simple_self_check_can_be_turned_off(tmp_path):
    config = make_config(tmp_path)
    config.assistant.simple_mode = "on"
    config.assistant.simple_self_check = False
    llm = ScriptedLLM([Turn(content="Первый ответ."), Turn(content="Лишний ход")])
    llm.model = "smollm-135m"
    agent = Agent(
        config,
        llm,  # type: ignore[arg-type]
        make_registry(tmp_path),
        PermissionManager(config),
        memory=None,
    )
    events = list(agent.run("напиши сайт на python", observe=False))
    assert events[-1].kind == "final"
    assert events[-1].text == "Первый ответ."


def test_quality_gate_stays_on_for_big_models(tmp_path):
    config = make_config(tmp_path)
    config.assistant.simple_mode = "off"
    agent = Agent(
        config,
        ScriptedLLM([Turn(content="Готово.")]),  # type: ignore[arg-type]
        _gate_registry(tmp_path),
        PermissionManager(config),
        memory=None,
    )
    list(agent.run("напиши сайт на python", observe=False))
    assert agent._quality_gate is not None
