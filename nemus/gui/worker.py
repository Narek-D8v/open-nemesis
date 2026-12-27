"""Фоновое выполнение агента: поток + события для GUI."""

from __future__ import annotations

import threading
from typing import Any

from PySide6.QtCore import QThread, Signal

from nemus.core.agent import Agent, AgentEvent
from nemus.core.tools.base import Tool


class AgentWorker(QThread):
    """Выполняет :meth:`Agent.run` в отдельном потоке, транслируя события в GUI."""

    event = Signal(object)  # AgentEvent
    confirm_requested = Signal(object)  # (Tool, dict)
    question_requested = Signal(object)  # (question, options)
    finished_run = Signal()

    def __init__(
        self,
        agent: Agent,
        text: str,
        parent: Any = None,
        images: list[str] | None = None,
    ) -> None:
        super().__init__(parent)
        self.agent = agent
        self.text = text
        #: data URL изображений из буфера обмена (vision-вложение)
        self.images = list(images or [])
        self._confirm_ready = threading.Event()
        self._confirm_value = False
        self._confirm_args: dict[str, Any] | None = None
        self._question_ready = threading.Event()
        self._question_value = ""

    # --------------------------------------------- вызывается рабочим потоком
    def _request_confirmation(self, tool: Tool, args: dict[str, Any]) -> bool:
        self._confirm_ready.clear()
        self._confirm_value = False
        self._confirm_args = args
        self.confirm_requested.emit((tool, dict(args)))
        self._confirm_ready.wait()
        return self._confirm_value

    def _request_question(self, question: str, options: list[str]) -> str:
        """Спрашивает решение посреди работы и ждёт ответа из GUI."""
        self._question_ready.clear()
        self._question_value = ""
        self.question_requested.emit((question, list(options)))
        self._question_ready.wait()
        return self._question_value

    # --------------------------------------------- вызывается главным потоком
    def resolve_question(self, answer: str) -> None:
        self._question_value = str(answer or "")
        self._question_ready.set()

    def resolve_confirmation(
        self, allowed: bool, extra: dict[str, Any] | None = None
    ) -> None:
        """Разрешает подтверждение и добавляет выданные UI аргументы (токен)."""
        if allowed and extra and self._confirm_args is not None:
            self._confirm_args.update(extra)
        self._confirm_value = allowed
        self._confirm_ready.set()

    # ---------------------------------------------------------------- QThread
    def run(self) -> None:  # noqa: D102
        self.agent.confirm = self._request_confirmation
        self.agent.ask = self._request_question
        stop_event = None
        try:
            from nemus.core import shortcut_actions

            shortcut_actions.reset_stop()
            stop_event = shortcut_actions._stop_event
        except Exception:  # noqa: BLE001
            stop_event = None
        try:
            for agent_event in self.agent.run(
                self.text, images=self.images or None, stop=stop_event
            ):
                self.event.emit(agent_event)
        except Exception as exc:  # noqa: BLE001
            self.event.emit(AgentEvent(kind="error", error=str(exc)))
        finally:
            # callback живёт только пока идёт эта задача: не оставляем
            # ссылку на завершённый поток, иначе следующий вопрос из
            # другого запуска будет ждать событие, которое уже некому поднять
            self.agent.ask = None
            self.finished_run.emit()


__all__ = ["AgentWorker"]
