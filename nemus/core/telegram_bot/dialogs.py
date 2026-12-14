"""Подтверждения, вопросы, callback-и."""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any

from nemus.core.telegram_format import html_chunks, to_html
from nemus.utils.logger import logger

from . import progress
from .state import ASK_TIMEOUT, CONFIRM_TIMEOUT

if TYPE_CHECKING:
    from .sessions import ChatSession


class DialogsMixin:
    # -------------------------------------------------------------- отмена
    def _request_stop(
        self,
        chat_id: int,
        *,
        draft_id: int | None = None,
        task_id: int | None = None,
    ) -> bool:
        """Ставит отмену текущей задачи, если сигнал относится именно к ней."""
        session = self._ensure_sessions().get(int(chat_id))
        event = (
            session.stop_event
            if session and session.stop_event
            else getattr(self, "_stop_event", None)
        )
        current_chat = (
            session.current_task_chat
            if session
            else getattr(self, "_current_task_chat", None)
        )
        current_id = (
            session.current_task_id
            if session
            else getattr(self, "_current_task_id", None)
        )
        draft = session.draft_id if session else getattr(self, "_draft_id", None)
        if event is None or current_chat != chat_id or current_id is None:
            return False
        if task_id is not None and task_id != current_id:
            return False
        if draft_id is not None and draft_id != draft:
            return False
        if event.is_set():
            return True
        event.set()
        self._deny_pending_confirmations(chat_id)
        progress = (
            session.active_progress if session else getattr(self, "_active_progress", None)
        )
        if progress is not None:
            try:
                note_task = asyncio.get_running_loop().create_task(
                    progress.note("⏹ Останавливаю…")
                )
                if session is not None:
                    session.stop_note_task = note_task
                else:
                    self._stop_note_task = note_task
            except RuntimeError:
                pass  # задача уже завершилась
        return True


    async def _cancel_stop_note(self, session: ChatSession | None = None) -> None:
        """Гасит заметку Stop до закрытия прогресса, чтобы не было гонки."""
        if session is None:
            session = self._current_session()
        if session is not None:
            task = session.stop_note_task
            session.stop_note_task = None
        else:
            task = getattr(self, "_stop_note_task", None)
            self._stop_note_task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            pass


    def _deny_pending_confirmations(self, chat_id: int) -> None:
        """Отклоняет все ждущие подтверждения этого чата."""
        prefix = f"{chat_id}:"
        for key, (future, _text) in list(self._pending.items()):
            if key.startswith(prefix) and not future.done():
                future.set_result(False)
        asks = getattr(self, "_pending_asks", {})
        for key, (future, _text, _options) in list(asks.items()):
            if key.startswith(prefix) and not future.done():
                future.set_result("")


    async def _on_raw_update(self, update: Any, context: Any) -> None:
        """Неизвестные PTB поля Update: остановка генерации."""
        # Остановка генерации — тоже действие: чужой человек в группе не
        # должен уметь прервать задачу владельца.
        if not self._authorized(update):
            return
        kwargs = getattr(update, "api_kwargs", None) or {}
        stopped = kwargs.get("stopped_message_generation")
        if isinstance(stopped, dict):
            chat = stopped.get("chat")
            chat_id = chat.get("id") if isinstance(chat, dict) else None
            if chat_id is None:
                chat_id = getattr(
                    getattr(update, "effective_chat", None), "id", None
                )
            if chat_id is not None:
                draft_id = stopped.get("draft_id")
                if isinstance(draft_id, str) and draft_id.isdigit():
                    draft_id = int(draft_id)
                if not isinstance(draft_id, int):
                    draft_id = None
                self._request_stop(int(chat_id), draft_id=draft_id)


    # -------------------------------------------------------- подтверждение
    def _wait_confirm_future(self, future: Any) -> bool:
        """Ждёт ответа на кнопку, не блокируя Stop дольше четверти секунды.


        ``td:``-согласие приходит как ``asyncio.Future`` из event loop бота,
        обычное подтверждение — как ``concurrent.futures.Future``. У обоих
        типов разные ``result(timeout=...)``, поэтому asyncio-фьючерс сначала
        оборачивается в wait_for внутри цикла бота.
        """
        deadline = time.monotonic() + CONFIRM_TIMEOUT + 30
        waiter = future
        if isinstance(future, asyncio.Future):
            loop = self._loop


            async def resolve() -> bool:
                remaining = max(0.1, deadline - asyncio.get_running_loop().time())
                return bool(
                    await asyncio.wait_for(asyncio.shield(future), timeout=remaining)
                )


            try:
                waiter = asyncio.run_coroutine_threadsafe(resolve(), loop)
            except RuntimeError:
                return False
        try:
            while True:
                stop_event = self._state("stop_event")
                if stop_event is not None and stop_event.is_set():
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                try:
                    return bool(waiter.result(timeout=min(0.25, remaining)))
                except TimeoutError:
                    continue
                except Exception:  # noqa: BLE001
                    return False
        finally:
            if waiter is not future and not waiter.done():
                waiter.cancel()


    def _ask_user(self, question: str, options: list[str]) -> str:
        """Задаёт вопрос инлайн-кнопками, не завершая задачу.


        Вызывается из потока агента через инструмент ``ask_user``. Ответ
        приходит из ``_on_ask_callback`` и возвращается модели как результат
        инструмента; после этого агент продолжает с того же места.
        """
        session = self._current_session()
        chat_id = session.chat_id if session else self._chat_id
        user_id = (
            session.current_user_id if session else None
        ) or self._user_id
        if chat_id is None or user_id is None or self._loop is None:
            return ""
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._ask_inline(chat_id, user_id, question, options),
                self._loop,
            )
            return self._wait_answer_future(future)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: вопрос по ходу работы не отправлен: {exc}")
            return ""


    def _wait_answer_future(self, future: Any) -> str:
        """Ждёт ответ, не блокируя Stop дольше четверти секунды."""
        deadline = time.monotonic() + ASK_TIMEOUT + 30
        try:
            while True:
                stop_event = self._state("stop_event")
                if stop_event is not None and stop_event.is_set():
                    return ""
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return ""
                try:
                    return str(future.result(timeout=min(0.25, remaining)) or "")
                except TimeoutError:
                    continue
                except Exception:  # noqa: BLE001
                    return ""
        finally:
            if not future.done():
                future.cancel()


    async def _ask_inline(
        self,
        chat_id: int,
        user_id: int,
        question: str,
        options: list[str],
    ) -> str:
        """Показывает вопрос с кнопками и ждёт выбора одного варианта."""
        key = f"{int(chat_id)}:{int(user_id)}:{time.time_ns()}"
        future: asyncio.Future = self._loop.create_future()
        original = (
            f"❓ {str(question or '').strip()}\n\n"
            "Выбери кнопку или просто напиши свой ответ."
        )[:3500]
        rows = [
            [(str(option), f"ask:{key}:{index}")]
            for index, option in enumerate(options[:6])
        ]
        rows.append([("✖ Отмена", f"ask:{key}:cancel")])
        markup = self._keyboard(rows)
        self._pending_asks[key] = (future, original, list(options[:6]))
        message: Any = None
        timed_out = False
        try:
            try:
                message = await self._app.bot.send_message(
                    chat_id, original[:3900], reply_markup=markup
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Telegram: не удалось задать вопрос: {exc}")
                if not future.done():
                    future.set_result("")
                return ""


            deadline = self._loop.time() + ASK_TIMEOUT
            while True:
                stop_event = self._stop_event_for(chat_id)
                if stop_event is not None and stop_event.is_set():
                    if not future.done():
                        future.set_result("")
                    return ""
                remaining = deadline - self._loop.time()
                if remaining <= 0:
                    timed_out = True
                    if not future.done():
                        future.set_result("")
                    return ""
                try:
                    answer = await asyncio.wait_for(
                        asyncio.shield(future), timeout=min(0.25, remaining)
                    )
                    return str(answer or "")
                except asyncio.TimeoutError:
                    continue
        finally:
            self._pending_asks.pop(key, None)
            if timed_out and message is not None:
                try:
                    await self._app.bot.send_message(
                        chat_id,
                        "⌛ Вопрос без ответа — продолжаю с безопасным "
                        "умолчанием. Если нужно иначе, просто напиши.",
                    )
                except Exception:  # noqa: BLE001
                    pass
            if message is not None:
                try:
                    await message.edit_reply_markup(reply_markup=None)
                except Exception:  # noqa: BLE001
                    pass


    async def _on_ask_callback(self, query: Any, data: str) -> None:
        """Разбирает ``ask:<chat>:<user>:<ns>:<index>`` и отвечает агенту."""
        parts = data.split(":")
        if len(parts) != 5 or parts[0] != "ask":
            await query.answer("Кнопка устарела")
            return
        key = ":".join(parts[1:4])
        choice = parts[4]
        chat_id = getattr(query.message, "chat_id", None)
        if chat_id is None:
            chat_id = getattr(getattr(query.message, "chat", None), "id", None)
        user_id = getattr(query.from_user, "id", None)
        if not key.startswith(f"{chat_id}:{user_id}:"):
            await query.answer("Кнопка не для этого чата", show_alert=True)
            return
        entry = self._pending_asks.get(key)
        if entry is None:
            await query.answer("Кнопка устарела")
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
            return
        future, original, options = entry
        if choice == "cancel":
            answer = ""
            # Отмена вопроса — это отмена задачи, а не «продолжай с
            # умолчанием»: без этого агент ещё полминуты думает и работает
            # после нажатия «Отмена».
            self._request_stop(int(chat_id))
        else:
            try:
                answer = options[int(choice)]
            except (ValueError, IndexError):
                await query.answer("Кнопка устарела")
                return
        if not future.done():
            future.set_result(answer)
        await query.answer((answer or "Отменено")[:190])
        try:
            suffix = f"\n\n👉 {answer}" if answer else "\n\n✖ Отменено"
            await query.edit_message_text(original + suffix, reply_markup=None)
        except Exception:  # noqa: BLE001
            pass


    def _confirm(self, tool: Any, args: dict[str, Any]) -> bool:
        """Спрашивает разрешение кнопками (вызывается из потока агента)."""
        session = self._current_session()
        chat_id = session.chat_id if session else self._chat_id
        user_id = (session.current_user_id if session else None) or self._user_id
        if chat_id is None or user_id is None or self._loop is None:
            return False
        try:
            if getattr(tool, "name", "") == "torrent_download":
                # Реальный производственный вызов _ask_torrent: согласие
                # приходит через td:-кнопки и превращается в одноразовый токен.
                detail = json.dumps(args, ensure_ascii=False, default=str)
                future = self._ask_torrent(chat_id, user_id, detail[:2000])
                allowed = self._wait_confirm_future(future)
                if allowed:
                    from nemus.core.tools.torrents import grant_torrent_consent


                    args.update(grant_torrent_consent(tool, args, True))
                return allowed
            future = asyncio.run_coroutine_threadsafe(
                self._ask_confirm(chat_id, user_id, tool, args), self._loop
            )
            return self._wait_confirm_future(future)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: подтверждение не получено: {exc}")
            return False


    async def _ask_confirm(
        self, chat_id: int, user_id: int, tool: Any, args: dict[str, Any]
    ) -> bool:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup


        # Ключ привязан к чату и автору: чужую кнопку нельзя нажать из
        # другого чата или под другой учёткой, даже если она ещё жива.
        key = f"{chat_id}:{user_id}:{time.time_ns()}"
        future: asyncio.Future = self._loop.create_future()
        detail = json.dumps(args, ensure_ascii=False, default=str)
        if len(detail) > 2500:
            detail = detail[:2500] + "…"
        text = f"⚠️ Разрешить действие?\n\n{tool.name}\n{detail}"
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ Разрешить", callback_data=f"tg:{key}:y"),
                    InlineKeyboardButton("❌ Отклонить", callback_data=f"tg:{key}:n"),
                ]
            ]
        )
        # Регистрируем future до отправки: иначе очень быстрый клик по кнопке
        # увидит «кнопка устарела» и агент будет ждать до таймаута.
        self._pending[key] = (future, text[:3500])
        try:
            message = await self._app.bot.send_message(
                chat_id, text[:3900], reply_markup=keyboard
            )
        except Exception:
            self._pending.pop(key, None)
            raise
        stopped = False
        try:
            deadline = self._loop.time() + CONFIRM_TIMEOUT
            while True:
                stop_event = self._stop_event_for(chat_id)
                if stop_event is not None and stop_event.is_set():
                    stopped = True
                    if not future.done():
                        future.set_result(False)
                    return False
                remaining = deadline - self._loop.time()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                try:
                    allowed = bool(
                        await asyncio.wait_for(
                            asyncio.shield(future),
                            timeout=min(0.25, remaining),
                        )
                    )
                except asyncio.TimeoutError:
                    continue
                stop_event = self._stop_event_for(chat_id)
                if not allowed and stop_event is not None and stop_event.is_set():
                    stopped = True
                return allowed
        except asyncio.TimeoutError:
            await self._app.bot.send_message(
                chat_id, "⌛ Время на подтверждение истекло — действие отменено."
            )
            try:
                await message.edit_reply_markup(reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
            return False
        finally:
            self._pending.pop(key, None)
            if stopped:
                try:
                    await message.edit_reply_markup(reply_markup=None)
                except Exception:  # noqa: BLE001
                    pass


    def _ask_torrent(
        self, chat_id: int, user_id: int, text: str
    ) -> asyncio.Future[bool]:
        """Спрашивает согласие на торрент инлайн-кнопками ``td:``.


        Возвращает future сразу, чтобы вызывающий мог ждать её в своём потоке.
        Ключ в ``_pending`` привязан к чату и человеку; тот же ключ разбирает
        ``_on_callback``. Таймаут и Stop обрабатывает ``_wait_torrent``.
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError as exc:
                raise RuntimeError(
                    "Нет event loop для инлайн-согласия на торрент"
                ) from exc
        key = f"{int(chat_id)}:{int(user_id)}:{time.time_ns()}"
        future: asyncio.Future[bool] = loop.create_future()
        original = f"⬇️ Скачать через торрент?\n\n{str(text or '')}"[:3500]
        markup = self._keyboard([
            [
                ("⬇️ Скачать через торрент", f"td:{key}:y"),
                ("❌ Отмена", f"td:{key}:n"),
            ]
        ])
        # Регистрируем future до отправки: быстрый клик не должен видеть
        # «кнопка устарела» и заставлять пользователя ждать таймаута.
        self._pending[key] = (future, original)
        try:
            asyncio.run_coroutine_threadsafe(
                self._wait_torrent(chat_id, key, future, original, markup, loop),
                loop,
            )
        except RuntimeError:
            self._pending.pop(key, None)
            if not future.done():
                future.set_result(False)
            raise
        return future


    async def _wait_torrent(
        self,
        chat_id: int,
        key: str,
        future: asyncio.Future,
        original: str,
        markup: Any,
        loop: asyncio.AbstractEventLoop,
    ) -> bool:
        """Отправляет запрос и гасит его по кнопке, Stop или таймауту."""
        message: Any = None
        stopped = False
        timed_out = False
        try:
            try:
                message = await self._app.bot.send_message(
                    chat_id, original[:3900], reply_markup=markup
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Telegram: не удалось спросить согласие на торрент: {exc}")
                if not future.done():
                    future.set_result(False)
                return False


            deadline = loop.time() + CONFIRM_TIMEOUT
            while True:
                stop_event = self._stop_event_for(chat_id)
                if stop_event is not None and stop_event.is_set():
                    stopped = True
                    if not future.done():
                        future.set_result(False)
                    return False
                remaining = deadline - loop.time()
                if remaining <= 0:
                    timed_out = True
                    if not future.done():
                        future.set_result(False)
                    return False
                try:
                    return bool(
                        await asyncio.wait_for(
                            asyncio.shield(future), timeout=min(0.25, remaining)
                        )
                    )
                except asyncio.TimeoutError:
                    continue
        finally:
            self._pending.pop(key, None)
            if timed_out:
                try:
                    await self._app.bot.send_message(
                        chat_id,
                        "⌛ Время на согласие истекло — торрент не запущен.",
                    )
                except Exception:  # noqa: BLE001
                    pass
            if (stopped or timed_out) and message is not None:
                try:
                    await message.edit_reply_markup(reply_markup=None)
                except Exception:  # noqa: BLE001
                    pass


    async def _callback_message(
        self, query: Any, text: str, reply_markup: Any | None = None
    ) -> None:
        """Ответ на кнопку: в группе — ephemeral, иначе обычное сообщение.


        Telegram требует отдельно ответить на callback query. В группе
        сначала отправляем ephemeral и только при успехе отвечаем на
        callback; при ошибке — один alert, без публичного спама.
        """
        message = getattr(query, "message", None)
        chat = getattr(message, "chat", None)
        chat_type = getattr(chat, "type", None)
        chat_id = getattr(message, "chat_id", None) or getattr(chat, "id", None)
        api = getattr(self, "_api", None)
        advanced = bool(getattr(self.cfg, "advanced_ui", True))
        if (
            chat_type in ("group", "supergroup")
            and advanced
            and api is not None
            and api.available("sendMessage")
            and chat_id is not None
        ):
            try:
                sent = await api.send_ephemeral(
                    chat_id=int(chat_id),
                    callback_query_id=str(getattr(query, "id", "")),
                    html=to_html(text),
                )
            except Exception as exc:  # noqa: BLE001
                logger.info(
                    "Telegram: ephemeral не отправлен "
                    f"({self._mask(str(exc))}) — отвечаю alert'ом"
                )
                await query.answer(text[:200], show_alert=True)
                return
            if sent is not None:
                await query.answer()
                return
            await query.answer(text[:200], show_alert=True)
            return
        await query.answer()
        await progress.start_message(
            self._app.bot, int(chat_id), text, reply_markup=reply_markup
        )


    async def _callback_edit(
        self, query: Any, text: str, reply_markup: Any | None = None
    ) -> None:
        """Показывает следующий экран справки в том же сообщении.


        В личке редактируем исходное сообщение, чтобы навигация не плодила
        новые сообщения. Если отредактировать нельзя (старое сообщение,
        несколько чанков, группа) — отправляем обычный ответ.
        """
        message = getattr(query, "message", None)
        chat = getattr(message, "chat", None)
        chat_type = getattr(chat, "type", None)
        chat_id = getattr(message, "chat_id", None) or getattr(chat, "id", None)
        edit = getattr(query, "edit_message_text", None)
        if (
            chat_type in ("group", "supergroup")
            or edit is None
            or chat_id is None
        ):
            await self._callback_message(query, text, reply_markup)
            return
        await query.answer()
        chunks = html_chunks(text) or ["…"]
        if len(chunks) != 1:
            await progress.start_message(
                self._app.bot, int(chat_id), text, reply_markup=reply_markup
            )
            return
        try:
            await edit(chunks[0], parse_mode="HTML", reply_markup=reply_markup)
        except Exception as exc:  # noqa: BLE001
            reason = str(exc).lower()
            if "not modified" in reason:
                return
            logger.debug(f"Telegram: не удалось изменить сообщение: {exc}")
            await progress.start_message(
                self._app.bot, int(chat_id), text, reply_markup=reply_markup
            )


    async def _on_torrent_callback(self, query: Any, data: str) -> None:
        """Разбирает ``td:<chat>:<user>:<ns>:y|n`` и решает future согласия."""
        parts = data.split(":")
        if len(parts) != 5 or parts[0] != "td" or parts[4] not in ("y", "n"):
            await query.answer("Кнопка устарела")
            return
        try:
            chat_id, user_id, namespace = (int(part) for part in parts[1:4])
        except ValueError:
            await query.answer("Кнопка устарела")
            return
        actual_chat = getattr(query.message, "chat_id", None)
        if actual_chat is None:
            actual_chat = getattr(getattr(query.message, "chat", None), "id", None)
        actual_user = getattr(query.from_user, "id", None)
        if actual_chat != chat_id or actual_user != user_id:
            await query.answer("Кнопка не для этого чата", show_alert=True)
            return
        key = f"{chat_id}:{user_id}:{namespace}"
        entry = self._pending.get(key)
        if entry is None:
            await query.answer("Кнопка устарела")
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
            return
        future, original = entry
        allowed = parts[4] == "y"
        if not future.done():
            future.set_result(allowed)
        await query.answer("Разрешено" if allowed else "Отклонено")
        try:
            await query.edit_message_text(
                f"{original}\n\n"
                + ("✅ Скачиваем через торрент" if allowed else "❌ Отмена"),
                reply_markup=None,
            )
        except Exception:  # noqa: BLE001
            pass

