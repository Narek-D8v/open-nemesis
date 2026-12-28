"""Сценарии («команды») Немуси: триггер → условие → действие.

Как в Astra: пользователь собирает команду из узлов на холсте, а движок
запускает её по фразе, горячей клавише или расписанию. Сценарии хранятся в
JSON (``data/scenarios.json``), переживают перезапуск и не требуют LLM.

Узлы:

* триггеры — ``trigger_phrase``, ``trigger_hotkey``, ``trigger_schedule``,
  ``trigger_manual`` (только кнопка «Запустить»);
* управление потоком — ``condition`` (две ветви: true/false) и ``delay``;
* действия — ``action_open_url``, ``action_notify``, ``action_speak``,
  ``action_type_text``, ``action_run_tool``.

Действия с инструментами идут через переданный хостом исполнитель
(``ScenarioActions``): в приложении он проверяет CommandGuard из
:mod:`nemus.core.security`, разрешения и спрашивает подтверждение у человека.
Сам движок ничего не обходит и опасные действия без исполнителя не делает.
"""

from __future__ import annotations

import copy
import ctypes
import json
import os
import random
import re
import threading
import time
import urllib.request
from uuid import uuid4
import uuid
import webbrowser
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from nemus.config import PROJECT_ROOT
from nemus.core.scheduler import next_daily
from nemus.utils.logger import logger

#: папка для файлов, куда пишет узел «Запись в файл»
SCENARIO_LOG_DIR = "data/scenario_logs"
#: максимальный размер такого файла до ротации
LOG_FILE_MAX_BYTES = 1024 * 1024
#: блокировка одновременной записи и ротации лог-файлов
_log_lock = threading.Lock()

#: сколько узлов может быть в одном сценарии
MAX_NODES = 64
#: сколько шагов выполняет один запуск (защита от зацикливания)
MAX_STEPS = 64
#: сколько сценариев хранит движок
MAX_SCENARIOS = 100
#: максимальная пауза узла delay, секунд
MAX_DELAY_SECONDS = 300.0
#: версия формата файла сценариев
SCHEMA_VERSION = 2
#: сколько уровней вложенности у групп условий
MAX_RULE_DEPTH = 3
#: сколько правил в одной группе условий
MAX_RULES = 20
#: сколько итераций может сделать один цикл
MAX_LOOP_ITERATIONS = 100
#: варианты одновременного запуска одной команды
CONCURRENCY_MODES = ("skip", "queue", "replace")
#: предел вложенности запусков (команда вызывает команду)
MAX_NESTING = 8

TRIGGER_KINDS = frozenset(
    {
        "trigger_phrase",
        "trigger_hotkey",
        "trigger_schedule",
        "trigger_manual",
        "trigger_startup",
        "trigger_process",
        "trigger_file",
    }
)
#: узлы с двумя выходами true / false
BRANCH_KINDS = ("condition", "condition_group", "wait_for", "random_branch")
#: предел длины значения переменной и ответа по сети / из файла
MAX_VALUE_LEN = 4000
CATEGORY_TRIGGER = "trigger"
CATEGORY_FLOW = "flow"
CATEGORY_ACTION = "action"

#: каталог узлов: заголовок, категория, поля и выходы.
#: Поля: ``name``, ``label``, ``type`` (text | number | choice | json),
#: ``default``, ``options`` (для choice).
NODE_SPECS: dict[str, dict[str, Any]] = {
    "trigger_phrase": {
        "title": "Фраза",
        "category": CATEGORY_TRIGGER,
        "outputs": ["out"],
        "fields": [
            {"name": "text", "label": "Фраза", "type": "text", "default": ""},
            {
                "name": "mode",
                "label": "Совпадение",
                "type": "choice",
                "options": ["contains", "exact", "starts_with", "regex"],
                "default": "contains",
            },
            {
                "name": "aliases",
                "label": "Синонимы (через |)",
                "type": "text",
                "default": "",
            },
            {
                "name": "cooldown",
                "label": "Пауза после срабатывания, с",
                "type": "number",
                "default": 2,
                "min": 0,
                "max": 3600,
            },
        ],
    },
    "trigger_hotkey": {
        "title": "Горячая клавиша",
        "category": CATEGORY_TRIGGER,
        "outputs": ["out"],
        "fields": [
            {"name": "keys", "label": "Клавиши", "type": "text", "default": "Alt+Y"},
        ],
    },
    "trigger_schedule": {
        "title": "Расписание",
        "category": CATEGORY_TRIGGER,
        "outputs": ["out"],
        "fields": [
            {
                "name": "schedule",
                "label": "Тип",
                "type": "choice",
                "options": ["daily", "interval"],
                "default": "daily",
            },
            {"name": "at", "label": "Время (ЧЧ:ММ)", "type": "text", "default": "09:00"},
            {
                "name": "every_minutes",
                "label": "Каждые, мин",
                "type": "number",
                "default": 30,
                "min": 1,
                "max": 10080,
            },
            {
                "name": "days",
                "label": "Дни",
                "type": "choice",
                "options": ["every_day", "weekdays", "weekend"],
                "default": "every_day",
            },
        ],
    },
    "trigger_manual": {
        "title": "Вручную",
        "category": CATEGORY_TRIGGER,
        "outputs": ["out"],
        "fields": [],
    },
    "trigger_startup": {
        "title": "При запуске",
        "category": CATEGORY_TRIGGER,
        "outputs": ["out"],
        "fields": [],
    },
    "condition": {
        "title": "Условие",
        "category": CATEGORY_FLOW,
        "outputs": ["true", "false"],
        "fields": [
            {
                "name": "check",
                "label": "Проверка",
                "type": "choice",
                "options": [
                    "process_running",
                    "file_exists",
                    "time_between",
                    "weekday",
                    "window_title",
                    "variable_equals",
                    "file_contains",
                ],
                "default": "process_running",
            },
            {"name": "value", "label": "Значение", "type": "text", "default": ""},
            {"name": "expected", "label": "Ожидаемое", "type": "text", "default": ""},
            {"name": "start", "label": "С (ЧЧ:ММ)", "type": "text", "default": "09:00"},
            {"name": "end", "label": "По (ЧЧ:ММ)", "type": "text", "default": "18:00"},
        ],
    },
    "delay": {
        "title": "Задержка",
        "category": CATEGORY_FLOW,
        "outputs": ["out"],
        "fields": [
            {
                "name": "seconds",
                "label": "Секунд",
                "type": "number",
                "default": 1.0,
                "min": 0.0,
                "max": MAX_DELAY_SECONDS,
                "step": 0.5,
            },
        ],
    },
    "note": {
        "title": "Заметка",
        "category": CATEGORY_FLOW,
        "outputs": ["out"],
        "fields": [
            {"name": "text", "label": "Текст заметки", "type": "text", "default": ""},
        ],
    },
    "condition_group": {
        "title": "Группа условий",
        "category": CATEGORY_FLOW,
        "outputs": ["true", "false"],
        "fields": [
            {
                "name": "op",
                "label": "Режим",
                "type": "choice",
                "options": ["all", "any"],
                "default": "all",
            },
            {"name": "rules", "label": "Правила", "type": "rules", "default": []},
        ],
    },
    "switch": {
        "title": "Выбор варианта",
        "category": CATEGORY_FLOW,
        "outputs": ["default"],
        "fields": [
            {"name": "value", "label": "Значение", "type": "text", "default": ""},
            {
                "name": "cases",
                "label": "Варианты (через |)",
                "type": "text",
                "default": "",
            },
        ],
    },
    "loop": {
        "title": "Цикл",
        "category": CATEGORY_FLOW,
        "outputs": ["body", "done"],
        "fields": [
            {
                "name": "times",
                "label": "Повторов",
                "type": "number",
                "default": 3,
                "min": 1,
                "max": MAX_LOOP_ITERATIONS,
            },
            {
                "name": "interval",
                "label": "Пауза между, с",
                "type": "number",
                "default": 0.0,
                "min": 0.0,
                "max": MAX_DELAY_SECONDS,
                "step": 0.5,
            },
        ],
    },
    "try_catch": {
        "title": "Попытка / Перехват",
        "category": CATEGORY_FLOW,
        "outputs": ["try", "catch"],
        "fields": [],
    },
    "action_open_url": {
        "title": "Открыть URL",
        "category": CATEGORY_ACTION,
        "outputs": ["out"],
        "fields": [
            {
                "name": "url",
                "label": "Адрес",
                "type": "text",
                "default": "https://example.com",
            },
        ],
    },
    "action_notify": {
        "title": "Уведомление",
        "category": CATEGORY_ACTION,
        "outputs": ["out"],
        "fields": [
            {"name": "text", "label": "Текст", "type": "text", "default": "Готово"},
        ],
    },
    "action_speak": {
        "title": "Сказать вслух",
        "category": CATEGORY_ACTION,
        "outputs": ["out"],
        "fields": [
            {"name": "text", "label": "Текст", "type": "text", "default": ""},
        ],
    },
    "action_type_text": {
        "title": "Напечатать текст",
        "category": CATEGORY_ACTION,
        "outputs": ["out"],
        "fields": [
            {"name": "text", "label": "Текст", "type": "text", "default": ""},
        ],
    },
    "action_run_tool": {
        "title": "Инструмент",
        "category": CATEGORY_ACTION,
        "outputs": ["out"],
        "fields": [
            {"name": "tool", "label": "Имя инструмента", "type": "text", "default": ""},
            {"name": "args", "label": "Аргументы (JSON)", "type": "json", "default": "{}"},
        ],
    },
    "action_set_variable": {
        "title": "Задать переменную",
        "category": CATEGORY_ACTION,
        "outputs": ["out"],
        "fields": [
            {"name": "name", "label": "Имя", "type": "text", "default": ""},
            {"name": "value", "label": "Значение", "type": "text", "default": ""},
        ],
    },
    "action_press_key": {
        "title": "Нажать клавиши",
        "category": CATEGORY_ACTION,
        "outputs": ["out"],
        "fields": [
            {"name": "keys", "label": "Клавиши", "type": "text", "default": "ctrl+c"},
        ],
    },
    "action_run_scenario": {
        "title": "Запустить команду",
        "category": CATEGORY_ACTION,
        "outputs": ["out"],
        "fields": [
            {"name": "scenario", "label": "Команда", "type": "text", "default": ""},
        ],
    },
    "action_open_path": {
        "title": "Открыть файл/папку",
        "category": CATEGORY_ACTION,
        "outputs": ["out"],
        "fields": [
            {"name": "path", "label": "Путь", "type": "text", "default": ""},
        ],
    },
    "action_stop": {
        "title": "Остановить команду",
        "category": CATEGORY_ACTION,
        "outputs": ["out"],
        "fields": [],
    },
    "action_append_file": {
        "title": "Запись в файл",
        "category": CATEGORY_ACTION,
        "outputs": ["out"],
        "fields": [
            {"name": "path", "label": "Файл", "type": "text", "default": "events.log"},
            {"name": "text", "label": "Текст", "type": "text", "default": ""},
        ],
    },
    "action_nemoguard_lock": {
        "title": "Заблокировать экран (NemoGuard)",
        "category": CATEGORY_ACTION,
        "outputs": ["out"],
        "fields": [],
    },
    "action_minimize_windows": {
        "title": "Свернуть окна",
        "category": CATEGORY_ACTION,
        "outputs": ["out"],
        "fields": [],
    },
}

