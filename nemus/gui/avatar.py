"""Окно персонажа (аватар) поверх остальных окон.

Три уровня реализации, выбор — в настройках (``avatar.mode``):

* ``sprites`` — 2D-спрайты: PNG/WebP/GIF/APNG из ``avatar.sprites_dir``
  (``idle``, ``thinking``, ``speaking``, ``alert``, ``locked``). Если файлов
  нет, рисуется встроенный персонаж.
* ``skeleton`` — 2D-скелет без внешнего SDK: дыхание, моргание, наклон
  головы, движение глаз и губ (встроенный parametric-риг).
* ``3d`` — отдельный процесс с WebGL/Three.js (``QWebEngineView``): загружает
  VRM/GLB/GLTF из ``avatar.model_path`` или рисует встроенного 3D-персонажа.
  Персонаж «живёт»: гуляет по нижнему краю экрана, моргает и косится по-человечески,
  зевает, потягивается, садится и засыпает, когда пользователь долго ничего не делает.

Окно прозрачное и без рамки; состояние приходит из ``MainWindow.state_changed``.
"""

from __future__ import annotations

import ctypes
import importlib.util
import json
import logging
import math
import os
import random
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, QObject, QPoint, QProcess, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QCursor,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QApplication, QMenu, QWidget

from nemus.config import PROJECT_ROOT, AvatarConfig
from nemus.core.state import AssistState
from nemus.utils.avatar_state import (
    acquire_lock,
    ensure_process,
    lock_pid,
    read_raw_state,
    read_state,
    release_lock,
    stop_process,
    windowless_python,
    write_state,
)

logger = logging.getLogger(__name__)

#: имена состояний персонажа
AVATAR_STATES = ("idle", "listening", "thinking", "speaking", "alert", "locked")

#: синонимы файлов спрайтов для каждого состояния
SPRITE_ALIASES: dict[str, tuple[str, ...]] = {
    "idle": ("idle", "default", "normal"),
    "listening": ("listening", "listen", "alert"),
    "thinking": ("thinking", "think"),
    "speaking": ("speaking", "speak", "talk"),
    "alert": ("alert", "error", "warning"),
    "locked": ("locked", "lock", "sleep"),
}

#: расширения спрайтов, которые умеет показать Qt
SPRITE_EXTS = (".png", ".apng", ".webp", ".gif")

#: целевые параметры движения для каждого состояния (плавно сглаживаются)
_GESTURES: dict[str, dict[str, float]] = {
    "idle": {
        "arm_l": 16.0, "arm_r": 16.0, "bend_l": 12.0, "bend_r": 12.0,
        "wave_l": 4.0, "wave_r": 4.0, "wave_speed": 1.6,
        "bob_amp": 4.0, "bob_speed": 2.0, "tilt_base": 0.0,
        "tilt_amp": 2.5, "tilt_speed": 1.5,
    },
    "listening": {
        "arm_l": 22.0, "arm_r": 24.0, "bend_l": 18.0, "bend_r": 22.0,
        "wave_l": 3.0, "wave_r": 3.0, "wave_speed": 2.4,
        "bob_amp": 2.5, "bob_speed": 4.0, "tilt_base": 2.0,
        "tilt_amp": 4.0, "tilt_speed": 2.4,
    },
    "thinking": {
        "arm_l": 14.0, "arm_r": 50.0, "bend_l": 8.0, "bend_r": 150.0,
        "wave_l": 2.0, "wave_r": 0.0, "wave_speed": 1.1,
        "bob_amp": 3.0, "bob_speed": 1.4, "tilt_base": -6.0,
        "tilt_amp": 1.5, "tilt_speed": 1.1,
    },
    "speaking": {
        "arm_l": 35.0, "arm_r": 35.0, "bend_l": 130.0, "bend_r": 130.0,
        "wave_l": 12.0, "wave_r": 12.0, "wave_speed": 5.0,
        "bob_amp": 3.0, "bob_speed": 9.0, "tilt_base": 0.0,
        "tilt_amp": 3.0, "tilt_speed": 3.0,
    },
    "alert": {
        "arm_l": 55.0, "arm_r": 55.0, "bend_l": 140.0, "bend_r": 140.0,
        "wave_l": 12.0, "wave_r": 12.0, "wave_speed": 12.0,
        "bob_amp": 2.0, "bob_speed": 12.0, "tilt_base": 3.0,
        "tilt_amp": 2.0, "tilt_speed": 14.0,
    },
    "locked": {
        "arm_l": 10.0, "arm_r": 10.0, "bend_l": 8.0, "bend_r": 8.0,
        "wave_l": 0.0, "wave_r": 0.0, "wave_speed": 1.0,
        "bob_amp": 0.5, "bob_speed": 1.0, "tilt_base": -2.0,
        "tilt_amp": 0.0, "tilt_speed": 1.0,
    },
    # позы-реакции на мышь (не состояния)
    "hover": {
        "arm_l": 24.0, "arm_r": 28.0, "bend_l": 20.0, "bend_r": 30.0,
        "wave_l": 6.0, "wave_r": 6.0, "wave_speed": 2.6,
        "bob_amp": 3.5, "bob_speed": 2.8, "tilt_base": 2.0,
        "tilt_amp": 4.0, "tilt_speed": 2.2,
    },
    "happy": {
        "arm_l": 55.0, "arm_r": 55.0, "bend_l": 140.0, "bend_r": 140.0,
        "wave_l": 16.0, "wave_r": 16.0, "wave_speed": 9.0,
        "bob_amp": 7.0, "bob_speed": 9.0, "tilt_base": 3.0,
        "tilt_amp": 5.0, "tilt_speed": 4.0,
    },
    "held": {
        "arm_l": 48.0, "arm_r": 48.0, "bend_l": 135.0, "bend_r": 135.0,
        "wave_l": 14.0, "wave_r": 14.0, "wave_speed": 11.0,
        "bob_amp": 2.0, "bob_speed": 11.0, "tilt_base": 0.0,
        "tilt_amp": 3.0, "tilt_speed": 10.0,
    },
}


def state_name(state: Any) -> str:
    """Переводит AssistState/строку в имя состояния персонажа."""
    value = getattr(state, "value", state)
    value = str(value).lower()
    if value in ("listening", "thinking", "speaking", "alert", "locked"):
        return value
    if value in ("error", "failed"):
        return "alert"
    return "idle"


def _is_animated(path: Path) -> bool:
    return path.suffix.lower() in (".gif", ".webp", ".apng")


# ====================================================== окна Windows (сидеть на окнах)
_GA_ROOT = 2
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x80
_SKIP_CLASSES = {
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "Windows.UI.Core.CoreWindow",
    "ApplicationManager_DesktopShellWindow",
}


class _Rect:
    def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top


def _win32_ready() -> bool:
    return sys.platform == "win32"


def _win32_rect(hwnd: int) -> _Rect | None:
    if not _win32_ready() or not hwnd:
        return None
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        rect = wintypes.RECT()
        if not user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect)):
            return None
        return _Rect(rect.left, rect.top, rect.right, rect.bottom)
    except Exception:  # noqa: BLE001
        return None


def _win32_pid(hwnd: int) -> int:
    try:
        user32 = ctypes.windll.user32
        pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
        return int(pid.value)
    except Exception:  # noqa: BLE001
        return 0


def _win32_class(hwnd: int) -> str:
    try:
        user32 = ctypes.windll.user32
        buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(ctypes.c_void_p(hwnd), buf, 128)
        return buf.value
    except Exception:  # noqa: BLE001
        return ""


def _win32_usable(hwnd: int, own_pid: int) -> _Rect | None:
    """Возвращает прямоугольник окна, если на нём можно «сидеть»."""
    if not hwnd or _win32_pid(hwnd) == own_pid:
        return None
    try:
        user32 = ctypes.windll.user32
        if not user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
            return None
        if user32.IsIconic(ctypes.c_void_p(hwnd)):
            return None
        exstyle = user32.GetWindowLongW(ctypes.c_void_p(hwnd), _GWL_EXSTYLE)
        if exstyle & _WS_EX_TOOLWINDOW:
            return None
        if _win32_class(hwnd) in _SKIP_CLASSES:
            return None
        rect = _win32_rect(hwnd)
        if rect is None or rect.width < 150 or rect.height < 80:
            return None
        return rect
    except Exception:  # noqa: BLE001
        return None


def _window_under_point(x: int, y: int, own_pid: int) -> tuple[int, _Rect] | None:
    """Окно приложения под точкой экрана (не наше окно и не рабочий стол)."""
    if not _win32_ready():
        return None
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        point = wintypes.POINT(int(x), int(y))
        user32.WindowFromPoint.argtypes = [wintypes.POINT]
        user32.WindowFromPoint.restype = ctypes.c_void_p
        user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        user32.GetAncestor.restype = ctypes.c_void_p
        hwnd = user32.WindowFromPoint(point)
        if not hwnd:
            return None
        root = user32.GetAncestor(hwnd, _GA_ROOT) or hwnd
        hwnd_int = int(root)
        rect = _win32_usable(hwnd_int, own_pid)
        if rect is None:
            return None
        return hwnd_int, rect
    except Exception:  # noqa: BLE001
        return None


def _foreground_window(own_pid: int) -> tuple[int, _Rect] | None:
    if not _win32_ready():
        return None
    try:
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        hwnd_int = int(hwnd)
        rect = _win32_usable(hwnd_int, own_pid)
        if rect is None:
            return None
        return hwnd_int, rect
    except Exception:  # noqa: BLE001
        return None


