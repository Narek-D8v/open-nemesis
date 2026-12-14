"""Строки загрузок моделей и файлов в прогрессе."""

from __future__ import annotations

import asyncio
from typing import Any

from nemus.core.download_events import (
    DownloadEvent,
    render_progress_bar,
    subscribe_download,
    unsubscribe_download,
)

from .state import _current_session


class DownloadsMixin:
    # -------------------------------------------------- прогресс загрузок
    @staticmethod
    def _model_to_download(event: Any) -> DownloadEvent:
        """Приводит legacy-событие GGUF к общей шине прогресса."""
        return DownloadEvent(
            kind="model",
            phase=getattr(event, "phase", "progress"),
            name=getattr(event, "name", "") or getattr(event, "filename", "модель"),
            done=getattr(event, "done", 0),
            total=getattr(event, "total", 0),
            path=getattr(event, "path", ""),
            message=getattr(event, "message", ""),
        )


    def _on_model_download_event(self, event: Any) -> None:
        """Событие загрузчика из чужого потока → в asyncio-цикл бота."""
        self._on_download_event(self._model_to_download(event))


    async def _update_model_download(self, event: Any) -> None:
        """Обратная совместимость: старый вызов теперь идёт через общую шину."""
        await self._update_download(self._model_to_download(event))


    def _on_download_event(self, event: DownloadEvent) -> None:
        """Событие загрузки из чужого потока → в asyncio-цикл бота."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._update_download(event), loop)
        except RuntimeError:
            pass


    @staticmethod
    def _download_line(event: DownloadEvent) -> str:
        """Одна строка статуса с полосой из 20 символов."""
        name = (event.name or "файл")[:90]
        if event.phase == "start":
            if event.kind == "model":
                return f"⬇️ Скачиваю модель {name}"
            return f"⬇️ {name}: {render_progress_bar(None)}"
        if event.phase == "done":
            if event.kind == "model":
                return f"✅ Модель скачана: {name}"
            return f"✅ {name}: {render_progress_bar(100)}"
        if event.phase == "cancelled":
            return f"⏹ {name}: загрузка отменена"
        if event.phase == "error":
            detail = (event.message or "ошибка загрузки")[:200]
            return f"⚠️ {name}: {detail}"
        from nemus.core.providers.hf_download import format_bytes


        bar = render_progress_bar(event.percent)
        if event.percent is None:
            return f"⬇️ {name}: {bar} ({format_bytes(event.done)})"
        return (
            f"⬇️ {name}: {bar} "
            f"({format_bytes(event.done)} / {format_bytes(event.total)})"
        )


    async def _update_download(self, event: DownloadEvent) -> None:
        """Обновляет прогресс в сообщении того чата, где идёт загрузка."""
        progress = None
        if event.task_id:
            mapped = getattr(self, "_download_chat_by_task", {}).get(event.task_id)
            if mapped:
                mapped_session = self._ensure_sessions().get(int(mapped))
                if mapped_session is not None:
                    progress = mapped_session.active_progress
        if progress is None:
            session = _current_session.get() or self._current_session()
            if session is not None:
                progress = session.active_progress
        if progress is None:
            progress = getattr(self, "_active_progress", None)
        if progress is None:
            return
        chat_id = getattr(progress, "chat_id", None)
        if chat_id is None:
            chat_id = self._chat_id or self._notify_chat_id or 0
        chat_id = int(chat_id)
        if event.task_id:
            getattr(self, "_download_chat_by_task", {})[event.task_id] = chat_id
        key = (chat_id, event.task_id or "model")
        rows = self._download_rows
        rows[key] = self._download_line(event)
        text = "\n".join(line for (cid, _), line in rows.items() if cid == chat_id)
        force = event.phase in {"done", "error", "cancelled"}
        await progress.download(text, force=force)
        if force:
            rows.pop(key, None)
            if event.task_id:
                getattr(self, "_download_chat_by_task", {}).pop(event.task_id, None)


    def _clear_download_rows(self, chat_id: int) -> None:
        """Убирает строки этого чата при закрытии задачи, даже без terminal-события."""
        rows = self._download_rows
        for key in [key for key in rows if key[0] == int(chat_id)]:
            rows.pop(key, None)
        mapping = getattr(self, "_download_chat_by_task", None)
        if mapping:
            for task_id, _owner in [
                item for item in mapping.items() if item[1] == int(chat_id)
            ]:
                mapping.pop(task_id, None)


    def _subscribe_download(self) -> None:
        """Подписывает работающий бот на общую шину (идемпотентно)."""
        if not self._download_token:
            self._download_token = subscribe_download(self._on_download_event)


    def _unsubscribe_download(self) -> None:
        """Снимает подписку с единой шины (идемпотентно)."""
        token = getattr(self, "_download_token", "")
        if token:
            unsubscribe_download(token)
            self._download_token = ""


    def _mask(self, text: str) -> str:
        """Убирает токен из текста ошибки, чтобы он не попал в лог и GUI."""
        token = (self.cfg.token or "").strip()
        return str(text).replace(token, "***") if token else str(text)