def _f(name: str, label: str, type_: str = "text", default: Any = "", **extra: Any) -> dict[str, Any]:
    return {"name": name, "label": label, "type": type_, "default": default, **extra}


def _node(title: str, category: str, *fields: dict[str, Any], outputs: tuple[str, ...] = ("out",)) -> dict[str, Any]:
    return {"title": title, "category": category, "outputs": list(outputs), "fields": list(fields)}


_MEDIA_KEYS = {
    "play_pause": "playpause",
    "next": "nexttrack",
    "previous": "prevtrack",
    "mute": "volumemute",
    "volume_up": "volumeup",
    "volume_down": "volumedown",
}

NODE_SPECS.update(
    {
        "trigger_process": _node(
            "Процесс запустился / закрылся", CATEGORY_TRIGGER,
            _f("process", "Имя процесса"),
            _f("event", "Событие", "choice", "started", options=["started", "stopped"]),
        ),
        "trigger_file": _node(
            "Файл изменился", CATEGORY_TRIGGER,
            _f("path", "Путь к файлу"),
        ),
        "wait_for": _node(
            "Ждать условие", CATEGORY_FLOW,
            _f("check", "Проверка", "choice", "process_running",
               options=["process_running", "file_exists", "window_title"]),
            _f("value", "Значение"),
            _f("timeout", "Ждать не дольше, с", "number", 30.0, min=1.0, max=MAX_DELAY_SECONDS),
            outputs=("true", "false"),
        ),
        "random_branch": _node(
            "Случайная ветка", CATEGORY_FLOW,
            _f("chance", "Шанс ветки true, %", "number", 50, min=0, max=100),
            outputs=("true", "false"),
        ),
        "action_math": _node(
            "Посчитать", CATEGORY_ACTION,
            _f("name", "Результат в переменную", default="result"),
            _f("a", "Число A", default="0"),
            _f("op", "Операция", "choice", "+", options=["+", "-", "*", "/", "%"]),
            _f("b", "Число B", default="1"),
        ),
        "action_random": _node(
            "Случайное значение", CATEGORY_ACTION,
            _f("name", "Результат в переменную", default="random"),
            _f("choices", "Варианты (через |), иначе число"),
            _f("low", "Число от", "number", 1, min=-1000000, max=1000000),
            _f("high", "Число до", "number", 100, min=-1000000, max=1000000),
        ),
        "action_text": _node(
            "Обработать текст", CATEGORY_ACTION,
            _f("name", "Результат в переменную", default="text"),
            _f("source", "Исходный текст", default="{last}"),
            _f("op", "Операция", "choice", "trim",
               options=["trim", "upper", "lower", "length", "replace", "regex"]),
            _f("find", "Найти / шаблон"),
            _f("replace", "Заменить на"),
        ),
        "action_read_file": _node(
            "Прочитать файл", CATEGORY_ACTION,
            _f("path", "Файл (из папки сценариев)", default="events.log"),
            _f("name", "В переменную", default="content"),
        ),
        "action_http_get": _node(
            "Запрос по сети (GET)", CATEGORY_ACTION,
            _f("url", "Адрес", default="https://"),
            _f("name", "Ответ в переменную", default="response"),
        ),
        "action_clipboard_set": _node(
            "Скопировать в буфер", CATEGORY_ACTION, _f("text", "Текст")
        ),
        "action_clipboard_get": _node(
            "Взять из буфера", CATEGORY_ACTION, _f("name", "В переменную", default="clipboard")
        ),
        "action_media": _node(
            "Звук и музыка", CATEGORY_ACTION,
            _f("command", "Команда", "choice", "play_pause", options=list(_MEDIA_KEYS)),
            _f("times", "Сколько раз", "number", 1, min=1, max=50),
        ),
        "action_screenshot": _node("Снимок экрана", CATEGORY_ACTION),
    }
)
NODE_SPECS["action_set_variable"]["fields"].append(
    _f("scope", "Хранить", "choice", "run", options=["run", "forever"])
)
for _spec in (NODE_SPECS["condition"],):
    _spec["fields"][0]["options"] += ["variable_contains", "number_greater", "number_less"]

#: порядок категорий в меню редактора
CATEGORIES: tuple[tuple[str, str], ...] = (
    (CATEGORY_TRIGGER, "Триггеры"),
    (CATEGORY_FLOW, "Поток"),
    (CATEGORY_ACTION, "Действия"),
)


# ---------------------------------------------------------------------------
#  Утилиты
# ---------------------------------------------------------------------------

def _clamp_text(value: Any, limit: int = 2000) -> str:
    return str(value if value is not None else "")[:limit]


def _parse_hhmm(value: str) -> tuple[int, int] | None:
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(value or ""))
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour, minute
    return None


def normalize_text(text: str) -> str:
    """Нормализует текст для сравнения фраз: нижний регистр, без лишних пробелов."""
    return " ".join(str(text or "").casefold().split())


def normalize_hotkey(keys: str) -> str:
    """Нормализует сочетание клавиш: ``Alt + Y`` → ``alt+y``."""
    parts = [part.strip().lower() for part in str(keys or "").split("+")]
    return "+".join(part for part in parts if part)


#: какие проверки доступны в правилах условий
RULE_CHECKS = (
    "process_running",
    "file_exists",
    "file_contains",
    "time_between",
    "weekday",
    "window_title",
    "variable_equals",
    "variable_contains",
    "number_greater",
    "number_less",
)


def _to_number(value: Any) -> float:
    return float(str(value).strip().replace(",", "."))


def normalize_rules(raw: Any, depth: int = 0) -> list[dict[str, Any]]:
    """Чистит дерево правил: правило или группа ALL/ANY с флагом NOT."""
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    for item in raw[:MAX_RULES]:
        if not isinstance(item, dict):
            continue
        if item.get("kind") == "group" or item.get("op") in ("all", "any") or "rules" in item:
            if depth >= MAX_RULE_DEPTH:
                continue
            result.append(
                {
                    "kind": "group",
                    "op": "any" if item.get("op") == "any" else "all",
                    "negate": bool(item.get("negate", False)),
                    "rules": normalize_rules(item.get("rules"), depth + 1),
                }
            )
            continue
        check = str(item.get("check") or "")
        if check not in RULE_CHECKS:
            continue
        result.append(
            {
                "kind": "rule",
                "negate": bool(item.get("negate", False)),
                "check": check,
                "value": _clamp_text(item.get("value"), 400),
                "expected": _clamp_text(item.get("expected"), 400),
                "start": _clamp_text(item.get("start"), 16),
                "end": _clamp_text(item.get("end"), 16),
            }
        )
    return result


def node_outputs(node: dict[str, Any]) -> list[str]:
    """Выходные порты узла с учётом вариантов Switch."""
    if not isinstance(node, dict):
        return ["out"]
    kind = str(node.get("kind") or "")
    if kind == "switch":
        cases = switch_cases(node.get("params") or {})
        return [f"case_{index}" for index in range(len(cases))] + ["default"]
    outputs = NODE_SPECS.get(kind, {}).get("outputs") or ["out"]
    return list(outputs)


def switch_cases(params: dict[str, Any]) -> list[str]:
    """Варианты Switch из строки «a | b | c»."""
    raw = str((params or {}).get("cases") or "")
    return [part.strip() for part in raw.split("|") if part.strip()][:8]


def normalize_params(kind: str, raw: dict[str, Any] | None) -> dict[str, Any]:
    """Оставляет только поля из каталога узла и приводит их к нужному типу."""
    spec = NODE_SPECS[kind]
    source = raw if isinstance(raw, dict) else {}
    params: dict[str, Any] = {}
    for field_spec in spec["fields"]:
        name = field_spec["name"]
        default = field_spec.get("default")
        value = source.get(name, default)
        kind_type = field_spec["type"]
        try:
            if kind_type == "number":
                if isinstance(default, int) and not isinstance(default, bool):
                    params[name] = int(float(value))
                else:
                    params[name] = float(value)
            elif kind_type == "choice":
                text = str(value)
                options = field_spec.get("options") or []
                params[name] = text if text in options else default
            elif kind_type == "json":
                if not isinstance(value, str):
                    value = json.dumps(value, ensure_ascii=False)
                params[name] = _clamp_text(value, 4000)
            elif kind_type == "rules":
                params[name] = normalize_rules(value)
            else:
                params[name] = _clamp_text(value)
        except (TypeError, ValueError):
            params[name] = default
    return params


def new_node(kind: str, x: float = 0.0, y: float = 0.0) -> dict[str, Any]:
    """Создаёт узел каталога с параметрами по умолчанию."""
    if kind not in NODE_SPECS:
        raise ValueError(f"Неизвестный тип узла: {kind}")
    return {
        "id": uuid.uuid4().hex[:8],
        "kind": kind,
        "params": normalize_params(kind, {}),
        "x": float(x),
        "y": float(y),
    }