# ============================================== жизнь на рабочем столе (3D)
def _user_idle_seconds() -> float:
    """Сколько секунд пользователь ничего не нажимал и не двигал мышью (Windows)."""
    if not _win32_ready():
        return 0.0
    try:
        from ctypes import wintypes

        class _LastInput(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        info = _LastInput()
        info.cbSize = ctypes.sizeof(_LastInput)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        now = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
        return max(0.0, ((now - info.dwTime) & 0xFFFFFFFF) / 1000.0)
    except Exception:  # noqa: BLE001
        return 0.0


class _Wanderer:
    """Решает, когда и куда персонаж идёт по нижнему краю экрана.

    Чистая логика без Qt: на вход — время, положение окна и границы экрана,
    на выход — новая координата X. Скорость плавно разгоняется и тормозит,
    как у человека; ``norm`` — скорость в долях от полной (−1…1) для походки.
    """

    SPEED_H = 0.40  # скорость в высотах окна в секунду

    def __init__(self, rng: random.Random | None = None) -> None:
        self.rng = rng or random.Random()
        self.vel = 0.0
        self.target: float | None = None
        self.next_at = 0.0
        self.x = 0.0
        self._started = False

    @property
    def moving(self) -> bool:
        return abs(self.vel) > 1.0 or self.target is not None

    def norm(self, height: float) -> float:
        full = self.SPEED_H * max(1.0, height)
        return max(-1.0, min(1.0, self.vel / full))

    def stop(self, now: float, pause: tuple[float, float] = (4.0, 12.0)) -> None:
        self.target = None
        self.next_at = now + self.rng.uniform(*pause)

    def update(
        self,
        now: float,
        dt: float,
        x: float,
        width: float,
        height: float,
        left: float,
        right: float,
        allowed: bool,
        calm: bool,
    ) -> float:
        """Возвращает новую X окна. ``allowed`` — можно ли вообще ходить,
        ``calm`` — рядом нет курсора пользователя (иначе стоит и общается)."""
        if not self._started:
            self._started = True
            self.next_at = now + self.rng.uniform(6.0, 14.0)
        if not self.moving:
            self.x = x
        speed = self.SPEED_H * max(1.0, height)
        max_x = right - width
        if not allowed:
            self.target = None
        elif self.target is None and calm and now >= self.next_at:
            span = self.rng.uniform(0.8, 3.0) * height
            sign = self.rng.choice((-1.0, 1.0))
            goal = self.x + sign * span
            if goal < left or goal > max_x:
                sign = -sign
                goal = self.x + sign * span
            goal = max(left, min(goal, max_x))
            if abs(goal - self.x) < 0.4 * height:
                self.next_at = now + 2.0
            else:
                self.target = goal
        if self.target is not None and not calm and abs(self.target - self.x) > 0.5 * height:
            # подошли к ней — останавливается поздороваться
            self.target = None
            self.next_at = now + self.rng.uniform(5.0, 10.0)
        desired = 0.0
        if self.target is not None:
            diff = self.target - self.x
            if abs(diff) < 3.0 and abs(self.vel) < 25.0:
                self.target = None
                self.vel = 0.0
                self.next_at = now + self.rng.uniform(5.0, 15.0)
            else:
                ease = max(0.25, min(1.0, abs(diff) / (0.6 * height)))
                desired = math.copysign(speed * ease, diff)
        accel = speed * 2.5 * dt
        self.vel += max(-accel, min(accel, desired - self.vel))
        if abs(self.vel) < 0.5 and desired == 0.0:
            self.vel = 0.0
        self.x = max(left, min(self.x + self.vel * dt, max_x))
        if self.x <= left or self.x >= max_x:
            self.vel = 0.0
            self.target = None
        return self.x


class AvatarWindow(QWidget):
    """Прозрачное окно персонажа: спрайты или 2D-скелет."""

    def __init__(self, cfg: AvatarConfig) -> None:
        super().__init__(None)
        self.cfg = cfg
        self.mode = "skeleton" if cfg.mode == "skeleton" else "sprites"
        self.avatar_state = "idle"
        self._size = max(120, int(cfg.size or 280))
        self._phase = 0.0
        self._last_tick = time.monotonic()
        self._blink_at = time.monotonic() + 2.5
        self._blink_until = 0.0
        self._look_x = 0.0
        self._look_y = 0.0
        self._anim: dict[str, float] = dict(_GESTURES["idle"])
        self._drag_offset: QPoint | None = None
        self._press_pos: QPoint | None = None
        self._dragging = False
        self._hover = False
        self._react_until = 0.0
        self._happy = False
        self._host_hwnd: int | None = None
        self._host_offset: float = 0.5
        self._movie: Any = None
        self._movie_path: Path | None = None
        self._sprite: QPixmap | None = None
        self._sprite_state: str = ""
        self._sprite_at = 0.0
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setWindowTitle("Немуся — персонаж")
        self.setWindowOpacity(max(0.2, min(1.0, float(cfg.opacity or 1.0))))
        self.setFixedSize(self._size, int(self._size * 1.18))
        self._place_corner()
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self._host_timer = QTimer(self)
        self._host_timer.setInterval(80)
        self._host_timer.timeout.connect(self._follow_host)
        self._load_sprite()

    def _place_corner(self) -> None:
        """Ставит окно в правый нижний угол экрана с отступом."""
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        x = area.x() + area.width() - self.width() - 24
        y = area.y() + area.height() - self.height() - 16
        self.move(x, y)

    # ------------------------------------------------------------- спрайты
    def _sprites_dir(self) -> Path:
        raw = str(self.cfg.sprites_dir or "data/avatar/sprites")
        path = Path(raw)
        if not path.is_absolute():
            path = Path(PROJECT_ROOT) / path
        return path

    def _find_sprite(self, state: str) -> Path | None:
        folder = self._sprites_dir()
        for name in SPRITE_ALIASES.get(state, (state,)):
            for ext in SPRITE_EXTS:
                candidate = folder / f"{name}{ext}"
                if candidate.is_file():
                    return candidate
        return None

    def _load_sprite(self) -> None:
        self._sprite = None
        self._movie = None
        self._movie_path = None
        self._sprite_state = ""
        if self.mode != "sprites":
            return
        path = self._find_sprite(self.avatar_state)
        if path is None:
            path = self._find_sprite("idle")
        if path is None:
            return
        if _is_animated(path):
            from PySide6.QtGui import QMovie

            movie = QMovie(str(path))
            if movie.isValid():
                movie.setCacheMode(QMovie.CacheMode.CacheAll)
                movie.start()
                self._movie = movie
                self._movie_path = path
                self._sprite_state = self.avatar_state
                return
        pix = QPixmap(str(path))
        if not pix.isNull():
            self._sprite = pix
            self._sprite_state = self.avatar_state

    def set_avatar_state(self, state: str) -> None:
        if state not in AVATAR_STATES:
            state = "idle"
        if state == self.avatar_state:
            return
        self.avatar_state = state
        if self.mode == "sprites":
            self._load_sprite()
        self.update()

    # ----------------------------------------------------------- управление
    def _tick(self) -> None:
        now = time.monotonic()
        dt = min(0.1, max(0.0, now - self._last_tick))
        self._last_tick = now
        self._phase += dt
        if self._dragging:
            pose = "held"
        elif now < self._react_until:
            pose = "happy"
        elif self._hover and self.avatar_state in ("idle", "locked"):
            pose = "hover"
        else:
            pose = self.avatar_state
        self._happy = now < self._react_until
        target = _GESTURES.get(pose, _GESTURES["idle"])
        k = 1.0 - math.exp(-dt * 8.0)
        for key, value in target.items():
            current = self._anim.get(key, value)
            self._anim[key] = current + (value - current) * k
        self._update_look(dt)
        if now >= self._blink_at:
            self._blink_until = now + 0.14
            self._blink_at = now + 2.2 + (hash(now) % 180) / 100.0
        self.update()

    def _update_look(self, dt: float) -> None:
        """Глаза тянутся к курсору мыши на экране."""
        target_x = target_y = 0.0
        try:
            pos = QCursor.pos()
            geo = self.geometry()
            cx = geo.x() + geo.width() / 2.0
            cy = geo.y() + geo.height() * 0.42
            dx = pos.x() - cx
            dy = pos.y() - cy
            dist = math.hypot(dx, dy)
            if dist > 1.0:
                strength = min(1.0, dist / 180.0)
                target_x = dx / dist * strength
                target_y = dy / dist * strength
        except Exception:  # noqa: BLE001
            pass
        k = 1.0 - math.exp(-dt * 10.0)
        self._look_x += (target_x - self._look_x) * k
        self._look_y += (target_y - self._look_y) * k

    def _blinking(self) -> bool:
        return time.monotonic() < self._blink_until

    def react(self, kind: str = "pat", seconds: float = 1.4) -> None:
        """Короткая реакция на действие мышью: клик/поглаживание."""
        if kind == "pat":
            self._react_until = time.monotonic() + seconds
        self.update()

    def enterEvent(self, event: Any) -> None:  # noqa: N802
        self._hover = True
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:  # noqa: N802
        self._hover = False
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.pos()
            self._press_pos = event.globalPosition().toPoint()
            self._dragging = False
            event.accept()
        elif event.button() == Qt.MouseButton.RightButton:
            self._show_menu(event.globalPosition().toPoint())

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            point = event.globalPosition().toPoint()
            if (
                self._press_pos is not None
                and (point - self._press_pos).manhattanLength() > 5
            ):
                self._dragging = True
            self.move(point - self._drag_offset)
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        was_dragging = self._dragging
        point = event.globalPosition().toPoint()
        self._drag_offset = None
        self._press_pos = None
        self._dragging = False
        if event.button() == Qt.MouseButton.LeftButton:
            if was_dragging:
                self._attach_to_window_at(point.x(), point.y())
            else:
                self.react("pat")

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._host_hwnd is not None:
            self.detach_from_window()
        else:
            self._attach_to_window_at(
                self.x() + self.width() // 2,
                self.y() + self.height() - 6,
            )

    def _show_menu(self, pos: QPoint) -> None:
        menu = QMenu(self)
        if self._host_hwnd is not None:
            menu.addAction("Отцепить от окна", self.detach_from_window)
        else:
            menu.addAction(
                "Сесть на окно под персонажем",
                lambda: self._attach_to_window_at(
                    self.x() + self.width() // 2,
                    self.y() + self.height() - 6,
                ),
            )
        menu.addAction("Показать 2D-персонажа", lambda: self.set_avatar_state("idle"))
        menu.addAction("Скрыть персонажа", self.hide)
        menu.addAction("Закрыть аватар", self._close_avatar)
        menu.exec(pos)

    def _close_avatar(self) -> None:
        """Закрывает окно и останавливает процесс аватара."""
        try:
            write_state("quit")
        except Exception:  # noqa: BLE001
            pass
        self.close()

    # ---------------------------------------------- сидеть на окнах приложений
    def _attach_to_window_at(self, x: int, y: int) -> None:
        """Садится на верхний край окна приложения под точкой (x, y)."""
        found = _window_under_point(x, y, os.getpid())
        if found is None:
            self.detach_from_window()
            return
        hwnd, rect = found
        self._host_hwnd = hwnd
        offset = (x - rect.left) / max(1, rect.width)
        self._host_offset = max(0.06, min(0.94, offset))
        self._host_timer.start()
        self._follow_host()

    def detach_from_window(self) -> None:
        self._host_hwnd = None
        self._host_timer.stop()

    def _follow_host(self) -> None:
        """Держит персонажа на верхнем крае окна, пока окно двигается."""
        hwnd = self._host_hwnd
        if hwnd is None:
            self._host_timer.stop()
            return
        if not _win32_ready():
            self.detach_from_window()
            return
        try:
            user32 = ctypes.windll.user32
            if not user32.IsWindow(ctypes.c_void_p(hwnd)) or user32.IsIconic(
                ctypes.c_void_p(hwnd)
            ):
                self.detach_from_window()
                return
        except Exception:  # noqa: BLE001
            self.detach_from_window()
            return
        rect = _win32_rect(hwnd)
        if rect is None:
            self.detach_from_window()
            return
        x = int(rect.left + rect.width * self._host_offset - self.width() / 2)
        # лапки чуть заходят на кромку окна
        y = int(rect.top - self.height() + 14)
        self.move(x, y)
        self.raise_()

    def hideEvent(self, event: Any) -> None:  # noqa: N802
        self._host_timer.stop()
        super().hideEvent(event)

    def showEvent(self, event: Any) -> None:  # noqa: N802
        super().showEvent(event)
        if self._host_hwnd is not None:
            self._host_timer.start()

    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        super().resizeEvent(event)

    # -------------------------------------------------------------- отрисовка
    def paintEvent(self, event: Any) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        rect = self.rect()
        if self.mode == "sprites":
            if self._draw_sprite(painter, rect):
                return
            self._draw_sprite_fallback(painter, rect)
            return
        if self.mode == "skeleton":
            self._draw_skeleton(painter, rect)
            return
        self._draw_sprite_fallback(painter, rect)

    def _draw_sprite(self, painter: QPainter, rect: Any) -> bool:
        pix: QPixmap | None = None
        if self._movie is not None:
            pix = self._movie.currentPixmap()
        elif self._sprite is not None:
            pix = self._sprite
        if pix is None or pix.isNull():
            return False
        target = QRectF(rect)
        if self.avatar_state == "speaking":
            bob = math.sin(self._phase * 9.0) * 3.0
            target = target.adjusted(0, bob, 0, bob)
        scaled = pix.scaled(
            target.size().toSize(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        x = target.x() + (target.width() - scaled.width()) / 2.0
        y = target.y() + (target.height() - scaled.height()) / 2.0
        painter.setOpacity(0.55 if self.avatar_state == "locked" else 1.0)
        painter.drawPixmap(int(x), int(y), scaled)
        return True

    # ------------------------------------------------------ встроенный персонаж
    def _draw_body(
        self,
        painter: QPainter,
        w: float,
        h: float,
        bob: float,
        squash: float = 0.0,
        tilt: float = 0.0,
        scale: float = 1.0,
    ) -> None:
        """Общая база: тело-капля и голова со смещениями (для 2D и fallback)."""
        cx = w / 2.0
        base_y = h * 0.96 + bob
        painter.save()
        painter.translate(cx, base_y)
        painter.rotate(tilt)
        painter.scale(scale, scale * (1.0 - squash * 0.5))

        body_w = w * 0.56
        body_h = h * 0.78
        body = QPainterPath()
        body.addEllipse(QRectF(-body_w / 2, -body_h, body_w, body_h))
        grad = QLinearGradient(0, -body_h, 0, 0)
        if self.avatar_state == "alert":
            grad.setColorAt(0.0, QColor("#ffd8cc"))
            grad.setColorAt(1.0, QColor("#e88d78"))
        elif self.avatar_state == "thinking":
            grad.setColorAt(0.0, QColor("#dce9ff"))
            grad.setColorAt(1.0, QColor("#8aa7e8"))
        else:
            grad.setColorAt(0.0, QColor("#e8f1ff"))
            grad.setColorAt(1.0, QColor("#9bb8f0"))
        painter.setBrush(grad)
        painter.setPen(QPen(QColor(90, 115, 175, 90), 2.0))
        painter.drawPath(body)

        # ушки-антенны
        pen = QPen(QColor(120, 145, 205, 190), 5.0)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawArc(QRectF(-body_w * 0.42, -body_h - 8, body_w * 0.84, 34), 20 * 16, 140 * 16)
        painter.restore()

    def _draw_heart(
        self, painter: QPainter, x: float, y: float, r: float, alpha: float
    ) -> None:
        """Маленькое сердечко радости."""
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 110, 140, max(0, min(255, int(alpha)))))
        path = QPainterPath()
        path.addEllipse(QRectF(x - r, y - r, r, r))
        path.addEllipse(QRectF(x, y - r, r, r))
        path.moveTo(x - r, y - r * 0.25)
        path.lineTo(x + r, y - r * 0.25)
        path.lineTo(x, y + r * 1.1)
        path.closeSubpath()
        painter.drawPath(path)

    def _draw_face(
        self,
        painter: QPainter,
        cx: float,
        cy: float,
        scale: float,
        look_x: float = 0.0,
        look_y: float = 0.0,
        blink: bool = False,
        mouth: float = 0.0,
        state: str = "idle",
        happy: bool = False,
    ) -> None:
        """Глаза, щёки и рот в локальных координатах головы."""
        s = scale
        eye_y = cy - 6 * s + look_y * 4 * s
        eye_dx = 26 * s
        eye_rx = 9.0 * s
        eye_ry = (2.0 if blink else 12.5) * s
        if happy:
            # радостно зажмуренные глаза «^ ^»
            pen = QPen(QColor(40, 55, 95), 3.6 * s)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for sign in (-1, 1):
                x = cx + sign * eye_dx + look_x * 3 * s
                painter.drawArc(
                    QRectF(x - eye_rx, eye_y - 4 * s, eye_rx * 2, eye_ry * 0.95),
                    20 * 16,
                    140 * 16,
                )
        else:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(40, 55, 95))
            for sign in (-1, 1):
                x = cx + sign * eye_dx + look_x * 5 * s
                painter.drawEllipse(QRectF(x - eye_rx, eye_y - eye_ry, eye_rx * 2, eye_ry * 2))
            if not blink:
                painter.setBrush(QColor(255, 255, 255, 220))
                for sign in (-1, 1):
                    x = cx + sign * eye_dx + look_x * 5 * s - 3 * s
                    painter.drawEllipse(QRectF(x - 3 * s, eye_y - 5 * s, 4.5 * s, 4.5 * s))

        # щёки
        blush = 160 if happy else (90 if state != "locked" else 30)
        painter.setBrush(QColor(255, 150, 170, blush))
        for sign in (-1, 1):
            painter.drawEllipse(
                QRectF(cx + sign * 44 * s - 9 * s, cy + 9 * s, 18 * s, 9 * s)
            )

        # рот
        if happy and state != "speaking":
            painter.setPen(QPen(QColor(58, 72, 110), 3.0 * s))
            painter.setBrush(QColor(255, 185, 198, 170))
            painter.drawPie(QRectF(cx - 16 * s, cy + 12 * s, 32 * s, 24 * s), 200 * 16, 140 * 16)
        elif state == "speaking":
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(58, 72, 110))
            open_h = (3.0 + 9.0 * abs(math.sin(mouth * 9.0))) * s
            painter.drawEllipse(QRectF(cx - 11 * s, cy + 18 * s, 22 * s, open_h + 4 * s))
        elif state == "alert":
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(58, 72, 110))
            painter.drawEllipse(QRectF(cx - 7 * s, cy + 20 * s, 14 * s, 12 * s))
        elif state == "locked":
            painter.setPen(QPen(QColor(58, 72, 110), 3.0 * s))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawLine(int(cx - 10 * s), int(cy + 26 * s), int(cx + 10 * s), int(cy + 26 * s))
        else:
            painter.setPen(QPen(QColor(58, 72, 110), 3.2 * s))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawArc(QRectF(cx - 13 * s, cy + 14 * s, 26 * s, 16 * s), 200 * 16, 140 * 16)

        # брови/реакции
        if state == "thinking":
            painter.setPen(QPen(QColor(70, 85, 125), 3.0 * s))
            painter.drawLine(int(cx - 36 * s), int(eye_y - 20 * s), int(cx - 14 * s), int(eye_y - 26 * s))
            painter.drawLine(int(cx + 14 * s), int(eye_y - 24 * s), int(cx + 36 * s), int(eye_y - 20 * s))
        elif state == "alert":
            painter.setPen(QPen(QColor(70, 85, 125), 3.0 * s))
            painter.drawLine(int(cx - 38 * s), int(eye_y - 27 * s), int(cx - 14 * s), int(eye_y - 21 * s))
            painter.drawLine(int(cx + 14 * s), int(eye_y - 21 * s), int(cx + 38 * s), int(eye_y - 27 * s))

        # значок состояния
        if state == "listening":
            painter.setPen(QPen(QColor(80, 140, 220, 210), 3.0 * s))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            phase = (self._phase * 2.2) % 1.0
            for i in range(3):
                radius = (10.0 + i * 8.0 + phase * 6.0) * s
                painter.drawArc(
                    QRectF(cx + 42 * s, cy - 34 * s - radius / 2, radius * 2, radius * 2),
                    310 * 16,
                    80 * 16,
                )
        elif state == "thinking":
            dots = int(self._phase * 2.2) % 4
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(80, 100, 150, 220))
            for i in range(dots):
                painter.drawEllipse(
                    QRectF(cx + (48 + i * 13) * s, cy - 46 * s - i * 7 * s, 8 * s, 8 * s)
                )
        elif state == "alert":
            painter.setBrush(QColor(230, 90, 60))
            painter.drawEllipse(QRectF(cx + 52 * s, cy - 62 * s, 26 * s, 26 * s))
            painter.setPen(QPen(QColor(255, 255, 255), 3.5 * s))
            painter.drawLine(int(cx + 65 * s), int(cy - 55 * s), int(cx + 65 * s), int(cy - 44 * s))
            painter.drawPoint(int(cx + 65 * s), int(cy - 41 * s))
        elif state == "locked":
            painter.setPen(QPen(QColor(90, 105, 145, 220), 3.0 * s))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(
                QRectF(cx - 16 * s, cy - 30 * s, 32 * s, 24 * s), 5 * s, 5 * s
            )
            painter.drawArc(QRectF(cx - 10 * s, cy - 42 * s, 20 * s, 26 * s), 0, 180 * 16)

        # сердечки при радости
        if happy:
            for i in range(3):
                p = (self._phase * 0.75 + i * 0.33) % 1.0
                hx = cx + ((i - 1) * 30 + 8 * math.sin(self._phase * 3 + i)) * s
                hy = cy - (48 + p * 42) * s
                self._draw_heart(painter, hx, hy, (7 + i) * s, 255 * (1.0 - p))

    def _draw_arms(
        self, painter: QPainter, w: float, h: float, bob: float
    ) -> None:
        """Руки-жесты: плечо, локоть и ладонь; зависят от состояния."""
        a = self._anim
        t = self._phase
        cx = w / 2.0
        base_y = h * 0.96 + bob
        body_w = w * 0.56
        body_h = h * 0.78
        speed = max(0.1, a.get("wave_speed", 1.6))
        for sign, arm_key, bend_key, wave_key, shift in (
            (-1, "arm_l", "bend_l", "wave_l", 0.0),
            (1, "arm_r", "bend_r", "wave_r", 0.8),
        ):
            wave = a.get(wave_key, 0.0)
            angle = a.get(arm_key, 16.0) + math.sin(t * speed + shift) * wave
            bend = a.get(bend_key, 12.0) + math.sin(
                t * speed * 0.8 + shift + 1.1
            ) * wave * 0.5
            sx = cx + sign * body_w * 0.42
            sy = base_y - body_h * 0.72
            l1 = body_w * 0.46
            l2 = body_w * 0.44
            a1 = math.radians(angle)
            ex = sx + sign * math.sin(a1) * l1
            ey = sy + math.cos(a1) * l1
            a2 = math.radians(angle + bend)
            hx = ex + sign * math.sin(a2) * l2
            hy = ey + math.cos(a2) * l2
            pen = QPen(QColor(155, 180, 230, 230), body_w * 0.16)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            path = QPainterPath()
            path.moveTo(sx, sy)
            path.lineTo(ex, ey)
            path.lineTo(hx, hy)
            painter.drawPath(path)
            r = body_w * 0.12
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(228, 238, 255))
            painter.drawEllipse(QRectF(hx - r, hy - r, r * 2, r * 2))

    def _draw_look(self, state: str) -> tuple[float, float]:
        """Направление взгляда: к курсору, с поправкой на состояние."""
        look_x, look_y = self._look_x, self._look_y
        if state == "thinking":
            look_x = -0.75 + look_x * 0.2
            look_y = -0.85 + look_y * 0.2
        elif state == "locked":
            look_x = look_y = 0.0
        return look_x, look_y

    def _draw_sprite_fallback(self, painter: QPainter, rect: Any) -> None:
        w, h = float(rect.width()), float(rect.height())
        state = self.avatar_state
        t = self._phase
        a = self._anim
        bob = math.sin(t * a["bob_speed"]) * a["bob_amp"]
        squash = 0.015 * math.sin(t * a["bob_speed"])
        happy = self._happy
        face_state = "idle" if happy and state != "speaking" else state
        look_x, look_y = self._draw_look(face_state)
        self._draw_arms(painter, w, h, bob)
        self._draw_body(painter, w, h, bob, squash=squash)
        # голова: чуть наклоняется для «скелетных» эмоций и к курсору
        painter.save()
        cx = w / 2.0
        head_cy = h * 0.48 + bob
        tilt = a["tilt_base"] + math.sin(t * a["tilt_speed"]) * a["tilt_amp"]
        tilt += look_x * 2.5
        painter.translate(cx, head_cy + 60)
        painter.rotate(tilt)
        painter.translate(-cx, -(head_cy + 60))
        scale = self._size / 280.0
        self._draw_face(
            painter,
            cx,
            head_cy,
            scale,
            look_x=look_x,
            look_y=look_y,
            blink=self._blinking(),
            mouth=t,
            state=face_state,
            happy=happy,
        )
        painter.restore()

    def _draw_skeleton(self, painter: QPainter, rect: Any) -> None:
        """2D-скелет: тело дышит, руки жестикулируют, глаза следят за курсором."""
        w, h = float(rect.width()), float(rect.height())
        state = self.avatar_state
        t = self._phase
        scale = self._size / 280.0
        a = self._anim
        bob_speed = max(0.1, a["bob_speed"])
        breathe = math.sin(t * bob_speed)
        bob = breathe * a["bob_amp"]
        squash = breathe * 0.02
        head_bob = math.sin(t * bob_speed - 0.5) * a["bob_amp"] * 0.75
        tilt = a["tilt_base"] + math.sin(t * a["tilt_speed"]) * a["tilt_amp"]
        happy = self._happy
        face_state = "idle" if happy and state != "speaking" else state
        look_x, look_y = self._draw_look(face_state)
        tilt += look_x * 2.5

        self._draw_arms(painter, w, h, bob)
        self._draw_body(painter, w, h, bob, squash=squash, tilt=tilt * 0.35)
        cx = w / 2.0
        head_cy = h * 0.47 + bob + head_bob
        # шея
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(160, 182, 225, 180))
        painter.drawRoundedRect(
            QRectF(cx - 18 * scale, head_cy + 44 * scale, 36 * scale, 36 * scale),
            10 * scale,
            10 * scale,
        )
        # голова-скелет вращается вокруг основания шеи
        pivot_y = head_cy + 62 * scale
        painter.save()
        painter.translate(cx, pivot_y)
        painter.rotate(tilt)
        painter.translate(-cx, -pivot_y)
        self._draw_face(
            painter,
            cx,
            head_cy,
            scale,
            look_x=look_x,
            look_y=look_y,
            blink=self._blinking() or state == "locked",
            mouth=t,
            state=face_state,
            happy=happy,
        )
        painter.restore()


