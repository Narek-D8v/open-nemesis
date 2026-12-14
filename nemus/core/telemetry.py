"""Телеметрия работы агента: токены, TTFT, время шагов и инструментов.

Зачем это нужно: без цифр любая оптимизация превращается в гадание. Каждый
прогон агента пишется одной строкой JSONL в ``data/telemetry.jsonl``:

* ``llm``  — вызовы модели: провайдер, модель, вход/выход токенов,
  время первого токена (TTFT) и общая длительность;
* ``tools`` — вызовы инструментов: имя, длительность, успех, размер аргументов;
* ``duration_ms`` и ``ok`` — итог всего прогона.

Сводка (:meth:`TelemetryStore.summary`) считает p50/p95 латентности, расход
токенов и долю успешных вызовов инструментов — по ней видно, стало ли
действительно быстрее и дешевле.

Трассировка привязана к текущей задачи через ``ContextVar``: агент запускает
``with trace_run(...)``, а LLM-клиент и обёртка инструментов пишут в тот же
прогон без прокидывания объектов через все слои.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from nemus.config import PROJECT_ROOT
from nemus.utils.logger import logger

DEFAULT_PATH = PROJECT_ROOT / "data" / "telemetry.jsonl"
#: сколько строк читаем по умолчанию при построении сводки
DEFAULT_SUMMARY_LIMIT = 200


# ---------------------------------------------------------------------------
#  Замеры
# ---------------------------------------------------------------------------
@dataclass
class LLMSpan:
    """Один вызов модели."""

    provider: str = ""
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    #: время до первого текстового фрагмента, мс (0 — фрагментов не было)
    ttft_ms: float = 0.0
    duration_ms: float = 0.0
    ok: bool = True
    error: str = ""


@dataclass
class ToolSpan:
    """Один вызов инструмента."""

    name: str
    duration_ms: float = 0.0
    ok: bool = True
    args_chars: int = 0
    error: str = ""


@dataclass
class RunTrace:
    """Все замеры одного запуска агента."""

    label: str = "задача"
    session: str = ""
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    started_at: float = field(default_factory=time.time)
    llm: list[LLMSpan] = field(default_factory=list)
    tools: list[ToolSpan] = field(default_factory=list)
    ok: bool = True
    error: str = ""

    @property
    def duration_ms(self) -> float:
        return (time.time() - self.started_at) * 1000.0

    def add_llm(self, span: LLMSpan) -> None:
        self.llm.append(span)

    def add_tool(self, span: ToolSpan) -> None:
        self.tools.append(span)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.run_id,
            "label": self.label,
            "session": self.session,
            "started_at": self.started_at,
            "duration_ms": round(self.duration_ms, 1),
            "ok": self.ok,
            "error": self.error,
            "llm": [span.__dict__ for span in self.llm],
            "tools": [span.__dict__ for span in self.tools],
            "prompt_tokens": sum(span.prompt_tokens for span in self.llm),
            "completion_tokens": sum(span.completion_tokens for span in self.llm),
        }


# ---------------------------------------------------------------------------
#  Хранилище
# ---------------------------------------------------------------------------
def _percentile(values: list[float], share: float) -> float:
    """Перцентиль без зависимостей (ближайший ранг)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(share * len(ordered)) - 1))
    return ordered[index]


