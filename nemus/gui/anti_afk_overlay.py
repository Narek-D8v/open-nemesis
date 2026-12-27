"""Маленький оверлей статуса анти-АФК.

Запускается демоном/приложением, читает ``data/anti_afk.json`` и показывает
небольшую плашку, пока режим включён. В обычном состоянии плашка почти
прозрачная и пропускает клики сквозь себя. При наведении мыши становится
заметнее и её можно перетаскивать; позиция запоминается.
"""

from __future__ import annotations

import ctypes
import json
import platform
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import Qt, QTimer  # noqa: E402
from PySide6.QtGui import QColor, QCursor, QFont, QPainter, QPainterPath  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

STATE_FILE = ROOT / "data" / "anti_afk.json"
POS_FILE = ROOT / "data" / "anti_afk_overlay_pos.json"
_WINDOWS = platform.system() == "Windows"

_MODE_LABELS = {"display": "экран", "input": "ввод", "both": "экран и ввод"}
#: прозрачность плашки: почти невидима, пока курсор не наведён
_OPACITY_IDLE = 0.24
_OPACITY_HOVER = 0.82

_GWL_EXSTYLE = -20
_WS_EX_TRANSPARENT = 0x00000020


class AntiAfkOverlay(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedSize(226, 58)
        self.setWindowOpacity(_OPACITY_IDLE)
        self._hovered = False
        self._dragging = False
        self._drag_anchor = None
        self._drag_origin = None
        self._click_through: bool | None = None
        self._title = "Анти-АФК"
        self._line = ""
        self._accent = QColor(80, 220, 140)
        self._seen_active = False
        self._off_since = 0.0
        self._stale = False
        self._place()

    # ------------------------------------------------------------- положение
    def _screen_area(self):
        screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        return screen.availableGeometry() if screen is not None else None

    def _place(self) -> None:
        """Восстанавливает сохранённую позицию или ставит в правый верх."""
        area = self._screen_area()
        if area is None:
            return
        try:
            saved = json.loads(POS_FILE.read_text(encoding="utf-8"))
            x, y = int(saved.get("x")), int(saved.get("y"))
            if area.left() <= x <= area.right() - self.width() and area.top() <= y <= area.bottom() - self.height():
                self.move(x, y)
                return
        except (OSError, ValueError, TypeError):
            pass
        self.move(area.right() - self.width() - 18, area.top() + 18)

    def _save_position(self) -> None:
        try:
            POS_FILE.parent.mkdir(parents=True, exist_ok=True)
            POS_FILE.write_text(
                json.dumps({"x": self.x(), "y": self.y()}), encoding="utf-8"
            )
        except OSError:
            pass

    # ---------------------------------------------------------- клики и мышь
    def _set_click_through(self, enabled: bool) -> None:
        """Включает/выключает пропуск кликов сквозь окно (Windows)."""
        if not _WINDOWS or self._click_through == enabled:
            return
        self._click_through = enabled
        try:
            user32 = ctypes.windll.user32
            hwnd = ctypes.c_void_p(int(self.winId()))
            user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.GetWindowLongW.restype = ctypes.c_long
            user32.SetWindowLongW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_long,
            ]
            user32.SetWindowLongW.restype = ctypes.c_long
            style = int(user32.GetWindowLongW(hwnd, _GWL_EXSTYLE))
            if enabled:
                style |= _WS_EX_TRANSPARENT
            else:
                style &= ~_WS_EX_TRANSPARENT
            user32.SetWindowLongW(hwnd, _GWL_EXSTYLE, style)
            # применяем стиль сразу, без перемещения/активации окна
            user32.SetWindowPos.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            user32.SetWindowPos(
                hwnd, None, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020
            )
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _key_down(vk: int) -> bool:
        """Нажата ли клавиша сейчас (для перетаскивания без захвата мыши)."""
        if not _WINDOWS:
            return False
        try:
            return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)
        except Exception:  # noqa: BLE001
            return False

    def poll_mouse(self) -> None:
        """Следит за курсором: прозрачность, клики сквозь, перетаскивание.

        Окно всегда пропускает клики (WS_EX_TRANSPARENT). Наведение и
        перетаскивание считаем по глобальной позиции курсора: тащить нужно
        с зажатым Ctrl (или Shift) и левой кнопкой мыши.
        """
        if not self.isVisible():
            return
        pos = QCursor.pos()
        inside = self.rect().contains(self.mapFromGlobal(pos))
        if self._dragging:
            inside = True
        if inside != self._hovered:
            self._hovered = inside
            self.setWindowOpacity(_OPACITY_HOVER if inside else _OPACITY_IDLE)
        # всегда пропускаем клики сквозь себя: кнопки под плашкой нажимаются
        self._set_click_through(True)

        left_down = self._key_down(0x01)  # VK_LBUTTON
        modifier = self._key_down(0x11) or self._key_down(0x10)  # Ctrl или Shift
        if not self._dragging:
            if inside and modifier and left_down:
                self._dragging = True
                self._drag_anchor = (pos.x(), pos.y())
                self._drag_origin = (self.x(), self.y())
                self.setWindowOpacity(_OPACITY_HOVER)
            return
        if not left_down:
            self._dragging = False
            self._drag_anchor = None
            self._drag_origin = None
            self._save_position()
            return
        if self._drag_anchor is not None and self._drag_origin is not None:
            dx = pos.x() - self._drag_anchor[0]
            dy = pos.y() - self._drag_anchor[1]
            self.move(self._drag_origin[0] + dx, self._drag_origin[1] + dy)
            self._hovered = True
            self.update()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        QTimer.singleShot(0, self.poll_mouse)

    # ------------------------------------------------------------- отрисовка
    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(0, 0, self.width(), self.height(), 10, 10)
        painter.fillPath(path, QColor(18, 20, 26, 235))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._accent)
        painter.drawRoundedRect(10, 10, 4, self.height() - 20, 2, 2)
        painter.setPen(QColor(235, 240, 245))
        painter.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        painter.drawText(22, 21, self._title)
        if self._hovered:
            painter.setPen(QColor(150, 165, 180))
            painter.setFont(QFont("Segoe UI", 7))
            painter.drawText(158, 20, "Ctrl + тащи" if not self._dragging else "тащу…")
        painter.setPen(QColor(190, 200, 210))
        painter.setFont(QFont("Segoe UI", 8))
        painter.drawText(22, 39, self._line)

    # ------------------------------------------------------------- состояние
    def _read_state(self) -> dict:
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def tick(self) -> None:
        data = self._read_state()
        now = time.time()
        active = bool(data.get("active"))
        if active:
            self._off_since = 0.0
            updated = float(data.get("updated_at") or 0.0)
            interval = float(data.get("interval_sec") or 60.0)
            stale_after = max(180.0, interval * 3.0 + 60.0)
            self._stale = bool(updated and now - updated > stale_after)
            self._seen_active = True
            self._title = "Анти-АФК: ВКЛ"
            self._accent = QColor(80, 220, 140)
            mode = _MODE_LABELS.get(str(data.get("mode") or "both"), "экран и ввод")
            if self._stale:
                self._line = "нет связи с Немусьей"
                self._accent = QColor(240, 170, 60)
            else:
                left = max(0, int(float(data.get("next_tick") or now) - now))
                self._line = f"{mode} · тик через ~{left} с"
            if not self.isVisible():
                self.show()
            self.update()
            return
        if self._seen_active:
            if self._off_since == 0.0:
                self._off_since = now
            if not self.isVisible():
                QApplication.quit()
                return
            self._title = "Анти-АФК: ВЫКЛ"
            self._accent = QColor(150, 160, 170)
            self._line = "Windows снова может уснуть"
            self.update()
            if now - self._off_since >= 1.5:
                QApplication.quit()
            return
        QApplication.quit()


def main() -> int:
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    widget = AntiAfkOverlay()
    state_timer = QTimer(widget)
    state_timer.timeout.connect(widget.tick)
    state_timer.start(300)
    mouse_timer = QTimer(widget)
    mouse_timer.timeout.connect(widget.poll_mouse)
    mouse_timer.start(30)
    widget.tick()
    widget.poll_mouse()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