# ===================================================================== 3D
#: HTML-страница Three.js для отдельного окна 3D
_PAGE_HTML = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<style>
html,body{margin:0;height:100%;overflow:hidden;background:transparent}
canvas{display:block;width:100%;height:100%}
#err{position:absolute;left:8px;bottom:8px;color:#e9edf5;background:rgba(10,14,25,.72);
padding:6px 10px;border-radius:8px;font:12px sans-serif;display:none;max-width:90%}
</style>
<script type="importmap">
{"imports":{
  "three":"https://unpkg.com/three@0.160.0/build/three.module.js",
  "three/addons/":"https://unpkg.com/three@0.160.0/examples/jsm/",
  "@pixiv/three-vrm":"https://unpkg.com/@pixiv/three-vrm@3.1.6/lib/three-vrm.module.min.js"
}}
</script></head><body><div id="err"></div>
<script type="module">
import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { VRMLoaderPlugin } from '@pixiv/three-vrm';

// ============================ НАСТРОЙКИ ПОВЕДЕНИЯ ============================
// Всё, что можно подкрутить под свою модель, собрано здесь.
const CFG = {
  walkFreq: 0.62,       // циклов шага в секунду на полной скорости
  walkSwing: 0.50,      // размах бедра при ходьбе, рад
  sleepAfterIdle: 240,  // секунд без ввода пользователя -> задремать
  enableSit: true,      // садиться отдохнуть (на пятки) и спать сидя
  enableFingers: true,  // расслабленные пальцы
  sitThigh: 1.30,       // поза «на пятках»: угол бедра вперёд, рад
  sitKnee: 2.50,        // сгиб колена в этой позе, рад
  sitHipHeight: 0.30,   // высота таза над полом в этой позе, м
  sitSpread: 0.10,      // колени чуть в стороны
  fidgetMin: 5,         // пауза между «житейскими» действиями, сек
  fidgetMax: 13,
};

// ============================ УТИЛИТЫ ============================
const TAU = Math.PI * 2;
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
const lerp = (a, b, k) => a + (b - a) * k;
const damp = (cur, tgt, lam, dt) => cur + (tgt - cur) * (1 - Math.exp(-lam * dt));
const sstep = (x) => { x = clamp(x, 0, 1); return x * x * (3 - 2 * x); };
const rand = (a, b) => a + Math.random() * (b - a);
const pickW = (obj) => {
  let s = 0;
  for (const k in obj) s += Math.max(0, obj[k]);
  let r = Math.random() * s;
  for (const k in obj) { r -= Math.max(0, obj[k]); if (r <= 0) return k; }
  return Object.keys(obj)[0];
};
const NZ = new Float32Array(512);
for (let i = 0; i < 512; i++) NZ[i] = Math.random() * 2 - 1;
// гладкий шум: нерегулярное «живое» дрожание вместо чистых синусоид
function noise(x, seed) {
  const s = Math.floor(seed || 0) * 53;
  const i = Math.floor(x);
  const f = x - i;
  const a = NZ[(i + s) & 511];
  const b = NZ[(i + 1 + s) & 511];
  const u = (1 - Math.cos(f * Math.PI)) / 2;
  return a + (b - a) * u;
}

const clock = new THREE.Clock();
let state = 'idle';
let speaking = false;
let lookX = 0, lookY = 0, targetLookX = 0, targetLookY = 0;
let ready = false;

// ============================ ВНЕШНИЙ МИР (то, что присылает Qt) ============================
const env = {
  have: false, cx: 0, cy: 0, w: 1, h: 1, inside: false,
  idle: 0, motion: 0, held: false, hvx: 0,
};
let cursorSpeed = 0, cursorMovedAt = -10, lastEnvMs = 0, insideSince = -1;
let extLevel = 0, extAt = -10;

window.setAvatarState = (s) => { state = s || 'idle'; speaking = state === 'speaking'; playStateClip(); };
window.setLook = (x, y) => { targetLookX = Number(x) || 0; targetLookY = Number(y) || 0; };
window.setSpeechLevel = (v) => { extLevel = clamp(Number(v) || 0, 0, 1); extAt = clock.elapsedTime; };
window.setEnv = (e) => {
  if (!e) return null;
  const nowMs = performance.now();
  const dtS = Math.max(0.02, (nowMs - lastEnvMs) / 1000);
  const t = clock.elapsedTime;
  if (env.have) {
    const sp = Math.hypot(Number(e.cx) - env.cx, Number(e.cy) - env.cy) / dtS;
    cursorSpeed = damp(cursorSpeed, sp, 8, Math.min(dtS, 0.2));
    if (sp > 25) cursorMovedAt = t;
  }
  lastEnvMs = nowMs;
  env.have = true;
  env.cx = Number(e.cx) || 0;
  env.cy = Number(e.cy) || 0;
  env.w = Math.max(1, Number(e.w) || 1);
  env.h = Math.max(1, Number(e.h) || 1);
  const inside = !!e.inside;
  if (inside && !env.inside) insideSince = t;
  if (!inside) insideSince = -1;
  env.inside = inside;
  env.idle = Math.max(0, Number(e.idle) || 0);
  env.motion = clamp(Number(e.motion) || 0, -1, 1);
  env.held = !!e.held;
  env.hvx = Number(e.hvx) || 0;
  return JSON.stringify({ walkOk: canWalk() });
};

// падение окна: в воздухе — руки вверх и ноги поджаты, при касании — присед
let falling = false;
let fallPose = 0;
let landStart = -10;
let landPower = 0;
window.setFall = (on, power) => {
  if (on) {
    falling = true;
  } else {
    falling = false;
    landStart = clock.elapsedTime;
    landPower = Math.max(0, Math.min(1, Number(power) || 0));
  }
};
// позвать: помахать рукой (из меню)
window.wave = () => { S.pokedAt = clock.elapsedTime; wakeNow(clock.elapsedTime); startAct('wave', clock.elapsedTime, true); };

window.avatarInfo = () => ({
  model: vrm ? 'vrm' : (head ? 'fallback' : 'none'), bones: !!vrmBones,
  clips: clipList.length, state, happy,
  act: act.name, sleeping: S.sleeping, sit: +S.sitK.toFixed(2), walk: +S.walkAmt.toFixed(2),
  gaze: gz.mode, feet: (head ? (() => {
    const b = posedBox();
    const Vh = 2 * Math.tan((32 / 2) * Math.PI / 180) * camera.position.z;
    return {
      margin: b.isEmpty() ? null : +(b.min.y - (camera.position.y - Vh / 2)).toFixed(4),
      modelY: +head.position.y.toFixed(4),
    };
  })() : null),
});

// ============================ СЦЕНА ============================
const scene = new THREE.Scene();
const camera = new THREE.PerspectiveCamera(32, window.innerWidth / window.innerHeight, 0.1, 100);
camera.position.set(0, 0.02, 3.8);
let renderer;
try {
  renderer = new THREE.WebGLRenderer({ alpha: true, antialias: true });
} catch (e) {
  showError('3D: WebGL недоступен. Выберите 2D-спрайты или 2D-скелет в настройках.');
  throw e;
}
renderer.setPixelRatio(Math.min(devicePixelRatio, 1.5));
renderer.setSize(window.innerWidth, window.innerHeight);
renderer.setClearColor(0x000000, 0);
document.body.appendChild(renderer.domElement);

scene.add(new THREE.HemisphereLight(0xffffff, 0x445577, 1.15));
const key = new THREE.DirectionalLight(0xffffff, 1.6);
key.position.set(2, 3, 4);
scene.add(key);

let fallbackLift = 0;
const root = new THREE.Group();
scene.add(root);

let mixer = null;
let mouth = null;
let head = null;
let baseY = 0;
let armMeshes = [];
let eyeMeshes = [];
let clipList = [];
let clipActions = new Map();
let activeAction = null;
let reactUntil = 0, happy = false;
let vrm = null;
let vrmBones = null;
let vrmFingers = null;
let vrmForward = 1;
let feetPending = 0;
const gazeObj = new THREE.Object3D();
scene.add(gazeObj);
const _v = new THREE.Vector3();
// опускание рук из T-позы (рад): плечо вниз и лёгкий сгиб локтя вперёд
const T_POSE_ARM_DOWN = 1.25;
const T_POSE_ELBOW_BEND = 0.30;

// ============================ КЛИКИ ============================
// короткое нажатие без перетаскивания — реакция; если окно тащат, Qt вызовет cancelClick
let clickStart = null;
const pokes = [];
window.addEventListener('pointerdown', (e) => {
  if (e.button === 0) clickStart = { x: e.clientX, y: e.clientY };
});
window.addEventListener('pointermove', (e) => {
  if (clickStart && Math.hypot(e.clientX - clickStart.x, e.clientY - clickStart.y) > 8) {
    clickStart = null;
  }
});
window.addEventListener('pointerup', (e) => {
  if (e.button === 0 && clickStart) onPoke(clock.elapsedTime);
  clickStart = null;
});
window.cancelClick = () => { clickStart = null; };

function onPoke(t) {
  S.pokedAt = t;
  pokes.push(t);
  while (pokes.length && t - pokes[0] > 3.2) pokes.shift();
  if (S.sleeping) { wakeNow(t); return; }
  if (pokes.length >= 4) {
    // тыкают слишком часто — обижается
    S.annoyedUntil = t + 5;
    act.name = null;
    return;
  }
  if (t < S.annoyedUntil) return;
  reactUntil = performance.now() + 2000;
  startAct(pokes.length >= 2 && Math.random() < 0.5 ? 'shrug' : 'wave', t, true);
}

function wakeNow(t) {
  if (S.sleeping || S.sitK > 0.5) {
    S.sitUntil = 0;
    S.startleAt = t;
  }
  S.forcedAwakeUntil = t + 90;
}

// ============================ КЛИПЫ МОДЕЛИ ============================
// какой клип анимации модели соответствует состоянию
function chooseClip() {
  if (!clipList.length) return null;
  const groups = {
    idle: ['idle', 'normal', 'default', 'stand', 'breath'],
    listening: ['listen', 'hear'],
    thinking: ['think', 'ponder'],
    speaking: ['speak', 'talk', 'say', 'voice'],
    alert: ['alert', 'error', 'warn', 'shock', 'surpris'],
    locked: ['lock', 'sleep', 'rest'],
    happy: ['happy', 'joy', 'smile', 'laugh', 'fun'],
  };
  const keys = groups[happy ? 'happy' : state] || groups.idle;
  for (const k of keys) {
    const found = clipList.find((c) => String(c.name || '').toLowerCase().includes(k));
    if (found) return found;
  }
  return clipList[0];
}

function playStateClip() {
  if (!mixer || !clipList.length) return;
  const clip = chooseClip();
  if (!clip) return;
  let action = clipActions.get(clip);
  if (!action) {
    action = mixer.clipAction(clip);
    clipActions.set(clip, action);
  }
  if (action === activeAction) return;
  action.reset();
  action.setLoop(THREE.LoopRepeat, Infinity);
  action.play();
  if (activeAction) activeAction.crossFadeTo(action, 0.35, false);
  activeAction = action;
}

function showError(text) {
  const el = document.getElementById('err');
  el.textContent = text;
  el.style.display = 'block';
}