def normalize_scenario(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """Проверяет и чистит сценарий; незнакомые узлы и связи отбрасывает."""
    if not isinstance(raw, dict):
        return None
    name = _clamp_text(raw.get("name") or "Команда", 80).strip() or "Команда"
    scenario: dict[str, Any] = {
        "id": _clamp_text(raw.get("id") or uuid.uuid4().hex[:10], 32),
        "name": name,
        "group": _clamp_text(raw.get("group") or "", 40).strip(),
        "enabled": bool(raw.get("enabled", True)),
        "concurrency": (
            str(raw.get("concurrency") or "skip")
            if str(raw.get("concurrency") or "skip") in CONCURRENCY_MODES
            else "skip"
        ),
        "max_steps": max(1, min(int(raw.get("max_steps") or MAX_STEPS), 256)),
        "timeout_sec": max(
            0.0,
            min(float(raw.get("timeout_sec") if raw.get("timeout_sec") is not None else 120), 3600.0),
        ),
        "created_at": float(raw.get("created_at") or time.time()),
        "nodes": [],
        "edges": [],
        "last_runs": {},
    }
    node_ids: set[str] = set()
    raw_nodes = raw.get("nodes")
    if isinstance(raw_nodes, list):
        for entry in raw_nodes:
            if len(scenario["nodes"]) >= MAX_NODES:
                break
            if not isinstance(entry, dict):
                continue
            kind = str(entry.get("kind") or "")
            if kind not in NODE_SPECS:
                continue
            node_id = _clamp_text(entry.get("id") or uuid.uuid4().hex[:8], 32)
            if node_id in node_ids:
                continue
            node_ids.add(node_id)
            try:
                x = float(entry.get("x", 0.0))
                y = float(entry.get("y", 0.0))
            except (TypeError, ValueError):
                x, y = 0.0, 0.0
            scenario["nodes"].append(
                {
                    "id": node_id,
                    "kind": kind,
                    "params": normalize_params(kind, entry.get("params")),
                    "x": x,
                    "y": y,
                }
            )
    kinds = {node["id"]: node["kind"] for node in scenario["nodes"]}
    nodes_by_id = {node["id"]: node for node in scenario["nodes"]}
    raw_edges = raw.get("edges")
    if isinstance(raw_edges, list):
        seen: set[tuple[str, str, str]] = set()
        for entry in raw_edges:
            if not isinstance(entry, dict):
                continue
            src, dst = str(entry.get("from") or ""), str(entry.get("to") or "")
            if src not in kinds or dst not in kinds or src == dst:
                continue
            port = str(entry.get("port") or "").strip().lower()
            src_kind = kinds[src]
            if src_kind == "switch":
                if not re.fullmatch(r"case_\d+|default", port):
                    continue
            elif src_kind in BRANCH_KINDS:
                if port not in ("true", "false"):
                    continue
            elif src_kind == "loop":
                if port not in ("body", "done"):
                    continue
            elif src_kind == "try_catch":
                if port not in ("try", "catch"):
                    continue
            else:
                if port not in ("", "out", "next"):
                    continue
                port = ""
            key = (src, dst, port)
            if key in seen:
                continue
            seen.add(key)
            edge: dict[str, str] = {"from": src, "to": dst}
            if port:
                edge["port"] = port
            scenario["edges"].append(edge)
    raw_last = raw.get("last_runs")
    if isinstance(raw_last, dict):
        for key, value in raw_last.items():
            if key in kinds and isinstance(value, (int, float)):
                scenario["last_runs"][str(key)] = float(value)
    return scenario


def new_scenario(name: str = "Новая команда", group: str = "") -> dict[str, Any]:
    """Шаблон новой команды: кнопка «Вручную» → уведомление."""
    trigger = new_node("trigger_manual", 40, 80)
    action = new_node("action_notify", 340, 80)
    return normalize_scenario(
        {
            "id": uuid.uuid4().hex[:10],
            "name": name,
            "group": group,
            "nodes": [trigger, action],
            "edges": [{"from": trigger["id"], "to": action["id"]}],
        }
    )  # type: ignore[return-value]


def node_summary(kind: str, params: dict[str, Any]) -> str:
    """Короткая подпись узла на карточке (что он делает)."""
    p = params or {}
    if kind == "trigger_process":
        word = "закрылся" if p.get("event") == "stopped" else "запустился"
        return f"{p.get('process') or '—'} {word}"
    if kind == "trigger_file":
        return str(p.get("path") or "—")
    if kind == "wait_for":
        return f"ждать: {p.get('value') or '—'} ({p.get('timeout'):g} с)"
    if kind == "random_branch":
        return f"шанс {p.get('chance')}%"
    if kind == "action_math":
        return f"{p.get('name')} = {p.get('a')} {p.get('op')} {p.get('b')}"
    if kind == "action_random":
        source = p.get("choices") or f"{p.get('low')}…{p.get('high')}"
        return f"{p.get('name')} = {source}"
    if kind == "action_text":
        return f"{p.get('name')} = {p.get('op')}({p.get('source')})"
    if kind == "action_read_file":
        return f"{p.get('name')} ← {p.get('path') or '—'}"
    if kind == "action_http_get":
        return str(p.get("url") or "—")
    if kind == "action_clipboard_set":
        return str(p.get("text") or "—")
    if kind == "action_clipboard_get":
        return f"буфер → {p.get('name')}"
    if kind == "action_media":
        return f"{p.get('command')} × {p.get('times')}"
    if kind == "action_screenshot":
        return "сделать снимок экрана"
    if kind == "trigger_phrase":
        return f"«{p.get('text') or '—'}»"
    if kind == "trigger_hotkey":
        return str(p.get("keys") or "—")
    if kind == "trigger_schedule":
        if p.get("schedule") == "interval":
            return f"каждые {p.get('every_minutes')} мин"
        return f"ежедневно в {p.get('at') or '—'}"
    if kind == "trigger_manual":
        return "запуск кнопкой"
    if kind == "trigger_startup":
        return "при запуске Немуси"
    if kind == "condition":
        check = p.get("check")
        if check == "process_running":
            return f"процесс: {p.get('value') or '—'}"
        if check == "file_exists":
            return f"файл: {p.get('value') or '—'}"
        if check == "file_contains":
            return f"файл {p.get('value') or '—'} содержит {p.get('expected') or '—'}"
        if check == "time_between":
            return f"время {p.get('start') or '—'}–{p.get('end') or '—'}"
        if check == "weekday":
            return f"день недели: {p.get('value') or '—'}"
        if check == "window_title":
            return f"окно: {p.get('value') or '—'}"
        signs = {
            "variable_equals": "=",
            "variable_contains": "содержит",
            "number_greater": ">",
            "number_less": "<",
        }
        if check in signs:
            return f"{p.get('value') or '—'} {signs[check]} {p.get('expected') or '—'}"
        return str(check or "—")
    if kind == "condition_group":
        op = "И" if p.get("op") != "any" else "ИЛИ"
        return f"правил: {len(p.get('rules') or [])} ({op})"
    if kind == "switch":
        return f"выбор: {p.get('value') or '—'}"
    if kind == "loop":
        return f"повторить {p.get('times')} раз"
    if kind == "try_catch":
        return "попытка / перехват"
    if kind == "action_stop":
        return "остановить команду"
    if kind == "action_append_file":
        return f"записать в {p.get('path') or '—'}"
    if kind == "action_nemoguard_lock":
        return "заблокировать экран (NemoGuard)"
    if kind == "action_minimize_windows":
        return "свернуть окна"
    if kind == "delay":
        return f"подождать {p.get('seconds')} с"
    if kind == "note":
        return str(p.get("text") or "—")
    if kind == "action_open_url":
        return str(p.get("url") or "—")
    if kind in ("action_notify", "action_speak", "action_type_text"):
        return str(p.get("text") or "—")
    if kind == "action_run_tool":
        return f"{p.get('tool') or '—'} {p.get('args') or ''}".strip()
    if kind == "action_set_variable":
        return f"{p.get('name') or '—'} = {p.get('value') or '—'}"
    if kind == "action_press_key":
        return str(p.get("keys") or "—")
    if kind == "action_run_scenario":
        return f"запустить «{p.get('scenario') or '—'}»"
    if kind == "action_open_path":
        return str(p.get("path") or "—")
    return ""


def validate_scenario(
    scenario: dict[str, Any] | None, known_scenarios: set[str] | None = None
) -> list[dict[str, Any]]:
    """Проверяет команду и возвращает список замечаний.

    Каждое замечание — словарь ``code`` (ключ i18n), ``level``
    (``error`` | ``warning``), ``node_id``, ``kind``, ``field`` и ``params``.
    """
    issues: list[dict[str, Any]] = []
    if not isinstance(scenario, dict):
        return [{"code": "commands.err.invalid", "level": "error"}]
    nodes = [node for node in (scenario.get("nodes") or []) if isinstance(node, dict)]

    def add(code: str, node: dict[str, Any] | None = None, field: str = "",
            level: str = "error", **params: Any) -> None:
        entry: dict[str, Any] = {"code": code, "level": level, "params": params}
        if node is not None:
            entry["node_id"] = node.get("id")
            entry["kind"] = node.get("kind")
        if field:
            entry["field"] = field
        issues.append(entry)

    if not any(node.get("kind") in TRIGGER_KINDS for node in nodes):
        add("commands.err.no_trigger")

    def check_rule(rule: dict[str, Any], node: dict[str, Any], depth: int = 0) -> None:
        if not isinstance(rule, dict):
            return
        if rule.get("kind") == "group" or "rules" in rule:
            if depth >= MAX_RULE_DEPTH:
                add("commands.err.rules_depth", node, "rules")
                return
            for child in rule.get("rules") or []:
                check_rule(child, node, depth + 1)
            return
        check = rule.get("check")
        if check in ("variable_contains", "number_greater", "number_less"):
            for field in ("value", "expected"):
                if not str(rule.get(field) or "").strip():
                    add("commands.err.empty_field", node, field)
            return
        val = str(rule.get("value") or "").strip()
        exp = str(rule.get("expected") or "").strip()
        if check in ("process_running", "file_exists", "window_title", "variable_equals"):
            if not val:
                add("commands.err.empty_field", node, "value")
        elif check == "file_contains":
            if not val:
                add("commands.err.empty_field", node, "value")
            if not exp:
                add("commands.err.empty_field", node, "expected")
        elif check == "time_between":
            for field in ("start", "end"):
                if _parse_hhmm(rule.get(field, "")) is None:
                    add("commands.err.bad_time", node, field, value=rule.get(field, ""))
        elif check == "weekday":
            if not _valid_weekday_list(val):
                add("commands.err.bad_weekday", node, "value", value=val)

    for node in nodes:
        kind = str(node.get("kind") or "")
        params = node.get("params") or {}
        value = str(params.get("value") or "").strip()
        expected = str(params.get("expected") or "").strip()
        required = {
            "trigger_process": ("process",),
            "trigger_file": ("path",),
            "wait_for": ("value",),
            "action_math": ("name", "a", "b"),
            "action_random": ("name",),
            "action_text": ("name",),
            "action_read_file": ("path", "name"),
            "action_http_get": ("url", "name"),
            "action_clipboard_set": ("text",),
            "action_clipboard_get": ("name",),
        }
        for field in required.get(kind, ()):
            if not str(params.get(field) or "").strip():
                add("commands.err.empty_field", node, field)
        if kind == "trigger_phrase":
            if not str(params.get("text") or "").strip():
                add("commands.err.empty_field", node, "text")
            elif params.get("mode") == "regex":
                try:
                    re.compile(str(params.get("text") or ""))
                except re.error as exc:
                    add("commands.err.bad_regex", node, "text", value=exc)
        elif kind == "trigger_hotkey":
            if not str(params.get("keys") or "").strip():
                add("commands.err.empty_field", node, "keys")
        elif kind == "trigger_schedule":
            if params.get("schedule") == "interval":
                try:
                    minutes = int(params.get("every_minutes") or 0)
                except (TypeError, ValueError):
                    minutes = 0
                if minutes <= 0:
                    add("commands.err.bad_interval", node, "every_minutes")
            elif _parse_hhmm(params.get("at", "")) is None:
                add("commands.err.bad_time", node, "at", value=params.get("at", ""))
        elif kind == "condition":
            check_rule(params, node)
        elif kind == "condition_group":
            rules = params.get("rules") or []
            if not rules:
                add("commands.err.no_rules", node, "rules")
            for rule in rules:
                check_rule(rule, node)
        elif kind == "switch":
            if not str(params.get("value") or "").strip():
                add("commands.err.empty_field", node, "value")
            if not switch_cases(params):
                add("commands.err.empty_field", node, "cases")
        elif kind == "loop":
            try:
                times = int(params.get("times") or 0)
            except (TypeError, ValueError):
                times = 0
            if times < 1 or times > MAX_LOOP_ITERATIONS:
                add("commands.err.bad_times", node, "times")
        elif kind == "action_open_url":
            if not str(params.get("url") or "").strip():
                add("commands.err.empty_field", node, "url")
        elif kind == "action_open_path":
            if not str(params.get("path") or "").strip():
                add("commands.err.empty_field", node, "path")
        elif kind == "action_append_file":
            if not str(params.get("path") or "").strip():
                add("commands.err.empty_field", node, "path")
            if not str(params.get("text") or "").strip():
                add("commands.err.empty_field", node, "text")
        elif kind == "action_press_key":
            if not str(params.get("keys") or "").strip():
                add("commands.err.empty_field", node, "keys")
        elif kind == "action_run_tool":
            if not str(params.get("tool") or "").strip():
                add("commands.err.empty_field", node, "tool")
            raw_args = params.get("args") or "{}"
            try:
                parsed = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                if not isinstance(parsed, dict):
                    add("commands.err.bad_json", node, "args")
            except json.JSONDecodeError as exc:
                add("commands.err.bad_json", node, "args", value=exc)
        elif kind == "action_run_scenario":
            target = str(params.get("scenario") or "").strip()
            if not target:
                add("commands.err.empty_field", node, "scenario")
            elif known_scenarios is not None and target not in known_scenarios:
                add("commands.err.unknown_scenario", node, "scenario", value=target)
        elif kind == "action_set_variable":
            if not str(params.get("name") or "").strip():
                add("commands.err.empty_field", node, "name")

    # граф: циклы и недостижимые узлы
    ids = {str(node.get("id")) for node in nodes}
    adjacency: dict[str, list[str]] = {node_id: [] for node_id in ids}
    for edge in scenario.get("edges") or []:
        src, dst = str(edge.get("from") or ""), str(edge.get("to") or "")
        if src in ids and dst in ids:
            adjacency[src].append(dst)
    colors: dict[str, int] = {node_id: 0 for node_id in ids}

    def has_cycle(node_id: str) -> bool:
        colors[node_id] = 1
        for nxt in adjacency.get(node_id, []):
            if colors.get(nxt) == 1:
                return True
            if colors.get(nxt) == 0 and has_cycle(nxt):
                return True
        colors[node_id] = 2
        return False

    if any(colors[node_id] == 0 and has_cycle(node_id) for node_id in ids):
        add("commands.err.cycle", level="warning")

    nodes_by_id = {str(node.get("id")): node for node in nodes}
    for edge in scenario.get("edges") or []:
        src = str(edge.get("from") or "")
        src_node = nodes_by_id.get(src)
        if src_node is None or src_node.get("kind") != "switch":
            continue
        port = str(edge.get("port") or "")
        if port not in node_outputs(src_node):
            add("commands.err.stale_edge", src_node, "cases", port=port)

    trigger_ids = [str(node.get("id")) for node in nodes if node.get("kind") in TRIGGER_KINDS]
    reachable: set[str] = set(trigger_ids)
    queue: deque[str] = deque(trigger_ids)
    while queue:
        current = queue.popleft()
        for nxt in adjacency.get(current, []):
            if nxt not in reachable:
                reachable.add(nxt)
                queue.append(nxt)
    for node in nodes:
        node_id = str(node.get("id"))
        if node.get("kind") not in TRIGGER_KINDS and node_id not in reachable:
            add("commands.err.unreachable", node, level="warning")
    return issues


def _valid_weekday_list(value: str) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    for token in re.split(r"[,\s]+", text):
        if not token:
            continue
        if "-" in token:
            first, _, last = token.partition("-")
            try:
                start, end = int(first), int(last)
            except ValueError:
                return False
            if not (1 <= start <= end <= 7):
                return False
        else:
            try:
                if not (1 <= int(token) <= 7):
                    return False
            except ValueError:
                return False
    return True


def node_category_color_key(kind: str) -> str:
    """Ключ категории узла: trigger / flow / action."""
    return str(NODE_SPECS.get(kind, {}).get("category") or CATEGORY_ACTION)


# ---------------------------------------------------------------------------
#  Действия и запуск
# ---------------------------------------------------------------------------

@dataclass
class ScenarioActions:
    """Внешние обработчики действий сценария.

    Всё, что не передано, работает через безопасное умолчание (лог,
    ``webbrowser.open``). ``run_tool`` без обработчика завершается ошибкой:
    движок не вызывает инструменты агента напрямую.
    """

    notify: Callable[[str], None] | None = None
    speak: Callable[[str], None] | None = None
    open_url: Callable[[str], None] | None = None
    type_text: Callable[[str], None] | None = None
    run_tool: Callable[[str, dict[str, Any]], str] | None = None
    press_key: Callable[[str], None] | None = None
    open_path: Callable[[str], None] | None = None
    nemoguard_lock: Callable[[], str] | None = None
    minimize_windows: Callable[[], None] | None = None


@dataclass
class RunResult:
    """Итог одного запуска сценария."""

    scenario_id: str
    scenario_name: str
    ok: bool = True
    steps: list[str] = field(default_factory=list)
    error: str = ""
    started_at: float = field(default_factory=time.time)
    duration: float = 0.0
    run_id: str = field(default_factory=lambda: uuid4().hex[:8])

    def text(self) -> str:
        """Строка для журнала и интерфейса."""
        head = f"«{self.scenario_name}»: {'выполнено' if self.ok else 'ошибка'}"
        lines = [head]
        lines.extend(f"• {step}" for step in self.steps)
        if self.error:
            lines.append(f"! {self.error}")
        return "\n".join(lines)

    def receipt(self) -> str:
        """Короткая квитанция для чата/Telegram/голоса."""
        ms = max(0, int(round(self.duration * 1000)))
        if self.ok:
            return (
                f"✓ Сценарий «{self.scenario_name}» выполнен "
                f"({ms} мс, id {self.run_id})"
            )
        detail = self.error or "ошибка"
        return (
            f"✗ Сценарий «{self.scenario_name}»: {detail} "
            f"({ms} мс, id {self.run_id})"
        )


def _in_time_range(start: str, end: str, now: datetime | None = None) -> bool:
    start_hm = _parse_hhmm(start)
    end_hm = _parse_hhmm(end)
    if start_hm is None or end_hm is None:
        return False
    current = now or datetime.now()
    minutes = current.hour * 60 + current.minute
    first = start_hm[0] * 60 + start_hm[1]
    last = end_hm[0] * 60 + end_hm[1]
    if first <= last:
        return first <= minutes <= last
    # через полночь: 22:00–06:00
    return minutes >= first or minutes <= last


def _weekday_matches(value: str) -> bool:
    """Строка с номерами дней 1..7 (1 = понедельник), можно через запятую и «1-5»."""
    text = str(value or "").strip()
    if not text:
        return False
    today = datetime.now().isoweekday()
    for token in re.split(r"[,\s]+", text):
        token = token.strip()
        if not token:
            continue
        if "-" in token:
            first, _, last = token.partition("-")
            try:
                start, end = int(first), int(last)
            except ValueError:
                continue
            if 1 <= start <= end <= 7 and start <= today <= end:
                return True
        else:
            try:
                if int(token) == today:
                    return True
            except ValueError:
                continue
    return False


def _active_window_title() -> str:
    """Заголовок активного окна (Windows); на других системах — пусто."""
    try:
        import ctypes  # noqa: PLC0415

        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(hwnd)
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        return buffer.value
    except Exception:  # noqa: BLE001
        return ""


def _process_running(pattern: str) -> bool:
    wanted = pattern.strip().casefold()
    if not wanted:
        return False
    candidates = {wanted}
    if wanted.endswith(".exe"):
        candidates.add(wanted[:-4])
    else:
        candidates.add(wanted + ".exe")
    try:
        import psutil  # noqa: PLC0415

        for proc in psutil.process_iter(["name"]):
            name = str(proc.info.get("name") or "").casefold()
            if name in candidates:
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


def _default_notify(text: str) -> None:
    logger.info(f"Сценарий: уведомление: {text}")


def _default_speak(text: str) -> None:
    logger.info(f"Сценарий: сказать вслух: {text}")


def _default_open_url(url: str) -> None:
    webbrowser.open(url)


def _default_type_text(text: str) -> None:
    try:
        import pyautogui  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"pyautogui недоступен: {exc}") from exc
    pyautogui.write(text, interval=0.01)


