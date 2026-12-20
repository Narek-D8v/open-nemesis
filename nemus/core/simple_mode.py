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

import itertools
import json
import os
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
    "Работай как внимательный мастер: сначала коротко пойми, что просят и "
    "какие 1–2 шага нужны; делай по одному шагу; перед ответом проверь "
    "результат инструментом (прочитай файл, запусти команду) и только "
    "потом отвечай. Не выдумывай результаты. Ошибся — исправь и повтори."
)

#: запрос самопроверки после ответа на задачу-создание: маленькая модель
#: сверяет результат с задачей и сама исправляет ошибки до сдачи
SELF_CHECK_HEADER = (
    "Проверь свою работу перед ответом пользователю.\n"
    "1) Сверь с задачей: всё ли сделано, нет ли ошибок и выдумок?\n"
    "2) Если что-то не так или не сделано — исправь инструментом и проверь "
    "результат снова.\n"
    "3) Если всё верно — напиши окончательный ответ пользователю заново, "
    "коротко и по делу.\n"
    "Задача: "
)


def self_check_request(task: str) -> str:
    """Короткая просьба проверить свой ответ по исходной задаче."""
    return SELF_CHECK_HEADER + _short(task, 500)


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


def _params_hint(tool: Any) -> str:
    """Имена параметров инструмента: обязательные сначала."""
    try:
        schema = tool.schema() or {}
    except Exception:  # noqa: BLE001 — сломанная схема не должна ломать промпт
        return ""
    function = schema.get("function", schema) if isinstance(schema, dict) else {}
    params = function.get("parameters") or {}
    props = params.get("properties") or {}
    if not isinstance(props, dict) or not props:
        return ""
    required = set(params.get("required") or ())
    names = [name for name in props if name in required]
    names += [f"{name}?" for name in props if name not in required][:3]
    return ", ".join(names)


def build_simple_prompt(config: Config, tools: list[Any]) -> str:
    """Короткий системный промпт: кто, что умеет, как вызывать."""
    lines = [PROMPT_HEADER]
    personality = _short(getattr(config.assistant, "personality", ""), 240)
    if personality:
        lines.append(f"О тебе: {personality}")
    if tools:
        lines.append("Инструменты (в скобках — параметры, ? — необязательный):")
        for tool in tools:
            params = _params_hint(tool)
            tail = f" ({params})" if params else ""
            lines.append(
                f"- {tool.name}{tail}: {_short(getattr(tool, 'description', ''), 80)}"
            )
        lines.append('Пример: ВЫЗОВ: read_file {"path": "data/notes.md"}')
        lines.append("Параметры бери из названий в описании. Ошибся — повтори.")
        workspace = str(getattr(config.tools, "workspace", "") or "").strip()
        if workspace:
            lines.append(
                f"Рабочая папка: {workspace}. Пиши файлы по имени внутри неё, "
                'например ВЫЗОВ: write_file {"path": "итог.txt", "content": "…"}. '
                f'Посмотреть файлы: ВЫЗОВ: list_directory {{"path": "{workspace}"}}'
            )
        else:
            lines.append(
                "Пиши файлы по имени, без «/» в начале: например итог.txt."
            )
    else:
        lines.append("Инструментов нет: отвечай текстом.")
    return "\n".join(lines)


#: сквозной счётчик id вызовов: одинаковые text-1 из разных шагов
#: ломали историю провайдера (дубли tool_call_id)
_CALL_IDS = itertools.count(1)


def _new_call_id() -> str:
    """Уникальный id текстового вызова на всё время работы процесса."""
    return f"text-{next(_CALL_IDS)}"


def parse_text_calls(
    text: str, known: set[str], limit: int = 3
) -> list[ToolCall]:
    """Достаёт вызовы инструментов из обычного текста модели.

    Понимает три вида: строку ``ВЫЗОВ: имя {…}``, блок
    ``<tool_call>{"name": …, "arguments": {…}}</tool_call>`` (так отвечает
    шаблон чата llama.cpp) и просто JSON-объект с полями ``name`` и
    ``arguments``. Если модель написала не JSON — пары ``ключ=значение``.
    """
    return parse_and_strip(text, known, limit)[0]