// ============================ ЗАПАСНОЙ ПЕРСОНАЖ ============================
// жесты рук запасного персонажа: [плечо, локоть] в радианах от «вниз», амплитуда маха и скорость
const ARM_TARGETS = {
  idle:      { l: [0.28, 0.20], r: [0.28, 0.20], waveL: 0.07, waveR: 0.07, speed: 1.6 },
  listening: { l: [0.38, 0.30], r: [0.42, 0.36], waveL: 0.05, waveR: 0.05, speed: 2.4 },
  thinking:  { l: [0.24, 0.15], r: [0.95, 2.60], waveL: 0.03, waveR: 0.00, speed: 1.1 },
  speaking:  { l: [0.40, 2.20], r: [0.40, 2.20], waveL: 0.30, waveR: 0.30, speed: 5.0 },
  alert:     { l: [2.90, -0.30], r: [2.90, -0.30], waveL: 0.12, waveR: 0.12, speed: 12.0 },
  locked:    { l: [0.18, 0.12], r: [0.18, 0.12], waveL: 0.00, waveR: 0.00, speed: 1.0 },
  happy:     { l: [0.30, 0.25], r: [2.10, 1.05], waveL: 0.04, waveR: 0.30, speed: 8.0 },
  fall:      { l: [2.35, -0.45], r: [2.35, -0.45], waveL: 0.40, waveR: 0.40, speed: 9.5 },
};
const armNow = { l0: 0.28, l1: 0.20, r0: 0.28, r1: 0.20 };

function buildFallback() {
  const skin = new THREE.MeshStandardMaterial({ color: 0xbcd3ff, roughness: 0.55 });
  const dark = new THREE.MeshStandardMaterial({ color: 0x28385f, roughness: 0.4 });
  const white = new THREE.MeshStandardMaterial({ color: 0xffffff, roughness: 0.3 });
  const body = new THREE.Mesh(new THREE.CapsuleGeometry(0.42, 0.5, 8, 24), skin);
  body.position.y = -0.85;
  root.add(body);
  head = new THREE.Group();
  head.position.y = 0.15;
  root.add(head);
  const skull = new THREE.Mesh(new THREE.SphereGeometry(0.62, 40, 32), skin);
  skull.scale.set(1.0, 1.05, 0.95);
  head.add(skull);
  for (const sign of [-1, 1]) {
    const eye = new THREE.Mesh(new THREE.SphereGeometry(0.085, 20, 16), dark);
    eye.position.set(sign * 0.22, 0.08, 0.55);
    eye.scale.set(1, 1.25, 0.55);
    head.add(eye);
    const glint = new THREE.Mesh(new THREE.SphereGeometry(0.028, 12, 10), white);
    glint.position.set(sign * 0.19, 0.12, 0.61);
    head.add(glint);
    eyeMeshes.push({ eye, glint, sign });
  }
  mouth = new THREE.Mesh(new THREE.SphereGeometry(0.11, 20, 16), dark);
  mouth.position.set(0, -0.22, 0.54);
  mouth.scale.set(1.25, 0.35, 0.5);
  head.add(mouth);
  const earMat = new THREE.MeshStandardMaterial({ color: 0x9cb6ea, roughness: 0.6 });
  for (const sign of [-1, 1]) {
    const ear = new THREE.Mesh(new THREE.ConeGeometry(0.13, 0.32, 16), earMat);
    ear.position.set(sign * 0.42, 0.56, 0);
    ear.rotation.z = sign * -0.35;
    head.add(ear);
  }
  // руки: плечо -> локоть -> ладонь
  const arms = [];
  for (const sign of [-1, 1]) {
    const shoulder = new THREE.Group();
    shoulder.position.set(sign * 0.42, -0.48, 0);
    const upper = new THREE.Mesh(new THREE.CapsuleGeometry(0.085, 0.32, 6, 12), skin);
    upper.position.y = -0.2;
    shoulder.add(upper);
    const elbow = new THREE.Group();
    elbow.position.y = -0.4;
    const fore = new THREE.Mesh(new THREE.CapsuleGeometry(0.075, 0.28, 6, 12), skin);
    fore.position.y = -0.18;
    elbow.add(fore);
    const hand = new THREE.Mesh(new THREE.SphereGeometry(0.105, 16, 12), skin);
    hand.position.y = -0.37;
    elbow.add(hand);
    shoulder.add(elbow);
    root.add(shoulder);
    arms.push({ sign, shoulder, elbow });
  }
  armMeshes = arms;
  fitFallback();
  ready = true;
}

function fitFallback() {
  root.updateWorldMatrix(true, true);
  let box = new THREE.Box3().setFromObject(root);
  const h = (box.max.y - box.min.y) || 1;
  root.scale.setScalar(1.85 / h);
  root.updateWorldMatrix(true, true);
  box = new THREE.Box3().setFromObject(root);
  const Vh = 2 * Math.tan((32 / 2) * Math.PI / 180) * camera.position.z;
  const visibleBottom = camera.position.y - Vh / 2;
  fallbackLift = (visibleBottom + 0.04) - box.min.y;
  root.position.y = fallbackLift;
}

// ============================ VRM ============================
function setVrmExpr(name, value) {
  const em = vrm && vrm.expressionManager;
  if (!em) return;
  try {
    if (em.expressionMap && !(name in em.expressionMap)) return;
    em.setValue(name, value);
  } catch (e) { /* нет такой эмоции — пропускаем */ }
}

function setupVrm(model) {
  const h = model.humanoid;
  if (!h) return;
  // VRM 0.x смотрит в -Z, 1.0 — в +Z
  const isVrm0 = !!(model.meta && String(model.meta.metaVersion) === '0');
  const forward = isVrm0 ? -1 : 1;
  vrmForward = forward;
  const node = (name) => { try { return h.getNormalizedBoneNode(name); } catch (e) { return null; } };
  const bones = {
    lUpper: node('leftUpperArm'),
    rUpper: node('rightUpperArm'),
    lLower: node('leftLowerArm'),
    rLower: node('rightLowerArm'),
    lShoulder: node('leftShoulder'),
    rShoulder: node('rightShoulder'),
    chest: node('chest') || node('upperChest'),
    spine: node('spine'),
    hips: node('hips'),
    neck: node('neck'),
    head: node('head'),
    lUpperLeg: node('leftUpperLeg'),
    rUpperLeg: node('rightUpperLeg'),
    lLowerLeg: node('leftLowerLeg'),
    rLowerLeg: node('rightLowerLeg'),
    lFoot: node('leftFoot'),
    rFoot: node('rightFoot'),
  };
  if (!bones.lUpper || !bones.rUpper) return;
  if (bones.hips) bones.hips.userData.basePos = bones.hips.position.clone();
  // T-поза -> A-поза: плечи вниз, локти чуть согнуты вперёд
  bones.lUpper.rotation.set(0, 0, -T_POSE_ARM_DOWN);
  bones.rUpper.rotation.set(0, 0, T_POSE_ARM_DOWN);
  if (bones.lLower) bones.lLower.rotation.set(0, -T_POSE_ELBOW_BEND * forward, 0);
  if (bones.rLower) bones.rLower.rotation.set(0, T_POSE_ELBOW_BEND * forward, 0);
  vrmBones = bones;
  // пальцы: [проксимальная, средняя, дистальная] фаланги
  vrmFingers = { L: [], R: [] };
  if (CFG.enableFingers && forward === 1) {
    const fingers = [['Index', 0.16, 0.26, 0.14], ['Middle', 0.22, 0.32, 0.18],
      ['Ring', 0.28, 0.36, 0.20], ['Little', 0.34, 0.40, 0.22]];
    for (const side of ['left', 'right']) {
      for (const f of fingers) {
        const segs = [node(side + f[0] + 'Proximal'), node(side + f[0] + 'Intermediate'),
          node(side + f[0] + 'Distal')];
        if (segs[0]) vrmFingers[side === 'left' ? 'L' : 'R'].push({ segs, base: [f[1], f[2], f[3]] });
      }
    }
  }
  // взгляд направляем сами (см. updateGaze), а не на камеру
  if (model.lookAt) model.lookAt.target = gazeObj;
}

function fitModel(obj) {
  const box = new THREE.Box3().setFromObject(obj);
  const size = box.getSize(new THREE.Vector3());
  const center = box.getCenter(new THREE.Vector3());
  const maxDim = Math.max(size.x, size.y, size.z) || 1;
  const s = 1.8 / maxDim;
  obj.position.sub(center.multiplyScalar(1));
  obj.scale.setScalar(s);
  obj.updateWorldMatrix(true, true);
  const Vh = 2 * Math.tan((32 / 2) * Math.PI / 180) * camera.position.z;
  const visibleBottom = camera.position.y - Vh / 2;
  const b2 = new THREE.Box3().setFromObject(obj);
  // стопы стоят на полу у нижнего края окна, с небольшим зазором
  obj.position.y += (visibleBottom + 0.03) - b2.min.y;
  obj.position.x += -(b2.min.x + b2.max.x) / 2;
  baseY = obj.position.y;
  head = obj;
  // у VRM скелет в T-позе: точную посадку по стопам поправим после
  // первых кадров анимации, когда поза уже применена
  feetPending = vrm ? 5 : 0;
}

// габариты именно в текущей позе (у скелетных мешей обычный bbox — это T-поза)
function posedBox() {
  root.updateWorldMatrix(true, true);
  const box = new THREE.Box3();
  root.traverse((o) => {
    if (!o.isMesh || !o.geometry) return;
    if (o.isSkinnedMesh) {
      if (o.skeleton && o.skeleton.update) o.skeleton.update();
      o.computeBoundingBox();
    } else {
      o.geometry.computeBoundingBox();
    }
    const bb = o.isSkinnedMesh ? o.boundingBox : o.geometry.boundingBox;
    if (bb && !bb.isEmpty()) {
      box.union(bb.clone().applyMatrix4(o.matrixWorld));
    }
  });
  return box;
}

// насколько узким сделать окно, чтобы оно облегало фигуру
window.avatarFit = () => {
  // у VRM обычные кости догоняют позу только после update
  if (vrm) {
    try { vrm.update(0); } catch (e) { /* ok */ }
  }
  const b = posedBox();
  if (b.isEmpty() || !isFinite(b.min.x) || !isFinite(b.max.x)) return null;
  const Vh = 2 * Math.tan((32 / 2) * Math.PI / 180) * camera.position.z;
  const width = Math.max(0.2, b.max.x - b.min.x);
  // запас на поднятые руки, шаг и покачивание
  const aspect = Math.max(0.26, Math.min(1.25, (width * 1.95) / Vh));
  return { aspect: +aspect.toFixed(4) };
};

function loadModel() {
  fetch('/model').then((r) => {
    if (!r.ok) throw new Error('no model');
    return r.arrayBuffer();
  }).then((buf) => new Promise((resolve, reject) => {
    const loader = new GLTFLoader();
    loader.register((parser) => new VRMLoaderPlugin(parser));
    loader.parse(buf, '', resolve, reject);
  })).then((gltf) => {
    const modelVrm = gltf.userData.vrm || null;
    if (modelVrm) {
      // VRM 0.x смотрит в -Z — разворачиваем лицом к зрителю
      if (modelVrm.meta && String(modelVrm.meta.metaVersion) === '0') {
        modelVrm.scene.rotation.y = Math.PI;
      }
      vrm = modelVrm;
      setupVrm(vrm);
    }
    root.add(gltf.scene);
    fitModel(gltf.scene);
    if (gltf.animations && gltf.animations.length) {
      mixer = new THREE.AnimationMixer(gltf.scene);
      clipList = gltf.animations.slice();
      clipActions = new Map();
      activeAction = null;
      playStateClip();
    }
    ready = true;
  }).catch(() => buildFallback());
}

loadModel();

// ============================ «ЖИЗНЬ»: ОБЩЕЕ СОСТОЯНИЕ ============================
const S = {
  sleeping: false, sleepDepth: 0, sitK: 0, sitUntil: 0,
  walkSpeed: 0, walkAmt: 0, walkDir: 1, gait: 0, yaw: 0, roll: 0,
  ws: { v: 0, t: 0, next: 3 },
  bph: 0, breathRate: 1.5,
  pokedAt: -100, annoyedUntil: -1, forcedAwakeUntil: -1, startleAt: -10,
  held: false, heldSince: -1, petK: 0, greeted: false,
  nod: 0, nodNext: 3,
};
const brain = { next: 7 };
const act = { name: null, t0: 0, dur: 0, pts: null };
const gz = {
  mode: 'camera', until: 0, yaw: 0, pitch: 0, hy: 0, hp: 0, hr: 0,
  sacAt: 0, sacY: 0, sacP: 0, wy: 0, wp: 0, prevT: 0,
};
const blinkS = { next: 2.5, t0: -1, dur: 0.16, second: false, str: 1 };
const exS = { happy: 0, relaxed: 0, surprised: 0, sad: 0, angry: 0, aa: 0, ih: 0, ou: 0, ee: 0, oh: 0, blink: 0 };
const exSent = {};
const lip = { next: 0, pauseUntil: 0, phraseEnd: 0, tv: { aa: 0, ih: 0, ou: 0, ee: 0, oh: 0 } };
const sg = { next: 2, until: 0, hand: 'R', p: [0.4, 0, 0.9, 0, 0.15] };
const armS = {
  L: [0.26, 0, 0.22, 0, 0],
  R: [0.26, 0, 0.22, 0, 0],
};
let fingerCurl = { L: 0, R: 0 };

function sleepiness() {
  const hr = new Date().getHours();
  if (hr >= 23 || hr < 6) return 0.7;
  if (hr >= 21) return 0.3;
  return 0;
}

function canWalk() {
  const a = act.name ? ACTS[act.name] : null;
  return !activeAction && !S.sleeping && S.sitK < 0.15 && !S.held && !falling && landPower <= 0 &&
    state === 'idle' && clock.elapsedTime >= S.annoyedUntil && S.petK < 0.3 &&
    (!a || a.walkOk);
}

// ============================ ДЕЙСТВИЯ (житейские мелочи) ============================
function setArm(ov, side, w, p) {
  const cur = ov[side];
  if (!cur || w >= cur.w) ov[side] = { w, p };
}
function freshOv() {
  return {
    L: null, R: null, headYaw: 0, headPitch: 0, headRoll: 0, lean: 0, shoulders: 0,
    breath: 0, expr: {}, blink: 0, mouth: 0, gaze: null, finger: { L: 0, R: 0 },
  };
}
function addExpr(ov, name, v) { ov.expr[name] = (ov.expr[name] || 0) + v; }
const bell = (u, d) => Math.sin(Math.PI * clamp(u / d, 0, 1));

