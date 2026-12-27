"""Сторож NemoGuard: отдельный процесс, который держит замок.

Запуск: ``pythonw -m nemoguard run`` (обычно его поднимает клиент).
Правила:
* при старте проверяет флаг блокировки на диске: если он выставлен,
  замок показывается сразу — падение Немуси или сторожа его не снимает;
* заявки из ``requests/`` проверяются по HMAC-подписи и свежести;
* разблокировка — только пароль или код восстановления.
"""

from __future__ import annotations

import os
import sys
from typing import Any

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from . import auth, client, store
from .lock_screen import LockScreen


class GuardDaemon:
    def __init__(self, app: QApplication) -> None:
        self.app = app
        self._locked = False
        self.screen = LockScreen(self._on_unlock)

        state = store.get_state()
        if state["locked"]:
            self._lock(
                source=state.get("source") or "state",
                reason=state.get("reason") or "",
                restored=True,
            )

        self._timer = QTimer(self.app)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _tick(self) -> None:
        for path in client.cleanup_requests():
            payload = client.take_request(path)
            if not payload:
                continue
            if self._locked:
                store.audit("request_ignored_locked", source=payload.get("source", ""))
                continue
            self._lock(
                source=str(payload.get("source") or ""),
                reason=str(payload.get("reason") or ""),
            )

    def _lock(self, *, source: str, reason: str, restored: bool = False) -> None:
        if self._locked:
            return
        self._locked = True
        store.set_locked(True, reason=reason, source=source)
        store.audit("locked", source=source, reason=reason, restored=restored)
        self.screen.show_locked()

    def _on_unlock(self, method: str) -> None:
        self._locked = False
        store.set_locked(False)
        store.audit("unlocked_state", method=method)


def run() -> int:
    if not auth.is_configured():
        print(
            "NemoGuard не настроен: задай пароль командой "
            "python -m nemoguard set-password",
            file=sys.stderr,
        )
        return 2
    store.ensure_dir()
    try:
        from . import autostart

        autostart.install()
    except Exception:  # noqa: BLE001
        pass
    other = store.daemon_pid()
    if other and other != os.getpid():
        print(f"NemoGuard уже работает (PID {other}).", file=sys.stderr)
        return 0
    store.write_daemon_pid()
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("NemoGuard")
    app.setQuitOnLastWindowClosed(False)
    app.aboutToQuit.connect(store.clear_daemon_pid)
    daemon: Any = GuardDaemon(app)
    app._guard_daemon = daemon  # держим ссылку на время работы
    store.audit("daemon_started", pid=os.getpid())
    try:
        return int(app.exec())
    finally:
        store.clear_daemon_pid()


__all__ = ["GuardDaemon", "run"]
