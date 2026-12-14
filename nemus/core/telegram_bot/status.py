"""Сводка состояния бота для GUI и /doctor."""

from __future__ import annotations

import json
import re
from typing import Any

from nemus.core.tools.telegram import _ALLOWED_REACTIONS, normalize_reaction
from nemus.utils.logger import logger

from . import state


def _reaction_from_reply(reply: str) -> str:
    """Достаёт эмодзи из JSON-ответа модели и проверяет, что оно допустимо."""
    text = (reply or "").strip()
    if not text:
        return ""
    match = re.search(r"\{.*\}", text, re.S)
    raw = ""
    if match:
        try:
            data = json.loads(match.group(0))
        except (TypeError, ValueError):
            data = None
        if isinstance(data, dict):
            value = data.get("emoji")
            if isinstance(value, str):
                raw = value.strip()
    if not raw and len(text) <= 8:
        raw = text
    emoji = normalize_reaction(raw)
    if emoji and emoji in _ALLOWED_REACTIONS:
        return emoji
    if raw and raw.lower() not in {"null", "none"}:
        logger.warning(f"Telegram: модель выбрала недопустимую реакцию «{raw}»")
    return ""


def telegram_status() -> dict[str, Any]:
    """Состояние бота для GUI: работает ли и под каким именем."""
    # читаем через модуль состояния: бот и последняя ошибка меняются из
    # другого модуля, и копия значения на импорте уже была бы устаревшей
    bot = state._active_bot
    if bot is None or not bot.running:
        return {"running": False, "username": "", "error": state._last_error}
    if not bot.healthy:
        return {
            "running": False,
            "username": bot.username,
            "error": state._last_error or "Polling остановился: бот перезапускается",
        }
    return {"running": True, "username": bot.username, "error": ""}


def _note_numbers(values: list[str], total: int) -> list[int]:
    """Номера заметок из аргументов ``/notes del``: ``2``, ``2,5``, ``2-4``."""
    numbers: set[int] = set()
    for chunk in values:
        for part in re.split(r"[,\s]+", str(chunk)):
            match = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
            if not match:
                continue
            start = int(match.group(1))
            end = int(match.group(2) or start)
            if end < start:
                start, end = end, start
            numbers.update(n for n in range(start, end + 1) if 1 <= n <= total)
    return sorted(numbers)


def _note_line_text(line: str) -> str:
    """Строка заметки без служебной даты: ``- 2026-11-10 00:00 — текст``."""
    text = line[2:] if line.startswith("- ") else line
    match = re.match(
        r"(\d{4})-(\d{2})-(\d{2})(?:\s+\d{2}:\d{2})?\s*[—-]\s*(.*)$", text
    )
    if not match:
        return text.strip()
    _, month, day, body = match.groups()
    return f"{day}.{month} — {body.strip()}"
