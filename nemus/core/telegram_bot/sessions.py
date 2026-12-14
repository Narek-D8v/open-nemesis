"""Диалоги, контексты и вложения каждого чата."""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from nemus.core.agent import Agent
from nemus.utils.logger import logger

from .state import ATTACHMENT_CONTEXT_TTL, _current_session


@dataclass
class ChatSession:
    """Всё состояние одного Telegram-чата: свой агент, память и блокировки."""


    chat_id: int
    memory: Any = None
    agent: Any = None
    session_id: int = 0
    task_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    inbox_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    agent_lock: threading.Lock = field(default_factory=threading.Lock)
    #: поток, который сейчас держит agent_lock: если он умер, замок
    #: освобождается сам, иначе бот навсегда говорит «дождись задачи»
    lock_owner: threading.Thread | None = None
    waiting: int = 0
    pending: dict[str, tuple[asyncio.Future, str]] = field(default_factory=dict)
    pending_asks: dict[str, tuple[asyncio.Future, str, list[str]]] = field(
        default_factory=dict
    )
    pending_attachments: dict[
        tuple[int, int], tuple[str, list[str], float, int | None, int | None]
    ] = field(default_factory=dict)
    brainstorm: dict[str, Any] = field(default_factory=dict)
    settings_message: int | None = None
    settings_pending: tuple[str, str, int | None, int] | None = None
    last_task: tuple[str, list[str] | None, int | None, int | None] | None = None
    last_task_id: int = 0
    task_seq: int = 0
    task_sources: tuple[int | None, str] | None = None
    stop_event: threading.Event | None = None
    current_task_id: int | None = None
    current_task_chat: int | None = None
    current_user_id: int | None = None
    current_message_id: int | None = None
    reaction_set: bool = False
    draft_id: int | None = None
    draft_chat_id: int | None = None
    active_progress: Any = None
    active_context: dict[str, Any] | None = None
    stop_note_task: asyncio.Task | None = None
    agent_thread: threading.Thread | None = None
    hints_shown: bool = False
    hints_muted: bool = False
    download_rows: dict[tuple[int, str], str] = field(default_factory=dict)
    base_system_suffix: str = ""
    base_notes_file: str = ""


