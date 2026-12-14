"""Шина событий модулей: дебаунс, антифлуд и ограниченный буфер.

События приходят из потока-читателя транспорта. Здесь они фильтруются по
``ModuleEventSpec`` и передаются подписчикам в отдельном потоке: медленный
получатель (Telegram, GUI-мост) не должен задерживать чтение stdout воркера.
"""

from __future__ import annotations

import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, replace
from typing import Any, Callable

from nemus.core.modules.manifest import ModuleEventSpec
from nemus.utils.logger import logger

#: подписчик получает готовое событие; вызывается в потоке шины
Subscriber = Callable[["ModuleEvent"], None]


@dataclass(frozen=True)
class ModuleEvent:
    """Нормализованное событие среды."""

    module_id: str
    name: str
    data: dict[str, Any]
    received_at: float
    #: монотонный номер доставки: агент забирает только новые события
    seq: int = 0


class EventBus:
    """Фильтрует события и доставляет их подписчикам.

    - ``debounce_ms`` — серия событий одного имени склеивается в последнее;
    - ``min_interval_ms`` — не чаще одного события за интервал;
    - ``max_per_minute`` — жёсткий антифлуд;
    - ``drop_self`` — отбрасывает эхо собственных действий модуля.
    """

    def __init__(self, maxlen: int = 200) -> None:
        self._lock = threading.RLock()
        self._buffer: deque[ModuleEvent] = deque(maxlen=max(1, maxlen))
        self._subscribers: list[Subscriber] = []
        self._pending: dict[tuple[str, str], tuple[ModuleEvent, threading.Timer]] = {}
        self._last: dict[tuple[str, str], float] = {}
        self._window: dict[tuple[str, str], deque[float]] = {}
        self._closed = False
        self._seq = 0
        self._queue: queue.Queue[ModuleEvent | None] = queue.Queue()
        self._worker = threading.Thread(
            target=self._run, name="module-events", daemon=True
        )
        self._worker.start()

    # ------------------------------------------------------------- подписка
    def subscribe(self, callback: Subscriber) -> Callable[[], None]:
        with self._lock:
            if self._closed:
                return lambda: None
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                try:
                    self._subscribers.remove(callback)
                except ValueError:
                    pass

        return unsubscribe

    # ---------------------------------------------------------------- приём
    @staticmethod
    def _is_self(data: dict[str, Any]) -> bool:
        return bool(
            data.get("self") or data.get("own") or data.get("is_self")
        )

    def submit(self, event: ModuleEvent, spec: ModuleEventSpec) -> None:
        """Применяет фильтры и ставит событие в очередь доставки."""
        now = time.monotonic()
        key = (event.module_id, event.name)
        with self._lock:
            if self._closed:
                return
            if spec.drop_self and self._is_self(event.data):
                return
            if spec.max_per_minute > 0:
                window = self._window.setdefault(key, deque())
                cutoff = now - 60.0
                while window and window[0] < cutoff:
                    window.popleft()
                if len(window) >= spec.max_per_minute:
                    logger.debug(
                        f"Модуль {event.module_id}: событие {event.name} "
                        "отброшено антифлудом"
                    )
                    return
                window.append(now)
            if spec.min_interval_ms > 0:
                last = self._last.get(key)
                if last is not None and (now - last) * 1000 < spec.min_interval_ms:
                    return
            if spec.debounce_ms > 0:
                pending = self._pending.get(key)
                if pending is not None:
                    pending[1].cancel()
                timer = threading.Timer(
                    spec.debounce_ms / 1000.0, self._emit_pending, args=(key,)
                )
                timer.daemon = True
                self._pending[key] = (event, timer)
                timer.start()
                return
            self._last[key] = now
            self._deliver(event)

    def _emit_pending(self, key: tuple[str, str]) -> None:
        with self._lock:
            item = self._pending.pop(key, None)
            if item is None or self._closed:
                return
            event, _timer = item
            self._last[key] = time.monotonic()
            self._deliver(event)

    def _deliver(self, event: ModuleEvent) -> None:
        # буфер пополняется сразу, даже если подписчики ещё работают
        self._seq += 1
        event = replace(event, seq=self._seq)
        self._buffer.append(event)
        self._queue.put(event)

    def _run(self) -> None:
        while True:
            event = self._queue.get()
            try:
                if event is None:
                    return
                with self._lock:
                    subscribers = list(self._subscribers)
                for callback in subscribers:
                    try:
                        callback(event)
                    except (Exception, SystemExit):  # noqa: BLE001
                        logger.exception(
                            f"Модуль {event.module_id}: подписчик события упал"
                        )
            finally:
                self._queue.task_done()

    # -------------------------------------------------------------- запросы
    def recent(
        self, module_id: str | None = None, limit: int = 20
    ) -> list[ModuleEvent]:
        with self._lock:
            items = list(self._buffer)
        if module_id is not None:
            items = [item for item in items if item.module_id == module_id]
        return items[-max(1, limit):]

    def snapshot(
        self, since_seq: int = 0, limit: int = 10
    ) -> tuple[list[ModuleEvent], int]:
        """Новые события и текущий номер доставки — одной операцией."""
        with self._lock:
            items = [item for item in self._buffer if item.seq > since_seq]
            latest = self._seq
        return items[-max(1, limit):], latest

    def drop_module(self, module_id: str) -> None:
        """Отменяет отложенные дебаунсом события выключенного модуля."""
        with self._lock:
            for key in [key for key in self._pending if key[0] == module_id]:
                pending = self._pending.pop(key, None)
                if pending is not None:
                    pending[1].cancel()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for _event, timer in self._pending.values():
                timer.cancel()
            self._pending.clear()
        self._queue.put(None)
        self._worker.join(timeout=1.0)


__all__ = ["EventBus", "ModuleEvent", "Subscriber"]
