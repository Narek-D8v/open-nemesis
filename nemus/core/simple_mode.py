"""Простой режим: Немуся для маленьких моделей.

Маленькая модель (2B и меньше) не выдерживает 12k токенов правил и не умеет
вызывать инструменты через JSON-схемы. В этом режиме:

* системный промпт короткий (около тысячи символов);
* модель видит 4–8 простых инструментов вместо 112;
* инструмент вызывается строкой ``ВЫЗОВ: имя {"параметр": "значение"}`` —
  так умеет почти любая модель, которая вообще понимает текст;
* строгий контроль качества (research, план, брейншторм) выключен: у
  маленькой модели нет сил на такую цепочку.

Режим включается явно (``assistant.simple_mode: on``) или сам, если имя
модели говорит о размере: ``smollm-135m``, ``qwen2.5-0.5b``,
``gpt-oss-20b`` не подходит — это 20B, а не 20M.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nemus.config import Config
from nemus.core.providers import ToolCall

#: инструменты, которые остаются в простом режиме: частые, понятные и
#: короткие по описанию. Порядок — по важности для маленькой модели.
SIMPLE_TOOL_NAMES = (
    "read_file",
    "write_file",
    "append_file",
    "list_directory",
    "run_shell",
    "get_time",
    "calculate",
    "web_search",
    "fetch_url",
    "open_url",
)

#: больше инструментов маленькая модель путает: она начинает вызывать их
#: подряд и теряет задачу
SIMPLE_TOOL_LIMIT = 6

#: сколько символов истории уходит модели в простом режиме
SIMPLE_HISTORY_CHARS = 12000

#: маркеры размера модели: миллионы (m) и миллиарды (b) параметров
_SIZE_RE = re.compile(r"(?<![a-z0-9])(\d+(?:\.\d+)?)([mb])(?![a-z0-9])")

#: строки вызова инструмента, которые понимает парсер
_CALL_RE = re.compile(
    r"(?im)^\s*(?:ВЫЗОВ|CALL|TOOL)\s*[:：]\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*(.*)$"
)

PROMPT_HEADER = (
    "Ты — Немуся, помощник на компьютере. Отвечай коротко и по-русски.\n"
    "У тебя есть инструменты. Чтобы вызвать инструмент, напиши одну строку:\n"
    'ВЫЗОВ: имя {"параметр": "значение"}\n'
    "Потом подожди результат и продолжи. Когда всё готово, напиши ответ "
    "обычным текстом, без слова ВЫЗОВ.\n"
    "Не выдумывай результаты. Не пиши план, если можно сразу сделать. "
    "Один шаг за раз."
)


@dataclass(frozen=True)
class SimpleSettings:
    """Что включить в простом режиме."""

    enabled: bool
    tools: tuple[str, ...]
    history_chars: int


def _mode_value(config: Config) -> str:
    value = getattr(config.assistant, "simple_mode", "auto")
    return str(value or "auto").strip().lower()


def detect_small_model(model: str, max_billion: float = 2.0) -> bool:
    """True, если в имени модели виден размер не больше ``max_billion`` B."""
    text = (model or "").strip().lower()
    if not text:
        return False
    for value, unit in _SIZE_RE.findall(text):
        try:
            number = float(value)
        except ValueError:  # pragma: no cover - regex уже отсекает
            continue
        params = number * (1e9 if unit == "b" else 1e6)
        if params <= max_billion * 1e9:
            return True
    return False


def is_enabled(config: Config, model: str) -> bool:
    """Включать ли простой режим для этой модели."""
    mode = _mode_value(config)
    if mode in ("on", "true", "yes", "1", "вкл"):
        return True
    if mode in ("off", "false", "no", "0", "выкл"):
        return False
    limit = float(getattr(config.assistant, "simple_max_params", 2.0) or 2.0)
    return detect_small_model(model, limit)


def settings_for(config: Config, model: str) -> SimpleSettings:
    """Настройки режима: включён ли, какие инструменты, сколько истории."""
    enabled = is_enabled(config, model)
    names = tuple(getattr(config.assistant, "simple_tools", ()) or SIMPLE_TOOL_NAMES)
    limit = int(getattr(config.assistant, "simple_tool_limit", 0) or SIMPLE_TOOL_LIMIT)
    return SimpleSettings(
        enabled=enabled,
        tools=names[: max(1, limit)],
        history_chars=int(
            getattr(config.assistant, "simple_history_chars", 0)
            or SIMPLE_HISTORY_CHARS
        ),
    )


def select_tools(registry: Any, names: tuple[str, ...]) -> list[Any]:
    """Инструменты из списка, которые реально есть в реестре."""
    picked: list[Any] = []
    for name in names:
        tool = registry.get(name)
        if tool is not None:
            picked.append(tool)
    return picked


def _short(text: str, limit: int = 110) -> str:
    one_line = " ".join(str(text or "").split())
    return one_line if len(one_line) <= limit else one_line[: limit - 1] + "…"


def build_simple_prompt(config: Config, tools: list[Any]) -> str:
    """Короткий системный промпт: кто, что умеет, как вызывать."""
    lines = [PROMPT_HEADER]
    personality = _short(getattr(config.assistant, "personality", ""), 240)
    if personality:
        lines.append(f"О тебе: {personality}")
    if tools:
        lines.append("Инструменты:")
        for tool in tools:
            lines.append(f"- {tool.name}: {_short(getattr(tool, 'description', ''))}")
        lines.append('Пример: ВЫЗОВ: read_file {"path": "data/notes.md"}')
        lines.append("Параметры бери из названий в описании. Ошибся — повтори.")
    else:
        lines.append("Инструментов нет: отвечай текстом.")
    return "\n".join(lines)


def parse_text_calls(text: str, known: set[str], limit: int = 3) -> list[ToolCall]:
    """Достаёт вызовы инструментов из обычного текста модели.

    Понимает JSON после имени, а если модель написала не JSON —
    пары ``ключ=значение``.
    """
    calls: list[ToolCall] = []
    for match in _CALL_RE.finditer(text or ""):
        name = match.group(1)
        if name not in known:
            continue
        raw = match.group(2).strip()
        arguments = _parse_arguments(raw)
        if arguments is None:
            continue
        calls.append(
            ToolCall(id=f"text-{len(calls) + 1}", name=name, arguments=arguments)
        )
        if len(calls) >= limit:
            break
    return calls


def _parse_arguments(raw: str) -> dict[str, Any] | None:
    text = raw.strip().strip("`")
    if text.startswith("```"):
        text = text.strip("`").split("\n", 1)[-1].rsplit("`", 1)[0]
    text = text.strip()
    if not text:
        return {}
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(text[start : end + 1])
        except (TypeError, ValueError):
            data = None
        if isinstance(data, dict):
            return data
    # запасной вариант: key=value key2="значение"
    pairs = re.findall(r"([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*(\"[^\"]*\"|'[^']*'|\S+)", text)
    if pairs:
        result: dict[str, Any] = {}
        for key, value in pairs:
            clean = value.strip().strip("\"'")
            result[key] = clean
        return result
    return None


def strip_text_calls(text: str) -> str:
    """Текст без строк вызова — это финальный ответ модели."""
    cleaned = _CALL_RE.sub("", text or "")
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


_prompt_cache: dict[str, tuple[float, int, str]] = {}


def read_prompt_file(path: str | Path | None) -> str:
    """Читает файл промпта; правка файла читается без перезапуска.

    Кеш держит содержимое по времени изменения: если файл не трогали,
    диск не читается на каждом шаге.
    """
    if not path:
        return ""
    target = Path(path)
    try:
        stat = target.stat()
    except OSError:
        return ""
    key = str(target.resolve())
    cached = _prompt_cache.get(key)
    if cached and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
        return cached[2]
    try:
        content = target.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    _prompt_cache[key] = (stat.st_mtime, stat.st_size, content)
    return content