def _default_press_key(keys: str) -> None:
    try:
        import pyautogui  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"pyautogui недоступен: {exc}") from exc
    parts = [part.strip().lower() for part in str(keys or "").split("+") if part.strip()]
    if not parts:
        raise ValueError("пустое сочетание клавиш")
    if len(parts) == 1:
        pyautogui.press(parts[0])
    else:
        pyautogui.hotkey(*parts)


def _default_nemoguard_lock() -> str:
    try:
        from nemoguard import client as guard_client  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"NemoGuard недоступен: {exc}") from exc
    # сценарий — явная команда с собственным cooldown триггера; общий
    # анти-дребезг ручных нажатий (5 с) не должен глотать «прятки» после
    # ручного теста
    ok, message = guard_client.request_lock(
        source="scenario", reason="команда-сценарий", min_interval=0.0
    )
    if not ok:
        raise RuntimeError(str(message or "NemoGuard не заблокировал экран"))
    return str(message or "экран заблокирован")


def _default_minimize_windows() -> None:
    """Сворачивает видимые окна с заголовком (Windows); без закрытия вкладок."""
    if not hasattr(ctypes, "windll"):
        raise RuntimeError("свернуть окна можно только в Windows")
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    SW_MINIMIZE = 6

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _callback(hwnd: int, _lparam: int) -> bool:
        if user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd) > 0:
            user32.ShowWindow(hwnd, SW_MINIMIZE)
        return True

    user32.EnumWindows(_callback, 0)


def _default_open_path(path: str) -> None:
    expanded = os.path.expandvars(os.path.expanduser(path))
    if not os.path.exists(expanded):
        raise FileNotFoundError(f"путь не найден: {expanded}")
    if hasattr(os, "startfile"):
        os.startfile(expanded)  # type: ignore[attr-defined]
        return
    webbrowser.open(Path(expanded).as_uri())


def _system_values() -> dict[str, str]:
    """Системные переменные для шаблонов: читаются каждый раз заново."""
    now = datetime.now()
    return {
        "now": now.strftime("%Y-%m-%d %H:%M:%S"),
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%H:%M"),
        "weekday": str(now.isoweekday()),
        "active_window": _active_window_title(),
    }


def _sandbox_path(path: str) -> Path:
    """Путь внутри scenario_logs; выход за пределы папки запрещён."""

    def norm(path_obj: Path) -> str:
        # Windows иногда возвращает префикс длинных путей \\?\ — убираем его
        text = os.path.normcase(str(path_obj))
        if text.startswith("\\\\?\\"):
            text = text[4:]
        return text

    raw_base = PROJECT_ROOT / SCENARIO_LOG_DIR
    raw_base.mkdir(parents=True, exist_ok=True)
    base_norm = norm(raw_base.resolve())
    raw = str(path or "").strip()
    if not raw:
        raise ValueError("пустой путь файла")
    candidate = Path(os.path.expandvars(os.path.expanduser(raw)))
    resolved = (candidate if candidate.is_absolute() else raw_base / candidate).resolve()
    target_norm = norm(resolved)
    try:
        inside = os.path.commonpath([base_norm, target_norm]) == base_norm
    except ValueError:
        inside = False
    if not inside:
        raise PermissionError(
            f"доступ запрещён: файл должен лежать в {SCENARIO_LOG_DIR}"
        )
    target = resolved
    if target.is_dir():
        raise IsADirectoryError(f"это папка, а не файл: {target.name}")
    return target


