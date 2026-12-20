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
import json
import os
import re
import threading
import time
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

#: сколько узлов может быть в одном сценарии
MAX_NODES = 64
#: сколько шагов выполняет один запуск (защита от зацикливания)
MAX_STEPS = 64
#: сколько сценариев хранит движок
MAX_SCENARIOS = 100
#: максимальная пауза узла delay, секунд
MAX_DELAY_SECONDS = 300.0

TRIGGER_KINDS = frozenset(
    {"trigger_phrase", "trigger_hotkey", "trigger_schedule", "trigger_manual"}
)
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
                "options": ["contains", "exact"],
                "default": "contains",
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
            },
        ],
    },
    "trigger_manual": {
        "title": "Вручную",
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
                "options": ["process_running", "file_exists", "time_between"],
                "default": "process_running",
            },
            {"name": "value", "label": "Значение", "type": "text", "default": ""},
            {"name": "start", "label": "С (ЧЧ:ММ)", "type": "text", "default": "09:00"},
            {"name": "end", "label": "По (ЧЧ:ММ)", "type": "text", "default": "18:00"},
        ],
    },
    "delay": {
        "title": "Задержка",
        "category": CATEGORY_FLOW,
        "outputs": ["out"],
        "fields": [
            {"name": "seconds", "label": "Секунд", "type": "number", "default": 1.0},
        ],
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
}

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
            if kinds[src] == "condition":
                if port not in ("true", "false"):
                    continue
            else:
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
    if kind == "condition":
        check = p.get("check")
        if check == "process_running":
            return f"процесс: {p.get('value') or '—'}"
        if check == "file_exists":
            return f"файл: {p.get('value') or '—'}"
        if check == "time_between":
            return f"время {p.get('start') or '—'}–{p.get('end') or '—'}"
        return str(check or "—")
    if kind == "delay":
        return f"подождать {p.get('seconds')} с"
    if kind == "action_open_url":
        return str(p.get("url") or "—")
    if kind in ("action_notify", "action_speak", "action_type_text"):
        return str(p.get("text") or "—")
    if kind == "action_run_tool":
        return f"{p.get('tool') or '—'} {p.get('args') or ''}".strip()
    return ""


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

    def text(self) -> str:
        """Строка для журнала и интерфейса."""
        head = f"«{self.scenario_name}»: {'выполнено' if self.ok else 'ошибка'}"
        lines = [head]
        lines.extend(f"• {step}" for step in self.steps)
        if self.error:
            lines.append(f"! {self.error}")
        return "\n".join(lines)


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
        self._load()

    # ------------------------------------------------------------- хранилище
    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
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
                    {"scenarios": self.scenarios},
                    ensure_ascii=False,
                    indent=1,
                ),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
        except OSError as exc:
            logger.warning(f"Сценарии: не удалось сохранить файл: {exc}")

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

    def handle_text(self, text: str) -> list[str]:
        """Запускает сценарии, у которых сработала фраза. Возвращает имена."""
        normalized = normalize_text(text)
        if not normalized:
            return []
        launched: list[str] = []
        for scenario in self._snapshot():
            if not scenario["enabled"]:
                continue
            for node in scenario["nodes"]:
                if node["kind"] != "trigger_phrase":
                    continue
                params = node["params"]
                phrase = normalize_text(params.get("text", ""))
                if not phrase:
                    continue
                hit = (
                    normalized == phrase
                    if params.get("mode") == "exact"
                    else phrase in normalized
                )
                if not hit:
                    continue
                if self._launch(scenario["id"], start_node=node["id"]) is not None:
                    launched.append(scenario["name"])
                break
        return launched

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
                    if node["kind"] != "trigger_schedule":
                        continue
                    params = node["params"]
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

    # ------------------------------------------------------------ выполнение
    def _launch(
        self, scenario_id: str, start_node: str | None = None
    ) -> Future[RunResult] | RunResult | None:
        """Запускает сценарий в пуле; без пула (тесты) — синхронно."""
        if self._pool is None:
            if scenario_id in self._running:
                return None
            return self.run(scenario_id, start_node=start_node)
        with self._lock:
            if scenario_id in self._running:
                return None
            self._running.add(scenario_id)
            future = self._pool.submit(self._run_safely, scenario_id, start_node)
        return future

    def _run_safely(
        self, scenario_id: str, start_node: str | None
    ) -> RunResult:
        try:
            return self.run(scenario_id, start_node=start_node)
        finally:
            with self._lock:
                self._running.discard(scenario_id)

    def run_async(
        self, scenario_id: str, start_node: str | None = None
    ) -> Future[RunResult] | RunResult | None:
        """Ручной запуск кнопкой «Запустить» (не блокирует интерфейс)."""
        return self._launch(scenario_id, start_node=start_node)

    def run(
        self, scenario_id: str, start_node: str | None = None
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
        queue: deque[str] = deque(starts)
        visited: set[str] = set()
        steps = 0
        while queue:
            node_id = queue.popleft()
            if node_id in visited:
                continue
            visited.add(node_id)
            node = nodes.get(node_id)
            if node is None:
                continue
            steps += 1
            if steps > MAX_STEPS:
                result.ok = False
                result.error = "Слишком много шагов — возможно, цикл."
                break
            kind = node["kind"]
            params = node["params"]
            truth = True
            try:
                if kind in TRIGGER_KINDS:
                    pass
                elif kind == "condition":
                    truth = self._check_condition(params)
                    result.steps.append(
                        f"условие {node_summary(kind, params)}: "
                        f"{'да' if truth else 'нет'}"
                    )
                elif kind == "delay":
                    seconds = max(0.0, min(float(params.get("seconds", 0)), MAX_DELAY_SECONDS))
                    if seconds:
                        time.sleep(seconds)
                    result.steps.append(f"пауза {seconds:g} с")
                elif kind == "action_run_tool":
                    message = self._run_tool(params)
                    result.steps.append(f"инструмент: {message}")
                elif kind.startswith("action_"):
                    result.steps.append(self._run_action(kind, params))
            except Exception as exc:  # noqa: BLE001
                result.ok = False
                result.error = f"{type(exc).__name__}: {exc}"
                break
            if kind == "condition":
                branch = "true" if truth else "false"
                next_ids = [
                    edge["to"]
                    for edge in edges
                    if edge["from"] == node_id
                    and (edge.get("port") or "") == branch
                ]
            else:
                next_ids = [
                    edge["to"]
                    for edge in edges
                    if edge["from"] == node_id
                    and (edge.get("port") or "") in ("", "out", "next")
                ]
            queue.extend(next_ids)
        result.duration = time.perf_counter() - started
        logger.info(f"Сценарий: {result.text()}")
        self._record_run(result)
        return result

    def _check_condition(self, params: dict[str, Any]) -> bool:
        check = params.get("check")
        if check == "process_running":
            return _process_running(str(params.get("value") or ""))
        if check == "file_exists":
            value = str(params.get("value") or "").strip()
            if not value:
                return False
            return os.path.exists(os.path.expandvars(os.path.expanduser(value)))
        if check == "time_between":
            return _in_time_range(
                str(params.get("start") or ""), str(params.get("end") or "")
            )
        return False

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
        text = str(params.get("text") or "")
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

    def _run_tool(self, params: dict[str, Any]) -> str:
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
    "RunResult",
    "ScenarioActions",
    "ScenarioEngine",
    "TRIGGER_KINDS",
    "new_node",
    "new_scenario",
    "node_category_color_key",
    "node_summary",
    "normalize_hotkey",
    "normalize_params",
    "normalize_scenario",
    "normalize_text",
]