const ACTS = {
  wave: {
    dur: () => 2.8, walkOk: false,
    apply(k, u, d, ov, t) {
      const sw = Math.sin(t * 8.5);
      setArm(ov, 'R', k, [0.85 - sw * 0.05, 0, 0, 1.95 + sw * 0.22, 0]);
      addExpr(ov, 'happy', 0.6 * k);
      ov.gaze = { mode: 'camera' };
      ov.headRoll += 0.07 * k;
      ov.finger.R = -0.18 * k;
    },
  },
  shrug: {
    dur: () => 2.2, walkOk: false,
    apply(k, u, d, ov) {
      const b = bell(u, d);
      setArm(ov, 'L', k, [0.62, 0, 1.0, 0, 0.05]);
      setArm(ov, 'R', k, [0.62, 0, 1.0, 0, 0.05]);
      ov.shoulders += 0.20 * b;
      ov.headRoll += 0.10 * b;
      addExpr(ov, 'surprised', 0.12 * b);
      ov.gaze = { mode: 'camera' };
      ov.finger.L = -0.15 * b; ov.finger.R = -0.15 * b;
    },
  },
  stretch: {
    dur: () => 4.6, walkOk: false,
    apply(k, u, d, ov) {
      const b = bell(u, d);
      const up = sstep((u - 0.2) / 1.2) * sstep((d - u - 0.6) / 1.0);
      setArm(ov, 'L', up, [2.75, 0, 0.12, 0, 0]);
      setArm(ov, 'R', up, [2.75, 0, 0.12, 0, 0]);
      ov.lean -= 0.20 * up;
      ov.headPitch += 0.28 * up;
      ov.breath += 0.05 * up;
      ov.blink = Math.max(ov.blink, 0.85 * up);
      addExpr(ov, 'relaxed', 0.3 * b);
      ov.mouth = Math.max(ov.mouth, 0.35 * up);
      ov.finger.L = -0.2 * up; ov.finger.R = -0.2 * up;
    },
  },
  yawn: {
    dur: () => 3.4, walkOk: false,
    apply(k, u, d, ov) {
      const b = bell(u, d);
      const m = Math.pow(b, 0.8);
      setArm(ov, 'R', sstep(u / 0.8) * sstep((d - u) / 0.6), [0.35, 0.55, 1.45, 0, 0]);
      ov.mouth = Math.max(ov.mouth, 0.95 * m);
      ov.blink = Math.max(ov.blink, 0.9 * m);
      ov.headPitch += 0.10 * m;
      ov.breath += 0.04 * m;
      addExpr(ov, 'relaxed', 0.3 * b);
      ov.finger.R = 0.35 * k;
    },
  },
  scratch: {
    dur: () => 3.2, walkOk: false,
    apply(k, u, d, ov, t) {
      setArm(ov, 'R', k, [0.95, 0, 0, 2.05 + Math.sin(t * 15) * 0.14, 0]);
      ov.headRoll += 0.10 * k;
      addExpr(ov, 'relaxed', 0.3 * k);
      ov.gaze = { mode: 'away', y: -0.25, p: 0.25 };
      ov.finger.R = 0.1 * k;
    },
  },
  inspect: {
    dur: () => 4.2, walkOk: false,
    apply(k, u, d, ov) {
      setArm(ov, 'R', k, [0.55, 0.45, 1.25, 0, 0.25]);
      ov.gaze = { mode: 'fixed', y: 0.18, p: -0.62 };
      addExpr(ov, 'relaxed', 0.25 * k);
      ov.finger.R = 0.1 * k;
    },
  },
  ponder: {
    dur: () => 4.6, walkOk: false,
    apply(k, u, d, ov) {
      setArm(ov, 'R', k, [0.35, 0.55, 1.45, 0, 0]);
      ov.gaze = { mode: 'fixed', y: -0.45, p: 0.32 };
      ov.headRoll -= 0.10 * k;
      addExpr(ov, 'relaxed', 0.3 * k);
      ov.finger.R = 0.4 * k;
    },
  },
  sigh: {
    dur: () => 3.0, walkOk: true,
    apply(k, u, d, ov) {
      const b = bell(u, d);
      const inh = sstep(u / 1.0) * (1 - sstep((u - 1.0) / 0.3));
      const exh = sstep((u - 1.1) / 0.3) * (1 - sstep((u - 2.0) / 0.8));
      ov.breath += 0.06 * inh - 0.01 * exh;
      ov.shoulders += 0.12 * inh - 0.06 * exh;
      ov.mouth = Math.max(ov.mouth, 0.2 * exh);
      ov.blink = Math.max(ov.blink, 0.6 * exh);
      ov.headPitch -= 0.12 * exh;
      ov.gaze = { mode: 'fixed', y: 0, p: -0.4 * b };
    },
  },
  neckRoll: {
    dur: () => 3.6, walkOk: true,
    apply(k, u, d, ov) {
      const a = (u / d) * TAU;
      ov.headRoll += Math.sin(a) * 0.30 * k;
      ov.headPitch += (1 - Math.cos(a)) * 0.06 * k;
      ov.blink = Math.max(ov.blink, 0.3 * k);
    },
  },
  lookAround: {
    dur: () => 5.2, walkOk: true,
    apply(k, u, d, ov) {
      const pts = act.pts || [[0.6, 0.1], [-0.7, 0.05], [0.2, 0.3]];
      const seg = Math.min(pts.length - 1, Math.floor(u / 1.5));
      const p = pts[seg];
      ov.gaze = { mode: 'fixed', y: p[0], p: p[1], follow: 0.95 };
      ov.headRoll += 0.05 * Math.sin(u * 1.3) * k;
    },
  },
};

function startAct(name, t, force) {
  const a = ACTS[name];
  if (!a) return;
  if (!force && (S.sleeping || S.held || falling)) return;
  act.name = name;
  act.t0 = t;
  act.dur = a.dur();
  act.pts = null;
  if (name === 'lookAround') {
    act.pts = [];
    let sx = Math.random() < 0.5 ? -1 : 1;
    for (let i = 0; i < 3; i++) { act.pts.push([sx * rand(0.4, 0.85), rand(-0.1, 0.3)]); sx = -sx; }
  }
}

function brainTick(dt, t) {
  if (act.name && t - act.t0 >= act.dur) act.name = null;
  if (act.name && !ACTS[act.name].walkOk && S.walkAmt > 0.2) act.name = null;
  // первое приветствие
  if (!S.greeted && ready && t > 1.6) {
    S.greeted = true;
    if (state === 'idle') startAct('wave', t, true);
  }
  if (S.sleeping || S.held || falling) act.name = null;
  if (S.sleeping || S.held || falling || state !== 'idle' || t < S.annoyedUntil) {
    brain.next = Math.max(brain.next, t + 3);
    return;
  }
  if (act.name || t < brain.next) return;
  const sitting = S.sitK > 0.5;
  const sl = sleepiness();
  let w;
  if (sitting) {
    w = { lookAround: 3, yawn: 0.6 + sl * 2, scratch: 1, inspect: 1, sigh: 1, neckRoll: 1, standUp: 1.2 };
  } else if (S.walkAmt > 0.1) {
    w = { lookAround: 2, sigh: 1, neckRoll: 1 };
  } else {
    w = {
      lookAround: 3, stretch: 1 + sl, yawn: 0.5 + sl * 3, scratch: 1, inspect: 1, ponder: 0.8,
      sigh: 1, neckRoll: 1, shrug: 0.7, sit: CFG.enableSit ? 0.9 : 0,
    };
  }
  const pick = pickW(w);
  brain.next = t + rand(CFG.fidgetMin, CFG.fidgetMax);
  if (pick === 'sit') S.sitUntil = t + rand(30, 80);
  else if (pick === 'standUp') S.sitUntil = 0;
  else startAct(pick, t);
}

// ============================ ВЗГЛЯД ============================
function headWorld(out) {
  if (vrmBones && vrmBones.head) return vrmBones.head.getWorldPosition(out);
  return out.set(0, camera.position.y + 0.3, 0);
}

function cursorAngles() {
  if (!env.have) return [clamp(targetLookX * 0.8, -1.2, 1.2), clamp(-targetLookY * 0.5, -0.7, 0.7)];
  const Vh = 2 * Math.tan(16 * Math.PI / 180) * camera.position.z;
  const asp = env.w / env.h;
  const wx = (env.cx / env.w - 0.5) * Vh * asp;
  const wy = (camera.position.y + Vh / 2) - (env.cy / env.h) * Vh;
  headWorld(_v);
  const dx = wx - _v.x;
  const dy = wy - _v.y;
  const depth = 1.15;
  return [clamp(Math.atan2(dx, depth), -1.25, 1.25), clamp(Math.atan2(dy, depth + Math.abs(dx) * 0.5), -0.8, 0.8)];
}

function pickGazeMode(t, ov) {
  const nearCursor = env.have && env.inside;
  let m, dur;
  if (S.sleeping) { m = 'down'; dur = 5; }
  else if (state === 'thinking') { m = 'away'; dur = rand(1.4, 2.8); }
  else if (state === 'alert') { m = 'camera'; dur = 3; }
  else if (state === 'listening') { m = pickW({ camera: 0.6, cursor: 0.4 }); dur = rand(1.5, 3.5); }
  else if (state === 'speaking') { m = pickW({ camera: 0.5, away: 0.25, cursor: 0.25 }); dur = rand(1.2, 3.0); }
  else if (nearCursor) { m = pickW({ cursor: 0.6, camera: 0.25, wander: 0.15 }); dur = rand(1.5, 4); }
  else { m = pickW({ cursor: 0.3, wander: 0.4, camera: 0.25, down: 0.05 }); dur = rand(1.5, 5); }
  gz.mode = m;
  gz.until = t + dur;
  if (m === 'wander') { gz.wy = rand(-0.7, 0.7); gz.wp = rand(-0.2, 0.3); }
  if (m === 'away') { gz.wy = (Math.random() < 0.5 ? -1 : 1) * rand(0.3, 0.6); gz.wp = rand(0.1, 0.35); }
}

function updateGaze(dt, t, ov) {
  if (t >= gz.until) pickGazeMode(t, ov);
  // курсор резко дёрнулся — внимание сразу на него
  if (env.have && cursorSpeed > 400 && state === 'idle' && gz.mode !== 'cursor' &&
      !S.sleeping && S.walkAmt < 0.1 && !ov.gaze) {
    gz.mode = 'cursor'; gz.until = t + rand(1.5, 3.2);
  }
  let mode = gz.mode;
  let by = 0, bp = 0, follow = env.have && env.inside ? 0.6 : 0.5;
  let go = ov.gaze;
  if (go) { mode = go.mode; }
  switch (mode) {
    case 'cursor': { const a = cursorAngles(); by = a[0]; bp = a[1]; break; }
    case 'camera': by = 0; bp = 0.02; break;
    case 'wander':
    case 'away': by = gz.wy; bp = gz.wp; break;
    case 'down': by = 0; bp = -0.55; break;
    default: break;
  }
  if (go && (go.mode === 'fixed' || go.mode === 'away')) {
    by = go.y !== undefined ? go.y : by;
    bp = go.p !== undefined ? go.p : bp;
  }
  if (go && go.follow) follow = go.follow;
  if (S.sleeping) { by = 0; bp = -0.5; }
  // идёт — смотрит по ходу движения
  if (S.walkAmt > 0.15) { by = S.walkDir * 0.85 * S.walkAmt + by * (1 - S.walkAmt) * 0.4; bp = 0; }
  // обиделась — отворачивается
  if (t < S.annoyedUntil) { by = (S.walkDir >= 0 ? -1 : 1) * 0.7; bp = 0.05; }
  // саккады: взгляд никогда не стоит абсолютно неподвижно
  if (t >= gz.sacAt) {
    gz.sacAt = t + rand(0.35, 1.9);
    const big = Math.random() < 0.12;
    gz.sacY = rand(-1, 1) * (big ? 0.13 : 0.035);
    gz.sacP = rand(-1, 1) * (big ? 0.08 : 0.025);
  }
  const ty = by + gz.sacY + noise(t * 2.2, 3) * 0.006;
  const tp = bp + gz.sacP + noise(t * 2.0, 4) * 0.006;
  // моргание при большом переводе взгляда
  if (Math.abs(ty - gz.yaw) > 0.32 && t - gz.prevT > 0.4 && blinkS.t0 < 0) {
    blinkNow(t, 0.85);
    gz.prevT = t;
  }
  // глаза быстрые, голова с задержкой
  gz.yaw = damp(gz.yaw, ty, 28, dt);
  gz.pitch = damp(gz.pitch, tp, 28, dt);
  const rel = clamp(gz.yaw - S.yaw, -1.7, 1.7);
  const dead = 0.09;
  const hyT = Math.sign(rel) * Math.max(0, Math.abs(rel) - dead) * follow * 1.25;
  const hpT = clamp(gz.pitch * 0.55, -0.4, 0.45);
  gz.hy = damp(gz.hy, clamp(hyT, -0.85, 0.85), 5.5, dt);
  gz.hp = damp(gz.hp, hpT, 6, dt);
  // куда смотрит VRM-lookAt (мировые координаты)
  if (vrm && vrm.lookAt) {
    headWorld(_v);
    const cp = Math.cos(gz.pitch);
    gazeObj.position.set(
      _v.x + Math.sin(gz.yaw) * cp * 2.0,
      _v.y + Math.sin(gz.pitch) * 2.0,
      _v.z + Math.cos(gz.yaw) * cp * 2.0,
    );
  }
  // запасной персонаж: те же углы -> lookX/lookY
  lookX = damp(lookX, clamp(gz.yaw / 0.8, -1, 1), 20, dt);
  lookY = damp(lookY, clamp(-gz.pitch / 0.6, -1, 1), 20, dt);
}

// ============================ МОРГАНИЕ ============================
function blinkNow(t, strength) {
  blinkS.t0 = t;
  blinkS.dur = rand(0.13, 0.2) * (1 + sleepiness() * 0.5);
  blinkS.str = strength || 1;
}
function updateBlink(dt, t, ov) {
  if (blinkS.t0 < 0 && t >= blinkS.next) {
    blinkNow(t, 1);
    const k = state === 'speaking' ? 0.85 : (state === 'thinking' ? 1.4 : 1);
    if (blinkS.second) {
      blinkS.second = false;
      blinkS.next = t + rand(2.2, 5.6) * k;
    } else if (Math.random() < 0.15) {
      // иногда моргает дважды подряд
      blinkS.second = true;
      blinkS.next = t + blinkS.dur + 0.1;
    } else {
      blinkS.next = t + rand(2.2, 5.6) * k;
    }
  }
  let v = 0;
  if (blinkS.t0 >= 0) {
    const p = (t - blinkS.t0) / blinkS.dur;
    if (p >= 1) {
      blinkS.t0 = -1;
    } else {
      // быстро закрывает, медленнее открывает
      v = (p < 0.35 ? p / 0.35 : 1 - (p - 0.35) / 0.65) * (blinkS.str || 1);
    }
  }
  // дрёма и вечерняя усталость: веки тяжелеют
  const droop = Math.max(S.sleepDepth * 0.98, sleepiness() * 0.18 + S.petK * 0.35);
  const target = Math.max(v, droop, ov.blink);
  // не «залипаем» на хорошем настроении
  exS.blink = damp(exS.blink, target, target > exS.blink ? 45 : 22, dt);
}

// ============================ ВЫРАЖЕНИЯ И ГУБЫ ============================
const VOWELS = { aa: 3, oh: 2, ee: 1.5, ih: 1.5, ou: 1 };
function updateLips(dt, t, ov) {
  const tv = lip.tv;
  let any = 0;
  if (speaking) {
    if (t - extAt < 0.35) {
      // внешний уровень речи (если TTS его присылает)
      tv.aa = extLevel * 0.9; tv.oh = extLevel * 0.2; tv.ih = 0; tv.ee = 0; tv.ou = 0;
    } else if (t >= lip.next) {
      if (t >= lip.phraseEnd) {
        lip.pauseUntil = t + rand(0.25, 0.75);
        lip.phraseEnd = lip.pauseUntil + rand(1.0, 2.8);
      }
      for (const k in tv) tv[k] = 0;
      if (t >= lip.pauseUntil) {
        tv[pickW(VOWELS)] = rand(0.35, 0.95);
        if (Math.random() < 0.25) { for (const k in tv) tv[k] *= 0.5; }
      }
      lip.next = t + rand(0.08, 0.2);
    }
  } else {
    for (const k in tv) tv[k] = 0;
  }
  for (const k in tv) {
    const tgt = tv[k] + (k === 'aa' ? ov.mouth : 0);
    exS[k] = damp(exS[k], clamp(tgt, 0, 1), 24, dt);
    any += exS[k];
  }
  return any;
}

