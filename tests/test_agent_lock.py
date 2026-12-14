"""Замок агента не должен залипать после умершей задачи.

Пользователь видел «дождись завершения задачи», хотя бот ничего не делал:
замок остался от прошлой задачи, поток которой уже умер.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

from nemus.core.telegram_bot import TelegramBot


def _bot() -> TelegramBot:
    return TelegramBot.__new__(TelegramBot)


def test_lock_of_dead_thread_is_released():
    bot = _bot()
    lock = threading.Lock()
    lock.acquire()
    holder = threading.Thread(target=lambda: None)
    holder.start()
    holder.join()
    session = SimpleNamespace(lock_owner=holder)

    assert bot._break_stale_agent_lock(session, lock) is True
    assert not lock.locked()
    assert session.lock_owner is None


def test_lock_of_live_thread_is_kept():
    bot = _bot()
    lock = threading.Lock()
    lock.acquire()
    release = threading.Event()
    holder = threading.Thread(target=release.wait, daemon=True)
    holder.start()
    session = SimpleNamespace(lock_owner=holder)
    try:
        assert bot._break_stale_agent_lock(session, lock) is False
        assert lock.locked()
    finally:
        release.set()
        holder.join(timeout=5)
        if lock.locked():
            lock.release()


def test_free_lock_needs_no_breaking():
    bot = _bot()
    lock = threading.Lock()
    session = SimpleNamespace(lock_owner=None)
    assert bot._break_stale_agent_lock(session, lock) is False
    assert not lock.locked()
