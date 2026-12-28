"""Экран блокировки NemoGuard.

Честное окно, без хуков и «неубиваемых» костылей: topmost-окно на все
мониторы, ввод идёт только в него, счётчик попыток с паузой после ошибок.
Alt+Tab, Win, Ctrl+Alt+Del, Диспетчер задач и перезагрузка его обходят —
это защита от любопытного взгляда, а не граница безопасности.
"""

from __future__ import annotations

import os
import time
from typing import Callable

from PySide6.QtCore import QRect, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import auth, store

MAX_ATTEMPTS = 5
BASE_DELAY = 30.0
MAX_DELAY = 900.0

_STYLE = """
#guardRoot { background: #0b0d12; }
#guardCard {
    background: #141821;
    border: 1px solid #2a3040;
    border-radius: 18px;
}
#guardTitle { color: #e8ecf5; font-size: 34px; font-weight: 700; }
#guardSubtitle { color: #aeb7c9; font-size: 17px; }
#guardHint { color: #7f8aa0; font-size: 13px; }
#guardFooter { color: #55607a; font-size: 11px; }
#guardError { color: #ff7b7b; font-size: 13px; }
#guardInput {
    background: #0e121a;
    color: #e8ecf5;
    border: 1px solid #303a4f;
    border-radius: 10px;
    padding: 10px 12px;
    font-size: 16px;
}
#guardInput:focus { border: 1px solid #5b8cff; }
#guardButton {
    background: #3f6fff;
    color: #ffffff;
    border: none;
    border-radius: 10px;
    padding: 10px 16px;
    font-size: 15px;
    font-weight: 600;
}
#guardButton:disabled { background: #2a3040; color: #66708a; }
"""


