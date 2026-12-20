"""Команды справки, статуса, заметок, дневника и файлов."""

from __future__ import annotations

import asyncio
import html
import re
import threading
import time
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any

from nemus.core.diary import diary_access
from nemus.core.emotions import summary_html
from nemus.core.providers import Message
from nemus.core.telegram_commands import (
    command_detail_text,
    command_home_rows,
    command_home_text,
    search_commands,
)
from nemus.core.telegram_health import doctor_report, pc_report
from nemus.core.telegram_users import display_name
from nemus.core.telegram_ux import main_menu_rows, start_text
from nemus.core.todo import TodoList
from nemus.utils.logger import logger
from nemus.utils.redact import redact_secrets

from . import progress
from .state import _FAST_LINE_RE, _TOKEN_LINE_RE, _TOOL_LINE_RE
from .status import _note_line_text, _note_numbers


class CommandsMixin:
    # ------------------------------------------------------------- команды
    async def _cmd_start(self, update: Any, context: Any) -> None:
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        self._set_hint_muted(chat_id, False)
        self._mark_hint_shown(chat_id)
        await progress.start_message(
            self._app.bot,
            chat_id,
            start_text(self._names()[1], self._aliases(), self._hints_enabled),
            reply_to=update.message.message_id,
            reply_markup=self._keyboard(main_menu_rows(self._hints_enabled)),
        )


    async def _cmd_help(self, update: Any, context: Any) -> None:
        """Интерактивная справка: категории и карточки команд."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        hints = self._hints_active(chat_id)
        args = list(getattr(context, "args", None) or [])
        if args:
            text = command_detail_text(args[0])
            rows = [[("⬅️ Все команды", "ux:h")]] if hints else []
            if hints:
                rows.append([("📋 Примеры задач", "ux:examples")])
        else:
            text = command_home_text()
            rows = command_home_rows() if hints else []
        await progress.start_message(
            self._app.bot,
            chat_id,
            text,
            reply_to=update.message.message_id,
            reply_markup=self._keyboard(rows),
        )


    async def _cmd_id(self, update: Any, context: Any) -> None:
        user = update.effective_user
        await update.message.reply_text(
            f"Ваш ID: {user.id}\n"
            f"Username: @{user.username}" if user.username else f"Ваш ID: {user.id}"
        )


    def _status_text(self, chat_id: int | None = None) -> str:
        """Состояние бота и текущего диалога."""
        session = self._session_for(chat_id) if chat_id is not None else None
        if session is not None and not session.task_lock.locked():
            try:
                self._prepare_session(chat_id)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "Telegram: не удалось подготовить сессию для статуса "
                    f"{chat_id}"
                )
        uptime = time.monotonic() - (self.started_at or time.monotonic())
        hours, minutes = int(uptime // 3600), int(uptime % 3600 // 60)
        agent = session.agent if session is not None else getattr(self, "agent", None)
        busy = (
            "выполняю задачу"
            if (session is not None and session.current_task_id is not None)
            or getattr(self, "_chat_id", None)
            else "свободна"
        )
        history = getattr(agent, "history", [])
        turns = sum(1 for message in history if getattr(message, "role", "") == "user")
        summary = bool(getattr(agent, "_summary", ""))
        memory = session.memory if session is not None else getattr(self, "memory", None)
        if not summary and memory is not None:
            getter = getattr(memory, "get_summary", None)
            if callable(getter):
                try:
                    summary = bool(getter())
                except Exception:  # noqa: BLE001
                    summary = False
        if not self._hints_enabled:
            hints = "выключены"
        elif chat_id is not None and self._hint_muted(chat_id):
            hints = "включены (для этого чата выключены)"
        else:
            hints = "включены"
        return (
            f"**Состояние**\n"
            f"• модель: `{self.core.llm.model}`\n"
            f"• провайдер: {self.core.llm.provider}\n"
            f"• бот: @{self.username or '?'}\n"
            f"• работаю: {hours} ч {minutes} мин\n"
            f"• сейчас: {busy}\n"
            f"• диалог: {turns} реплик\n"
            f"• память: {'сжатая выжимка' if summary else 'обычная'}\n"
            f"• подсказки: {hints}"
        )


    def _history_excerpt(
        self, limit: int = 16, agent: Any | None = None
    ) -> str:
        """Короткий снимок диалога для субагента /btw."""
        rows: list[str] = []
        session = self._current_session()
        source = agent or (session.agent if session else None)
        source = source or getattr(self, "agent", None)
        history = getattr(source, "history", []) or []
        for message in history[-limit * 2 :]:
            role = getattr(message, "role", "")
            if role not in ("user", "assistant"):
                continue
            content = getattr(message, "content", "")
            if isinstance(content, list):
                content = " ".join(
                    str(block.get("text") or "")
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                )
            text = redact_secrets(str(content or "")).strip()
            if not text:
                continue
            who = "Пользователь" if role == "user" else "Немуся"
            if len(text) > 1200:
                text = text[:1200] + "…"
            rows.append(f"{who}: {text}")
        return "\n".join(rows[-limit:])


    def _todo_for_chat(self, chat_id: int) -> TodoList:
        """План этого чата, даже если основная задача идёт в другом."""
        session = self._session_for(chat_id)
        if not session.task_lock.locked():
            try:
                self._prepare_session(chat_id)
            except Exception:  # noqa: BLE001
                logger.exception("Telegram: не удалось открыть сессию для /todo")
        return session.agent.todo


    def _btw_context(self, chat_id: int) -> str:
        """Собирает задачу, план и недавний чат для вопроса /btw."""
        session = self._session_for(chat_id)
        active = session.active_context if session.task_lock.locked() else None
        parts: list[str] = []
        if active and active.get("chat_id") == chat_id:
            task = str(active.get("task") or "").strip()
            if task:
                parts.append("Текущая задача: " + task[:2000])
            history = str(active.get("history") or "").strip()
            if history:
                parts.append("Недавний диалог:\n" + history)
            todo = session.agent.todo.render().strip()
            if todo and "Плана пока нет" not in todo:
                parts.append(todo)
        else:
            memory = session.memory or getattr(self, "memory", None)
            rows: list[dict[str, Any]] = []
            todo = TodoList()
            if memory is not None:
                try:
                    sid = memory.get_meta(self._session_key(chat_id))
                    if sid:
                        rows = memory.session_messages(int(sid), limit=20)
                        todo.load(memory.get_meta(f"todo:{int(sid)}"))
                except (TypeError, ValueError, OSError):
                    rows = []
            history: list[str] = []
            for row in rows:
                if row.get("role") not in ("user", "assistant"):
                    continue
                text = redact_secrets(str(row.get("content") or "")).strip()
                if not text:
                    continue
                who = "Пользователь" if row.get("role") == "user" else "Немуся"
                if len(text) > 1200:
                    text = text[:1200] + "…"
                history.append(f"{who}: {text}")
            if history:
                parts.append("Недавний диалог:\n" + "\n".join(history[-16:]))
            plan = todo.render().strip()
            if plan and "Плана пока нет" not in plan:
                parts.append(plan)
        return "\n\n".join(parts)[:14000]


    def _btw_answer(self, chat_id: int, question: str) -> str:
        """Быстрый ответ отдельного субагента, без инструментов и очереди."""
        llm = getattr(self.core, "llm", None)
        if llm is None:
            raise RuntimeError("Модель не подключена.")
        context = self._btw_context(chat_id)
        system = (
            "Ты — быстрый субагент Немуси. Пользователь задаёт тебе отдельный "
            "вопрос по контексту чата, возможно, пока основная Немуся занята "
            "задачей. Отвечай только на вопрос, "
            "опираясь на контекст ниже; не выполняй задачу, не вызывай "
            "инструменты и не обещай действий. Если ответа в контексте нет, "
            "честно скажи об этом. Кратко: до 6 предложений, без вступлений. "
            "Отвечай на языке вопроса."
        )
        user = (
            ("КОНТЕКСТ ЧАТА:\n" + (context or "Контекста пока нет."))
            + "\n\nВОПРОС:\n"
            + question
        )
        response = llm.complete(
            [
                Message(role="system", content=system),
                Message(role="user", content=user),
            ],
            attempts=1,
            budget=25.0,
        )
        answer = redact_secrets(str(getattr(response, "content", "") or "")).strip()
        if not answer:
            raise RuntimeError("Субагент не вернул ответ.")
        return answer


    async def _cmd_wake(self, update: Any, context: Any) -> None:
        """Будит до утреннего ритуала: иначе она молчит до 09:30."""
        self._sleep_notices.pop(update.effective_chat.id, None)
        if self._rituals is not None:
            self._rituals.wake_up()
        await update.effective_message.reply_text("Проснулась. Что случилось?")


    async def _cmd_status(self, update: Any, context: Any) -> None:
        if not self._authorized(update):
            await self._deny(update)
            return
        await progress.start_message(
            self._app.bot,
            update.effective_chat.id,
            self._status_text(update.effective_chat.id),
            reply_to=update.message.message_id,
        )


    async def _cmd_stats(self, update: Any, context: Any) -> None:
        """`/stats` — расход токенов, ошибки и инструменты за сегодня."""
        if not self._authorized(update):
            await self._deny(update)
            return
        await progress.start_message(
            self._app.bot,
            update.effective_chat.id,
            self._stats_text(),
            reply_to=update.message.message_id,
        )


    async def _cmd_files(self, update: Any, context: Any) -> None:
        """`/files` — страница обмена большими файлами (своя папка)."""
        if not self._authorized(update):
            await self._deny(update)
            return
        user = getattr(update, "effective_user", None)
        user_id = int(getattr(user, "id", 0) or 0)
        url, https = self._files_url(user_id)
        if not url:
            await update.message.reply_text(
                "Страница файлов ещё не поднялась. Запусти бота и попробуй /files снова."
            )
            return
        caption = (
            "📎 <b>Файлы</b>\n\n"
            "Кидай файлы любого размера — 4 ГБ и больше: они идут напрямую "
            "на компьютер, а не через Telegram. Скачивание тоже без лимитов, "
            "с докачкой.\n\n"
            "Ссылка личная и живёт 24 часа: этот же адрес можно открыть "
            "с телефона в браузере."
        )
        if https:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo


            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "📎 Открыть файлы",
                            web_app=WebAppInfo(url=url),
                        )
                    ]
                ]
            )
            await update.message.reply_text(
                caption, parse_mode="HTML", reply_markup=keyboard
            )
            return
        await update.message.reply_text(
            caption + f"\n\n{escape(url)}",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )


    async def _cmd_chats(self, update: Any, context: Any) -> None:
        """`/chats` — открывает веб-чат со всеми чатами и аватарами."""
        if not self._authorized(update):
            await self._deny(update)
            return
        if not self._is_admin(update):
            await update.message.reply_text(self._admin_only_denied())
            return
        url, https = self._web_chat_url()
        if not url:
            await update.message.reply_text(
                "Веб-чат ещё не поднялся. Запусти бота и попробуй /chats снова."
            )
            return
        if https:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo


            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "💬 Все чаты",
                            web_app=WebAppInfo(url=url),
                        )
                    ]
                ]
            )
            await update.message.reply_text(
                "💬 <b>Чаты пользователей</b>\n\n"
                "Слева — все собеседники с аватарами, справа — переписка. "
                "Можно открыть любой чат, отправить сообщение от имени Немуси, "
                "ответить, отредактировать её сообщение, удалить или поставить "
                "реакцию.",
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            return
        await update.message.reply_text(
            "💬 <b>Чаты пользователей</b>\n\n"
            f"Открой на этом компьютере:\n{escape(url)}",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )


    async def _cmd_chat(self, update: Any, context: Any) -> None:
        """`/chat ID` — открывает веб-чат со всей историей (только админ)."""
        if not self._authorized(update):
            await self._deny(update)
            return
        if not self._is_admin(update):
            await update.message.reply_text(self._admin_only_denied())
            return
        args = list(getattr(context, "args", None) or [])
        if not args:
            await update.message.reply_text(
                "Формат: /chat ID\nСписок ID: /chats"
            )
            return
        try:
            target_id = int(str(args[0]).strip().lstrip("@"))
        except ValueError:
            await update.message.reply_text("ID должен быть числом. Список: /chats")
            return
        if target_id <= 0:
            await update.message.reply_text("ID должен быть положительным.")
            return
        store = self._user_store()
        profile = await asyncio.to_thread(store.profile, target_id)
        name = display_name(profile, target_id) if isinstance(profile, dict) else ""
        url, https = self._web_chat_url(target_id)
        if not url:
            await update.message.reply_text(
                "Веб-чат ещё не поднялся. Запусти бота и попробуй /chat снова."
            )
            return
        if https:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo


            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "💬 Открыть чат",
                            web_app=WebAppInfo(url=url),
                        )
                    ]
                ]
            )
            await update.message.reply_text(
                f"💬 <b>Переписка с {escape(name)}</b>\n"
                f"ID: <code>{target_id}</code>\n\n"
                "Там вся история, файлы, картинки и реакции. Можно писать "
                "этому человеку от имени Немуси, отвечать, редактировать и "
                "удалять её сообщения.",
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            return
        await update.message.reply_text(
            f"💬 <b>Переписка с {escape(name)}</b>\n"
            f"ID: <code>{target_id}</code>\n\n"
            f"Открой на этом компьютере:\n{escape(url)}",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )


    def _notes_config(self) -> tuple[Any, str] | None:
        """Файл заметок, если они включены в конфиге."""
        memory_cfg = getattr(self.config, "memory", None)
        path = getattr(memory_cfg, "notes_file", "")
        if not getattr(memory_cfg, "notes", False) or not path:
            return None
        return memory_cfg, str(path)


    async def _cmd_notes(self, update: Any, context: Any) -> None:
        """`/notes` — список заметок о пользователе, `/notes del N` — удалить."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        reply_to = getattr(update.message, "message_id", None)
        configured = self._notes_config()
        if configured is None:
            await update.message.reply_text(
                "Заметки о пользователе выключены: memory.notes в config.yaml."
            )
            return
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)
        if not user_id:
            return
        from nemus.core.notes import NoteBook


        store = self._user_store()
        store.ensure(int(user_id))
        notebook = NoteBook(store.notes_path(int(user_id)))
        args = [str(arg) for arg in (getattr(context, "args", None) or [])]
        if args and args[0].lower() in {"del", "delete", "rm", "удалить", "удали"}:
            notes = notebook.notes()
            numbers = _note_numbers(args[1:], len(notes))
            if not numbers:
                hint = (
                    "Нет таких номеров: всего заметок "
                    f"{len(notes)}. Удали так: `/notes del 2` или "
                    "`/notes del 2,5`."
                    if notes
                    else "Заметок пока нет — удалять нечего."
                )
                await progress.start_message(
                    self._app.bot,
                    chat_id,
                    hint,
                    reply_to=reply_to,
                )
                return
            removed: list[str] = []
            # с конца: удаление не сдвигает номера ещё не удалённых записей
            for number in sorted(numbers, reverse=True):
                line = notebook.delete(number)
                if line:
                    removed.append(line)
            logger.info(f"Telegram: удалено заметок — {len(removed)}")
            if not removed:
                await progress.start_message(
                    self._app.bot,
                    chat_id,
                    "Такого номера нет — посмотри `/notes`.",
                    reply_to=reply_to,
                )
                return
            lines = [f"<b>Удалено заметок: {len(removed)}</b>"]
            lines.extend(
                f"• {html.escape(_note_line_text(line))}" for line in removed[:10]
            )
            await progress.start_message(
                self._app.bot,
                chat_id,
                "\n".join(lines),
                reply_to=reply_to,
                raw_html=True,
            )
            return
        notes = notebook.notes()
        if not notes:
            await progress.start_message(
                self._app.bot,
                chat_id,
                "Заметок пока нет. Скажи «запомни, что …» — и я запишу.",
                reply_to=reply_to,
            )
            return
        window = 30
        shown = notes[-window:]
        lines = [f"<b>Заметки о пользователе</b> — {len(notes)}"]
        if len(notes) > window:
            lines.append(f"<i>показаны последние {window} из {len(notes)}</i>")
        offset = len(notes) - len(shown)
        for index, line in enumerate(shown, start=offset + 1):
            lines.append(f"{index}. {html.escape(_note_line_text(line))}")
        lines.append("<i>Удалить: /notes del 2 или /notes del 2,5</i>")
        await progress.start_message(
            self._app.bot,
            chat_id,
            "\n".join(lines),
            reply_to=reply_to,
            raw_html=True,
        )


    def _stats_text(self) -> str:
        """Сводка за сегодня по логу: токены, ошибки, инструменты."""
        day = datetime.now().strftime("%Y-%m-%d")
        path = Path(getattr(self.config.logging, "file", "data/nemus.log"))
        calls = input_tokens = output_tokens = 0
        quota = overload = 0
        max_in = 0
        step_calls = step_in = 0
        short_calls = short_in = 0
        fast: list[float] = []
        tools: dict[str, int] = {}
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.startswith(day):
                        continue
                    match = _TOKEN_LINE_RE.search(line)
                    if match:
                        calls += 1
                        spent = int(match.group(1))
                        input_tokens += spent
                        output_tokens += int(match.group(2))
                        max_in = max(max_in, spent)
                        # Шаги задачи и короткие вызовы различаем по источнику
                        # строки: в шаге летит полный контекст со схемами, в
                        # коротком вызове — пара сообщений. Одно среднее по
                        # всем вызовам не показывает ни того, ни другого.
                        if "_stream_response" in line:
                            step_calls += 1
                            step_in += spent
                        else:
                            short_calls += 1
                            short_in += spent
                        continue
                    match = _TOOL_LINE_RE.search(line)
                    if match:
                        name = match.group(1)
                        tools[name] = tools.get(name, 0) + 1
                        continue
                    match = _FAST_LINE_RE.search(line)
                    if match:
                        fast.append(float(match.group(1)))
                        continue
                    if "RESOURCE_EXHAUSTED" in line or " 429" in line:
                        quota += 1
                    elif " 503" in line:
                        overload += 1
        except OSError as exc:
            return f"Не смогла прочитать лог: {exc}"
        avg_in = input_tokens // calls if calls else 0
        fastest = (
            f"{sum(fast) / len(fast):.1f} с"
            if fast
            else "нет"
        )
        top = ", ".join(
            f"{name} {count}"
            for name, count in sorted(tools.items(), key=lambda kv: -kv[1])[:5]
        )
        def num(value: int) -> str:
            return f"{value:,}".replace(",", " ")


        parts = [
            "**Статистика за сегодня**",
            f"• запросов к модели: {calls}",
            f"• вход: {num(input_tokens)} токенов, в среднем {num(avg_in)}, "
            f"максимум {num(max_in)}",
        ]
        if step_calls:
            parts.append(
                f"• шаги задачи: {step_calls} вызовов, средний вход "
                f"{num(step_in // step_calls)}"
            )
        if short_calls:
            parts.append(
                f"• короткие вызовы: {short_calls} вызовов, средний вход "
                f"{num(short_in // short_calls)}"
            )
        parts.extend(
            [
                f"• выход: {num(output_tokens)} токенов",
                f"• быстрых ответов: {len(fast)}, среднее {fastest}",
                f"• лимит 429: {quota}, перегрузка 503: {overload}",
                f"• вызовов инструментов: {num(sum(tools.values()))}",
            ]
        )
        parts.append(
            f"• чаще всего: {top}" if top else "• инструменты не вызывались"
        )
        return "\n".join(parts)


    async def _cmd_emotions(self, update: Any, context: Any) -> None:
        """`/emotions` — характер и текущее эмоциональное состояние."""
        if not self._authorized(update):
            await self._deny(update)
            return
        try:
            manager = self._emotions
            if manager is not None:
                state = manager.state()
            else:
                from nemus.core.emotions import EmotionStore


                state = EmotionStore(self.config.character.state_file).snapshot()
            text = summary_html(self.config, state)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: /emotions: {exc}")
            await update.message.reply_text("Не удалось прочитать эмоции.")
            return
        await progress.start_message(
            self._app.bot,
            update.effective_chat.id,
            text,
            reply_to=update.message.message_id,
            raw_html=True,
        )


    async def _cmd_diary(self, update: Any, context: Any) -> None:
        """`/diary` — присылает личный дневник файлом, если она доверяет."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        reply_to = getattr(getattr(update, "message", None), "message_id", None)
        try:
            book = getattr(self.core, "diary", None)
            if book is None:
                from nemus.core.diary import DiaryBook


                book = DiaryBook(self.config.character.diary_file)
            boundary = None
            try:
                from nemus.core.diary_guard import get_boundary


                boundary = get_boundary(self.config)
                if boundary is not None:
                    # Сначала сверка: ensure() не должен маскировать
                    # удалённый дневник, создавая пустой файл.
                    boundary.check_and_apply()
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"Telegram: /diary: проверка границ: {exc}")
            # если файла нет, она замечает это и заводит новый дневник
            created = book.ensure()
            manager = self._emotions
            if manager is not None:
                store = manager.store
            else:
                from nemus.core.emotions import EmotionStore


                store = EmotionStore(self.config.character.state_file)
            state = store.snapshot()
            if boundary is not None:
                access = boundary.access(state)
            else:
                attachment = (
                    state.attachment
                    if state.attachment is not None
                    else self.config.character.attachment
                )
                access = diary_access(state.hurt, state.trust, attachment)
            if access == "offended":
                # Если дневник закрыт из-за неразобранных вторжений, обида
                # уже начислена стражей. Новый удар — только за низкое
                # доверие, а не за каждый повторный запрос.
                if boundary is None or boundary.ledger.pending_count() == 0:
                    store.apply_hurt(
                        self.config.character,
                        amount=16,
                        reason=(
                            "попросил показать мой личный дневник, хотя я ему "
                            "не доверяю"
                        ),
                        trust_delta=-4,
                        attachment_delta=-6,
                    )
                    state = store.snapshot()
                text = (
                    boundary.refusal(access, state)
                    if boundary is not None
                    else "Нет. Дневник — это слишком личное."
                )
            elif access != "share":
                text = (
                    boundary.refusal(access, state)
                    if boundary is not None
                    else "Не покажу. Это слишком личное."
                )
            else:
                has_entries = bool(book.entries())
                if not has_entries:
                    caption = (
                        "Я только что завела дневник. Пока он пуст."
                        if created
                        else "Дневник пока пуст."
                    )
                else:
                    caption = (
                        "Держи. Это мой дневник. Только не смейся и не пересылай."
                    )
                from telegram import InputFile

                from nemus.core.diary_guard import expected_read


                # Это разрешённая выдача, а не чужое открытие.
                with expected_read(book.path):
                    with book.path.open("rb") as fh:
                        await self._app.bot.send_document(
                            chat_id,
                            document=InputFile(fh, filename="diary.md"),
                            caption=caption,
                            reply_to_message_id=reply_to,
                            allow_sending_without_reply=True,
                        )
                return
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: /diary: {exc}")
            await update.message.reply_text("Не удалось прочитать дневник.")
            return
        if boundary is not None and access != "share":
            # Отказ не должен жить только в этой команде: следующий запрос
            # в чате обязан помнить, что дневник уже закрыт.
            boundary.record_refusal(text, access)
        await progress.start_message(
            self._app.bot,
            chat_id,
            text,
            reply_to=reply_to,
        )


    async def _cmd_todo(self, update: Any, context: Any) -> None:
        """`/todo` — план текущей или последней задачи."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        try:
            todo = self._todo_for_chat(chat_id)
            text = todo.render()
            items = todo.items
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: /todo: {exc}")
            await update.message.reply_text("Не удалось прочитать план задачи.")
            return
        session = self._session_for(chat_id)
        active = session.task_lock.locked() and session.active_context
        if active:
            task = str(active.get("task") or "").replace("\n", " ").strip()
            if task:
                if len(task) > 180:
                    task = task[:180] + "…"
                text = f"🎯 Сейчас: {task}\n\n{text}"
        elif items and any(item.status != "completed" for item in items):
            text = "📌 Последний план\n\n" + text
        await progress.start_message(
            self._app.bot,
            chat_id,
            text,
            reply_to=update.message.message_id,
        )


    async def _cmd_btw(self, update: Any, context: Any) -> None:
        """`/btw` — короткий ответ субагента, пока основная задача идёт."""
        if not self._authorized(update):
            await self._deny(update)
            return
        question = " ".join(getattr(context, "args", None) or []).strip()
        if not question:
            await update.message.reply_text(
                "Напиши вопрос после команды, например:\n"
                "/btw что ты уже проверила и что осталось?"
            )
            return
        chat_id = update.effective_chat.id
        active = self._session_for(chat_id).task_lock.locked()
        try:
            answer = await asyncio.to_thread(self._btw_answer, chat_id, question)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: /btw: {exc}")
            await update.message.reply_text(
                "Субагент не смог ответить: " + self._mask(str(exc))
            )
            return
        prefix = "💬 Пока задача идёт\n\n" if active else "💬 /btw\n\n"
        await progress.start_message(
            self._app.bot,
            chat_id,
            prefix + answer,
            reply_to=update.message.message_id,
        )


    async def _cmd_restart(self, update: Any, context: Any) -> None:
        """Перезапускает Telegram-бота: headless-демон или Немусю в GUI."""
        if not self._authorized(update):
            await self._deny(update)
            return
        if getattr(self, "_restarting", False):
            await update.message.reply_text("Перезапуск уже идёт, подожди немного.")
            return
        await update.message.reply_text(
            "♻️ Перезапускаю бота… Вернусь через несколько секунд."
        )
        if not self.request_restart():
            await update.message.reply_text("Не удалось начать перезапуск.")


    async def _cmd_stop(self, update: Any, context: Any) -> None:
        if not self._authorized(update):
            await self._deny(update)
            return
        await update.message.reply_text(
            "Останавливаю бота. Включить снова можно галочкой в настройках Немуси."
        )
        # Очередь в других чатах не должна молча исчезнуть при остановке.
        for session in getattr(self, "_sessions", {}).values():
            if session.waiting > 0:
                self.send_text(
                    "⏹ Задача отменена: бот останавливается.",
                    chat_id=session.chat_id,
                )
        threading.Thread(target=self.stop, name="telegram-stop", daemon=True).start()


    async def _cmd_pc(self, update: Any, context: Any) -> None:
        """Ресурсы компьютера: CPU, RAM, диски, батарея, процессы."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        await self._chat_action(chat_id)
        report = await asyncio.to_thread(pc_report, self.config.tools.workspace)
        await progress.start_message(
            self._app.bot,
            chat_id,
            report,
            reply_to=update.message.message_id,
        )


    async def _cmd_doctor(self, update: Any, context: Any) -> None:
        """Самодиагностика: Telegram, Web App, туннель, LLM, MCP, лог."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        await self._chat_action(chat_id)
        report = await asyncio.to_thread(doctor_report, self)
        await progress.start_message(
            self._app.bot,
            chat_id,
            report,
            reply_to=update.message.message_id,
        )


    async def _cmd_read(self, update: Any, context: Any) -> None:
        """`/read URL [вопрос]` — прочитать и разобрать страницу."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        raw = (update.message.text or "").strip()
        payload = raw.split(maxsplit=1)[1].strip() if len(raw.split(maxsplit=1)) > 1 else ""
        if not payload:
            await update.message.reply_text(
                "Формат: `/read https://example.com` или "
                "`/read https://example.com коротко перескажи`.",
                parse_mode="Markdown",
            )
            return
        url, _, question = payload.partition(" ")
        if not re.match(r"^https?://", url, re.IGNORECASE):
            url = "https://" + url
        notice = await update.message.reply_text("🌐 Читаю страницу…")
        result = await asyncio.to_thread(self._fetch_site, url, not bool(question))
        if not result.ok:
            await notice.edit_text(f"Не получилось: {result.content}")
            return
        if question.strip():
            await notice.edit_text("📄 Страница прочитана, разбираю…")
            task = (
                f"Пользователь попросил прочитать страницу {url} и ответить: "
                f"{question.strip()}\n\n{result.content}"
            )
            await self._run_task(update, task)
            return
        await notice.edit_text("✅ Готово")
        await progress.start_message(
            self._app.bot,
            chat_id,
            result.content,
            reply_to=update.message.message_id,
        )


    @staticmethod
    def _fetch_site(url: str, include_links: bool = False) -> Any:
        """Синхронно читает сайт инструментом с SSRF-защитой."""
        from nemus.core.tools.web import FetchUrlTool


        return FetchUrlTool().execute(
            url=url, max_chars=14_000, include_links=include_links
        )


    async def _cmd_unknown(self, update: Any, context: Any) -> None:
        """Неизвестная команда: команды скиллов уходят агенту, остальные — отказ.


        Telegram считает командой любое сообщение с ``/``, поэтому раньше
        ``/i-have-adhd`` и ``/frontend-slides`` до агента не доходили и
        отвечали «не знаю такой команды». Теперь известные имена скиллов
        передаются в обычную задачу: агент подгрузит инструкцию и выполнит её.
        """
        if not self._authorized(update):
            await self._deny(update)
            return
        text = (update.message.text or "").strip()
        if text and await asyncio.to_thread(self._is_skill_command, text):
            await self._run_task(update, text)
            return
        token = text.lstrip().split(maxsplit=1)[0].lstrip("/") if text else ""
        guesses = search_commands(token, limit=3)
        if guesses:
            rows = [
                [(f"/{item.name}", f"ux:hx:{item.name}") for item in guesses]
            ]
            await update.message.reply_text(
                "Не знаю такую команду. Возможно, ты имела в виду:\n"
                + "\n".join(f"• /{item.name} — {item.title}" for item in guesses)
                + "\n\nВсе команды: /help, скиллы: /skills.",
                reply_markup=self._keyboard(rows),
            )
            return
        await update.message.reply_text(
            "Не знаю такой команды. Открой /help — там все команды "
            "по категориям, с синтаксисом и примерами. Быстрый доступ: "
            "/skills, /panel, /status."
        )


    async def _cmd_cancel(self, update: Any, context: Any) -> None:
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        brainstorm = self._brainstorm.pop(chat_id, None)
        pending = self._settings_pending.pop(chat_id, None)
        if pending is None:
            if brainstorm is not None:
                await update.message.reply_text(
                    "⏹ Брейншторм отменён. Можете сразу написать новую задачу."
                )
                return
            await update.message.reply_text("Сейчас нечего отменять.")
            return
        section_id, _field_id, _index, page = pending
        await self._show_settings(
            chat_id,
            section_id,
            page=page,
            message_id=self._settings_message.get(chat_id),
            toast="Ввод отменён",
        )


    async def _cmd_panel(self, update: Any, context: Any) -> None:
        """`/panel` — настройки в Telegram Mini App."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat = update.effective_chat
        if getattr(chat, "type", None) != "private":
            await update.message.reply_text(
                "Панель настроек доступна только в личке с ботом."
            )
            return
        chat_id = chat.id
        self._settings_pending.pop(chat_id, None)
        url = self._web_app_url()
        tunnel = getattr(self, "_tunnel", None)
        if not url and tunnel is not None and getattr(tunnel, "starting", False):
            await update.message.reply_text(
                "⏳ Поднимаю HTTPS-туннель для Web App. Попробуй /panel через "
                "несколько секунд."
            )
            return
        if not url and tunnel is not None and getattr(tunnel, "failed", False):
            await update.message.reply_text(
                "⚠️ Автотуннель не поднялся: "
                f"{getattr(tunnel, 'error', '')[:250]}. Открываю inline-резерв."
            )
        if url:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo


            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "⚙️ Открыть настройки",
                            web_app=WebAppInfo(url=url),
                        )
                    ]
                ]
            )
            try:
                await update.message.reply_text(
                    "⚙️ <b>Настройки Немуси</b>\n\nОткрой Mini App — это те же "
                    "разделы, что в GUI.",
                    parse_mode="HTML",
                    reply_markup=keyboard,
                )
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Telegram: Web App не отправлен ({self._mask(str(exc))}) — inline fallback")
        await self._show_settings(chat_id, "root")

