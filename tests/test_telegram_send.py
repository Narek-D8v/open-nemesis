"""Отправка сообщений: повтор после сетевой ошибки.

Регресс к 14.12.2026: Telegram API не ответил один раз, и сообщение
«Задача зависла и была остановлена» не дошло до пользователя.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from nemus.core.telegram_bot import TelegramBot, messaging


def _bot_with(send_message) -> TelegramBot:
    """Бот без полной сборки: только то, что нужно send_text."""
    bot = TelegramBot.__new__(TelegramBot)
    app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
    thread = SimpleNamespace(is_alive=lambda: True)
    bot._app = app
    bot._thread = thread
    bot._notify_chat_id = 1
    bot._chat_target = lambda chat_id=None: 1
    bot.cfg = SimpleNamespace(token="")
    return bot


def _run_in_loop(bot: TelegramBot, text: str) -> bool:
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    bot._loop = loop
    try:
        return bot.send_text(text)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()


def test_send_text_retries_and_succeeds(monkeypatch):
    monkeypatch.setattr(messaging, "SEND_RETRY_DELAY", 0.0)
    calls: list[str] = []

    async def send_message(**kwargs: object) -> None:
        calls.append(str(kwargs.get("text")))
        if len(calls) < 3:
            raise RuntimeError("network")

    assert _run_in_loop(_bot_with(send_message), "привет") is True
    assert len(calls) == 3, calls


def test_send_text_gives_up_after_all_attempts(monkeypatch):
    monkeypatch.setattr(messaging, "SEND_RETRY_DELAY", 0.0)
    monkeypatch.setattr(messaging, "SEND_ATTEMPTS", 2)
    calls: list[int] = []

    async def send_message(**kwargs: object) -> None:
        calls.append(1)
        raise RuntimeError("")

    assert _run_in_loop(_bot_with(send_message), "привет") is False
    # на каждую попытку два вызова: HTML, затем простой текст
    assert len(calls) == 4, calls
