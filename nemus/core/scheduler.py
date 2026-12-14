"""Фоновый планировщик задач: интервалы, «каждый день в HH:MM», разово.

Отличие от автопилота: автопилот реагирует на события (ошибка в логе, мало
места), а планировщик запускает полноценную задачу агента по расписанию и без
пинга из чата — утренняя сводка, проверка сайта каждые 30 минут, напоминание.

Задачи хранятся в JSON, переживают рестарт, выполняются в отдельном пуле
потоков (агент синхронный), с ограничением параллелизма и повтором при
падении. Результат отдаётся уведомлением через ``notifier``.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from nemus.config import PROJECT_ROOT
from nemus.utils.logger import logger

#: предел длины запроса задачи: это не место для простыни на 100 КБ
MAX_PROMPT_CHARS = 8000


@dataclass
class ScheduledTask:
    """Одна задача по расписанию."""

    id: str
    prompt: str
    #: 0 — общий чат владельца; иначе конкретный chat_id
    chat_id: int = 0
    title: str = ""
    #: interval | daily | once
    kind: str = "interval"
    interval_minutes: int = 0
    #: для daily: «HH:MM» в локальном времени
    at: str = ""
    enabled: bool = True
    created_at: float = field(default_factory=time.time)
    next_run: float = 0.0
    last_run: float = 0.0
    last_status: str = ""
    last_error: str = ""
    run_count: int = 0
    retry_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "prompt": self.prompt,
            "chat_id": self.chat_id,
            "title": self.title,
            "kind": self.kind,
            "interval_minutes": self.interval_minutes,
            "at": self.at,
            "enabled": self.enabled,
            "created_at": self.created_at,
            "next_run": self.next_run,
            "last_run": self.last_run,
            "last_status": self.last_status,
            "last_error": self.last_error,
            "run_count": self.run_count,
            "retry_count": self.retry_count,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ScheduledTask":
        known = {name: raw[name] for name in cls.__dataclass_fields__ if name in raw}
        return cls(**known)


def next_daily(at: str, now: float | None = None) -> float:
    """Следующее наступление ``HH:MM`` (локальное время)."""
    hour, minute = (int(part) for part in at.split(":", 1))
    current = datetime.fromtimestamp(now if now is not None else time.time())
    target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= current:
        target += timedelta(days=1)
    return target.timestamp()


def next_interval(minutes: int, now: float | None = None) -> float:
    base = now if now is not None else time.time()
    return base + max(1, minutes) * 60.0


class Scheduler:
    """Хранит расписание, будит задачи и выполняет их в пуле потоков."""

    def __init__(
        self,
        config: Any,
        runner: Callable[[ScheduledTask], str] | None = None,
        notifier: Callable[[ScheduledTask, str], None] | None = None,
    ) -> None:
        cfg = getattr(config, "scheduler", None)
        self.enabled = bool(getattr(cfg, "enabled", True))
        path = Path(str(getattr(cfg, "state_file", "data/scheduler.json")))
        self.path = path if path.is_absolute() else PROJECT_ROOT / path
        self.poll_seconds = max(5, int(getattr(cfg, "poll_seconds", 20) or 20))
        self.max_parallel = max(1, int(getattr(cfg, "max_parallel", 1) or 1))
        self.max_minutes = max(0, int(getattr(cfg, "max_minutes", 30) or 0))
        self.retry_attempts = max(0, int(getattr(cfg, "retry_attempts", 1) or 0))
        self.retry_delay = max(1, int(getattr(cfg, "retry_delay_minutes", 10) or 10)) * 60.0
        self.runner = runner
        self.notifier = notifier
        self.tasks: list[ScheduledTask] = []
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pool: ThreadPoolExecutor | None = None
        self._running: set[str] = set()
        self._futures: dict[str, Future[Any]] = {}
        self._load()

    # ------------------------------------------------------------- хранилище
    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        items = raw.get("tasks") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return
        for entry in items:
            try:
                self.tasks.append(ScheduledTask.from_dict(entry))
            except (TypeError, ValueError):
                continue

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    {"tasks": [task.to_dict() for task in self.tasks]},
                    ensure_ascii=False,
                    indent=1,
                ),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
        except OSError as exc:
            logger.warning(f"Планировщик: не удалось сохранить расписание: {exc}")

    # ---------------------------------------------------------------- задачи
    def add(
        self,
        prompt: str,
        *,
        interval_minutes: int = 0,
        at: str = "",
        once: bool = False,
        chat_id: int = 0,
        title: str = "",
    ) -> ScheduledTask:
        """Добавляет задачу. ``at`` важнее интервала, интервал важнее «разово»."""
        text = (prompt or "").strip()[:MAX_PROMPT_CHARS]
        if not text:
            raise ValueError("Пустая задача.")
        kind = "daily" if at else ("interval" if interval_minutes > 0 else "once")
        now = time.time()
        if kind == "daily":
            next_run = next_daily(at, now)
        elif kind == "interval":
            next_run = next_interval(interval_minutes, now)
        else:
            next_run = now
        task = ScheduledTask(
            id=uuid.uuid4().hex[:10],
            prompt=text,
            chat_id=int(chat_id or 0),
            title=(title or text[:60]).strip(),
            kind=kind,
            interval_minutes=int(interval_minutes if kind == "interval" else 0),
            at=at if kind == "daily" else "",
            created_at=now,
            next_run=next_run,
        )
        with self._lock:
            self.tasks.append(task)
            self._save()
        logger.info(
            f"Планировщик: добавлена задача {task.id} «{task.title}» "
            f"({kind}, следующий запуск {datetime.fromtimestamp(next_run):%d.%m %H:%M})"
        )
        return task

    def cancel(self, task_id: str) -> bool:
        with self._lock:
            before = len(self.tasks)
            self.tasks = [task for task in self.tasks if task.id != task_id]
            if len(self.tasks) == before:
                return False
            self._save()
        return True

    def list(self) -> list[ScheduledTask]:
        with self._lock:
            return [task for task in self.tasks if task.enabled]

    def find(self, task_id: str) -> ScheduledTask | None:
        with self._lock:
            for task in self.tasks:
                if task.id == task_id:
                    return task
        return None

    # ------------------------------------------------------------- выполнение
    def start(self) -> bool:
        if not self.enabled or self._thread is not None:
            return False
        self._pool = ThreadPoolExecutor(
            max_workers=self.max_parallel, thread_name_prefix="nemus-schedule"
        )
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="nemus-scheduler", daemon=True
        )
        self._thread.start()
        logger.info(
            f"Планировщик: запущен, задач {len(self.list())}, "
            f"проверка каждые {self.poll_seconds} с"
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
                logger.exception("Планировщик: ошибка цикла")

    def due(self, now: float | None = None) -> list[ScheduledTask]:
        moment = now if now is not None else time.time()
        with self._lock:
            return [
                task
                for task in self.tasks
                if task.enabled
                and task.next_run
                and task.next_run <= moment
                and task.id not in self._running
            ]

    def tick(self, now: float | None = None) -> list[str]:
        """Запускает созревшие задачи, возвращает их id (для тестов)."""
        launched: list[str] = []
        for task in self.due(now):
            if self._pool is None:
                # без пула (тесты/ручной запуск) выполняем последовательно
                self.execute(task)
                launched.append(task.id)
                continue
            with self._lock:
                self._running.add(task.id)
                future = self._pool.submit(self._execute_safely, task)
                self._futures[task.id] = future
            launched.append(task.id)
        return launched

    def run_now(self, task_id: str) -> bool:
        task = self.find(task_id)
        if task is None:
            return False
        self.execute(task)
        return True

    def _execute_safely(self, task: ScheduledTask) -> None:
        try:
            self.execute(task)
        finally:
            with self._lock:
                self._running.discard(task.id)
                self._futures.pop(task.id, None)

    def execute(self, task: ScheduledTask) -> None:
        """Выполняет задачу один раз и планирует следующий запуск."""
        if self.runner is None:
            logger.warning("Планировщик: нет исполнителя задачи")
            return
        logger.info(f"Планировщик: запуск «{task.title}» ({task.id})")
        started = time.perf_counter()
        try:
            result = self.runner(task) or ""
            with self._lock:
                task.last_status = "ok"
                task.last_error = ""
                task.retry_count = 0
            if self.notifier is not None:
                try:
                    self.notifier(task, result)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"Планировщик: уведомление не отправлено: {exc}")
            logger.info(
                f"Планировщик: «{task.title}» готова за "
                f"{time.perf_counter() - started:.1f} с"
            )
        except Exception as exc:  # noqa: BLE001
            message = f"{type(exc).__name__}: {exc}"
            with self._lock:
                task.last_status = "error"
                task.last_error = message[:500]
            logger.warning(f"Планировщик: «{task.title}» упала: {message}")
        finally:
            with self._lock:
                task.last_run = time.time()
                task.run_count += 1
                self._schedule_next(task)
                self._save()

    def _schedule_next(self, task: ScheduledTask) -> None:
        now = time.time()
        if task.last_status == "error" and task.retry_count < self.retry_attempts:
            task.retry_count += 1
            task.next_run = now + self.retry_delay
            return
        task.retry_count = 0
        if task.kind == "once":
            task.enabled = False
            task.next_run = 0.0
            return
        if task.kind == "daily":
            task.next_run = next_daily(task.at, now)
        else:
            # Отсчёт от последнего запуска: без дрейфа и без повторов в ту же
            # секунду, если задача выполнилась дольше интервала.
            base = max(task.last_run, now - task.interval_minutes * 60.0)
            task.next_run = next_interval(task.interval_minutes, base)

    # ------------------------------------------------------------------ сводка
    def describe(self) -> str:
        tasks = self.list()
        if not tasks:
            return "Задач по расписанию нет."
        lines = ["Задачи по расписанию:"]
        for task in tasks:
            when = (
                datetime.fromtimestamp(task.next_run).strftime("%d.%m %H:%M")
                if task.next_run
                else "—"
            )
            schedule = (
                f"каждые {task.interval_minutes} мин"
                if task.kind == "interval"
                else f"ежедневно в {task.at}"
                if task.kind == "daily"
                else "разово"
            )
            status = f", последний: {task.last_status}" if task.last_status else ""
            lines.append(
                f"• {task.id} — {task.title} ({schedule}, дальше {when}{status})"
            )
        return "\n".join(lines)