def append_log_line(path: str, text: str) -> Path:
    """Дописывает строку в файл внутри песочницы scenario_logs.

    Выход за пределы папки запрещён. Если файл больше лимита, старый
    переименовывается в ``*.1`` и запись идёт в новый.
    """
    target = _sandbox_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = str(text or "") + "\n"
    data = line.encode("utf-8")
    with _log_lock:
        for attempt in range(6):
            try:
                if (
                    target.exists()
                    and target.stat().st_size + len(data) > LOG_FILE_MAX_BYTES
                ):
                    rotated = target.with_name(target.name + ".1")
                    os.replace(target, rotated)
                with target.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                return target
            except PermissionError:
                # Windows: файл могут кратко держать антивирус или индексатор
                if attempt >= 5:
                    raise
                time.sleep(0.02 * (attempt + 1))
    return target


def _render_template(text: str, variables: dict[str, str], last: str) -> str:
    """Подставляет ``{имя}`` из переменных, ``{last}`` и системные значения."""
    raw = str(text or "")
    if "{" not in raw:
        return raw
    pattern = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
    names = {match.group(1) for match in pattern.finditer(raw)}
    system: dict[str, str] | None = None

    def replace(match: re.Match[str]) -> str:
        nonlocal system
        name = match.group(1)
        if name == "last":
            return last
        if name in variables:
            return variables[name]
        if system is None:
            system = _system_values()
        if name in system:
            return system[name]
        return match.group(0)

    if not names:
        return raw
    return pattern.sub(replace, raw)


def _render_json(value: Any, variables: dict[str, str], last: str) -> Any:
    """Рендер подстановок внутри значений JSON (кавычки не ломают JSON)."""
    if isinstance(value, str):
        return _render_template(value, variables, last)
    if isinstance(value, list):
        return [_render_json(item, variables, last) for item in value]
    if isinstance(value, dict):
        return {
            str(key): _render_json(item, variables, last)
            for key, item in value.items()
        }
    return value


def _eval_rule_tree(
    node: dict[str, Any], variables: dict[str, str], last: str = ""
) -> bool:
    """Вычисляет правило/группу ALL/ANY/NOT с коротким замыканием."""
    if not isinstance(node, dict):
        return False
    negate = bool(node.get("negate", False))
    if node.get("kind") == "group" or "rules" in node:
        rules = node.get("rules") or []
        if not rules:
            result = False
        elif node.get("op") == "any":
            result = False
            for rule in rules:
                if _eval_rule_tree(rule, variables, last):
                    result = True
                    break
        else:
            result = True
            for rule in rules:
                if not _eval_rule_tree(rule, variables, last):
                    result = False
                    break
        return (not result) if negate else result
    check = str(node.get("check") or "")
    value = _render_template(str(node.get("value") or ""), variables, last)
    expected = _render_template(str(node.get("expected") or ""), variables, last)
    start = _render_template(str(node.get("start") or ""), variables, last)
    end = _render_template(str(node.get("end") or ""), variables, last)
    if check == "process_running":
        result = _process_running(value.strip())
    elif check == "file_exists":
        path = value.strip()
        result = bool(path) and os.path.exists(
            os.path.expandvars(os.path.expanduser(path))
        )
    elif check == "file_contains":
        path = value.strip()
        if path and expected:
            full = Path(os.path.expandvars(os.path.expanduser(path)))
            try:
                result = expected.casefold() in full.read_text(
                    encoding="utf-8", errors="ignore"
                ).casefold()
            except OSError:
                result = False
        else:
            result = False
    elif check == "time_between":
        result = _in_time_range(start, end)
    elif check == "weekday":
        result = _weekday_matches(value)
    elif check == "window_title":
        result = bool(value.strip()) and value.strip().casefold() in _active_window_title().casefold()
    elif check == "variable_equals":
        name = value.strip()
        result = bool(name) and variables.get(name, "") == expected
    elif check == "variable_contains":
        result = bool(expected) and expected.casefold() in variables.get(value.strip(), "").casefold()
    elif check in ("number_greater", "number_less"):
        try:
            left, right = _to_number(variables.get(value.strip(), "")), _to_number(expected)
            result = left > right if check == "number_greater" else left < right
        except ValueError:
            result = False
    else:
        result = False
    return (not result) if negate else result


def _value_math(p: dict[str, Any]) -> str:
    a, b = _to_number(p.get("a")), _to_number(p.get("b"))
    op = p.get("op")
    if op == "+":
        result = a + b
    elif op == "-":
        result = a - b
    elif op == "*":
        result = a * b
    elif op == "/":
        result = a / b
    else:
        result = a % b
    return str(int(result)) if result.is_integer() else f"{result:.10g}"


def _value_random(p: dict[str, Any]) -> str:
    choices = [c.strip() for c in str(p.get("choices") or "").split("|") if c.strip()]
    if choices:
        return random.choice(choices)
    low, high = sorted((int(p.get("low") or 0), int(p.get("high") or 0)))
    return str(random.randint(low, high))


def _value_text(p: dict[str, Any]) -> str:
    source, find = str(p.get("source") or ""), str(p.get("find") or "")
    op = p.get("op")
    if op == "upper":
        return source.upper()
    if op == "lower":
        return source.lower()
    if op == "length":
        return str(len(source))
    if op == "replace":
        return source.replace(find, str(p.get("replace") or "")) if find else source
    if op == "regex":
        match = re.search(find, source) if find else None
        if match is None:
            return ""
        return (match.group(1) if match.groups() else match.group(0)) or ""
    return source.strip()


def _value_read_file(p: dict[str, Any]) -> str:
    with _sandbox_path(str(p.get("path") or "")).open(encoding="utf-8", errors="ignore") as fh:
        return fh.read(MAX_VALUE_LEN)


def _value_http_get(p: dict[str, Any]) -> str:
    url = str(p.get("url") or "").strip()
    if not re.match(r"^https?://", url, re.IGNORECASE):
        raise ValueError("адрес должен начинаться с http:// или https://")
    with urllib.request.urlopen(url, timeout=10) as response:  # noqa: S310
        return response.read(MAX_VALUE_LEN).decode("utf-8", errors="ignore")


def _value_clipboard(_p: dict[str, Any]) -> str:
    import pyperclip  # noqa: PLC0415

    return str(pyperclip.paste() or "")


_VALUE_ACTIONS: dict[str, Callable[[dict[str, Any]], str]] = {
    "action_math": _value_math,
    "action_random": _value_random,
    "action_text": _value_text,
    "action_read_file": _value_read_file,
    "action_http_get": _value_http_get,
    "action_clipboard_get": _value_clipboard,
}