function updateExpressions(dt, t, ov) {
  const T = { happy: 0, relaxed: 0, surprised: 0, sad: 0, angry: 0 };
  const hold = S.held;
  if (S.startleAt > 0 && t - S.startleAt < 1.0) T.surprised += 0.7 * (1 - (t - S.startleAt));
  if (falling || landPower > 0.25) T.surprised += 0.85;
  else if (hold) {
    const dur = t - S.heldSince;
    T.surprised += dur < 4 ? 0.6 : 0.2;
    if (dur > 4) T.angry += clamp((dur - 4) * 0.3, 0, 0.35);
  } else if (t < S.annoyedUntil) { T.angry += 0.55; T.sad += 0.1; }
  else if (happy) T.happy += 0.85;
  else if (state === 'alert') T.surprised += 0.85;
  else if (state === 'listening') T.relaxed += 0.45;
  else if (state === 'thinking') T.relaxed += 0.35;
  else if (state === 'locked' || S.sleeping) T.relaxed += 0.35;
  else if (state === 'speaking') T.relaxed += 0.15;
  else {
    // в покое — лёгкая тёплая полуулыбка; рядом с курсором теплее
    T.happy += 0.10 + (env.have && env.inside ? 0.08 : 0) + S.petK * 0.35;
    T.relaxed += 0.10 + S.petK * 0.3;
  }
  for (const k in ov.expr) T[k] = (T[k] || 0) + ov.expr[k];
  for (const k of ['happy', 'relaxed', 'surprised', 'sad', 'angry']) {
    exS[k] = damp(exS[k], clamp(T[k], 0, 1), 8, dt);
  }
}

function pushExpressions() {
  for (const k of ['happy', 'relaxed', 'surprised', 'sad', 'angry', 'aa', 'ih', 'ou', 'ee', 'oh', 'blink']) {
    const v = exS[k];
    if (exSent[k] === undefined || Math.abs(exSent[k] - v) > 0.003) {
      setVrmExpr(k, v);
      exSent[k] = v;
    }
  }
}

// ============================ ТЕЛО (VRM) ============================
const ARM_DOWN = [0.26, 0, 0.22, 0, 0];

function speechGestures(dt, t) {
  // «жестикуляция по смыслу»: не качает руками без остановки, а делает отдельные жесты
  if (t >= sg.next) {
    sg.hand = pickW({ R: 0.5, L: 0.3, B: 0.2 });
    sg.p = [rand(0.45, 0.85), rand(0.15, 0.45), rand(0.95, 1.4), 0, rand(0.1, 0.35)];
    sg.until = t + rand(0.55, 1.0);
    sg.next = t + rand(1.0, 2.6);
    S.nod = 1;
  }
  return t < sg.until;
}

function targetsForState(t, ov) {
  // базовые позы рук по состоянию (A — левая, B — правая); ходьба/сидение накладываются позже
  let L = ARM_DOWN.slice();
  let R = ARM_DOWN.slice();
  let fL = 0.0, fR = 0.0;
  if (state === 'listening') { L = [0.30, 0, 0.35, 0, 0.05]; R = [0.30, 0, 0.35, 0, 0.05]; }
  else if (state === 'thinking') { R = [0.35, 0.55, 1.45, 0, 0]; L = [0.30, 0.2, 0.9, 0, 0.2]; fR = 0.4; }
  else if (state === 'speaking') {
    L = [0.30, 0.1, 0.8, 0, 0.12]; R = [0.30, 0.1, 0.8, 0, 0.12];
    if (speechGestures(0, t)) {
      const g = sg.p;
      if (sg.hand === 'R' || sg.hand === 'B') R = [g[0], g[1], g[2], 0, g[4]];
      if (sg.hand === 'L' || sg.hand === 'B') L = [g[0], g[1], g[2], 0, g[4]];
    }
  } else if (state === 'alert') {
    L = [0.75, 0.2, 1.4, 0, 0.3]; R = [0.75, 0.2, 1.4, 0, 0.3];
  }
  if (t < S.annoyedUntil) { L = [0.45, 0.45, 1.4, 0, 0.35]; R = [0.45, 0.45, 1.4, 0, 0.35]; }
  if (state === 'listening' || state === 'speaking') { fL = 0.12; fR = 0.12; }
  return { L, R, fL, fR };
}

function mixArm(base, o) {
  if (!o) return base;
  const out = base.slice();
  for (let i = 0; i < 5; i++) out[i] = lerp(base[i], o.p[i], clamp(o.w, 0, 1));
  return out;
}

function updateBody(dt, t, ov) {
  const b = vrmBones;
  const F = vrmForward;
  const tg = targetsForState(t, ov);

  // ---- ходьба / сон / сидение ----
  S.walkSpeed = damp(S.walkSpeed, env.have ? env.motion : 0, 10, dt);
  S.walkAmt = clamp(Math.abs(S.walkSpeed), 0, 1);
  if (Math.abs(S.walkSpeed) > 0.06) S.walkDir = S.walkSpeed > 0 ? 1 : -1;
  const walk = S.walkAmt * (S.held || falling ? 0 : 1);
  if (walk > 0.02) S.gait += dt * TAU * CFG.walkFreq * (0.35 + 0.65 * walk);

  const userIdle = env.have ? env.idle : 0;
  const awake = t < S.forcedAwakeUntil;
  const wantSleep = state === 'locked' || (state === 'idle' && userIdle > CFG.sleepAfterIdle && !awake && !S.held);
  if (wantSleep !== S.sleeping) {
    S.sleeping = wantSleep;
    if (!wantSleep) {
      S.startleAt = t; S.sitUntil = 0;
      if (state === 'idle') startAct('stretch', t + 0.8, true);
    } else if (CFG.enableSit) { /* засыпает сидя */ }
  }
  S.sleepDepth = damp(S.sleepDepth, S.sleeping ? 1 : 0, S.sleeping ? 0.7 : 3.5, dt);
  const sitWant = CFG.enableSit && (S.sleeping || (S.sitUntil > t && state === 'idle' && !S.held && !falling));
  S.sitK = damp(S.sitK, sitWant ? 1 : 0, sitWant ? 2.2 : 2.8, dt);
  const sit = S.sitK;
  const stand = 1 - sit;

  // ---- «погладили»: курсор долго лежит на ней ----
  const petting = env.have && env.inside && insideSince >= 0 && (t - insideSince) > 2.2 &&
    cursorSpeed < 250 && state === 'idle' && !S.sleeping && t >= S.annoyedUntil && !S.held;
  S.petK = damp(S.petK, petting ? 1 : 0, petting ? 1.2 : 2.5, dt);

  // ---- удержание мышью ----
  if (env.held && !S.held) { S.held = true; S.heldSince = t; act.name = null; }
  if (!env.held && S.held) { S.held = false; }

  // ---- дыхание ----
  S.breathRate = damp(S.breathRate,
    (S.sleeping ? 0.95 : 1.45) + (speaking ? 0.3 : 0) + walk * 0.6 - sleepiness() * 0.15, 1.2, dt);
  S.bph += dt * S.breathRate * (1 + noise(t * 0.2, 7) * 0.08);
  const breath = Math.sin(S.bph) * (0.022 + S.sleepDepth * 0.012) + ov.breath;

  // ---- перенос веса стоя ----
  if (t >= S.ws.next) {
    S.ws.t = (Math.random() < 0.8 ? -Math.sign(S.ws.t || 1) : Math.sign(S.ws.t || 1)) * rand(0.45, 1);
    S.ws.next = t + rand(3.5, 9);
  }
  S.ws.v = damp(S.ws.v, S.ws.t, 1.5, dt);
  const sway = S.ws.v * stand * (1 - walk) * (S.held || falling ? 0 : 1);

  // ---- лёгкие шумовые покачивания ----
  const nA = noise(t * 0.33, 11), nB = noise(t * 0.27, 12), nC = noise(t * 0.4, 13);

  // ---- ноги ----
  let thL = 0, thR = 0;                   // бедро вперёд (+)
  let kL = 0.06 + Math.max(0, -sway) * 0.17;
  let kR = 0.06 + Math.max(0, sway) * 0.17;
  const hipRoll = sway * 0.04;
  let hipYaw = 0, spineYaw = 0, hipDrop = 0, hipBobX = sway * 0.03;
  let lean = 0;
  if (walk > 0.01) {
    const A = CFG.walkSwing * walk;
    const s = Math.sin(S.gait);
    thL += A * s; thR -= A * s;
    kL += walk * 0.9 * Math.max(0, Math.cos(S.gait));
    kR += walk * 0.9 * Math.max(0, Math.cos(S.gait + Math.PI));
    hipYaw = s * 0.14 * walk;
    spineYaw = -s * 0.10 * walk;
    hipDrop += walk * 0.022 * (0.5 - 0.5 * Math.cos(2 * S.gait));
    lean += 0.05 * walk;
  }
  // реакции тела
  const heldK = S.held ? 1 : 0;
  const bounce = happy ? Math.abs(Math.sin(t * 12)) * 0.16 : 0;
  kL += bounce; kR += bounce;
  if (state === 'alert') { kL += 0.28 * stand; kR += 0.28 * stand; lean -= 0.05; }
  else if (state === 'listening') lean += 0.07;
  else if (state === 'thinking') lean += 0.03;
  if (state === 'speaking') hipYaw += Math.sin(t * 1.7) * 0.04;
  // в падении ноги поджаты и болтают, при приземлении — присед
  fallPose += ((falling ? 1 : 0) - fallPose) * (1 - Math.exp(-dt * 10));
  let land = 0;
  if (landPower > 0) {
    const age = t - landStart;
    if (age >= 0 && age < 0.6) {
      land = landPower * Math.min(1, age / 0.05) * Math.pow(1 - age / 0.6, 2);
    } else if (age >= 0.6) {
      landPower = 0;
    }
  }
  if (fallPose > 0.01) {
    const kick = Math.sin(t * 8.0);
    kL += fallPose * (0.38 + 0.20 * kick);
    kR += fallPose * (0.38 - 0.20 * kick);
    lean += -0.08 * fallPose;
  }
  if (land > 0) { kL += land * 0.85; kR += land * 0.85; lean += 0.14 * land; }
  // подвешена за шкирку: ноги болтаются как маятник
  S.roll = damp(S.roll, heldK ? -clamp(env.hvx / 2400, -0.18, 0.18) : 0, 6, dt);
  if (heldK) {
    thL += 0.05 + Math.sin(t * 2.6) * 0.10 + S.roll * 0.5;
    thR += 0.05 + Math.sin(t * 2.6 + 1.2) * 0.10 + S.roll * 0.5;
    kL += 0.12 + Math.max(0, Math.sin(t * 2.6 + 0.5)) * 0.15;
    kR += 0.12 + Math.max(0, Math.sin(t * 2.6 + 1.7)) * 0.15;
  }
  // сидение «на пятках»
  let sitLeanF = 0;
  if (sit > 0.001) {
    thL = lerp(thL, CFG.sitThigh, sit); thR = lerp(thR, CFG.sitThigh, sit);
    kL = lerp(kL, CFG.sitKnee, sit); kR = lerp(kR, CFG.sitKnee, sit);
    const base = b.hips && b.hips.userData.basePos;
    if (base) hipDrop += Math.max(0, base.y - CFG.sitHipHeight) * sit;
    // вставая/садясь, корпус наклоняется вперёд
    sitLeanF = 0.25 * Math.sin(Math.PI * sit) + 0.04 * sit;
    hipBobX *= stand;
  }
  const legOut = fallPose * 0.07 + sit * CFG.sitSpread;
  const zL = 0.02 - sway * 0.065 - hipRoll + legOut;
  const zR = -0.02 - sway * 0.065 - hipRoll - legOut;

  if (b.hips) {
    b.hips.rotation.set(-fallPose * 0.05, hipYaw + gz.hy * 0.1, sway * 0.04 + nA * 0.004);
    const base = b.hips.userData.basePos;
    if (base) {
      b.hips.position.x = base.x + hipBobX;
      b.hips.position.y = base.y - hipDrop - Math.max(0, kL + kR - 0.20) * 0.085 * stand;
    }
  }
  const leanX = (lean + sitLeanF + ov.lean + S.sleepDepth * 0.16) * F;
  // шея/голова: ходьба стабилизирует голову (контрвращение)
  if (b.spine) b.spine.rotation.set(-breath * 0.6 + leanX, spineYaw - hipYaw * 0.4, -sway * 0.03 + nB * 0.004);
  if (b.chest) b.chest.rotation.set(-breath + leanX * 0.5, spineYaw * 0.6, -sway * 0.015);
  // голова: взгляд ведёт голову, поверх — шум, кивки и действия
  S.nod = damp(S.nod, 0, 4, dt);
  if (state === 'listening' && t >= S.nodNext) { S.nod = 0.8; S.nodNext = t + rand(2.2, 5.5); }
  let headDown = -gz.hp * 0.9 + S.nod * 0.09 - ov.headPitch + S.sleepDepth * (0.35 + 0.12 * noise(t * 0.3, 5));
  headDown += nA * 0.025 + (S.petK * 0.04);
  const headYaw = gz.hy + nB * 0.03 + ov.headYaw;
  let headRoll = -gz.hy * 0.06 + nC * 0.03 + ov.headRoll + (state === 'thinking' ? -0.10 : 0) +
    (happy ? 0.08 : 0) + S.petK * 0.10 + (state === 'listening' ? Math.sin(t * 0.8) * 0.05 + 0.05 : 0);
  if (S.held) { headRoll += S.roll * 0.4; headDown += 0.05; }
  if (b.neck) b.neck.rotation.set(headDown * 0.35 * F, headYaw * 0.35, -gz.hy * 0.02);
  if (b.head) b.head.rotation.set(headDown * 0.65 * F, headYaw * 0.65, headRoll);

  // ---- ноги: углы ----
  // бедро: -th (вперёд); при стоячей позе добавляем компенсацию, чтобы стопа была ровной
  if (b.lUpperLeg) b.lUpperLeg.rotation.set(-(thL + kL * 0.5 * stand), 0, zL);
  if (b.rUpperLeg) b.rUpperLeg.rotation.set(-(thR + kR * 0.5 * stand), 0, zR);
  if (b.lLowerLeg) b.lLowerLeg.rotation.set(kL, 0, 0);
  if (b.rLowerLeg) b.rLowerLeg.rotation.set(kR, 0, 0);
  // стопа: плоско на полу (угол бедра вперёд минус сгиб колена)
  const footL = clamp((thL + kL * 0.5 * stand) - kL, -1.0, 0.9);
  const footR = clamp((thR + kR * 0.5 * stand) - kR, -1.0, 0.9);
  if (b.lFoot) b.lFoot.rotation.set(footL, 0, -(zL + hipRoll));
  if (b.rFoot) b.rFoot.rotation.set(footR, 0, -(zR + hipRoll));

  // ---- плечи (ключицы) ----
  const shr = breath * 0.5 + ov.shoulders - S.sleepDepth * 0.03 - 0.02;
  if (b.lShoulder) b.lShoulder.rotation.set(0, 0, shr);
  if (b.rShoulder) b.rShoulder.rotation.set(0, 0, -shr);

  // ---- руки ----
  let LL = mixArm(tg.L, ov.L), RR = mixArm(tg.R, ov.R);
  if (S.held) {
    LL = [1.1 + noise(t * 2, 21) * 0.25, 0.1, 0.25, 0, 0];
    RR = [1.1 + noise(t * 2, 22) * 0.25, 0.1, 0.25, 0, 0];
  }
  if (fallPose > 0.3) {
    LL = [2.35 + Math.sin(t * 9.5) * 0.2, 0, 0, 0, 0];
    RR = [2.35 + Math.sin(t * 9.5 + 0.8) * 0.2, 0, 0, 0, 0];
  }
  if (sit > 0.01) {
    // руки на коленях
    const sl = [0.40, 0.1, 0.95, 0, 0.42];
    LL = LL.map((v, i) => lerp(v, sl[i], sit * (ov.L ? 1 - clamp(ov.L.w, 0, 1) : 1)));
    RR = RR.map((v, i) => lerp(v, sl[i], sit * (ov.R ? 1 - clamp(ov.R.w, 0, 1) : 1)));
  }
  if (S.sleepDepth > 0.01) {
    LL = LL.map((v, i) => lerp(v, [0.34, 0.05, 0.7, 0, 0.5][i], S.sleepDepth));
    RR = RR.map((v, i) => lerp(v, [0.34, 0.05, 0.7, 0, 0.5][i], S.sleepDepth));
  }
  // руки живут: лёгкий дрейф + противофаза к весу
  LL[0] += noise(t * 0.5, 31) * 0.035 - sway * 0.02;
  RR[0] += noise(t * 0.5, 32) * 0.035 + sway * 0.02;
  const ak = 1 - Math.exp(-dt * (ov.L || ov.R ? 9 : 6.5));
  for (let i = 0; i < 5; i++) {
    armS.L[i] += (LL[i] - armS.L[i]) * ak;
    armS.R[i] += (RR[i] - armS.R[i]) * ak;
  }
  // размах рук при ходьбе — в противофазе к ногам
  const swL = walk * CFG.walkSwing * 0.8 * -Math.sin(S.gait);
  const swR = walk * CFG.walkSwing * 0.8 * Math.sin(S.gait);
  const aL = armS.L, aR = armS.R;
  const e1 = Math.max(0, Math.min(aL[2], 1.45)), e2 = Math.max(0, Math.min(aR[2], 1.45));
  b.lUpper.rotation.set(-(aL[4] + swL), -aL[1] * F, -Math.PI / 2 + aL[0]);
  b.rUpper.rotation.set(-(aR[4] + swR), aR[1] * F, Math.PI / 2 - aR[0]);
  if (b.lLower) b.lLower.rotation.set(0, -e1 * F, aL[3]);
  if (b.rLower) b.rLower.rotation.set(0, e2 * F, -aR[3]);
  // «руки идут сильнее сгибаются» при ходьбе
  if (walk > 0.05) {
    if (b.lLower) b.lLower.rotation.y = -(e1 + walk * 0.25 + Math.max(0, swL) * 0.4) * F;
    if (b.rLower) b.rLower.rotation.y = (e2 + walk * 0.25 + Math.max(0, swR) * 0.4) * F;
  }

  // ---- пальцы ----
  if (vrmFingers && (vrmFingers.L.length || vrmFingers.R.length)) {
    for (const side of ['L', 'R']) {
      const sgn = side === 'L' ? -1 : 1;
      const target = clamp(ov.finger[side], -0.3, 0.6);
      fingerCurl[side] = damp(fingerCurl[side], target, 8, dt);
      let i = 0;
      for (const f of vrmFingers[side]) {
        const n = noise(t * 0.4 + i * 3.1, 40 + i);
        for (let s = 0; s < 3; s++) {
          const seg = f.segs[s];
          if (!seg) continue;
          const v = Math.max(0, f.base[s] * (1 + fingerCurl[side]) + n * 0.03 + fingerCurl[side] * 0.25);
          seg.rotation.set(0, 0, sgn * v);
        }
        i++;
      }
    }
  }
}

