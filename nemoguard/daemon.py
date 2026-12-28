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
from PySide6.QtWidgets import QApplication, QStyle, QSystemTrayIcon

from . import auth, client, honeypot, integrity, monitor, selfdefense, store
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

        # наблюдение за ПК: быстрые проверки каждые 2 с, медленные — раз в 20 с
        self._tray = self._make_tray()
        self._honeypot = honeypot.Honeypot(notify=self._notify)
        self._integrity = integrity.IntegrityMonitor(notify=self._notify)
        self._monitor = monitor.PcMonitor(notify=self._notify)
        self._monitor_fast()
        self._fast_timer = QTimer(self.app)
        self._fast_timer.setInterval(2000)
        self._fast_timer.timeout.connect(self._monitor_fast)
        self._fast_timer.start()
        self._slow_timer = QTimer(self.app)
        self._slow_timer.setInterval(20000)
        self._slow_timer.timeout.connect(self._monitor_slow)
        self._slow_timer.start()
        QTimer.singleShot(1500, self._monitor_slow)

    def _tick(self) -> None:
        for path in client.cleanup_requests():
            payload = client.take_request(path)
            if not payload:
                continue
            source = str(payload.get("source") or "")
            reason = str(payload.get("reason") or "")
            action = str(payload.get("action") or "lock")
            if action == "unlock":
                self._unlock_from_request(source, reason)
                continue
            if self._locked:
                store.audit("request_ignored_locked", source=source)
                continue
            self._lock(source=source, reason=reason)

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

    def _unlock_from_request(self, source: str, reason: str) -> None:
        """Удалённая разблокировка по подписанной заявке."""
        if not self._locked:
            store.audit(
                "unlock_request_ignored", source=source, reason="экран не заблокирован"
            )
            return
        store.audit("remote_unlock", source=source, reason=reason)
        self._notify("NemoGuard", "Экран разблокирован по команде.")
        if not self.screen.unlock_remote("remote"):
            store.audit("remote_unlock_failed", source=source)

    def _make_tray(self) -> Any:
        """Значок в трее для всплывающих предупреждений наблюдения."""
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return None
        try:
            if not QSystemTrayIcon.isSystemTrayAvailable():
                return None
            icon = self.app.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxWarning)
            tray = QSystemTrayIcon(icon, self.app)
            tray.setToolTip("NemoGuard")
            tray.show()
            return tray
        except Exception:  # noqa: BLE001
            return None

    def _notify(self, title: str, text: str) -> None:
        tray = getattr(self, "_tray", None)
        if tray is None:
            return
        try:
            tray.showMessage(
                title, text, QSystemTrayIcon.MessageIcon.Warning, 8000
            )
        except Exception:  # noqa: BLE001
            pass

    def _monitor_fast(self) -> None:
        try:
            self._monitor.tick_fast()
        except Exception as exc:  # noqa: BLE001
            store.audit(
                "monitor_error",
                check="tick_fast",
                error=f"{type(exc).__name__}: {exc}",
            )
        try:
            issue = self._honeypot.check()
            if issue and not self._locked:
                self._lock(
                    source="honeypot",
                    reason=f"файл-приманка: {issue.get('file', '')}",
                )
        except Exception as exc:  # noqa: BLE001
            store.audit(
                "monitor_error",
                check="honeypot",
                error=f"{type(exc).__name__}: {exc}",
            )

    def _monitor_slow(self) -> None:
        try:
            self._monitor.tick_slow()
        except Exception as exc:  # noqa: BLE001
            store.audit(
                "monitor_error",
                check="tick_slow",
                error=f"{type(exc).__name__}: {exc}",
            )
        try:
            self._integrity.check()
        except Exception as exc:  # noqa: BLE001
            store.audit(
                "monitor_error",
                check="integrity",
                error=f"{type(exc).__name__}: {exc}",
            )


def _run() -> int:
    if not auth.is_configured():
        store.audit("daemon_error", error="not_configured")
        print(
            "NemoGuard не настроен: задай пароль командой "
            "python -m nemoguard set-password",
            file=sys.stderr,
        )
        return 2
    store.ensure_dir()
    # Если сторож уже работает (например, его подняла задача планировщика),
    # выходим тихо и не пишем каждый раз autostart_installed в аудит.
    other = store.daemon_pid()
    if other and other != os.getpid():
        stream = sys.stderr if sys.stderr is not None else sys.stdout
        if stream is not None:
            print(f"NemoGuard уже работает (PID {other}).", file=stream)
        return 0
    try:
        from . import autostart

        autostart.install()
    except Exception:  # noqa: BLE001
        pass
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("NemoGuard")
    app.setQuitOnLastWindowClosed(False)
    daemon: Any = GuardDaemon(app)
    # PID пишем только после того, как окно и таймер созданы:
    # клиент не должен считать сторож живым, если он упал при старте
    store.write_daemon_pid()
    app.aboutToQuit.connect(store.clear_daemon_pid)
    app._guard_daemon = daemon  # держим ссылку на время работы
    store.audit("daemon_started", pid=os.getpid())
    try:
        selfdefense.ensure_watchdog()
        if not selfdefense.task_installed():
            selfdefense.install_task()
    except Exception:  # noqa: BLE001
        pass
    try:
        return int(app.exec())
    finally:
        store.clear_daemon_pid()


def run() -> int:
    """Точка входа сторожа: любое падение оставляет след в аудите."""
    try:
        return _run()
    except Exception as exc:  # noqa: BLE001
        store.audit("daemon_error", error=f"{type(exc).__name__}: {exc}")
        stream = sys.stderr if sys.stderr is not None else sys.stdout
        if stream is not None:
            print(f"NemoGuard: сбой сторожа ({type(exc).__name__}: {exc})", file=stream)
        return 1


__all__ = ["GuardDaemon", "run"]