class TelemetryStore:
    """Пишет прогоны в JSONL и считает сводку."""

    def __init__(self, path: str | os.PathLike[str] = DEFAULT_PATH, enabled: bool = True) -> None:
        self.path = Path(path)
        if not self.path.is_absolute():
            self.path = PROJECT_ROOT / self.path
        self.enabled = enabled
        self._lock = threading.Lock()

    def append(self, trace: RunTrace) -> None:
        if not self.enabled:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(trace.to_dict(), ensure_ascii=False)
            with self._lock, self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            # Телеметрия не должна ронять задачу: молча теряем запись, но
            # оставляем след в логе один раз на ошибку.
            logger.warning(f"Телеметрия: не удалось записать прогон: {exc}")

    def runs(self, limit: int = DEFAULT_SUMMARY_LIMIT) -> list[dict[str, Any]]:
        """Последние прогоны (старые отбрасываются)."""
        if not self.path.exists():
            return []
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                lines = handle.readlines()[-limit:]
        except OSError:
            return []
        runs: list[dict[str, Any]] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                runs.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return runs

    def summary(self, limit: int = DEFAULT_SUMMARY_LIMIT) -> dict[str, Any]:
        """Сводка по последним прогонам: латентность, токены, успех шагов."""
        runs = self.runs(limit)
        if not runs:
            return {"runs": 0}

        llm = [span for run in runs for span in run.get("llm", [])]
        tools = [span for run in runs for span in run.get("tools", [])]
        durations = [float(run.get("duration_ms") or 0.0) for run in runs]
        ttfts = [float(span.get("ttft_ms") or 0.0) for span in llm if span.get("ttft_ms")]
        tool_times = [float(span.get("duration_ms") or 0.0) for span in tools]
        ok_tools = sum(1 for span in tools if span.get("ok"))
        models: dict[str, dict[str, float]] = {}
        for span in llm:
            name = str(span.get("model") or "?")
            bucket = models.setdefault(
                name, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
            )
            bucket["calls"] += 1
            bucket["prompt_tokens"] += int(span.get("prompt_tokens") or 0)
            bucket["completion_tokens"] += int(span.get("completion_tokens") or 0)
        return {
            "runs": len(runs),
            "ok_runs": sum(1 for run in runs if run.get("ok")),
            "duration_ms": {
                "p50": round(_percentile(durations, 0.5), 1),
                "p95": round(_percentile(durations, 0.95), 1),
                "max": round(max(durations), 1),
            },
            "llm_calls": len(llm),
            "ttft_ms": {
                "p50": round(_percentile(ttfts, 0.5), 1),
                "p95": round(_percentile(ttfts, 0.95), 1),
            },
            "tokens": {
                "prompt": sum(int(span.get("prompt_tokens") or 0) for span in llm),
                "completion": sum(int(span.get("completion_tokens") or 0) for span in llm),
            },
            "tools": {
                "calls": len(tools),
                "ok": ok_tools,
                "success_rate": round(ok_tools / len(tools), 3) if tools else 1.0,
                "p50_ms": round(_percentile(tool_times, 0.5), 1),
                "p95_ms": round(_percentile(tool_times, 0.95), 1),
            },
            "models": models,
        }


#: глобальное хранилище: настраивается фабрикой, работает и без явной настройки
STORE = TelemetryStore()

_CURRENT: ContextVar[RunTrace | None] = ContextVar("nemus_telemetry_run", default=None)


def configure(enabled: bool = True, path: str | os.PathLike[str] = DEFAULT_PATH) -> None:
    """Применяет настройки ``telemetry`` из конфига."""
    STORE.enabled = bool(enabled)
    STORE.path = Path(path) if Path(path).is_absolute() else PROJECT_ROOT / Path(path)


def current() -> RunTrace | None:
    """Текущий прогон (None — код вне агентской задачи)."""
    return _CURRENT.get()


@contextmanager
def trace_run(label: str = "задача", session: str = "") -> Iterator[RunTrace]:
    """Открывает прогон и сохраняет его при выходе (даже при ошибке)."""
    trace = RunTrace(label=label, session=session)
    token = _CURRENT.set(trace)
    try:
        yield trace
    except Exception as exc:
        trace.ok = False
        trace.error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _CURRENT.reset(token)
        STORE.append(trace)


def record_llm(span: LLMSpan) -> None:
    trace = current()
    if trace is not None:
        trace.add_llm(span)


def record_tool(span: ToolSpan) -> None:
    trace = current()
    if trace is not None:
        trace.add_tool(span)


def format_summary(summary: dict[str, Any]) -> str:
    """Человекочитаемая сводка для лога/консоли."""
    if not summary.get("runs"):
        return "Телеметрия: прогонов пока нет."
    duration = summary["duration_ms"]
    ttft = summary["ttft_ms"]
    tools = summary["tools"]
    tokens = summary["tokens"]
    return (
        f"Телеметрия: прогонов {summary['runs']} (успешных {summary['ok_runs']}), "
        f"время p50 {duration['p50']} мс / p95 {duration['p95']} мс, "
        f"TTFT p50 {ttft['p50']} мс, "
        f"токены вход {tokens['prompt']} / выход {tokens['completion']}, "
        f"инструменты {tools['ok']}/{tools['calls']} успешно "
        f"(p50 {tools['p50_ms']} мс, p95 {tools['p95_ms']} мс)"
    )