// ============================ ГЛАВНЫЙ ЦИКЛ ============================
const FRAME_MS = 1000 / 30;   // не больше 30 FPS — берегём встроенную графику
let lastFrame = 0;
function animate(now) {
  requestAnimationFrame(animate);
  if (typeof now === 'number') {
    if (now - lastFrame < FRAME_MS - 1) return;
    lastFrame = now;
  }
  const dt = Math.min(clock.getDelta(), 0.05);
  const t = clock.elapsedTime;
  if (mixer) mixer.update(dt);
  const nowHappy = performance.now() < reactUntil;
  if (nowHappy !== happy) { happy = nowHappy; playStateClip(); }

  // действие-наложение (житейские мелочи)
  const ov = freshOv();
  brainTick(dt, t);
  if (act.name) {
    const a = ACTS[act.name];
    const u = t - act.t0;
    const k = sstep(u / 0.4) * sstep((act.dur - u) / 0.5);
    a.apply(k, u, act.dur, ov, t);
  }
  updateGaze(dt, t, ov);
  updateBlink(dt, t, ov);
  updateLips(dt, t, ov);
  updateExpressions(dt, t, ov);

  if (vrm) {
    if (vrmBones && !activeAction) {
      updateBody(dt, t, ov);
      S.yaw = damp(S.yaw, bodyYawTarget(), 5, dt);
      root.rotation.y = S.yaw;
      root.rotation.z = S.roll;
      vrm.update(dt);
      pushExpressions();
    } else {
      // у модели свои клипы — тело не трогаем, но глаза, моргание и рот живые
      S.yaw = damp(S.yaw, 0, 5, dt);
      root.rotation.y = S.yaw;
      pushExpressions();
      vrm.update(dt);
    }
    if (feetPending > 0 && !activeAction) {
      feetPending--;
      if (feetPending === 0 && head) {
        const pb = posedBox();
        if (!pb.isEmpty()) {
          const Vh2 = 2 * Math.tan((32 / 2) * Math.PI / 180) * camera.position.z;
          const vBottom = camera.position.y - Vh2 / 2;
          head.position.y += (vBottom + 0.06) - pb.min.y;
          head.position.x -= (pb.min.x + pb.max.x) / 2;
          baseY = head.position.y;
        }
      }
    }
    root.position.y = fallbackLift;
  } else if (head) {
    animateFallback(dt, t, ov);
  }
  renderer.render(scene, camera);
}

function bodyYawTarget() {
  if (S.sleeping || S.sitK > 0.6) return 0;
  if (S.walkAmt > 0.06) return S.walkDir * 0.95;
  if (clock.elapsedTime < S.annoyedUntil) return (S.walkDir >= 0 ? -1 : 1) * 0.55;
  // стоя поворачивается корпусом к тому, на что смотрит
  return clamp(gz.yaw * 0.25, -0.35, 0.35);
}

// запасной персонаж: те же глаза/моргание, жесты рук по состоянию
function animateFallback(dt, t, ov) {
  const nowHappyFb = happy;
  let bob = Math.sin(t * 1.8) * 0.02;
  let tilt = Math.sin(t * 0.9) * 0.03;
  if (state === 'listening') { tilt = Math.sin(t * 2.4) * 0.07; bob = Math.sin(t * 4.2) * 0.012; }
  else if (state === 'thinking') { tilt = -0.12; bob = Math.sin(t * 1.2) * 0.012; }
  else if (state === 'speaking') { tilt = Math.sin(t * 3.0) * 0.08; bob = Math.sin(t * 4.5) * 0.015; }
  else if (state === 'alert') { tilt = Math.sin(t * 14.0) * 0.06; bob = Math.sin(t * 14.0) * 0.012; }
  else if (state === 'locked') { bob = 0.0; tilt = -0.05; }
  if (nowHappyFb) bob += Math.sin(t * 12.0) * 0.035;
  tilt += lookX * 0.08;
  const walk = env.have ? Math.abs(env.motion) : 0;
  S.walkSpeed = damp(S.walkSpeed, env.have ? env.motion : 0, 10, dt);
  S.walkAmt = Math.abs(S.walkSpeed);
  if (Math.abs(S.walkSpeed) > 0.06) S.walkDir = S.walkSpeed > 0 ? 1 : -1;
  S.gait += dt * TAU * CFG.walkFreq * S.walkAmt;
  bob += Math.abs(Math.sin(S.gait)) * 0.04 * S.walkAmt;
  tilt += Math.sin(S.gait) * 0.05 * S.walkAmt;
  if (env.held && !S.held) { S.held = true; S.heldSince = t; }
  if (!env.held && S.held) S.held = false;

  const tgt = falling ? ARM_TARGETS.fall : (happy ? ARM_TARGETS.happy : (ARM_TARGETS[state] || ARM_TARGETS.idle));
  const ak = 1 - Math.exp(-dt * 8);
  armNow.l0 += (tgt.l[0] - armNow.l0) * ak;
  armNow.l1 += (tgt.l[1] - armNow.l1) * ak;
  armNow.r0 += (tgt.r[0] - armNow.r0) * ak;
  armNow.r1 += (tgt.r[1] - armNow.r1) * ak;
  for (const arm of armMeshes) {
    const isLeft = arm.sign < 0;
    const base = isLeft ? armNow.l0 : armNow.r0;
    const bend = isLeft ? armNow.l1 : armNow.r1;
    const wave = (isLeft ? tgt.waveL : tgt.waveR) || 0;
    const shift = isLeft ? 0 : 0.8;
    const speed = tgt.speed || 1.6;
    arm.shoulder.rotation.z = arm.sign * (base + Math.sin(t * speed + shift) * wave);
    arm.elbow.rotation.z = arm.sign * (bend + Math.sin(t * speed * 0.8 + shift + 1.1) * wave * 0.5);
  }
  const blinking = exS.blink > 0.5;
  for (const e of eyeMeshes) {
    e.eye.position.x = e.sign * 0.22 + lookX * 0.05;
    e.eye.position.y = 0.08 - lookY * 0.04 + (happy ? 0.03 : 0);
    e.eye.scale.y = (blinking || happy) ? 0.12 : 1.25;
    e.glint.position.x = e.sign * 0.19 + lookX * 0.05;
    e.glint.position.y = 0.12 - lookY * 0.04;
    e.glint.visible = !blinking && !happy;
  }
  if (mouth) {
    const open = speaking ? 0.4 + (exS.aa + exS.oh + exS.ee + exS.ih + exS.ou) * 1.1 : (happy ? 0.95 : (state === 'alert' ? 0.8 : 0.35));
    mouth.scale.y = open;
    mouth.scale.x = happy ? 1.6 : (state === 'alert' ? 0.8 : 1.25);
  }
  S.yaw = damp(S.yaw, bodyYawTarget(), 5, dt);
  root.rotation.y = S.yaw + Math.sin(t * 0.45) * 0.03;
  root.position.y = bob + fallbackLift;
  head.rotation.z = tilt;
}

animate();

