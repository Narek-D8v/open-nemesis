"""Живое сообщение о прогрессе задачи в Telegram."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from nemus.core.telegram_format import clip_utf16, html_chunks, split_message, strip_html
from nemus.utils.logger import logger

#: сколько секунд держим «живое» сообщение с прогрессом
PROGRESS_INTERVAL = 1.5


#: сколько раз пробуем удалить статус: сеть Telegram иногда отвечает ошибкой
PROGRESS_DELETE_ATTEMPTS = 3


#: пауза между попытками удаления статуса, сек
PROGRESS_DELETE_BACKOFF = 0.2


#: как часто повторяем нативный draft, чтобы он не истёк (30 с у Telegram)
DRAFT_KEEPALIVE = 10.0


#: сколько подряд сбоев keepalive терпим до отката на обычный прогресс
DRAFT_KEEPALIVE_FAILS = 2

#: сколько раз пробуем снять черновик после ответа
DRAFT_CLEAR_ATTEMPTS = 3

#: пауза между попытками снятия черновика, сек
DRAFT_CLEAR_BACKOFF = 0.3


class _Progress:
    """Одно редактируемое сообщение: «Думаю…», инструменты, хвост ответа."""


    def __init__(self, bot: Any, chat_id: int) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.message_id: int | None = None
        self._base = ""
        self._notes: list[str] = []
        self._download = ""
        self._tail = ""
        self._last = 0.0
        self._closed = False


    def _render(self) -> str:
        parts = [self._base, *self._notes, self._download]
        if self._tail:
            parts.append("…" + self._tail[-700:])
        text = "\n".join(p for p in parts if p)
        return clip_utf16(text[-3900:], 3900)


    async def start(self, text: str) -> None:
        self._base = text
        try:
            message = await self.bot.send_message(self.chat_id, text)
            self.message_id = message.message_id
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: не удалось отправить статус: {exc}")


    async def note(self, text: str) -> None:
        self._notes.append(text)
        self._notes = self._notes[-6:]
        await self._flush()


    async def download(self, text: str, *, force: bool = False) -> None:
        """Строка прогресса загрузки (не дублируется в notes)."""
        self._download = text
        await self._flush(force=force)


    async def tail(self, text: str, *, force: bool = False) -> None:
        self._tail = (text or "").strip()
        await self._flush(force=force)


    async def _flush(self, force: bool = False) -> None:
        if self.message_id is None:
            return
        now = time.monotonic()
        if not force and now - self._last < PROGRESS_INTERVAL:
            return
        self._last = now
        try:
            await self.bot.edit_message_text(
                self._render(), chat_id=self.chat_id, message_id=self.message_id
            )
        except Exception:  # noqa: BLE001
            pass  # «message is not modified» и гонки правок — не повод падать


    async def close(self) -> None:
        """Удаляет статус; повторные вызовы безопасны, сетевые сбои повторяются."""
        if self._closed:
            return
        self._closed = True
        if self.message_id is None:
            return
        message_id = self.message_id
        self.message_id = None
        last_error: Exception | None = None
        for attempt in range(PROGRESS_DELETE_ATTEMPTS):
            try:
                await self.bot.delete_message(self.chat_id, message_id)
                return
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt + 1 < PROGRESS_DELETE_ATTEMPTS:
                    await asyncio.sleep(PROGRESS_DELETE_BACKOFF * (attempt + 1))
        logger.warning(f"Telegram: не удалось удалить статус: {last_error}")
        # Если удалить так и не вышло, хотя бы убираем «Думаю…» и список
        # инструментов: иначе ответ висит рядом со старым прогрессом.
        try:
            await self.bot.edit_message_text(
                "✅ Готово", chat_id=self.chat_id, message_id=message_id
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: не удалось очистить статус: {exc}")


    async def fail(self, text: str, reply_markup: Any | None = None) -> None:
        self._closed = True
        if self.message_id is None:
            await start_message(
                self.bot, self.chat_id, text, reply_markup=reply_markup
            )
            return
        message_id = self.message_id
        self.message_id = None
        try:
            await self.bot.edit_message_text(
                f"❌ {text}"[:3900],
                chat_id=self.chat_id,
                message_id=message_id,
                reply_markup=reply_markup,
            )
        except Exception:  # noqa: BLE001
            await start_message(
                self.bot,
                self.chat_id,
                f"❌ {text}",
                reply_markup=reply_markup,
            )
            # редактирование не прошло — статус всё ещё висит в чате
            try:
                await self.bot.delete_message(self.chat_id, message_id)
            except Exception:  # noqa: BLE001
                pass


    async def plain(self, text: str) -> None:
        """Показывает ответ простым текстом, если отправка с разметкой упала."""
        plain_text = clip_utf16(
            (text or "Ответ не отправлен").strip()[:3900], 3900
        )
        self._closed = True
        if self.message_id is not None:
            message_id = self.message_id
            try:
                await self.bot.edit_message_text(
                    plain_text, chat_id=self.chat_id, message_id=message_id
                )
                self.message_id = None
                return
            except Exception:  # noqa: BLE001
                pass
        try:
            await self.bot.send_message(self.chat_id, plain_text)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: простой ответ не отправлен: {exc}")
        if self.message_id is not None:
            message_id = self.message_id
            self.message_id = None
            try:
                await self.bot.delete_message(self.chat_id, message_id)
            except Exception:  # noqa: BLE001
                pass


class _DraftProgress:
    """Нативный draft-прогресс с кнопкой «Стоп»; умеет откатиться.


    Черновик живёт около 30 секунд, поэтому раз в ``DRAFT_KEEPALIVE``
    повторяем текущий рендер, даже если событий нет. Первый сбой обычного
    обновления сразу переводит на ``_Progress``; keepalive терпит два сбоя
    подряд, чтобы случайная гонка не ломала нативный стрим.
    """


    def __init__(self, api: Any, bot: Any, chat_id: int) -> None:
        self.api = api
        self.bot = bot
        self.chat_id = chat_id
        self.draft_id = time.time_ns() & 0x7FFFFFFF or 1
        self._base = ""
        self._notes: list[str] = []
        self._download = ""
        self._tail = ""
        self._last = 0.0
        self._fails = 0
        self._fallback: _Progress | None = None
        self._keepalive: asyncio.Task | None = None
        self._closed = False


    def _render(self) -> str:
        parts = [self._base, *self._notes, self._download]
        if self._tail:
            parts.append("…" + self._tail[-700:])
        text = "\n".join(p for p in parts if p)
        return clip_utf16(text[-3900:], 3900)


    async def _send(self, text: str) -> bool:
        try:
            return await self.api.send_message_draft(
                chat_id=self.chat_id, draft_id=self.draft_id, text=text
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Telegram: draft не обновился: {exc}")
            return False


    async def start(self, text: str) -> None:
        self._base = text
        # Пустой текст Telegram показывает как "Thinking..."; свой статус
        # полезнее и сразу объясняет, что бот уже работает.
        if not await self._send(self._base or "⏳ Думаю…"):
            await self._to_progress()
            return
        self._keepalive = asyncio.create_task(self._keepalive_loop())


    async def note(self, text: str) -> None:
        if self._fallback is not None:
            await self._fallback.note(text)
            return
        self._notes.append(text)
        self._notes = self._notes[-6:]
        await self._flush()


    async def download(self, text: str, *, force: bool = False) -> None:
        if self._fallback is not None:
            await self._fallback.download(text, force=force)
            return
        self._download = text
        await self._flush(force=force)


    async def tail(self, text: str, *, force: bool = False) -> None:
        if self._fallback is not None:
            await self._fallback.tail(text, force=force)
            return
        self._tail = (text or "").strip()
        await self._flush(force=force)


    async def _flush(self, *, force: bool = False) -> None:
        if self._closed or self._fallback is not None:
            return
        now = time.monotonic()
        if not force and now - self._last < PROGRESS_INTERVAL:
            return
        if await self._send(self._render()):
            self._last = now
            self._fails = 0
        else:
            await self._to_progress()


    async def _keepalive_loop(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(DRAFT_KEEPALIVE)
                await self._keepalive_tick()
        except asyncio.CancelledError:
            pass


    async def _keepalive_tick(self) -> None:
        """Один тик удержания черновика (тесты зовут напрямую)."""
        if self._closed or self._fallback is not None:
            return
        if await self._send(self._render()):
            self._fails = 0
            return
        self._fails += 1
        if self._fails >= DRAFT_KEEPALIVE_FAILS:
            await self._to_progress()


    def _cancel_keepalive(self) -> None:
        if self._keepalive is not None and not self._keepalive.done():
            self._keepalive.cancel()
        self._keepalive = None


    async def _to_progress(self) -> None:
        """Переводит объект на обычное сообщение, переиграв состояние."""
        if self._fallback is not None:
            return
        self._cancel_keepalive()
        progress = _Progress(self.bot, self.chat_id)
        await progress.start(self._base or "⏳ Думаю…")
        for note in self._notes:
            await progress.note(note)
        if self._download:
            await progress.download(self._download)
        if self._tail:
            await progress.tail(self._tail, force=True)
        self._fallback = progress


    def _clear_text(self) -> None:
        """Очищает состояние черновика (пустой draft = «Thinking…» в Telegram)."""
        self._base = ""
        self._notes = []
        self._download = ""
        self._tail = ""


    async def close(self) -> None:
        """Снимает черновик «Думаю…»; повторный вызов ничего не делает."""
        if self._closed:
            return
        self._closed = True
        self._cancel_keepalive()
        self._clear_text()
        if self._fallback is not None:
            await self._fallback.close()
            return
        # Черновик остаётся на экране, если его не снять: пустой текст
        # убирает «Думаю…» и анимацию точек после ответа. Один неудачный
        # запрос раньше оставлял точки бегать, поэтому повторяем.
        for attempt in range(DRAFT_CLEAR_ATTEMPTS):
            if await self._send(""):
                return
            if attempt + 1 < DRAFT_CLEAR_ATTEMPTS:
                await asyncio.sleep(DRAFT_CLEAR_BACKOFF * (attempt + 1))
        logger.warning("Telegram: черновик не снят — точки могли остаться")


    async def fail(self, text: str, reply_markup: Any | None = None) -> None:
        self._closed = True
        self._cancel_keepalive()
        self._clear_text()
        if self._fallback is not None:
            await self._fallback.fail(text, reply_markup=reply_markup)
            return
        await start_message(
            self.bot,
            self.chat_id,
            f"❌ {text}",
            reply_markup=reply_markup,
        )


    async def plain(self, text: str) -> None:
        """Черновик нельзя редактировать — шлём ответ обычным сообщением."""
        self._closed = True
        self._cancel_keepalive()
        self._clear_text()
        if self._fallback is not None:
            await self._fallback.plain(text)
            return
        plain_text = clip_utf16(
            (text or "Ответ не отправлен").strip()[:3900], 3900
        )
        try:
            await self.bot.send_message(self.chat_id, plain_text)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: простой ответ не отправлен: {exc}")


async def start_message(
    bot: Any,
    chat_id: int,
    text: str,
    reply_to: int | None = None,
    reply_markup: Any | None = None,
    return_message_id: bool = False,
    raw_html: bool = False,
    reply_quote: str = "",
) -> int | None:
    """Отправляет ответ с форматированием Telegram и разбивкой по лимиту.


    Если Telegram не принял разметку (например, модель выдала странный тег),
    тот же текст уходит обычным сообщением — без падения задачи.
    Клавиатура ставится на последний чанк, чтобы не дублироваться.
    При ``return_message_id`` возвращает id последнего отправленного чанка.
    При ``raw_html`` текст уже размечен как HTML и не конвертируется повторно.
    """
    chunks = (split_message(text) if raw_html else html_chunks(text)) or ["…"]
    last_id: int | None = None
    for index, chunk in enumerate(chunks):
        kwargs: dict[str, Any] = {
            "allow_sending_without_reply": True,
            "reply_markup": reply_markup if index == len(chunks) - 1 else None,
        }
        if index == 0 and reply_to:
            if reply_quote:
                from telegram import ReplyParameters


                kwargs["reply_parameters"] = ReplyParameters(
                    message_id=reply_to,
                    quote=reply_quote,
                    allow_sending_without_reply=True,
                )
            else:
                kwargs["reply_to_message_id"] = reply_to
        try:
            sent = await bot.send_message(
                chat_id, chunk, parse_mode="HTML", **kwargs
            )
            last_id = getattr(sent, "message_id", last_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Telegram: HTML не принят ({exc}) — отправляю текстом")
            try:
                sent = await bot.send_message(
                    chat_id, strip_html(chunk), **kwargs
                )
                last_id = getattr(sent, "message_id", last_id)
            except Exception as exc2:  # noqa: BLE001
                logger.warning(
                    f"Telegram: не удалось отправить сообщение: {exc2}"
                )
                return last_id if return_message_id else None
    return last_id if return_message_id else None