class SessionsMixin:
    # -------------------------------------------------- состояние по чатам
    def _ensure_sessions(self) -> dict[int, ChatSession]:
        sessions = getattr(self, "_sessions", None)
        if sessions is None:
            sessions = {}
            self._sessions = sessions
        return sessions


    def _session_for(self, chat_id: int) -> ChatSession:
        """Лениво создаёт независимую сессию чата (живёт до рестарта)."""
        chat_id = int(chat_id)
        sessions = self._ensure_sessions()
        session = sessions.get(chat_id)
        if session is not None:
            return session
        session = ChatSession(chat_id=chat_id)
        sessions[chat_id] = session
        # Эти словари уже ключуются по chat_id, поэтому общий доступ безопасен.
        session.pending = getattr(self, "_pending", {})
        session.pending_asks = getattr(self, "_pending_asks", {})
        session.pending_attachments = getattr(self, "_pending_attachments", {})
        session.brainstorm = getattr(self, "_brainstorm", {})
        session.settings_message = getattr(self, "_settings_message", {})
        session.settings_pending = getattr(self, "_settings_pending", {})
        session.download_rows = getattr(self, "_download_rows", {})
        session.task_seq = int(getattr(self, "_task_seq", {}).get(chat_id, 0) or 0)
        session.last_task = getattr(self, "_last_tasks", {}).get(chat_id)
        session.last_task_id = int(
            getattr(self, "_last_task_ids", {}).get(chat_id, 0) or 0
        )
        session.memory = self._make_session_memory(chat_id)
        session.agent = self._make_session_agent(chat_id, session.memory)
        self.agent = session.agent  # зеркало «последнего тронутого» чата
        return session


    def _make_session_memory(self, chat_id: int) -> Any:
        injected = getattr(self, "memory", None)
        if not hasattr(self, "_default_memory"):
            return injected  # ручная сборка бота в тесте
        default = getattr(self, "_default_memory", None)
        if injected is not None and injected is not default:
            return injected  # тестовая подмена
        try:
            from pathlib import Path

            from nemus.core.memory import Memory


            database = getattr(getattr(self, "config", None), "memory", None)
            path = Path(getattr(database, "database", "") or "data/nemus.db")
            return Memory(path.with_name("telegram.db"))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: отдельная память чата {chat_id} недоступна: {exc}")
            return injected


    def _make_session_agent(self, chat_id: int, memory: Any) -> Any:
        injected = getattr(self, "agent", None)
        if not hasattr(self, "_default_agent"):
            return injected  # ручная сборка бота в тесте
        default = getattr(self, "_default_agent", None)
        sessions = self._ensure_sessions()
        known = any(injected is item.agent for item in sessions.values())
        if injected is not None and injected is not default and not known:
            return injected  # тестовая подмена


        suffix = self._system_suffix() if callable(getattr(self, "_system_suffix", None)) else ""
        return Agent(
            config=self.config,
            llm=self.core.llm,
            registry=self.core.registry,
            permissions=self.core.permissions,
            confirm=self._confirm,
            memory=memory,
            system_suffix=suffix,
            ask=self._ask_user,
            modules=getattr(self.core, "modules", None),
            max_steps=int(getattr(self.cfg, "max_steps", 30) or 30),
        )


    def _task_lock_for(self, chat_id: int) -> asyncio.Lock:
        chat_id = int(chat_id)
        lock = getattr(self, "_task_lock", None)
        session = self._ensure_sessions().get(chat_id)
        if session is not None:
            # Совместимость со старыми тестами: если глобальный лок уже занят
            # задачей этого чата, используем именно его.
            legacy_chat = getattr(self, "_legacy_task_lock_chat", None)
            if (
                lock is not None
                and lock.locked()
                and (legacy_chat is None or int(legacy_chat) == chat_id)
                and not session.task_lock.locked()
            ):
                session.task_lock = lock
                self._legacy_task_lock_chat = chat_id
            return session.task_lock
        if lock is None:
            lock = asyncio.Lock()
            self._task_lock = lock
        return lock


    def _session_for_call(self, user_id: int) -> ChatSession | None:
        """Сессия голосового звонка — та, где пользователь говорил в чате."""
        chat_id = 0
        if user_id:
            try:
                chat_id = int(
                    self._user_store().profile(int(user_id)).get("last_chat_id") or 0
                )
            except (OSError, ValueError, AttributeError):
                chat_id = 0
        if not chat_id:
            chat_id = int(getattr(self, "_notify_chat_id", 0) or 0)
        if not chat_id:
            return None
        return self._session_for(chat_id)


    def _current_session(self) -> ChatSession | None:
        session = _current_session.get()
        if session is not None:
            return session
        chat_id = getattr(self, "_chat_id", None)
        if chat_id is None:
            return None
        return self._ensure_sessions().get(int(chat_id))


    def _state(self, name: str) -> Any:
        """Читает состояние задачи из сессии, с fallback на старые поля."""
        session = self._current_session()
        if session is not None:
            value = getattr(session, name, None)
            if value is not None:
                return value
        return getattr(self, f"_{name}", None)


    def _stop_event_for(self, chat_id: int | None) -> Any:
        session = self._ensure_sessions().get(int(chat_id)) if chat_id else None
        if session is not None and session.stop_event is not None:
            return session.stop_event
        return getattr(self, "_stop_event", None)


    def _session_key(self, chat_id: int) -> str:
        """Ключ meta с session_id для конкретного Telegram-чата."""
        return f"telegram_session:{chat_id}"


    def _prepare_session(self, chat_id: int) -> None:
        """Открывает сохранённый диалог в сессии этого чата (или создаёт её)."""
        session = self._session_for(chat_id)
        memory = session.memory or getattr(self, "memory", None)
        agent = session.agent or getattr(self, "agent", None)
        if memory is None or agent is None:
            return
        key = self._session_key(chat_id)
        raw = memory.get_meta(key)
        try:
            session_id = int(raw) if raw else 0
        except (TypeError, ValueError):
            session_id = 0
        if session_id:
            try:
                agent.switch_session(session_id)
                session.session_id = session_id
                self.agent = agent
                return
            except ValueError:
                logger.info(
                    f"Telegram: сессия {session_id} для чата {chat_id} "
                    "не найдена — создаю новую"
                )
        session_id = agent.new_session(f"Telegram {chat_id}")
        memory.set_meta(key, str(session_id))
        session.session_id = session_id
        self.agent = agent


    @staticmethod
    def _context_title(chat_id: int) -> str:
        """Название контекста, по которому видно, какому чату он принадлежит."""
        return f"Telegram {int(chat_id)}"


    def _contexts_for_chat(self, chat_id: int) -> list[dict[str, Any]]:
        """Контексты только этого чата (свежие первыми)."""
        session = self._session_for(chat_id)
        memory = session.memory or getattr(self, "memory", None)
        if memory is None:
            return []
        title = self._context_title(chat_id)
        try:
            rows = memory.list_sessions(limit=200)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: контексты чата {chat_id} не прочитаны: {exc}")
            return []
        return [row for row in rows if str(row.get("title") or "") == title]


    def _switch_context(self, chat_id: int, session_id: int) -> tuple[bool, str]:
        """Переключает контекст чата; возвращает (успех, текст для человека)."""
        chat_id = int(chat_id)
        session_id = int(session_id)
        session = self._session_for(chat_id)
        if self._task_lock_for(chat_id).locked():
            return False, "Сначала дождись завершения текущей задачи."
        memory = session.memory or getattr(self, "memory", None)
        agent = session.agent or getattr(self, "agent", None)
        if memory is None or agent is None:
            return False, "Контексты пока недоступны."
        try:
            title = memory.session_title(session_id)
        except Exception:  # noqa: BLE001
            title = ""
        if title != self._context_title(chat_id):
            return False, "Этот контекст принадлежит другому чату."
        if session_id == session.session_id:
            return True, "Этот контекст уже открыт."
        try:
            agent.switch_session(session_id)
        except ValueError:
            return False, "Контекст уже удалён — обнови список /contexts."
        memory.set_meta(self._session_key(chat_id), str(session_id))
        session.session_id = session_id
        self.agent = agent
        self._brainstorm.pop(chat_id, None)
        self._clear_pending_attachments(chat_id)
        self._last_tasks.pop(chat_id, None)
        self._last_task_ids.pop(chat_id, None)
        getattr(self, "_task_sources", {}).pop(chat_id, None)
        return True, f"Открыт контекст #{session_id}."


    def _contexts_text(self, chat_id: int) -> str:
        rows = self._contexts_for_chat(chat_id)
        if not rows:
            return "Контекстов пока нет — напиши сообщение или создай /new."
        session = self._session_for(chat_id)
        active = session.session_id
        lines = ["Контексты этого чата", ""]
        for row in rows:
            mark = "✅" if int(row["id"]) == active else "▫️"
            date = str(row.get("updated_at") or "")
            try:
                date = datetime.fromisoformat(date).strftime("%d.%m %H:%M")
            except ValueError:
                date = date[:16].replace("T", " ")
            lines.append(
                f"{mark} #{int(row['id'])} · {int(row.get('messages') or 0)} сообщ. · {date}"
            )
        lines += ["", "Нажми кнопку ниже или отправь /contexts <id>."]
        return "\n".join(lines)


    def _contexts_markup(self, chat_id: int) -> Any | None:
        rows = self._contexts_for_chat(chat_id)
        if not rows:
            return None
        buttons = [
            (f"#{int(row['id'])} · {int(row.get('messages') or 0)} сообщ.", f"ctx:use:{int(row['id'])}")
            for row in rows[:10]
        ]
        return self._keyboard([[item] for item in buttons])


    def _new_session_for_chat(self, chat_id: int) -> None:
        """/new: новый диалог только для этого чата."""
        session = self._session_for(chat_id)
        memory = session.memory or getattr(self, "memory", None)
        agent = session.agent or getattr(self, "agent", None)
        if memory is None:
            if agent is not None:
                agent.reset()
            return
        session_id = agent.new_session(self._context_title(chat_id))
        memory.set_meta(self._session_key(chat_id), str(session_id))
        session.session_id = session_id
        self.agent = agent


    def _remember_pending_attachment(
        self,
        chat_id: int,
        text: str,
        images: list[str],
        at: float | None = None,
        *,
        message_id: int | None = None,
        user_id: int | None = None,
    ) -> None:
        """Запоминает вложение без подписи для конкретного чата.


        ``message_id`` — сообщение с кнопками, ``user_id`` — кто прислал
        файл. Они не дают старой кнопке забрать более новое вложение или
        чужой файл в общем чате.
        """
        self._pending_attachments[(chat_id, int(user_id or 0))] = (
            text,
            list(images),
            time.time() if at is None else at,
            message_id,
            user_id,
        )


    def _pending_attachment_key(
        self, chat_id: int, user_id: int | None
    ) -> tuple[int, int]:
        if user_id is not None:
            return (chat_id, int(user_id))
        # Совместимость со старыми вызовами без автора: берём самое свежее
        # вложение этого чата. Боевые пути всегда передают user_id.
        keys = [key for key in self._pending_attachments if key[0] == chat_id]
        if not keys:
            return (chat_id, 0)
        return max(keys, key=lambda key: self._pending_attachments[key][2])


    def _peek_pending_attachment(
        self, chat_id: int, user_id: int | None = None
    ) -> tuple[str, list[str]]:
        """Смотрит недавнее вложение автора, не забирая его."""
        key = self._pending_attachment_key(chat_id, user_id)
        item = self._pending_attachments.get(key)
        if item is None:
            return "", []
        text, images, at, _message_id, _user_id = item
        if time.time() - at > ATTACHMENT_CONTEXT_TTL:
            self._pending_attachments.pop(key, None)
            return "", []
        return text, list(images)


    def _pending_attachment_matches(
        self,
        chat_id: int,
        message_id: int | None,
        user_id: int | None,
    ) -> bool:
        """Относится ли живое вложение к этой кнопке и этому пользователю."""
        key = self._pending_attachment_key(chat_id, user_id)
        item = self._pending_attachments.get(key)
        if item is None:
            return False
        _text, _images, at, stored_message, stored_user = item
        if time.time() - at > ATTACHMENT_CONTEXT_TTL:
            self._pending_attachments.pop(key, None)
            return False
        if stored_message is not None and stored_message != message_id:
            return False
        if stored_user is not None and stored_user != user_id:
            return False
        return True


    def _take_pending_attachment(
        self, chat_id: int, user_id: int | None = None
    ) -> tuple[str, list[str]]:
        """Забирает недавнее вложение автора: текст и сами изображения."""
        text, images = self._peek_pending_attachment(chat_id, user_id)
        self._pending_attachments.pop(
            self._pending_attachment_key(chat_id, user_id), None
        )
        return text, images


    def _clear_pending_attachments(
        self, chat_id: int | None = None, user_id: int | None = None
    ) -> None:
        """Сбрасывает вложения: все, весь чат или одного автора в чате."""
        if chat_id is None:
            self._pending_attachments.clear()
        elif user_id is None:
            for key in [k for k in self._pending_attachments if k[0] == chat_id]:
                self._pending_attachments.pop(key, None)
        else:
            self._pending_attachments.pop(
                self._pending_attachment_key(chat_id, user_id), None
            )


    async def _cmd_new(self, update: Any, context: Any) -> None:
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        if self._task_lock_for(chat_id).locked():
            await update.message.reply_text(
                "⏳ Сначала дождись завершения текущей задачи — потом /new."
            )
            return
        self._brainstorm.pop(chat_id, None)
        self._clear_pending_attachments(chat_id)
        self._new_session_for_chat(chat_id)
        self._last_tasks.pop(chat_id, None)
        getattr(self, "_task_sources", {}).pop(chat_id, None)
        await update.message.reply_text(
            "🆕 Новый контекст создан. Старые доступны в /contexts."
        )


    async def _cmd_contexts(self, update: Any, context: Any) -> None:
        """/contexts — список контекстов чата; /contexts <id> — переключиться."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        try:
            self._prepare_session(chat_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: контекст чата {chat_id} не открыт: {exc}")
        args = [str(item) for item in (getattr(context, "args", None) or [])]
        if args and args[0].isdigit():
            ok, message = self._switch_context(chat_id, int(args[0]))
            await update.message.reply_text(message)
            if ok:
                await update.message.reply_text(
                    self._contexts_text(chat_id),
                    reply_markup=self._contexts_markup(chat_id),
                )
            return
        if args and args[0].lower() in {"new", "новый"}:
            self._new_session_for_chat(chat_id)
            await update.message.reply_text("🆕 Новый контекст создан.")
            return
        await update.message.reply_text(
            self._contexts_text(chat_id),
            reply_markup=self._contexts_markup(chat_id),
        )


    async def _on_context_callback(self, query: Any, data: str) -> None:
        """Кнопка контекста: ctx:use:<session_id>."""
        parts = data.split(":")
        if len(parts) != 3 or parts[1] != "use" or not parts[2].isdigit():
            await query.answer("Кнопка устарела")
            return
        message = getattr(query, "message", None)
        chat = getattr(message, "chat", None)
        chat_id = getattr(chat, "id", None)
        if chat_id is None:
            await query.answer("Не поняла, из какого это чата", show_alert=True)
            return
        ok, text = self._switch_context(int(chat_id), int(parts[2]))
        await query.answer(text, show_alert=not ok)
        if not ok:
            return
        try:
            await query.edit_message_text(
                self._contexts_text(int(chat_id)),
                reply_markup=self._contexts_markup(int(chat_id)),
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Telegram: список контекстов не обновлён: {exc}")

