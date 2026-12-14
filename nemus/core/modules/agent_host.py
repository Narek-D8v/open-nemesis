"""Хост агентских процессов модулей.

Модуль — это не только воркер среды, но и собственный агентский контур.
Ядро не содержит кода конкретного модуля: оно запускает отдельный процесс
``nemus.core.modules.agent_worker``, передаёт ему события из манифеста и
разрешает вызывать только объявленные инструменты модуля. Вся политика
(промпты, auth, память) лежит в ``module.yaml`` рядом с модулем.

Границы изоляции:

- агент живёт в своём процессе и падает/перезапускается отдельно от ядра;
- у него нет реестра инструментов ядра — только RPC-прокси с белым списком
  ``agent.tool_prefix``;
- у него своя БД памяти, он не видит историю Telegram/GUI;
- ответ в среду уходит только через объявленный ``reply_tool``.
"""

from __future__ import annotations

import os
import queue
import sys
import threading
from typing import TYPE_CHECKING, Any

from nemus.config import PROJECT_ROOT
from nemus.core.modules.transport import StdioJsonRpcTransport
from nemus.core.tools.base import ToolResult
from nemus.utils.logger import logger

if TYPE_CHECKING:
    from nemus.core.modules.events import ModuleEvent
    from nemus.core.modules.manager import ModuleManager

#: сколько событий держим в очереди на модуль; старые отбрасываются
QUEUE_LIMIT = 32
#: таймаут запуска агентского процесса: импорт ядра и модели не мгновенный
STARTUP_TIMEOUT = 60.0