class LockScreen(QWidget):
    """Полноэкранный замок. Создаётся один раз, показывается по команде."""

    def __init__(self, on_unlock: Callable[[str], None]) -> None:
        super().__init__(None)
        self._on_unlock = on_unlock
        self._locked = False
        self._attempts = 0
        self._backoff_until = 0.0
        self._unlocking = False

        self.setWindowTitle("NemoGuard")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setObjectName("guardRoot")
        self.setStyleSheet(_STYLE)

        root = QVBoxLayout(self)
        root.setContentsMargins(40, 40, 40, 40)
        root.setAlignment(Qt.AlignmentFlag.AlignCenter)

        card = QFrame(self)
        card.setObjectName("guardCard")
        card.setFixedWidth(440)
        root.addWidget(card, alignment=Qt.AlignmentFlag.AlignCenter)

        box = QVBoxLayout(card)
        box.setContentsMargins(32, 30, 32, 24)
        box.setSpacing(10)

        title = QLabel("NemoGuard", card)
        title.setObjectName("guardTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        box.addWidget(title)

        subtitle = QLabel("Ноутбук заблокирован", card)
        subtitle.setObjectName("guardSubtitle")
        subtitle.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        box.addWidget(subtitle)

        box.addSpacing(10)

        hint = QLabel(
            "Введи пароль Немуси или 6-значный код из Google Authenticator. "
            "Код восстановления из поля пароля тоже подойдёт.",
            card,
        )
        hint.setObjectName("guardHint")
        hint.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        hint.setWordWrap(True)
        box.addWidget(hint)

        self.input = QLineEdit(card)
        self.input.setObjectName("guardInput")
        self.input.setEchoMode(QLineEdit.EchoMode.Password)
        self.input.setPlaceholderText("Пароль")
        self.input.setMaxLength(128)
        self.input.textChanged.connect(self._clear_error_on_edit)
        box.addWidget(self.input)

        self.code_input = QLineEdit(card)
        self.code_input.setObjectName("guardInput")
        self.code_input.setPlaceholderText("Код Google Authenticator: 123-456")
        self.code_input.setMaxLength(7)
        self.code_input.textChanged.connect(self._clear_error_on_edit)
        self.code_input.textEdited.connect(self._format_code)
        self.code_input.returnPressed.connect(self._submit)
        box.addWidget(self.code_input)

        self.error = QLabel("", card)
        self.error.setObjectName("guardError")
        self.error.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.error.setWordWrap(True)
        box.addWidget(self.error)

        self.button = QPushButton("Разблокировать", card)
        self.button.setObjectName("guardButton")
        self.button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.button.clicked.connect(self._submit)
        box.addWidget(self.button)

        recovery = QLabel(
            "Забыли пароль? Подойдёт 6-значный код Google Authenticator или код восстановления.",
            card,
        )
        recovery.setObjectName("guardHint")
        recovery.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        recovery.setWordWrap(True)
        box.addWidget(recovery)

        box.addSpacing(6)

        footer = QLabel(
            "NemoGuard защищает от любопытного взгляда, а не заменяет пароль Windows.",
            card,
        )
        footer.setObjectName("guardFooter")
        footer.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        footer.setWordWrap(True)
        box.addWidget(footer)

        self._top_timer = QTimer(self)
        self._top_timer.setInterval(700)
        self._top_timer.timeout.connect(self._keep_on_top)

        self._backoff_timer = QTimer(self)
        self._backoff_timer.setInterval(250)
        self._backoff_timer.timeout.connect(self._update_backoff_text)

    # ------------------------------------------------------------- показ
    def show_locked(self) -> None:
        self._locked = True
        self._unlocking = False
        self._attempts = 0
        self._backoff_until = 0.0
        self.error.setText("")
        self.input.clear()
        self.code_input.clear()
        self.input.setEnabled(True)
        self.code_input.setEnabled(True)
        self.button.setEnabled(True)
        self.setGeometry(self._virtual_geometry())
        self.show()
        self.raise_()
        self.activateWindow()
        self.input.setFocus(Qt.FocusReason.OtherFocusReason)
        # окно из фонового процесса Windows не отдаёт фокус сразу:
        # пробуем ещё раз, когда окно уже на экране
        QTimer.singleShot(0, self._take_foreground)
        QTimer.singleShot(150, self._take_foreground)
        self._top_timer.start()

    @staticmethod
    def _virtual_geometry() -> QRect:
        geo = QRect()
        for screen in QGuiApplication.screens():
            geo = geo.united(screen.geometry())
        return geo

    def _take_foreground(self) -> None:
        """Забирает фокус ввода: без него не работают клавиатура и кнопки."""
        if not self._locked:
            return
        self.raise_()
        self.activateWindow()
        self._force_foreground_windows()
        if not (self.input.hasFocus() or self.code_input.hasFocus()):
            self.input.setFocus(Qt.FocusReason.OtherFocusReason)

    def _force_foreground_windows(self) -> None:
        """Честный SetForegroundWindow без хуков: окну нужен фокус с клавиатуры."""
        if os.name != "nt":
            return
        try:
            import ctypes

            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            hwnd = int(self.winId())
            if user32.GetForegroundWindow() == hwnd:
                return
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            fg = user32.GetForegroundWindow()
            fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
            this_tid = kernel32.GetCurrentThreadId()
            attached = False
            if fg_tid and fg_tid != this_tid:
                attached = bool(user32.AttachThreadInput(this_tid, fg_tid, True))
            try:
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
                user32.SetActiveWindow(hwnd)
            finally:
                if attached:
                    user32.AttachThreadInput(this_tid, fg_tid, False)
        except Exception:  # noqa: BLE001
            pass

    def _keep_on_top(self) -> None:
        if not self._locked:
            return
        self.raise_()
        if not self.isActiveWindow():
            self._take_foreground()

    # ------------------------------------------------------------ ввод
    def _in_backoff(self) -> bool:
        return time.monotonic() < self._backoff_until

    def _format_code(self, text: str) -> None:
        """Ставит дефис после третьей цифры: «123456» → «123-456»."""
        from . import totp

        pretty = totp.format_code(text)
        if pretty != text:
            self.code_input.setText(pretty)
            self.code_input.setCursorPosition(len(pretty))

    def _clear_error_on_edit(self, _text: str = "") -> None:
        """Начало ввода после ошибки убирает старое сообщение."""
        if self._attempts and not self._in_backoff():
            self.error.setText("")

    def _submit(self) -> None:
        if not self._locked or self._unlocking or self._in_backoff():
            return
        password = self.input.text()
        code = self.code_input.text()
        if not password and not code:
            return
        details = auth.check_unlock_details(password, code)
        method = str(details["method"])
        self.input.clear()
        self.code_input.clear()
        if method:
            self._attempts = 0
            self._unlocking = True
            store.audit("unlock", method=method)
            self._hide_after_unlock()
            self._on_unlock(method)
            return
        self._attempts += 1
        store.audit(
            "unlock_failed",
            attempt=self._attempts,
            password_ok=bool(details["password_ok"]),
            totp_ok=bool(details["totp_ok"]),
            recovery_ok=bool(details["recovery_ok"]),
        )
        if self._attempts >= MAX_ATTEMPTS:
            delay = min(BASE_DELAY * (2 ** (self._attempts - MAX_ATTEMPTS)), MAX_DELAY)
            self._backoff_until = time.monotonic() + delay
            self.input.setEnabled(False)
            self.code_input.setEnabled(False)
            self.button.setEnabled(False)
            self.error.setText(f"Слишком много ошибок. Подожди {int(delay)} с.")
            self._backoff_timer.start()
        else:
            left = MAX_ATTEMPTS - self._attempts
            self.error.setText(auth.unlock_error_text(details, left))
            self.input.setFocus(Qt.FocusReason.OtherFocusReason)

    def _update_backoff_text(self) -> None:
        left = self._backoff_until - time.monotonic()
        if left <= 0:
            self._backoff_timer.stop()
            self._backoff_until = 0.0
            self.error.setText("")
            self.input.setEnabled(True)
            self.code_input.setEnabled(True)
            self.button.setEnabled(True)
            self.input.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        self.error.setText(f"Слишком много ошибок. Подожди {int(left) + 1} с.")

    def _hide_after_unlock(self) -> None:
        self._locked = False
        self._top_timer.stop()
        self._backoff_timer.stop()
        self.hide()

    def unlock_remote(self, method: str = "remote") -> bool:
        """Снимает замок по подписанной заявке (Telegram/CLI)."""
        if not self._locked:
            return False
        self._attempts = 0
        self._unlocking = False
        self._backoff_until = 0.0
        self.error.setText("")
        self.input.clear()
        self.code_input.clear()
        self.input.setEnabled(True)
        self.code_input.setEnabled(True)
        self.button.setEnabled(True)
        self._hide_after_unlock()
        self._on_unlock(method)
        return True

    # ------------------------------------------------ защита от закрытия
    def closeEvent(self, event) -> None:  # noqa: N802
        if self._locked:
            event.ignore()
            return
        super().closeEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if self._locked and event.key() == Qt.Key.Key_Escape:
            event.ignore()
            return
        super().keyPressEvent(event)

    def is_locked(self) -> bool:
        return self._locked


__all__ = ["LockScreen", "MAX_ATTEMPTS", "BASE_DELAY", "MAX_DELAY"]