def parse_and_strip(
    text: str,
    known: set[str],
    limit: int = 3,
    workspace: str | Path | None = None,
) -> tuple[list[ToolCall], str]:
    """Как ``parse_text_calls``, но ещё и убирает вызовы из текста ответа."""
    raw = text or ""
    calls: list[ToolCall] = []
    for match in _CALL_RE.finditer(raw):
        name = match.group(1)
        if name not in known:
            continue
        arguments = _parse_arguments(match.group(2).strip())
        if arguments is None:
            continue
        calls.append(
            ToolCall(
                id=_new_call_id(),
                name=name,
                arguments=_fix_paths(arguments, workspace),
            )
        )
        if len(calls) >= limit:
            break
    if len(calls) < limit:
        calls.extend(
            _json_calls(raw, known, limit - len(calls), len(calls), workspace)
        )
    if not calls:
        salvaged = _salvage_call(raw, known, len(calls), workspace)
        if salvaged is not None:
            calls.append(salvaged)
    if not calls:
        return [], raw
    cleaned = _drop_call_blocks(raw, known)
    return calls, re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _call_from_dict(data: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Имя и аргументы из JSON-объекта вида tool-call, если он им является."""
    name = data.get("name") or data.get("tool") or data.get("tool_name")
    if not isinstance(name, str) or not name:
        return None
    args = data.get("arguments", data.get("parameters", data.get("args")))
    if args is None:
        return name, {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return None
    if not isinstance(args, dict):
        return None
    return name, args


def _json_calls(
    text: str,
    known: set[str],
    limit: int,
    offset: int = 0,
    workspace: str | Path | None = None,
) -> list[ToolCall]:
    """Вызовы из JSON-объектов в тексте, включая блоки ``<tool_call>``.

    Обход идёт по тексту с настоящим JSON-декодером: объекты бывают внутри
    обёртки ``{{…}}`` или внутри тегов, и вложенные скобки не ломают разбор.
    """
    found: list[ToolCall] = []
    decoder = json.JSONDecoder()
    position = 0
    body = text or ""
    while position < len(body) and len(found) < limit:
        start = body.find("{", position)
        if start == -1:
            break
        try:
            data, end = decoder.raw_decode(body[start:])
        except ValueError:
            position = start + 1
            continue
        position = start + max(end, 1)
        if not isinstance(data, dict):
            continue
        parsed = _call_from_dict(data)
        if parsed is None or parsed[0] not in known:
            continue
        found.append(
            ToolCall(
                id=_new_call_id(),
                name=parsed[0],
                arguments=_fix_paths(parsed[1], workspace),
            )
        )
    return found


#: поля-пути, где маленькая модель часто ставит лишний «/» в начале
_PATH_KEYS = ("path", "dir", "directory", "folder", "file", "cwd", "target")


def _fix_paths(
    arguments: dict[str, Any], workspace: str | Path | None = None
) -> dict[str, Any]:
    """Чинит пути, которые маленькая модель пишет как попало.

    На Windows «/data/x» — это ``D:\\data\\x``, а не папка проекта; такие пути
    получают лишний корень. Если путь всё равно оказался вне рабочей папки, файл
    кладётся в неё саму — иначе инструмент отказал бы по песочнице.
    """
    root: Path | None = None
    if workspace:
        try:
            root = Path(workspace).expanduser().resolve()
        except OSError:
            root = None
    fixed: dict[str, Any] = {}
    for key, value in arguments.items():
        if key in _PATH_KEYS and isinstance(value, str):
            if os.name == "nt" and value.startswith("/") and not Path(value).exists():
                value = value.lstrip("/")
            path = Path(value)
            if root is not None and path.is_absolute() and _lost_in_project(
                path, root
            ):
                value = path.name
        fixed[key] = value
    return fixed


def _lost_in_project(path: Path, workspace: Path) -> bool:
    """Файл попал в корень проекта вместо рабочей папки.

    Модель склеивает корень проекта с именем файла (``D:\\Nemesis\\итог.txt``).
    Только этот случай и чиним: чужие абсолютные пути не трогаем.
    """
    try:
        resolved = path.resolve()
    except OSError:
        return False
    project = workspace.parent.parent
    if project not in resolved.parents:
        return False
    return workspace not in resolved.parents and resolved != workspace


_TOOL_CALL_TAG_RE = re.compile(
    r"</?tool_call>|<\|tool_call\|>|<\|/tool_call\|>", re.I
)

#: блок вызова целиком — вместе с тегами и даже если закрывающий тег потерян
_TOOL_CALL_BLOCK_RE = re.compile(
    r"<tool_call>.*?(?:</tool_call>|$)", re.S | re.I
)

_SALVAGE_NAME_RE = re.compile(r'"name"\s*:\s*"([A-Za-z_][A-Za-z0-9_]*)"')
_SALVAGE_PAIR_RE = re.compile(
    r'"([A-Za-z_][A-Za-z0-9_]*)"\s*:\s*"((?:[^"\\]|\\.)*)', re.S
)


def looks_like_call_attempt(text: str) -> bool:
    """Похоже, что модель пыталась вызвать инструмент, но формат сломан."""
    body = text or ""
    if "<tool_call" in body.lower():
        return True
    return bool(_CALL_RE.search(body) or '"arguments"' in body)


def _unescape(value: str) -> str:
    return (
        value.replace("\\n", "\n")
        .replace("\\t", "\t")
        .replace("\\r", "")
        .replace('\\"', '"')
    )


def _salvage_call(
    text: str,
    known: set[str],
    offset: int = 0,
    workspace: str | Path | None = None,
) -> ToolCall | None:
    """Достаёт вызов из сломанного JSON: имя и пары ключ-значение.

    Маленькие модели часто закрывают скобки неправильно или экранируют
    аргументы строкой. Жёсткий JSON-разбор такое отвергает, а вызов при этом
    понятен. Лучше выполнить его, чем отдать человеку сырой текст.
    """
    plain = (text or "").replace('\\"', '"').replace("\\\\", "\\")
    name_match = _SALVAGE_NAME_RE.search(plain)
    if name_match is None or name_match.group(1) not in known:
        return None
    arguments: dict[str, Any] = {}
    for key, value in _SALVAGE_PAIR_RE.findall(plain):
        if key in ("name", "arguments"):
            continue
        arguments[key] = _unescape(value)
    return ToolCall(
        id=_new_call_id(),
        name=name_match.group(1),
        arguments=_fix_paths(arguments, workspace),
    )


def clean_arguments(tool: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    """Убирает из аргументов то, что маленькая модель придумала.

    Пустые необязательные поля (``"encoding": ""``) и неизвестные имена
    роняют инструмент, хотя вызов по смыслу верный.
    """
    try:
        schema = tool.schema() or {}
    except Exception:  # noqa: BLE001
        return arguments
    function = schema.get("function", schema) if isinstance(schema, dict) else {}
    params = function.get("parameters") or {}
    props = params.get("properties") or {}
    if not isinstance(props, dict) or not props:
        return arguments
    required = set(params.get("required") or ())
    cleaned: dict[str, Any] = {}
    for key, value in arguments.items():
        if key not in props:
            continue
        if value == "" and key not in required:
            continue
        cleaned[key] = value
    return cleaned or arguments


def strip_call_attempt(text: str) -> str:
    """Убирает из ответа остатки сломанного вызова — человеку их не показывают."""
    cleaned = _TOOL_CALL_BLOCK_RE.sub("", text or "")
    cleaned = _TOOL_CALL_TAG_RE.sub("", cleaned)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _drop_call_blocks(text: str, known: set[str]) -> str:
    """Удаляет из ответа блоки, которые уже стали вызовами инструментов."""
    cleaned = _TOOL_CALL_BLOCK_RE.sub("", text or "")
    cleaned = _CALL_RE.sub("", cleaned)
    cleaned = _TOOL_CALL_TAG_RE.sub("", cleaned)
    decoder = json.JSONDecoder()
    parts: list[str] = []
    position = 0
    body = cleaned
    while position < len(body):
        start = body.find("{", position)
        if start == -1:
            parts.append(body[position:])
            break
        parts.append(body[position:start])
        try:
            data, end = decoder.raw_decode(body[start:])
        except ValueError:
            parts.append(body[start])
            position = start + 1
            continue
        position = start + max(end, 1)
        parsed = _call_from_dict(data) if isinstance(data, dict) else None
        if parsed is not None and parsed[0] in known:
            continue  # этот объект уже выполнен — в ответе он не нужен
        parts.append(body[start:position])
    return "".join(parts)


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