class ModuleAgentHost:
    """Держит по одному агентскому процессу на модуль с ``agent.enabled``."""

    def __init__(self, manager: "ModuleManager") -> None:
        self._manager = manager
        self._lock = threading.RLock()
        self._queues: dict[str, queue.Queue[Any]] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._transports: dict[str, StdioJsonRpcTransport] = {}
        self._stopped: set[str] = set()
        self._closed = False
        self._unsubscribe = manager.subscribe(self._on_event)

    # ------------------------------------------------------------- события
    def _on_event(self, event: "ModuleEvent") -> None:
        manifest = self._manager.manifest(event.module_id)
        if manifest is None or not manifest.agent.enabled:
            return
        if event.name not in manifest.agent.events:
            return
        if not self._manager.enabled(event.module_id):
            return
        self._enqueue(event.module_id, event)

    def _enqueue(self, module_id: str, event: "ModuleEvent") -> None:
        with self._lock:
            if self._closed:
                return
            self._stopped.discard(module_id)
            queue_ = self._queues.get(module_id)
            if queue_ is None:
                queue_ = queue.Queue(maxsize=QUEUE_LIMIT)
                self._queues[module_id] = queue_
                thread = threading.Thread(
                    target=self._loop,
                    args=(module_id, queue_),
                    name=f"module-{module_id}-agent",
                    daemon=True,
                )
                self._threads[module_id] = thread
                thread.start()
        try:
            queue_.put_nowait(event)
        except queue.Full:
            # среда шумит быстрее, чем агент отвечает: свежие события важнее
            try:
                queue_.get_nowait()
            except queue.Empty:
                pass
            try:
                queue_.put_nowait(event)
            except queue.Full:
                pass

    def _loop(self, module_id: str, queue_: queue.Queue[Any]) -> None:
        while True:
            item = queue_.get()
            if item is None:
                return
            with self._lock:
                if self._closed or module_id in self._stopped:
                    continue
            transport = self._ensure(module_id)
            if transport is None:
                continue
            try:
                transport.notify(
                    "event", {"name": item.name, "data": item.data}
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    f"Модуль {module_id}: агент не принял событие"
                )
                self._drop(module_id)

    # ------------------------------------------------------------ процесс
    def _ensure(self, module_id: str) -> StdioJsonRpcTransport | None:
        with self._lock:
            if self._closed or module_id in self._stopped:
                return None
            transport = self._transports.get(module_id)
            if transport is not None and transport.healthy():
                return transport
            if transport is not None:
                self._transports.pop(module_id, None)
                try:
                    transport.stop()
                except Exception:  # noqa: BLE001
                    logger.debug(
                        f"Модуль {module_id}: остановка старого агента",
                        exc_info=True,
                    )

        manifest = self._manager.manifest(module_id)
        if manifest is None or not manifest.agent.enabled:
            return None
        if not self._manager.enabled(module_id):
            return None

        # Конфиг передаётся снимком, а не путём: агентский процесс должен
        # работать с тем же конфигом, что и ядро (включая CLI/env). Секции с
        # токенами Telegram/Web App/Spotify агенту модуля не нужны.
        config_data = self._manager.config.model_dump(mode="json")
        for section in ("telegram", "server", "spotify", "voice"):
            config_data.pop(section, None)
        payload = {
            "module_id": module_id,
            "agent": manifest.agent.model_dump(mode="json"),
            "module_config": dict(
                self._manager.module_config(module_id) or {}
            ),
            "tools": [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                    "timeout": tool.timeout,
                }
                for tool in manifest.tools
            ],
            "config": config_data,
        }
        # Конфиг передаётся снимком, но токены Hugging Face живут только в
        # окружении — без них локальная модель не скачается.
        env = {
            key: os.environ[key]
            for key in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN")
            if os.environ.get(key)
        }
        transport = StdioJsonRpcTransport(
            module_id=f"{module_id}-agent",
            command=[
                sys.executable,
                "-m",
                "nemus.core.modules.agent_worker",
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            request_timeout=30.0,
            startup_timeout=STARTUP_TIMEOUT,
            shutdown_timeout=10.0,
            initialize=payload,
            on_request=lambda method, params: self._handle_request(
                module_id, method, params
            ),
            on_log=lambda line: logger.info(
                f"Модуль {module_id} (агент): {line}"
            ),
        )
        try:
            transport.start()
        except Exception:  # noqa: BLE001
            logger.exception(
                f"Модуль {module_id}: агентский процесс не запустился"
            )
            return None

        with self._lock:
            if self._closed or module_id in self._stopped:
                try:
                    transport.stop()
                except Exception:  # noqa: BLE001
                    pass
                return None
            self._transports[module_id] = transport
        logger.info(f"Модуль {module_id}: агентский процесс запущен")
        return transport

    def _drop(self, module_id: str) -> None:
        with self._lock:
            transport = self._transports.pop(module_id, None)
        if transport is not None:
            try:
                transport.stop()
            except Exception:  # noqa: BLE001
                logger.debug(
                    f"Модуль {module_id}: остановка агента", exc_info=True
                )

    # -------------------------------------------------------- RPC от агента
    def _handle_request(
        self, module_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        manifest = self._manager.manifest(module_id)
        if manifest is None or not self._manager.enabled(module_id):
            return {"ok": False, "content": "модуль выключен"}
        agent = manifest.agent

        if method == "tool.invoke":
            name = str(params.get("tool") or "")
            args = params.get("args")
            if not isinstance(args, dict):
                args = {}
            if not name.startswith(agent.tool_prefix):
                return {
                    "ok": False,
                    "content": f"инструмент {name!r} вне изоляции модуля",
                }
            if name not in manifest.tool_names():
                return {
                    "ok": False,
                    "content": f"модуль не объявляет инструмент {name!r}",
                }
            result = self._execute(name, args)
            return _result_dict(result)

        if method == "reply":
            text = str(params.get("text") or "").strip()
            text = text[: agent.max_reply_chars]
            if not text:
                return {"ok": False, "content": "пустой ответ"}
            result = self._execute(agent.reply_tool, {"text": text})
            return _result_dict(result)

        if method == "status":
            if not agent.status_tool:
                return {"ok": False, "content": "снимок не объявлен"}
            result = self._execute(agent.status_tool, {})
            return _result_dict(result)

        raise ValueError(f"неизвестный метод агента: {method!r}")

    def _execute(self, name: str, args: dict[str, Any]) -> ToolResult:
        registry = self._manager.registry
        if registry is None:
            return ToolResult.failure("реестр инструментов недоступен")
        return registry.execute(name, args)

    # ------------------------------------------------------------ остановка
    def stop(self, module_id: str) -> None:
        """Останавливает агент модуля (модуль выключен или остановлен)."""
        with self._lock:
            self._stopped.add(module_id)
            queue_ = self._queues.pop(module_id, None)
            thread = self._threads.pop(module_id, None)
            transport = self._transports.pop(module_id, None)
        if queue_ is not None:
            try:
                queue_.put_nowait(None)
            except queue.Full:
                try:
                    queue_.get_nowait()
                    queue_.put_nowait(None)
                except queue.Empty:
                    pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        if transport is not None:
            try:
                transport.stop()
            except Exception:  # noqa: BLE001
                logger.debug(
                    f"Модуль {module_id}: ошибка остановки агента",
                    exc_info=True,
                )

    def close(self) -> None:
        try:
            self._unsubscribe()
        except Exception:  # noqa: BLE001
            pass
        with self._lock:
            self._closed = True
            module_ids = list(self._queues)
        for module_id in module_ids:
            self.stop(module_id)
        with self._lock:
            self._queues.clear()
            self._threads.clear()
            self._transports.clear()


def _result_dict(result: ToolResult) -> dict[str, Any]:
    """Только то, что нужно агенту: данные могут быть несериализуемыми."""
    return {"ok": bool(result.ok), "content": str(result.content)}


__all__ = ["ModuleAgentHost", "QUEUE_LIMIT", "STARTUP_TIMEOUT"]