class ScenarioImportError(ValueError):
    """Импорт команды отклонён: есть ошибки проверки или опасные инструменты."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.issues: list[dict[str, Any]] = []
        self.blocked: list[tuple[str, str]] = []


class _StepError(Exception):
    """Ошибка выполнения шага команды (может быть перехвачена Try/Catch)."""


class _Cancelled(_StepError):
    """Отмена или таймаут: Try/Catch их не перехватывает."""


@dataclass
class _RunContext:
    """Контекст одного запуска: переменные, счётчики, срок и отмена."""

    result: RunResult
    nodes: dict[str, dict[str, Any]]
    edges: list[dict[str, Any]]
    variables: dict[str, str] = field(default_factory=dict)
    last_result: str = ""
    steps: int = 0
    max_steps: int = MAX_STEPS
    deadline: float | None = None
    cancel: threading.Event | None = None
    stop: bool = False


class ScenarioEngine:
    """Хранит сценарии, слушает триггеры и выполняет команды."""

    def __init__(self, config: Any, actions: ScenarioActions | None = None) -> None:
        cfg = getattr(config, "scenarios", None)
        self.enabled = bool(getattr(cfg, "enabled", True))
        path = Path(str(getattr(cfg, "state_file", "data/scenarios.json")))
        self.path = path if path.is_absolute() else PROJECT_ROOT / path
        self.poll_seconds = max(5, int(getattr(cfg, "poll_seconds", 10) or 10))
        self.actions = actions or ScenarioActions()
        #: колбэк после каждого запуска (для реакции аватара и виджетов)
        self.on_run: Callable[[RunResult], None] | None = None
        self.scenarios: list[dict[str, Any]] = []
        self._history: list[dict[str, Any]] = []
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pool: ThreadPoolExecutor | None = None
        self._running: set[str] = set()
        self._run_count: dict[str, int] = {}
        self._text_cooldowns: dict[tuple[str, str], float] = {}
        self._cancel_events: dict[str, set[threading.Event]] = {}
        #: колбэк о шагах для пошагового дебага в редакторе
        self.on_node: Callable[[dict[str, Any]], None] | None = None
        self._local = threading.local()
        #: что в последний раз видели триггеры процесса и файла
        self._watch: dict[tuple[str, str, str], Any] = {}
        self.vars_path = self.path.with_name("scenario_vars.json")
        self._globals = self._load_globals()
        self._load()

    # ------------------------------------------------------------- хранилище
    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        # старый формат (v1, без schema_version) читается так же: поля v2
        # получают значения по умолчанию, узлы и связи не теряются
        items = raw.get("scenarios") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return
        for entry in items:
            scenario = normalize_scenario(entry)
            if scenario is not None:
                self.scenarios.append(scenario)

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    {"schema_version": SCHEMA_VERSION, "scenarios": self.scenarios},
                    ensure_ascii=False,
                    indent=1,
                ),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
        except OSError as exc:
            logger.warning(f"Сценарии: не удалось сохранить файл: {exc}")

    def _load_globals(self) -> dict[str, str]:
        try:
            raw = json.loads(self.vars_path.read_text(encoding="utf-8"))
            return {str(k): str(v) for k, v in raw.items()}
        except (OSError, json.JSONDecodeError, AttributeError):
            return {}

    def _set_global(self, name: str, value: str) -> None:
        with self._lock:
            self._globals[name] = value
            try:
                self.vars_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.vars_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self._globals, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, self.vars_path)
            except OSError as exc:
                logger.warning(f"Сценарии: не удалось сохранить переменные: {exc}")

    # ---------------------------------------------------------------- CRUD
    def all(self) -> list[dict[str, Any]]:
        with self._lock:
            return [copy.deepcopy(item) for item in self.scenarios]

    def find(self, scenario_id: str) -> dict[str, Any] | None:
        with self._lock:
            for scenario in self.scenarios:
                if scenario["id"] == scenario_id:
                    return copy.deepcopy(scenario)
        return None

    def create(self, name: str = "", group: str = "") -> dict[str, Any]:
        scenario = new_scenario(name or "Новая команда", group)
        with self._lock:
            if len(self.scenarios) >= MAX_SCENARIOS:
                raise ValueError("Достигнут предел числа сценариев.")
            self.scenarios.append(scenario)
            self._save()
            return copy.deepcopy(scenario)

    def update(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Заменяет сценарий по id (или добавляет новый) и сохраняет файл."""
        scenario = normalize_scenario(raw)
        if scenario is None:
            raise ValueError("Некорректный сценарий.")
        with self._lock:
            for index, existing in enumerate(self.scenarios):
                if existing["id"] == scenario["id"]:
                    # last_runs не должен теряться при правке из редактора
                    scenario["last_runs"] = existing.get("last_runs", {})
                    self.scenarios[index] = scenario
                    break
            else:
                if len(self.scenarios) >= MAX_SCENARIOS:
                    raise ValueError("Достигнут предел числа сценариев.")
                self.scenarios.append(scenario)
            self._save()
            return copy.deepcopy(scenario)

    def delete(self, scenario_id: str) -> bool:
        with self._lock:
            before = len(self.scenarios)
            self.scenarios = [
                item for item in self.scenarios if item["id"] != scenario_id
            ]
            if len(self.scenarios) == before:
                return False
            self._save()
        return True

    def set_enabled(self, scenario_id: str, enabled: bool) -> bool:
        with self._lock:
            for scenario in self.scenarios:
                if scenario["id"] == scenario_id:
                    scenario["enabled"] = bool(enabled)
                    self._save()
                    return True
        return False

    def history(self) -> list[dict[str, Any]]:
        """Последние запуски команд (до 20), новые в конце."""
        with self._lock:
            return [dict(item) for item in self._history]

    def _record_run(self, result: RunResult) -> None:
        entry = {
            "name": result.scenario_name,
            "ok": bool(result.ok),
            "error": (result.error or "")[:200],
            "steps": len(result.steps),
            "started_at": result.started_at,
            "duration": round(result.duration, 2),
        }
        with self._lock:
            self._history.append(entry)
            del self._history[:-20]
        callback = self.on_run
        if callback is not None:
            try:
                callback(result)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Сценарии: сбой обработчика запуска: {exc}")

    def export_scenario(self, scenario_id: str) -> dict[str, Any] | None:
        """Одна команда для экспорта в JSON (с версией формата)."""
        scenario = self.find(scenario_id)
        if scenario is None:
            return None
        return {"schema_version": SCHEMA_VERSION, "scenario": scenario}

    def import_scenario(self, raw: Any) -> dict[str, Any]:
        """Проверяет и добавляет команду из JSON (экспорт или обычный сценарий).

        Ошибки проверки и опасные инструменты (CommandGuard) блокируют импорт.
        Ссылки «Запустить команду» на себя (по id или имени) переназначаются
        на новый id и новое имя, чужие ссылки не меняются.
        """
        data = raw.get("scenario") if isinstance(raw, dict) and "scenario" in raw else raw
        scenario = normalize_scenario(data)
        if scenario is None:
            raise ScenarioImportError("Некорректный формат команды.")
        with self._lock:
            existing_ids = {item["id"] for item in self.scenarios}
            existing_names = {str(item["name"]) for item in self.scenarios}
        old_id = scenario["id"]
        old_name = str(scenario["name"])
        new_id = old_id
        if new_id in existing_ids:
            new_id = uuid.uuid4().hex[:10]
        new_name = old_name
        if new_name in existing_names:
            base = old_name[:70]
            counter = 2
            while f"{base} ({counter})" in existing_names:
                counter += 1
            new_name = f"{base} ({counter})"[:80]
        scenario["id"] = new_id
        scenario["name"] = new_name
        for node in scenario["nodes"]:
            if node["kind"] != "action_run_scenario":
                continue
            target = str(node["params"].get("scenario") or "").strip()
            if target == old_id:
                node["params"]["scenario"] = new_id
            elif target == old_name:
                node["params"]["scenario"] = new_name
        known = set(existing_names) | set(existing_ids) | {old_id, old_name, new_id, new_name}
        issues = validate_scenario(scenario, known_scenarios=known)
        errors = [issue for issue in issues if issue.get("level") == "error"]
        blocked: list[tuple[str, str]] = []
        try:
            from nemus.core import security  # noqa: PLC0415

            for node in scenario["nodes"]:
                if node["kind"] != "action_run_tool":
                    continue
                tool = str(node["params"].get("tool") or "").strip()
                if not tool:
                    continue
                raw_args = node["params"].get("args") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except json.JSONDecodeError:
                    args = {}
                reason = security.LAYER.blocked_reason(
                    tool, args if isinstance(args, dict) else {}
                )
                if reason:
                    blocked.append((tool, str(reason)))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Сценарии: проверка инструментов при импорте пропущена: {exc}")
        if errors or blocked:
            error = ScenarioImportError("Импорт отклонён проверкой команды.")
            error.issues = errors
            error.blocked = blocked
            raise error
        with self._lock:
            if len(self.scenarios) >= MAX_SCENARIOS:
                raise ValueError("Достигнут предел числа сценариев.")
            self.scenarios.append(scenario)
            self._save()
            return copy.deepcopy(scenario)

    def describe(self) -> str:
        scenarios = self.all()
        if not scenarios:
            return "Сценариев пока нет."
        lines = ["Сценарии:"]
        for scenario in scenarios:
            triggers = sum(
                1 for node in scenario["nodes"] if node["kind"] in TRIGGER_KINDS
            )
            actions = sum(
                1
                for node in scenario["nodes"]
                if node_category_color_key(node["kind"]) == CATEGORY_ACTION
            )
            state = "вкл" if scenario["enabled"] else "выкл"
            lines.append(
                f"• {scenario['id']} — {scenario['name']} "
                f"(триггеров: {triggers}, действий: {actions}, {state})"
            )
        return "\n".join(lines)

    # ------------------------------------------------------------- триггеры
    def _snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self.scenarios)

    @staticmethod
    def _phrase_variants(params: dict[str, Any]) -> list[str]:
        """Основная фраза и синонимы (через ``|`` или перевод строки)."""
        raw = [str(params.get("text") or "")]
        aliases = str(params.get("aliases") or "")
        raw.extend(re.split(r"[|\n]", aliases))
        variants: list[str] = []
        for item in raw:
            phrase = normalize_text(item)
            if phrase and phrase not in variants:
                variants.append(phrase)
        return variants

    @staticmethod
    def _matches_phrase(normalized: str, phrase: str, mode: str) -> bool:
        if mode == "exact":
            return normalized == phrase
        if mode == "starts_with":
            return normalized.startswith(phrase)
        if mode == "regex":
            try:
                return re.search(phrase, normalized, re.IGNORECASE) is not None
            except re.error:
                return False
        return phrase in normalized

    def _phrase_matches(self, node: dict[str, Any], normalized: str) -> bool:
        params = node.get("params") or {}
        mode = params.get("mode") or "contains"
        return any(
            self._matches_phrase(normalized, phrase, mode)
            for phrase in self._phrase_variants(params)
        )

    def match_text(self, text: str) -> list[str]:
        """Имена сценариев, чьи фразы (с учётом синонимов) совпали, без запуска."""
        normalized = normalize_text(text)
        if not normalized:
            return []
        matched: list[str] = []
        for scenario in self._snapshot():
            if not scenario["enabled"]:
                continue
            for node in scenario["nodes"]:
                if node["kind"] != "trigger_phrase":
                    continue
                if self._phrase_matches(node, normalized):
                    matched.append(scenario["name"])
                    break
        return matched

    def text_requires_owner(self, text: str) -> bool:
        """True, если совпавшая фраза ведёт к блокировке экрана NemoGuard."""
        normalized = normalize_text(text)
        if not normalized:
            return False
        for scenario in self._snapshot():
            if not scenario["enabled"]:
                continue
            hit = any(
                node["kind"] == "trigger_phrase"
                and self._phrase_matches(node, normalized)
                for node in scenario["nodes"]
            )
            if not hit:
                continue
            if any(
                node["kind"] == "action_nemoguard_lock"
                for node in scenario["nodes"]
            ):
                return True
        return False

    def route_text(self, text: str) -> dict[str, Any]:
        """Быстрый путь фраз: что совпало, что запущено, что на паузе.

        Возвращает словарь ``matched`` (имена совпавших), ``launched``
        (имена запущенных), ``suppressed`` (имена на cooldown) и ``runs``
        (пары ``name`` + ``future`` | ``result`` для квитанции). ``matched``
        непустой значит: текст обработан сценариями и в LLM его отдавать нельзя.
        """
        normalized = normalize_text(text)
        out: dict[str, Any] = {
            "matched": [],
            "launched": [],
            "suppressed": [],
            "runs": [],
        }
        if not normalized:
            return out
        now = time.monotonic()
        for scenario in self._snapshot():
            if not scenario["enabled"]:
                continue
            for node in scenario["nodes"]:
                if node["kind"] != "trigger_phrase":
                    continue
                if not self._phrase_matches(node, normalized):
                    continue
                name = scenario["name"]
                out["matched"].append(name)
                params = node.get("params") or {}
                try:
                    cooldown = float(params.get("cooldown") or 0)
                except (TypeError, ValueError):
                    cooldown = 0.0
                cooldown = max(0.0, min(3600.0, cooldown))
                ckey = (scenario["id"], node["id"])
                last = self._text_cooldowns.get(ckey)
                if cooldown > 0 and last is not None and now - last < cooldown:
                    out["suppressed"].append(name)
                    break
                result = self._launch(
                    scenario["id"], start_node=node["id"], variables={"text": str(text)}
                )
                if result is not None:
                    self._text_cooldowns[ckey] = now
                    out["launched"].append(name)
                    if isinstance(result, RunResult):
                        out["runs"].append(
                            {"name": name, "id": scenario["id"], "result": result}
                        )
                    else:
                        out["runs"].append(
                            {"name": name, "id": scenario["id"], "future": result}
                        )
                break
        return out

    def handle_text(self, text: str) -> list[str]:
        """Запускает сценарии, у которых сработала фраза. Возвращает имена."""
        return list(self.route_text(text)["launched"])

    def handle_hotkey(self, keys: str) -> list[str]:
        """Запускает сценарии с совпавшей горячей клавишей."""
        wanted = normalize_hotkey(keys)
        if not wanted:
            return []
        launched: list[str] = []
        for scenario in self._snapshot():
            if not scenario["enabled"]:
                continue
            for node in scenario["nodes"]:
                if node["kind"] != "trigger_hotkey":
                    continue
                if normalize_hotkey(node["params"].get("keys", "")) != wanted:
                    continue
                if self._launch(scenario["id"], start_node=node["id"]) is not None:
                    launched.append(scenario["name"])
        return launched

    def tick(self, now: float | None = None) -> list[str]:
        """Запускает сценарии, созревшие по расписанию. Возвращает их id."""
        moment = now if now is not None else time.time()
        launched: list[str] = []
        due: list[tuple[str, str]] = []
        with self._lock:
            for scenario in self.scenarios:
                if not scenario["enabled"]:
                    continue
                last_runs = scenario.setdefault("last_runs", {})
                for node in scenario["nodes"]:
                    if node["kind"] == "trigger_startup":
                        if node["id"] not in last_runs:
                            last_runs[node["id"]] = moment
                            due.append((scenario["id"], node["id"]))
                        continue
                    if node["kind"] in ("trigger_process", "trigger_file"):
                        if self._watch_fired(scenario["id"], node):
                            due.append((scenario["id"], node["id"]))
                        continue
                    if node["kind"] != "trigger_schedule":
                        continue
                    params = node["params"]
                    days = params.get("days") or "every_day"
                    weekday = datetime.fromtimestamp(moment).weekday()
                    if days == "weekdays" and weekday >= 5:
                        continue
                    if days == "weekend" and weekday < 5:
                        continue
                    base = last_runs.get(node["id"]) or scenario.get(
                        "created_at", moment
                    )
                    if params.get("schedule") == "interval":
                        minutes = int(params.get("every_minutes") or 0)
                        if minutes <= 0:
                            continue
                        next_at = base + minutes * 60.0
                    else:
                        if _parse_hhmm(params.get("at", "")) is None:
                            continue
                        next_at = next_daily(params["at"], base)
                    if moment < next_at:
                        continue
                    last_runs[node["id"]] = moment
                    due.append((scenario["id"], node["id"]))
            if due:
                self._save()
        for scenario_id, node_id in due:
            if self._launch(scenario_id, start_node=node_id) is not None:
                launched.append(scenario_id)
        return launched

    def _watch_fired(self, scenario_id: str, node: dict[str, Any]) -> bool:
        """Первое наблюдение только запоминается, срабатывает лишь изменение."""
        params = node["params"]
        if node["kind"] == "trigger_process":
            target = str(params.get("process") or "").strip()
            state: Any = _process_running(target)
        else:
            target = str(params.get("path") or "").strip()
            try:
                state = os.stat(os.path.expandvars(os.path.expanduser(target))).st_mtime
            except OSError:
                state = None
        if not target:
            return False
        key = (scenario_id, node["id"], target)
        seen = key in self._watch
        old = self._watch.get(key)
        self._watch[key] = state
        if not seen or old == state:
            return False
        if node["kind"] == "trigger_process":
            return state == (params.get("event") != "stopped")
        return state is not None

    # ------------------------------------------------------------ выполнение
    def _concurrency(self, scenario_id: str) -> str:
        scenario = self.find(scenario_id)
        mode = str((scenario or {}).get("concurrency") or "skip")
        return mode if mode in CONCURRENCY_MODES else "skip"

    def cancel(self, scenario_id: str) -> bool:
        """Останавливает текущий запуск и все ожидающие запуски в очереди."""
        with self._lock:
            events = list(self._cancel_events.get(scenario_id) or ())
        if not events:
            return False
        for event in events:
            event.set()
        return True

    def _launch(
        self,
        scenario_id: str,
        start_node: str | None = None,
        variables: dict[str, str] | None = None,
    ) -> Future[RunResult] | RunResult | None:
        """Запускает сценарий в пуле; без пула (тесты) — синхронно."""
        mode = self._concurrency(scenario_id)
        if self._pool is None:
            if mode == "skip" and scenario_id in self._running:
                return None
            return self.run(scenario_id, start_node=start_node, variables=variables)
        with self._lock:
            if mode == "skip" and self._run_count.get(scenario_id, 0) > 0:
                return None
            if mode == "replace":
                for old in self._cancel_events.get(scenario_id) or ():
                    old.set()
            event = threading.Event()
            self._cancel_events.setdefault(scenario_id, set()).add(event)
            self._run_count[scenario_id] = self._run_count.get(scenario_id, 0) + 1
            self._running.add(scenario_id)
            future = self._pool.submit(
                self._run_safely, scenario_id, start_node, event, variables
            )
        return future

    def _run_safely(
        self,
        scenario_id: str,
        start_node: str | None,
        event: threading.Event | None = None,
        variables: dict[str, str] | None = None,
    ) -> RunResult:
        try:
            return self.run(
                scenario_id, start_node=start_node, cancel_event=event, variables=variables
            )
        finally:
            with self._lock:
                left = self._run_count.get(scenario_id, 1) - 1
                if left <= 0:
                    self._run_count.pop(scenario_id, None)
                    self._running.discard(scenario_id)
                else:
                    self._run_count[scenario_id] = left
                if event is not None:
                    events = self._cancel_events.get(scenario_id)
                    if events is not None:
                        events.discard(event)
                        if not events:
                            self._cancel_events.pop(scenario_id, None)

    def run_async(
        self, scenario_id: str, start_node: str | None = None
    ) -> Future[RunResult] | RunResult | None:
        """Ручной запуск кнопкой «Запустить» (не блокирует интерфейс)."""
        return self._launch(scenario_id, start_node=start_node)

    def run(
        self,
        scenario_id: str,
        start_node: str | None = None,
        cancel_event: threading.Event | None = None,
        variables: dict[str, str] | None = None,
    ) -> RunResult:
        """Выполняет сценарий от выбранного триггера (или от всех триггеров)."""
        scenario = self.find(scenario_id)
        if scenario is None:
            missing = RunResult(
                scenario_id=scenario_id,
                scenario_name="—",
                ok=False,
                error="Сценарий не найден.",
            )
            self._record_run(missing)
            return missing
        result = RunResult(scenario_id=scenario["id"], scenario_name=scenario["name"])
        started = time.perf_counter()
        nodes = {node["id"]: node for node in scenario["nodes"]}
        edges = scenario["edges"]
        if start_node and start_node in nodes:
            starts = [start_node]
        else:
            starts = [
                node["id"]
                for node in scenario["nodes"]
                if node["kind"] in TRIGGER_KINDS
            ]
        if not starts:
            result.ok = False
            result.error = "В сценарии нет триггера."
            result.duration = time.perf_counter() - started
            self._record_run(result)
            return result
        stack: list[str] = getattr(self._local, "stack", None)
        if stack is None:
            stack = []
            self._local.stack = stack
        if scenario["id"] in stack:
            chain = [
                (self.find(sid) or {}).get("name") or sid for sid in stack
            ] + [scenario["name"]]
            result.ok = False
            result.error = "Команда вызывает саму себя (цикл): " + " → ".join(chain)
            result.duration = time.perf_counter() - started
            self._record_run(result)
            return result
        if len(stack) >= MAX_NESTING:
            result.ok = False
            result.error = "Слишком глубокая вложенность команд."
            result.duration = time.perf_counter() - started
            self._record_run(result)
            return result
        ctx = _RunContext(
            result=result,
            nodes=nodes,
            edges=edges,
            max_steps=int(scenario.get("max_steps") or MAX_STEPS),
            cancel=cancel_event,
            variables={**self._globals, **(variables or {})},
        )
        timeout = float(scenario.get("timeout_sec") or 0.0)
        if timeout > 0:
            ctx.deadline = started + timeout
        stack.append(scenario["id"])
        try:
            self._run_subgraph(starts, ctx, 0)
        except _StepError as exc:
            result.ok = False
            result.error = str(exc)
        finally:
            stack.pop()
        result.duration = time.perf_counter() - started
        logger.info(f"Сценарий: {result.text()}")
        self._record_run(result)
        return result

    def _sleep_checked(self, seconds: float, ctx: _RunContext) -> None:
        """Пауза с проверкой отмены, срока и лимита шагов."""
        end = time.perf_counter() + max(0.0, seconds)
        while True:
            self._check_run_state(ctx)
            left = end - time.perf_counter()
            if left <= 0:
                return
            time.sleep(min(0.05, left))

    def _check_run_state(self, ctx: _RunContext) -> None:
        if ctx.cancel is not None and ctx.cancel.is_set():
            ctx.stop = True
            raise _Cancelled("Команда отменена.")
        if ctx.deadline is not None and time.perf_counter() > ctx.deadline:
            raise _Cancelled("Превышено время выполнения команды.")

    def _emit_node(self, payload: dict[str, Any]) -> None:
        callback = self.on_node
        if callback is None:
            return
        try:
            callback(payload)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Сценарии: сбой обработчика шага: {exc}")

    def _run_subgraph(
        self, start_ids: list[str], ctx: _RunContext, depth: int
    ) -> None:
        """Выполняет ветку графа от start_ids (для условий, цикла и Try/Catch)."""
        if depth > MAX_NESTING:
            raise _StepError("Слишком глубокая вложенность команд.")
        queue: deque[str] = deque(start_ids)
        visited: set[str] = set()
        edges = ctx.edges
        while queue:
            self._check_run_state(ctx)
            if ctx.stop:
                return
            node_id = queue.popleft()
            if node_id in visited:
                continue
            visited.add(node_id)
            node = ctx.nodes.get(node_id)
            if node is None:
                continue
            ctx.steps += 1
            if ctx.steps > ctx.max_steps:
                raise _StepError("Слишком много шагов — возможно, цикл.")
            kind = node["kind"]
            raw_params = node.get("params") or {}
            params: dict[str, Any] = {}
            for key, value in raw_params.items():
                if key == "rules" or (kind == "action_run_tool" and key == "args"):
                    params[key] = copy.deepcopy(value)
                elif isinstance(value, str):
                    params[key] = _render_template(value, ctx.variables, ctx.last_result)
                else:
                    params[key] = value
            truth = True
            branch = ""
            step_text = ""
            node_started = time.perf_counter()
            self._emit_node(
                {
                    "scenario_id": ctx.result.scenario_id,
                    "node_id": node_id,
                    "kind": kind,
                    "phase": "enter",
                }
            )
            try:
                if kind in TRIGGER_KINDS or kind == "note":
                    if kind == "note" and params.get("text"):
                        step_text = f"заметка: {params['text']}"
                        ctx.result.steps.append(step_text)
                elif kind == "condition":
                    truth = _eval_rule_tree(raw_params, ctx.variables, ctx.last_result)
                    step_text = (
                        f"условие {node_summary(kind, raw_params)}: "
                        f"{'да' if truth else 'нет'}"
                    )
                    ctx.result.steps.append(step_text)
                elif kind == "condition_group":
                    group = {
                        "op": params.get("op") or "all",
                        "rules": params.get("rules") or [],
                    }
                    truth = _eval_rule_tree(group, ctx.variables, ctx.last_result)
                    step_text = f"группа условий: {'да' if truth else 'нет'}"
                    ctx.result.steps.append(step_text)
                elif kind == "random_branch":
                    truth = random.random() * 100 < float(params.get("chance") or 0)
                    step_text = f"случайная ветка: {'да' if truth else 'нет'}"
                    ctx.result.steps.append(step_text)
                elif kind == "wait_for":
                    truth = self._wait_for(params, ctx)
                    step_text = f"ожидание: {'дождались' if truth else 'время вышло'}"
                    ctx.result.steps.append(step_text)
                elif kind == "switch":
                    wanted = str(params.get("value") or "")
                    cases = switch_cases(params)
                    branch = "default"
                    for index, case in enumerate(cases):
                        if wanted == case:
                            branch = f"case_{index}"
                            break
                    step_text = f"выбор «{wanted}» → {branch}"
                    ctx.result.steps.append(step_text)
                elif kind == "delay":
                    seconds = max(
                        0.0, min(float(params.get("seconds", 0)), MAX_DELAY_SECONDS)
                    )
                    self._sleep_checked(seconds, ctx)
                    step_text = f"пауза {seconds:g} с"
                    ctx.result.steps.append(step_text)
                elif kind == "loop":
                    times = max(
                        1,
                        min(int(params.get("times") or 1), MAX_LOOP_ITERATIONS),
                    )
                    interval = max(
                        0.0, min(float(params.get("interval") or 0), MAX_DELAY_SECONDS)
                    )
                    body_ids = [
                        edge["to"]
                        for edge in edges
                        if edge["from"] == node_id and (edge.get("port") or "") == "body"
                    ]
                    done_ids = [
                        edge["to"]
                        for edge in edges
                        if edge["from"] == node_id and (edge.get("port") or "") == "done"
                    ]
                    for iteration in range(times):
                        self._check_run_state(ctx)
                        if ctx.stop:
                            break
                        ctx.result.steps.append(f"цикл {iteration + 1}/{times}")
                        if body_ids:
                            self._run_subgraph(body_ids, ctx, depth + 1)
                        if ctx.stop:
                            break
                        if interval and iteration + 1 < times:
                            self._sleep_checked(interval, ctx)
                    queue.extend(done_ids)
                    self._emit_node(
                        {
                            "scenario_id": ctx.result.scenario_id,
                            "node_id": node_id,
                            "kind": kind,
                            "phase": "exit",
                            "elapsed_ms": round((time.perf_counter() - node_started) * 1000, 1),
                        }
                    )
                    continue
                elif kind == "try_catch":
                    try_ids = [
                        edge["to"]
                        for edge in edges
                        if edge["from"] == node_id and (edge.get("port") or "") == "try"
                    ]
                    catch_ids = [
                        edge["to"]
                        for edge in edges
                        if edge["from"] == node_id and (edge.get("port") or "") == "catch"
                    ]
                    try:
                        if try_ids:
                            self._run_subgraph(try_ids, ctx, depth + 1)
                    except _StepError as exc:
                        if isinstance(exc, _Cancelled):
                            raise
                        message = str(exc)
                        ctx.variables["last_error"] = message
                        ctx.result.steps.append(f"ошибка перехвачена: {message}")
                        if catch_ids:
                            self._run_subgraph(catch_ids, ctx, depth + 1)
                        else:
                            raise
                    self._emit_node(
                        {
                            "scenario_id": ctx.result.scenario_id,
                            "node_id": node_id,
                            "kind": kind,
                            "phase": "exit",
                            "elapsed_ms": round((time.perf_counter() - node_started) * 1000, 1),
                        }
                    )
                    continue
                elif kind == "action_run_tool":
                    message = self._run_tool(params, ctx.variables, ctx.last_result)
                    step_text = f"инструмент: {message}"
                    ctx.result.steps.append(step_text)
                elif kind == "action_set_variable":
                    var_name = str(params.get("name") or "").strip()
                    if not var_name:
                        raise ValueError("не задано имя переменной")
                    ctx.variables[var_name] = str(params.get("value") or "")
                    if params.get("scope") == "forever":
                        self._set_global(var_name, ctx.variables[var_name])
                    step_text = f"{var_name} = {ctx.variables[var_name]}"
                    ctx.result.steps.append(step_text)
                elif kind == "action_run_scenario":
                    nested = self._run_nested(str(params.get("scenario") or ""))
                    step_text = f"команда: {nested.text()}"
                    ctx.result.steps.append(step_text)
                    if not nested.ok:
                        raise RuntimeError(nested.error or "вложенная команда не выполнена")
                elif kind == "action_stop":
                    ctx.stop = True
                    step_text = "остановлено по команде"
                    ctx.result.steps.append(step_text)
                elif kind in _VALUE_ACTIONS:
                    var_name = str(params.get("name") or "").strip()
                    if not var_name:
                        raise ValueError("не задано имя переменной")
                    value = _VALUE_ACTIONS[kind](params)[:MAX_VALUE_LEN]
                    ctx.variables[var_name] = value
                    step_text = f"{var_name}: {value}"
                    ctx.result.steps.append(step_text)
                elif kind.startswith("action_"):
                    step_text = self._run_action(kind, params)
                    ctx.result.steps.append(step_text)
            except _StepError as exc:
                self._emit_node(
                    {
                        "scenario_id": ctx.result.scenario_id,
                        "node_id": node_id,
                        "kind": kind,
                        "phase": "error",
                        "error": str(exc),
                        "elapsed_ms": round((time.perf_counter() - node_started) * 1000, 1),
                    }
                )
                raise
            except Exception as exc:  # noqa: BLE001
                error = _StepError(f"{type(exc).__name__}: {exc}")
                self._emit_node(
                    {
                        "scenario_id": ctx.result.scenario_id,
                        "node_id": node_id,
                        "kind": kind,
                        "phase": "error",
                        "error": str(error),
                        "elapsed_ms": round((time.perf_counter() - node_started) * 1000, 1),
                    }
                )
                raise error from exc
            self._emit_node(
                {
                    "scenario_id": ctx.result.scenario_id,
                    "node_id": node_id,
                    "kind": kind,
                    "phase": "exit",
                    "elapsed_ms": round((time.perf_counter() - node_started) * 1000, 1),
                }
            )
            if step_text:
                ctx.last_result = step_text.split(": ", 1)[-1]
            if kind in BRANCH_KINDS:
                branch = "true" if truth else "false"
                next_ids = [
                    edge["to"]
                    for edge in edges
                    if edge["from"] == node_id and (edge.get("port") or "") == branch
                ]
            elif kind == "switch":
                next_ids = [
                    edge["to"]
                    for edge in edges
                    if edge["from"] == node_id and (edge.get("port") or "") == branch
                ]
            else:
                next_ids = [
                    edge["to"]
                    for edge in edges
                    if edge["from"] == node_id
                    and (edge.get("port") or "") in ("", "out", "next")
                ]
            queue.extend(next_ids)

    def _wait_for(self, params: dict[str, Any], ctx: _RunContext) -> bool:
        rule = {"check": params.get("check"), "value": params.get("value")}
        limit = max(1.0, min(float(params.get("timeout") or 30), MAX_DELAY_SECONDS))
        end = time.perf_counter() + limit
        while True:
            self._check_run_state(ctx)
            if _eval_rule_tree(rule, ctx.variables, ctx.last_result):
                return True
            if time.perf_counter() >= end:
                return False
            self._sleep_checked(0.5, ctx)

    def _run_nested(self, target: str) -> RunResult:
        """Находит команду по id или имени и выполняет её (без циклов)."""
        wanted = str(target or "").strip()
        found: dict[str, Any] | None = None
        for scenario in self.all():
            if scenario["id"] == wanted or scenario["name"] == wanted:
                found = scenario
                break
        if found is None:
            raise ValueError(f"команда «{wanted}» не найдена")
        return self.run(found["id"])

    def _run_action(self, kind: str, params: dict[str, Any]) -> str:
        if kind == "action_open_url":
            url = str(params.get("url") or "").strip()
            if not url:
                raise ValueError("пустой URL")
            if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", url):
                url = "https://" + url
            handler = self.actions.open_url or _default_open_url
            handler(url)
            return f"открыт {url}"
        if kind == "action_open_path":
            path = str(params.get("path") or "").strip()
            if not path:
                raise ValueError("пустой путь")
            handler = self.actions.open_path or _default_open_path
            handler(path)
            return f"открыт путь {path}"
        if kind == "action_press_key":
            keys = str(params.get("keys") or "").strip()
            if not keys:
                raise ValueError("не заданы клавиши")
            handler = self.actions.press_key or _default_press_key
            handler(keys)
            return f"нажато {keys}"
        if kind == "action_append_file":
            path = str(params.get("path") or "").strip()
            if not path:
                raise ValueError("пустой путь файла")
            saved = append_log_line(path, str(params.get("text") or ""))
            return f"записано в {saved.name}"
        if kind == "action_nemoguard_lock":
            handler = self.actions.nemoguard_lock or _default_nemoguard_lock
            message = handler()
            return f"NemoGuard: {message or 'экран заблокирован'}"
        if kind == "action_minimize_windows":
            handler = self.actions.minimize_windows or _default_minimize_windows
            handler()
            return "окна свёрнуты"
        if kind == "action_media":
            key = _MEDIA_KEYS[str(params.get("command") or "play_pause")]
            handler = self.actions.press_key or _default_press_key
            for _ in range(max(1, min(int(params.get("times") or 1), 50))):
                handler(key)
            return f"медиа: {key}"
        if kind == "action_screenshot":
            import pyautogui  # noqa: PLC0415

            target = _sandbox_path(f"screen_{datetime.now():%Y%m%d_%H%M%S}.png")
            target.parent.mkdir(parents=True, exist_ok=True)
            pyautogui.screenshot(str(target))
            return f"снимок: {target.name}"
        text = str(params.get("text") or "")
        if kind == "action_clipboard_set":
            import pyperclip  # noqa: PLC0415

            pyperclip.copy(text)
            return "скопировано в буфер"
        if kind == "action_notify":
            (self.actions.notify or _default_notify)(text)
            return f"уведомление: {text}"
        if kind == "action_speak":
            (self.actions.speak or _default_speak)(text)
            return f"сказано: {text}"
        if kind == "action_type_text":
            (self.actions.type_text or _default_type_text)(text)
            return f"напечатано: {text[:60]}"
        raise ValueError(f"Неизвестное действие: {kind}")

    def _run_tool(
        self,
        params: dict[str, Any],
        variables: dict[str, str] | None = None,
        last: str = "",
    ) -> str:
        name = str(params.get("tool") or "").strip()
        if not name:
            raise ValueError("не указан инструмент")
        raw_args = params.get("args") or "{}"
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        except json.JSONDecodeError as exc:
            raise ValueError(f"аргументы не JSON: {exc}") from exc
        if not isinstance(args, dict):
            raise ValueError("аргументы должны быть JSON-объектом")
        # подстановка внутрь распарсенных значений: кавычки в переменной не ломают JSON
        args = _render_json(args, variables or {}, last)
        if self.actions.run_tool is None:
            raise RuntimeError("исполнитель инструментов не подключён")
        output = self.actions.run_tool(name, args)
        return str(output or "выполнено")[:500]

    # -------------------------------------------------------------- поток
    def start(self) -> bool:
        if not self.enabled or self._thread is not None:
            return False
        self._pool = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="nemus-scenario"
        )
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="nemus-scenarios", daemon=True
        )
        self._thread.start()
        logger.info(
            f"Сценарии: запущены, команд {len(self.scenarios)}, "
            f"проверка расписания каждые {self.poll_seconds} с"
        )
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        if self._pool is not None:
            self._pool.shutdown(wait=False)
            self._pool = None

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_seconds):
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                logger.exception("Сценарии: ошибка цикла расписания")


__all__ = [
    "CATEGORIES",
    "CATEGORY_ACTION",
    "CATEGORY_FLOW",
    "CATEGORY_TRIGGER",
    "MAX_DELAY_SECONDS",
    "MAX_NODES",
    "MAX_SCENARIOS",
    "MAX_STEPS",
    "NODE_SPECS",
    "RULE_CHECKS",
    "SCENARIO_LOG_DIR",
    "SCHEMA_VERSION",
    "RunResult",
    "ScenarioActions",
    "ScenarioEngine",
    "ScenarioImportError",
    "TRIGGER_KINDS",
    "append_log_line",
    "new_node",
    "new_scenario",
    "node_category_color_key",
    "node_summary",
    "normalize_hotkey",
    "normalize_params",
    "normalize_scenario",
    "normalize_text",
    "node_outputs",
    "switch_cases",
    "validate_scenario",
]
