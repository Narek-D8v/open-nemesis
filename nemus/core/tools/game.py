"""Инструменты игрового режима и переводчика."""

from __future__ import annotations

from typing import Any

from nemus.core import game_mode, translator
from nemus.core.tools.base import RiskLevel, Tool, ToolResult


def _status_text(state: dict[str, Any]) -> str:
    if state.get("enabled"):
        return (
            "Игровой режим включён: голос не слушается, аватар и фоновые "
            "службы на паузе, приоритет игры повышен. Переводчик — Ctrl+Alt+T."
        )
    return "Игровой режим выключен: всё работает как обычно."


class GameModeTool(Tool):
    """Включает, выключает или показывает состояние игрового режима."""

    name = "game_mode"
    description = (
        "Игровой режим: отключает фоновую прослушку микрофона, аватар и "
        "лишние фоновые службы, повышает приоритет игры. Действия: "
        "on — включить, off — выключить, toggle — переключить, status — "
        "показать состояние."
    )
    parameters = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["on", "off", "toggle", "status"],
                "description": "Что сделать с игровым режимом",
            }
        },
        "required": ["action"],
    }
    risk = RiskLevel.SAFE

    def execute(self, action: str = "status", **_: Any) -> ToolResult:
        act = str(action or "status").strip().lower()
        if act == "on":
            state = game_mode.set_active(True, "agent")
        elif act == "off":
            state = game_mode.set_active(False, "agent")
        elif act == "toggle":
            state = game_mode.toggle("agent")
        else:
            state = game_mode.read_state()
        return ToolResult.success(_status_text(state), data=state)


class TranslateTool(Tool):
    """Переводит текст на русский или английский."""

    name = "translate"
    description = (
        "Перевести текст. Направление: auto — русский на английский и "
        "наоборот, либо явно ru или en."
    )
    parameters = {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "Текст для перевода"},
            "target": {
                "type": "string",
                "enum": ["auto", "ru", "en"],
                "description": "Язык перевода (по умолчанию auto)",
            },
        },
        "required": ["text"],
    }
    risk = RiskLevel.SAFE

    def execute(self, text: str = "", target: str = "auto", **_: Any) -> ToolResult:
        try:
            translated, lang = translator.translate(str(text or ""), str(target or "auto"))
        except Exception as exc:  # noqa: BLE001
            return ToolResult.failure(f"Не удалось перевести: {exc}")
        return ToolResult.success(f"[{lang}] {translated}", data={"lang": lang})


def game_tools() -> list[Tool]:
    """Список инструментов игрового режима и переводчика."""
    return [GameModeTool(), TranslateTool()]


__all__ = ["GameModeTool", "TranslateTool", "game_tools"]
