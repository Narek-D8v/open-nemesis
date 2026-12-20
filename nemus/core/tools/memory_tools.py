"""Инструменты долговременной памяти: запоминать и вспоминать факты."""

from __future__ import annotations

from typing import Any

from nemus.core.tools.base import RiskLevel, Tool, ToolResult


class RememberFactTool(Tool):
    """Сохраняет важный факт о пользователе/мире в долговременную память."""

    name = "remember_fact"
    description = (
        "Запоминает важный факт на долгое время (имя, предпочтения, важную информацию). "
        "Используй, когда пользователь что-то важное о себе сообщает."
    )
    parameters = {
        "type": "object",
        "properties": {
            "key": {
                "type": "string",
                "description": "Краткий ключ, например 'имя_пользователя'.",
            },
            "value": {"type": "string", "description": "Что запомнить."},
        },
        "required": ["key", "value"],
    }
    risk = RiskLevel.SAFE

    #: подставляется фабрикой
    memory: Any = None

    def execute(self, key: str = "", value: str = "", **_: object) -> ToolResult:
        if self.memory is None:
            return ToolResult.failure("Память не подключена.")
        if not key.strip():
            return ToolResult.failure("Пустой ключ.")
        self.memory.set_fact(key.strip().lower(), value)
        return ToolResult.success(f"Запомнила: {key} = {value}")


class RecallFactTool(Tool):
    """Вспоминает сохранённые факты."""

    name = "recall_fact"
    description = (
        "Вспоминает сохранённый факт по ключу. Если ключ не указан — "
        "возвращает список всех сохранённых фактов."
    )
    parameters = {
        "type": "object",
        "properties": {
            "key": {
                "type": "string",
                "description": "Ключ факта (опционально).",
            }
        },
    }
    risk = RiskLevel.SAFE

    memory: Any = None

    def execute(self, key: str = "", **_: object) -> ToolResult:
        if self.memory is None:
            return ToolResult.failure("Память не подключена.")
        if key.strip():
            value = self.memory.get_fact(key.strip().lower())
            if value is None:
                return ToolResult.success(f"Нет факта по ключу '{key}'.")
            return ToolResult.success(f"{key} = {value}")
        facts = self.memory.all_facts()
        if not facts:
            return ToolResult.success("Память пуста.")
        body = "\n".join(f"- {k}: {v}" for k, v in facts.items())
        return ToolResult.success("Сохранённые факты:\n" + body)


class SearchMemoryTool(Tool):
    """Ищет по сохранённым фактам и заметкам (SQLite FTS5 + BM25)."""

    name = "search_memory"
    description = (
        "Ищет по старым фактам и заметкам. Лёгкий локальный полнотекстовый поиск "
        "(FTS5 + BM25), без внешних сервисов. Используй, когда пользователь "
        "спрашивает «что я говорил / что мы решили / напомни»."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Слова для поиска."},
            "limit": {"type": "integer", "description": "Сколько результатов (по умолчанию 5)."},
        },
        "required": ["query"],
    }
    risk = RiskLevel.SAFE

    memory: Any = None

    def execute(self, query: str = "", limit: int = 5, **_: object) -> ToolResult:
        if self.memory is None:
            return ToolResult.failure("Память не подключена.")
        if not str(query).strip():
            return ToolResult.failure("Пустой поисковый запрос.")
        try:
            found = self.memory.search(str(query), limit=max(1, min(int(limit or 5), 20)))
        except Exception as exc:  # noqa: BLE001
            return ToolResult.failure(f"Поиск по памяти не удался: {exc}")
        if not found:
            return ToolResult.success(f"По запросу «{query}» ничего не найдено.")
        lines = []
        for item in found:
            label = "факт" if item["scope"] == "fact" else "заметка"
            lines.append(f"- [{label}] {item['text']}")
        return ToolResult.success("Найдено в памяти:\n" + "\n".join(lines))


def memory_tools() -> list[Tool]:
    return [RememberFactTool(), RecallFactTool(), SearchMemoryTool()]
