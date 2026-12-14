"""Сценарный прогон агента: 12 типовых задач, замеры по шагам.

Модель здесь подменена скриптом: цель теста — проверить сам цикл
«модель → инструмент → модель», собрать телеметрию (время шагов, успех
инструментов, токены), а не проверять качество ответов LLM. Живой прогон на
настоящей модели — ``scripts/run_scenarios.py --live``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from nemus.config import Config
from nemus.core import telemetry
from nemus.core.agent import Agent
from nemus.core.llm import StreamEvent
from nemus.core.permissions import PermissionManager
from nemus.core.providers import LLMResponse, ToolCall
from nemus.core.tools.basic import CalculatorTool, CurrentTimeTool
from nemus.core.tools.files import (
    ListDirectoryTool,
    ReadFileTool,
    WriteFileTool,
)
from nemus.core.tools.registry import ToolRegistry
from nemus.core.tools.sandbox import PathGuard


@dataclass
class Turn:
    """Один ответ «модели»: текст и/или вызовы инструментов."""

    content: str = ""
    calls: list[ToolCall] = field(default_factory=list)


class ScriptedLLM:
    """LLM-заглушка: отдаёт заранее заданные ходы и считает вызовы."""

    model = "scripted/test"
    provider = "scripted"

    def __init__(self, turns: list[Turn]) -> None:
        self.turns = list(turns)
        self.calls = 0

    def _next(self) -> Turn:
        if not self.turns:
            return Turn(content="Готово.")
        turn = self.turns.pop(0)
        self.calls += 1
        return turn

    def stream(self, messages, tools=None, **overrides):
        turn = self._next()
        response = LLMResponse(
            content=turn.content,
            tool_calls=turn.calls,
            finish_reason="tool_calls" if turn.calls else "stop",
            model=self.model,
            usage={
                "prompt_tokens": 120,
                "completion_tokens": 30,
                "total_tokens": 150,
            },
        )
        if turn.content and not turn.calls:
            yield StreamEvent(kind="content", text=turn.content)
        yield StreamEvent(kind="final", response=response)

    def complete(self, messages, tools=None, **overrides):
        turn = self._next()
        return LLMResponse(content=turn.content or "Готово.", model=self.model)


def make_registry(workspace: Path) -> ToolRegistry:
    registry = ToolRegistry()
    write = WriteFileTool()
    write.guard = PathGuard(workspace=workspace)
    registry.register_many(
        [CalculatorTool(), CurrentTimeTool(), ListDirectoryTool(), ReadFileTool(), write]
    )
    return registry


def make_config(tmp_path: Path) -> Config:
    config = Config()
    config.tools.permission_mode = "full-auto"
    config.memory.notes = False
    config.memory.long_term = False
    config.telemetry.path = str(tmp_path / "telemetry.jsonl")
    telemetry.configure(path=config.telemetry.path, enabled=True)
    return config


def run_scenario(
    tmp_path: Path, prompt: str, turns: list[Turn], *, observe: bool = False
) -> tuple[list, Agent, ScriptedLLM]:
    config = make_config(tmp_path)
    llm = ScriptedLLM(turns)
    agent = Agent(
        config,
        llm,  # type: ignore[arg-type]
        make_registry(tmp_path),
        PermissionManager(config),
        memory=None,
    )
    agent.notes_file_override = str(tmp_path / "notes.md")
    events = list(agent.run(prompt, observe=observe))
    return events, agent, llm


def final_text(events: list) -> str:
    for event in events:
        if event.kind == "final":
            return event.text
    return ""


# ---------------------------------------------------------------------------
#  Сценарии: (имя, запрос, ходы модели, ожидаемые инструменты)
# ---------------------------------------------------------------------------
SCENARIOS = [
    ("calculate", "Посчитай выражение 17*23+5", [Turn(calls=[ToolCall("c1", "calculate", {"expression": "17*23+5"})]), Turn(content="396")], 1),
    ("calculate_chain", "Сложи 100 и 250, потом раздели на 7", [Turn(calls=[ToolCall("c1", "calculate", {"expression": "100+250"})]), Turn(calls=[ToolCall("c2", "calculate", {"expression": "350/7"})]), Turn(content="50")], 2),
    ("time", "Какое сейчас время на компьютере?", [Turn(calls=[ToolCall("c1", "get_time", {})]), Turn(content="Время получено")], 1),
    ("list_dir", "Посмотри, что лежит в папке с проектом", [Turn(calls=[ToolCall("c1", "list_directory", {"path": "."})]), Turn(content="Файлы перечислены")], 1),
    ("read_missing", "Прочитай файл отсутствующий.txt", [Turn(calls=[ToolCall("c1", "read_file", {"path": "отсутствующий.txt"})]), Turn(content="Такого файла нет")], 1),
    ("write_file", "Сохрани текст «проверка» в файл проверка.txt", [Turn(calls=[ToolCall("c1", "write_file", {"path": "проверка.txt", "content": "проверка"})]), Turn(content="Сохранено")], 1),
    ("two_tools", "Посчитай 8*8 и узнай время", [Turn(calls=[ToolCall("c1", "calculate", {"expression": "8*8"}), ToolCall("c2", "get_time", {})]), Turn(content="64, время есть")], 2),
    ("bad_expression", "Посчитай 2+", [Turn(calls=[ToolCall("c1", "calculate", {"expression": "2+"})]), Turn(content="Ошибка выражения")], 1),
    ("unknown_tool", "Позови инструмент foo", [Turn(calls=[ToolCall("c1", "foo", {})]), Turn(content="Инструмента нет")], 1),
    ("direct_answer", "Объясни, что такое файл", [Turn(content="Файл — это набор данных")], 0),
    ("recovery", "Посчитай 4*4, если ошибёшься — попробуй ещё", [Turn(calls=[ToolCall("c1", "calculate", {"expression": "4*"})]), Turn(calls=[ToolCall("c2", "calculate", {"expression": "4*4"})]), Turn(content="16")], 2),
    ("tool_then_text", "Узнай время и скажи, утро ли сейчас", [Turn(calls=[ToolCall("c1", "get_time", {"format": "%H"})]), Turn(content="Данные получены")], 1),
]


@pytest.mark.parametrize("name,prompt,turns,expected_tools", SCENARIOS, ids=[s[0] for s in SCENARIOS])
def test_scenario(tmp_path, name, prompt, turns, expected_tools):
    events, _agent, _llm = run_scenario(tmp_path, prompt, turns)
    text = final_text(events)
    assert text, f"{name}: агент не дошёл до финального ответа"
    tool_events = [event for event in events if event.kind == "tool_result"]
    assert len(tool_events) == expected_tools, (
        f"{name}: ожидалось инструментов {expected_tools}, было {len(tool_events)}"
    )

    path = tmp_path / "telemetry.jsonl"
    assert path.exists(), f"{name}: прогон не записан в телеметрию"
    record = json.loads(path.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert record["ok"] is True
    assert len(record["tools"]) == expected_tools
    assert record["llm"], "нет замеров LLM-вызовов"
    assert sum(span["prompt_tokens"] for span in record["llm"]) == 120 * len(record["llm"])
    for span in record["tools"]:
        assert span["duration_ms"] >= 0


def test_transcript_reports_step_timings(tmp_path):
    """Сводка по всем прогонам: латентность, токены, успех инструментов."""
    for _name, prompt, turns, _expected in SCENARIOS[:4]:
        run_scenario(tmp_path, prompt, turns)
    store = telemetry.TelemetryStore(tmp_path / "telemetry.jsonl")
    summary = store.summary()
    assert summary["runs"] == 4
    assert summary["tokens"]["prompt"] == 120 * summary["llm_calls"]
    assert summary["tools"]["calls"] >= 4
    assert summary["tools"]["success_rate"] >= 0.5


def test_telemetry_records_tool_failure(tmp_path):
    events, _agent, _llm = run_scenario(
        tmp_path / "bad", "Посчитай 2+", [Turn(calls=[ToolCall("c1", "calculate", {"expression": "2+"})]), Turn(content="Ошибка")]
    )
    record = json.loads(
        (tmp_path / "bad" / "telemetry.jsonl").read_text(encoding="utf-8").strip()
    )
    assert record["tools"][0]["ok"] is False
    assert record["tools"][0]["error"]