window.addEventListener('resize', () => {
  camera.aspect = window.innerWidth / window.innerHeight;
  camera.updateProjectionMatrix();
  renderer.setSize(window.innerWidth, window.innerHeight);
});
</script></body></html>
"""


class _Handler(BaseHTTPRequestHandler):
    """Отдаёт страницу 3D-окна и файл модели с localhost."""

    page_bytes: bytes = b""
    model_bytes: bytes | None = None

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/model" and self.model_bytes:
            data = self.model_bytes
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path in ("/", "/index.html"):
            data = self.page_bytes
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(404)
        self.end_headers()


class _ModelServer:
    """Маленький HTTP-сервер для 3D-окна (Three.js грузит модель по same-origin)."""

    def __init__(self, model_bytes: bytes | None) -> None:
        handler = type(
            "AvatarHandler",
            (_Handler,),
            {"page_bytes": _PAGE_HTML.encode("utf-8"), "model_bytes": model_bytes},
        )
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(
            target=self.httpd.serve_forever, name="avatar-3d-http", daemon=True
        ).start()

    def stop(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:  # noqa: BLE001
            pass


def find_default_model() -> Path | None:
    """Первый файл модели в ``data/avatar/models`` (сначала .vrm, потом .glb/.gltf)."""
    folder = Path(PROJECT_ROOT) / "data" / "avatar" / "models"
    if not folder.is_dir():
        return None
    for pattern in ("*.vrm", "*.VRM", "*.glb", "*.GLB", "*.gltf", "*.GLTF"):
        files = sorted(folder.glob(pattern))
        if files:
            return files[0]
    return None


class _MouseFilter(QObject):
    """Передаёт события мыши из дочернего виджета WebEngine в обработчик окна."""

    def __init__(self, callback: Any) -> None:
        super().__init__()
        self.callback = callback

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        try:
            return bool(self.callback(obj, event))
        except Exception:  # noqa: BLE001
            return False


def run_3d_window(model_path: str, size: int, autonomy: bool = True) -> int:
    """Отдельный процесс: прозрачное окно WebGL/Three.js с 3D-персонажем."""
    from PySide6.QtCore import QCoreApplication, QUrl
    from PySide6.QtGui import QColor, QCursor
    from PySide6.QtWebEngineWidgets import QWebEngineView

    # на Windows Qt6 WebEngine с WebGL мигает/пропадает при GPU-нагрузке
    # (например, рядом открыт другой 3D-редактор); программный композитинг
    # убирает это, WebGL при этом продолжает работать
    flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
    if "--disable-gpu-compositing" not in flags:
        os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = (
            flags + " --disable-gpu-compositing"
        ).strip()

    QCoreApplication.setAttribute(
        Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True
    )
    app = QApplication(sys.argv[:1])
    model_bytes: bytes | None = None
    path = Path(model_path) if model_path else None
    if path is not None and not path.is_absolute():
        path = Path(PROJECT_ROOT) / path
    if path is not None and path.is_file():
        try:
            if path.stat().st_size <= 64 * 1024 * 1024:
                model_bytes = path.read_bytes()
        except OSError:
            model_bytes = None
    server = _ModelServer(model_bytes)

    window = QWidget(None)
    window.setWindowTitle("Немуся — персонаж 3D")
    window.setWindowFlags(
        Qt.WindowType.FramelessWindowHint
        | Qt.WindowType.WindowStaysOnTopHint
        | Qt.WindowType.Tool
    )
    window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    h0 = int(max(160, size) * 1.18)
    window.setFixedHeight(h0)
    # стартовая ширина — узкая; точную подгонит под модель после загрузки
    window.resize(max(120, int(h0 * 0.45)), h0)
    screen = app.primaryScreen()
    if screen is not None:
        area = screen.availableGeometry()
        # стоим у нижнего края рабочего стола (над панелью задач)
        window.move(
            area.x() + area.width() - window.width() - 24,
            area.y() + area.height() - window.height() - 2,
        )
    view = QWebEngineView(window)
    view.setStyleSheet("background: transparent;")
    view.page().setBackgroundColor(QColor(0, 0, 0, 0))
    view.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
    view.resize(window.size())
    view.load(QUrl(f"http://127.0.0.1:{server.port}/"))

    # «жизнь»: самостоятельные прогулки, взгляд, сон при простое пользователя
    life: dict[str, Any] = {"autonomy": bool(autonomy), "walk_ok": False, "idle": 0.0}
    wanderer = _Wanderer()

    def move_to_corner() -> None:
        scr = window.screen() or app.primaryScreen()
        if scr is None:
            return
        area = scr.availableGeometry()
        window.move(
            area.x() + area.width() - window.width() - 24,
            area.y() + area.height() - window.height() - 2,
        )

    def open_menu(global_pos: Any) -> None:
        menu = QMenu(window)
        wave_act = menu.addAction("Позвать (помахать)")
        walk_act = menu.addAction(
            "Не гулять сама" if life["autonomy"] else "Гулять самой по рабочему столу"
        )
        corner_act = menu.addAction("Убрать в угол экрана")
        close_act = menu.addAction("Закрыть")
        chosen = menu.exec(global_pos)
        if chosen is wave_act:
            send_avatar_js("window.wave && window.wave()")
        elif chosen is walk_act:
            life["autonomy"] = not life["autonomy"]
            wanderer.stop(time.monotonic(), (2.0, 5.0))
        elif chosen is corner_act:
            wanderer.stop(time.monotonic())
            move_to_corner()
        elif chosen is close_act:
            window.close()

    # перетаскивание окна за тело персонажа мышью + гравитация при отпускании
    drag: dict[str, Any] = {"offset": None, "moved": False, "px": 0, "t": 0.0, "vx": 0.0}
    fall: dict[str, Any] = {"vy": 0.0, "last": 0.0, "target": 0, "air": False}
    fall_timer = QTimer(window)
    fall_timer.setInterval(16)

    def area_rect() -> Any:
        center = QPoint(
            window.x() + window.width() // 2, window.y() + window.height() // 2
        )
        scr = app.screenAt(center) or window.screen() or app.primaryScreen()
        return scr.availableGeometry() if scr is not None else None

    def ground_y() -> int:
        area = area_rect()
        if area is None:
            return window.y()
        return area.y() + area.height() - window.height() - 2

    def clamp_pos(x: int, y: int) -> tuple[int, int]:
        area = area_rect()
        if area is None:
            return x, y
        x = max(area.x(), min(x, area.x() + area.width() - window.width()))
        ground = area.y() + area.height() - window.height() - 2
        y = max(area.y(), min(y, ground))
        return x, y

    def send_avatar_js(code: str) -> None:
        try:
            view.page().runJavaScript(code)
        except Exception:  # noqa: BLE001
            pass

    def set_falling(active: bool, impact: float = 0.0) -> None:
        if active:
            send_avatar_js("window.setFall && window.setFall(true)")
        else:
            send_avatar_js(
                f"window.setFall && window.setFall(false, {max(0.0, min(1.0, impact)):.2f})"
            )

    def fall_tick() -> None:
        now = time.monotonic()
        dt = max(0.001, min(0.05, now - fall["last"]))
        fall["last"] = now
        target = ground_y()
        x, y0 = clamp_pos(window.x(), window.y())
        fall["vy"] += 2600.0 * dt
        y = y0 + fall["vy"] * dt
        if fall["vy"] > 0 and not fall["air"]:
            # снова летит вниз (после отскока) — поза «в воздухе»
            fall["air"] = True
            set_falling(True)
        if y >= target:
            window.move(x, target)
            if not fall["air"]:
                fall["air"] = True
                set_falling(True)
            speed = abs(fall["vy"])
            set_falling(False, min(1.0, max(0.25, speed / 1100.0)))
            fall["air"] = False
            if speed > 650.0:
                # лёгкий отскок от пола
                fall["vy"] = -speed * 0.30
            else:
                fall["vy"] = 0.0
                fall_timer.stop()
        else:
            window.move(x, int(round(y)))

    fall_timer.timeout.connect(fall_tick)

    def start_fall() -> None:
        target = ground_y()
        x, y = clamp_pos(window.x(), window.y())
        window.move(x, y)
        fall["vy"] = 0.0
        fall["last"] = time.monotonic()
        fall["target"] = target
        if y >= target:
            # окно уже на полу (или ниже) — просто приземляем с приседом
            window.move(x, target)
            set_falling(False, 0.45)
            fall["air"] = False
            fall_timer.stop()
            return
        fall["air"] = True
        set_falling(True)
        fall_timer.start()

    def on_view_event(obj: Any, ev: Any) -> bool:
        et = ev.type()
        if et == QEvent.Type.MouseButtonPress:
            if ev.button() == Qt.MouseButton.LeftButton:
                fall_timer.stop()
                wanderer.stop(time.monotonic(), (3.0, 8.0))
                wanderer.vel = 0.0
                drag["offset"] = ev.globalPosition().toPoint() - window.pos()
                drag["moved"] = False
                drag["px"] = window.x()
                drag["t"] = time.monotonic()
                drag["vx"] = 0.0
            elif ev.button() == Qt.MouseButton.RightButton:
                open_menu(ev.globalPosition().toPoint())
                return True
        elif et == QEvent.Type.MouseMove:
            off = drag["offset"]
            if off is not None and ev.buttons() & Qt.MouseButton.LeftButton:
                pos = ev.globalPosition().toPoint() - off
                cx, cy = clamp_pos(pos.x(), pos.y())
                if not drag["moved"]:
                    drag["moved"] = True
                    send_avatar_js("window.cancelClick && window.cancelClick()")
                window.move(cx, cy)
                # скорость руки — персонаж раскачивается как подвешенный
                now_t = time.monotonic()
                dt_m = max(0.008, now_t - drag["t"])
                inst = (cx - drag["px"]) / dt_m
                drag["vx"] = drag["vx"] * 0.6 + inst * 0.4
                drag["px"] = cx
                drag["t"] = now_t
        elif et == QEvent.Type.MouseButtonRelease:
            if ev.button() == Qt.MouseButton.LeftButton:
                was_dragged = bool(drag["moved"])
                drag["offset"] = None
                drag["moved"] = False
                drag["vx"] = 0.0
                if was_dragged:
                    # отпустили в воздухе — сразу посылаем «не держат», потом падение
                    push_env()
                start_fall()
        return False

    mouse_filter = _MouseFilter(on_view_event)
    view.installEventFilter(mouse_filter)

    def attach_proxy() -> None:
        proxy = view.focusProxy()
        if proxy is not None:
            proxy.installEventFilter(mouse_filter)

    view.loadFinished.connect(attach_proxy)

    incoming: list[str] = []
    lock = threading.Lock()

    def read_stdin() -> None:
        try:
            for line in sys.stdin:
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                value = str(data.get("state") or "idle")
                with lock:
                    incoming.append(value)
        except Exception:  # noqa: BLE001
            pass
        # родитель закрыл канал — окно больше не нужно
        with lock:
            incoming.append("quit")

    threading.Thread(target=read_stdin, name="avatar-3d-stdin", daemon=True).start()

    # окно по размеру модели: узкое, облегает фигуру, а не широкое с пустыми полями
    fit_state: dict[str, Any] = {"done": False, "asked": False}

    def on_fit(res: Any) -> None:
        fit_state["asked"] = False
        if fit_state["done"] or not res:
            return
        try:
            data = json.loads(res) if isinstance(res, str) else res
            aspect = float(data.get("aspect") or 0.0) if isinstance(data, dict) else 0.0
        except (TypeError, ValueError):
            return
        if aspect <= 0:
            return
        fit_state["done"] = True
        new_w = max(90, int(round(window.height() * aspect)))
        new_h = window.height()
        right = window.x() + window.width()
        bottom = window.y() + new_h
        window.resize(new_w, new_h)
        view.resize(new_w, new_h)
        window.move(right - new_w, bottom - new_h)

    def fit_to_model() -> None:
        if fit_state["done"] or fit_state["asked"]:
            return
        fit_state["asked"] = True
        try:
            view.page().runJavaScript(
                "JSON.stringify((window.avatarFit && window.avatarFit()) || null)",
                on_fit,
            )
        except Exception:  # noqa: BLE001
            fit_state["asked"] = False

    def poll_stdin() -> None:
        fit_to_model()
        with lock:
            states = incoming[:]
            incoming.clear()
        for value in states:
            if value == "quit":
                window.close()
                return
            view.page().runJavaScript(
                f"window.setAvatarState && window.setAvatarState({json.dumps(value)})"
            )
        push_env()

    def on_env(res: Any) -> None:
        try:
            data = json.loads(res) if isinstance(res, str) else res
            life["walk_ok"] = bool(isinstance(data, dict) and data.get("walkOk"))
        except (TypeError, ValueError):
            life["walk_ok"] = False

    def push_env() -> None:
        """Отдаёт странице курсор, простой пользователя, скорость ходьбы."""
        try:
            pos = QCursor.pos()
            geo = window.geometry()
            drag["vx"] *= 0.85
            life["idle"] = _user_idle_seconds()
            env = {
                "cx": pos.x() - geo.x(),
                "cy": pos.y() - geo.y(),
                "w": geo.width(),
                "h": geo.height(),
                "inside": bool(geo.contains(pos)),
                "idle": round(life["idle"], 1),
                "motion": round(wanderer.norm(geo.height()), 3),
                "held": bool(drag["offset"] is not None and drag["moved"]),
                "hvx": round(float(drag["vx"]), 1),
            }
            view.page().runJavaScript(
                f"window.setEnv && window.setEnv({json.dumps(env)})", on_env
            )
        except Exception:  # noqa: BLE001
            pass

    # ходьба: отдельный быстрый таймер, чтобы окно двигалось плавно
    walk_state = {"last": time.monotonic()}

    def walk_tick() -> None:
        now = time.monotonic()
        dt = max(0.001, min(0.05, now - walk_state["last"]))
        walk_state["last"] = now
        busy = drag["offset"] is not None or fall_timer.isActive()
        area = area_rect()
        if area is None:
            return
        geo = window.geometry()
        pos = QCursor.pos()
        near = math.hypot(
            pos.x() - (geo.x() + geo.width() / 2), pos.y() - (geo.y() + geo.height() / 2)
        ) < geo.height() * 0.9
        on_floor = geo.y() >= ground_y() - 3
        allowed = bool(life["autonomy"] and life["walk_ok"] and not busy and on_floor)
        new_x = wanderer.update(
            now, dt, float(geo.x()), float(geo.width()), float(geo.height()),
            float(area.x()), float(area.x() + area.width()), allowed, not near,
        )
        if wanderer.moving and not busy:
            nx = int(round(new_x))
            if nx != geo.x():
                window.move(nx, ground_y())

    walk_timer = QTimer(window)
    walk_timer.setInterval(16)
    walk_timer.setTimerType(Qt.TimerType.PreciseTimer)
    walk_timer.timeout.connect(walk_tick)
    walk_timer.start()

    poller = QTimer(window)
    poller.setInterval(80)
    poller.timeout.connect(poll_stdin)
    poller.start()

    def cleanup() -> None:
        poller.stop()
        walk_timer.stop()
        server.stop()
        try:
            write_state("quit")
        except Exception:  # noqa: BLE001
            pass

    app.aboutToQuit.connect(cleanup)
    window.show()
    view.show()
    attach_proxy()
    code = app.exec()
    server.stop()
    return code


# ============================================================== manager
class _LocalAvatarHost:
    """Держит само окно персонажа внутри процесса-хоста: 2D тут, 3D отдельно."""

    def __init__(self, parent: QWidget | None = None) -> None:
        self.parent = parent
        self.cfg = AvatarConfig()
        self._window: AvatarWindow | None = None
        self._process: QProcess | None = None
        self._mode = ""
        self._state = "idle"

    @staticmethod
    def _has_webengine() -> bool:
        try:
            return importlib.util.find_spec("PySide6.QtWebEngineWidgets") is not None
        except (ImportError, ValueError):
            return False

    @property
    def active(self) -> bool:
        if self._window is not None:
            return self._window.isVisible()
        return self._process is not None

    def start(self, cfg: AvatarConfig) -> None:
        """Запускает окно выбранного уровня, если включено в настройках."""
        self.cfg = cfg
        self.stop()
        if not cfg.enabled:
            return
        mode = str(cfg.mode or "sprites")
        if mode == "3d":
            if self._start_3d(cfg):
                return
            logger.warning("Аватар 3D недоступен — показываю 2D-скелет.")
            mode = "skeleton"
        self._mode = mode
        window_cfg = cfg.model_copy(update={"mode": mode})
        self._window = AvatarWindow(window_cfg)
        self._window.set_avatar_state(self._state)
        self._window.show()

    def restart(self, cfg: AvatarConfig) -> None:
        self.start(cfg)

    def _start_3d(self, cfg: AvatarConfig) -> bool:
        if getattr(sys, "frozen", False) or not self._has_webengine():
            return False
        model_path = str(cfg.model_path or "").strip()
        if model_path:
            check = Path(model_path)
            if not check.is_absolute():
                check = Path(PROJECT_ROOT) / check
            if not check.is_file():
                model_path = ""
        if not model_path:
            found = find_default_model()
            model_path = str(found) if found else ""
        proc = QProcess(self.parent)
        args = [
            "-m",
            "nemus.gui.avatar",
            "--avatar-3d",
            "--model",
            model_path,
            "--size",
            str(int(cfg.size or 280)),
            "--autonomy",
            "1" if bool(getattr(cfg, "autonomy", True)) else "0",
        ]
        # без pythonw у дочернего процесса появилось бы окно консоли
        proc.setProgram(windowless_python())
        proc.setArguments(args)
        proc.start()
        if not proc.waitForStarted(2000):
            return False
        self._process = proc
        self._mode = "3d"
        self._send_3d(self._state)
        return True

    def _send_3d(self, state: str) -> None:
        proc = self._process
        if proc is None:
            return
        try:
            proc.write((json.dumps({"state": state}) + "\n").encode("utf-8"))
        except Exception:  # noqa: BLE001
            pass

    def set_state(self, state: Any) -> None:
        name = state_name(state)
        self._state = name
        if self._window is not None:
            self._window.set_avatar_state(name)
        if self._process is not None:
            self._send_3d(name)

    def stop(self) -> None:
        if self._process is not None:
            proc = self._process
            self._process = None
            try:
                proc.write((json.dumps({"state": "quit"}) + "\n").encode("utf-8"))
                proc.waitForBytesWritten(300)
                proc.closeWriteChannel()
                if not proc.waitForFinished(800):
                    proc.terminate()
                    proc.waitForFinished(500)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        if self._window is not None:
            try:
                self._window.close()
                self._window.deleteLater()
            except Exception:  # noqa: BLE001
                pass
            self._window = None
        self._mode = ""


class AvatarManager:
    """GUI-сторона аватара: окно живёт отдельным процессом и переживает закрытие GUI.

    Здесь только запуск/остановка процесса окна и запись состояния
    в общий файл (``data/avatar_state.json``) с heartbeat.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        self.parent = parent
        self.cfg = AvatarConfig()
        self._state = "idle"
        self._active = False
        self._timer: QTimer | None = None

    @property
    def active(self) -> bool:
        return bool(self._active and lock_pid() is not None)

    def start(self, cfg: AvatarConfig) -> None:
        """Включает окно персонажа, если включено в настройках."""
        self.cfg = cfg
        self._state = "idle"
        if not cfg.enabled:
            self.stop()
            return
        if not ensure_process():
            logger.warning("Аватар: не удалось запустить окно персонажа.")
            self._active = False
            return
        self._active = True
        write_state(self._state)
        if self._timer is None:
            self._timer = QTimer(self.parent) if self.parent is not None else QTimer()
            self._timer.setInterval(2500)
            self._timer.timeout.connect(self._heartbeat)
        self._timer.start()

    def restart(self, cfg: AvatarConfig) -> None:
        self.start(cfg)

    def _heartbeat(self) -> None:
        if self._active:
            write_state(self._state)

    def set_state(self, state: Any) -> None:
        name = state_name(state)
        self._state = name
        if self._active:
            write_state(name)

    def stop(self, detach: bool = False) -> None:
        """Останавливает окно. ``detach=True`` — оставить его (закрытие GUI)."""
        if self._timer is not None:
            self._timer.stop()
        self._active = False
        if not detach:
            stop_process()


def run_daemon_avatar(config_path: str | None = None) -> int:
    """Процесс окна персонажа: читает состояние из файла, живёт сам по себе."""
    from nemus.config import get_config, load_config

    path = Path(config_path) if config_path else None
    try:
        config = load_config(path) if path is not None else get_config()
    except Exception:  # noqa: BLE001
        logger.warning("Аватар: не удалось прочитать конфиг", exc_info=True)
        return 1
    avatar_cfg = config.avatar
    if not avatar_cfg.enabled:
        return 0
    if not acquire_lock():
        # окно уже открыто в другом процессе
        return 0
    try:
        return _run_avatar_window(avatar_cfg)
    finally:
        release_lock()


def _run_avatar_window(avatar_cfg: AvatarConfig) -> int:
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    host = _LocalAvatarHost(None)
    host.start(avatar_cfg)
    last_state = "idle"
    timer = QTimer()

    def poll() -> None:
        nonlocal last_state
        _raw, _ts = read_raw_state()
        current = read_state()
        if current == "quit":
            timer.stop()
            host.stop()
            app.quit()
            return
        if current != last_state:
            last_state = current
            host.set_state(current)

    timer.timeout.connect(poll)
    timer.setInterval(120)
    timer.start()
    app.aboutToQuit.connect(host.stop)
    code = app.exec()
    host.stop()
    return code


def _main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--avatar-daemon" in args:
        config_path = ""
        if "--config" in args:
            index = args.index("--config")
            if index + 1 < len(args):
                config_path = args[index + 1]
        return run_daemon_avatar(config_path or None)
    if "--avatar-3d" not in args:
        print(
            "Использование: python -m nemus.gui.avatar --avatar-3d [--model PATH] [--size N] [--autonomy 0|1]\n"
            "             python -m nemus.gui.avatar --avatar-daemon [--config PATH]"
        )
        return 2
    model = ""
    size = 280
    autonomy = True
    if "--autonomy" in args:
        index = args.index("--autonomy")
        if index + 1 < len(args):
            autonomy = args[index + 1].strip().lower() not in ("0", "false", "no", "off")
    if "--model" in args:
        index = args.index("--model")
        if index + 1 < len(args):
            model = args[index + 1]
    if "--size" in args:
        index = args.index("--size")
        if index + 1 < len(args):
            try:
                size = int(args[index + 1])
            except ValueError:
                size = 280
    return run_3d_window(model, size, autonomy)


if __name__ == "__main__":
    raise SystemExit(_main())