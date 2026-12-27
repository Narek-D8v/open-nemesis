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
    acquire_3d_lock,
    acquire_lock,
    clear_closed_marker,
    clear_quit,
    ensure_process,
    lock_pid,
    mark_closed,
    quit_requested,
    read_level,
    read_say,
    read_state,
    release_3d_lock,
    release_lock,
    request_quit,
    stop_process,
    take_closed_marker,
    windowless_python,
    write_level,
    write_say,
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


def _win32_scale(hwnd: int) -> float:
    """Масштаб DPI окна: Win32 отдаёт физические пиксели, Qt — логические."""
    if not _win32_ready() or not hwnd:
        return 1.0
    try:
        fn = ctypes.windll.user32.GetDpiForWindow
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = ctypes.c_uint
        dpi = int(fn(ctypes.c_void_p(hwnd)))
        if dpi > 0:
            return dpi / 96.0
    except Exception:  # noqa: BLE001
        pass
    return 1.0


def _phys_rect_to_logical(rect: _Rect, scale: float) -> _Rect:
    if scale == 1.0:
        return rect
    return _Rect(
        int(round(rect.left / scale)),
        int(round(rect.top / scale)),
        int(round(rect.right / scale)),
        int(round(rect.bottom / scale)),
    )


def _win32_rect(hwnd: int) -> _Rect | None:
    if not _win32_ready() or not hwnd:
        return None
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        rect = wintypes.RECT()
        if not user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect)):
            return None
        raw = _Rect(rect.left, rect.top, rect.right, rect.bottom)
        return _phys_rect_to_logical(raw, _win32_scale(hwnd))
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
        rect = _win32_frame_rect(hwnd)
        if rect is None or rect.width < 150 or rect.height < 80:
            return None
        return rect
    except Exception:  # noqa: BLE001
        return None


def _window_under_point(x: int, y: int, own_pid: int) -> tuple[int, _Rect] | None:
    """Окно приложения под точкой экрана (не наше окно и не рабочий стол).

    Перебираем окна сверху вниз и пропускаем свои: WindowFromPoint вернул бы
    само окно аватара, если точка внутри него.
    """
    if not _win32_ready():
        return None
    for win in _enum_windows(own_pid):
        if not win.perch:
            continue
        rect = win.rect
        if rect.left <= x < rect.right and rect.top <= y < rect.bottom:
            return win.hwnd, rect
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


_WS_EX_TRANSPARENT = 0x20


def _win32_frame_rect(hwnd: int) -> _Rect | None:
    """Видимые границы окна (без невидимой рамки Windows 10/11)."""
    if not _win32_ready() or not hwnd:
        return None
    try:
        from ctypes import wintypes

        rect = wintypes.RECT()
        res = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            ctypes.c_void_p(hwnd), 9, ctypes.byref(rect), ctypes.sizeof(rect)
        )  # DWMWA_EXTENDED_FRAME_BOUNDS
        if res == 0 and rect.right > rect.left:
            raw = _Rect(rect.left, rect.top, rect.right, rect.bottom)
            return _phys_rect_to_logical(raw, _win32_scale(hwnd))
    except Exception:  # noqa: BLE001
        pass
    return _win32_rect(hwnd)


def _win32_cloaked(hwnd: int) -> bool:
    """Окно «скрыто» оболочкой (другой рабочий стол, свёрнутое UWP-приложение)."""
    try:
        value = ctypes.c_int(0)
        res = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            ctypes.c_void_p(hwnd), 14, ctypes.byref(value), ctypes.sizeof(value)
        )  # DWMWA_CLOAKED
        return res == 0 and value.value != 0
    except Exception:  # noqa: BLE001
        return False


class _WinInfo:
    def __init__(self, hwnd: int, rect: _Rect, perch: bool) -> None:
        self.hwnd = hwnd
        self.rect = rect
        self.perch = perch


def _enum_windows(own_pid: int) -> list[_WinInfo]:
    """Видимые окна сверху вниз по Z-порядку; ``perch`` — на кромке можно сидеть."""
    if not _win32_ready():
        return []
    result: list[_WinInfo] = []
    try:
        user32 = ctypes.windll.user32
        proto = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _cb(hwnd: Any, _lparam: Any) -> bool:
            try:
                h = int(hwnd or 0)
                if not h:
                    return True
                if not user32.IsWindowVisible(ctypes.c_void_p(h)):
                    return True
                if user32.IsIconic(ctypes.c_void_p(h)) or _win32_cloaked(h):
                    return True
                if _win32_pid(h) == own_pid:
                    return True
                ex = user32.GetWindowLongW(ctypes.c_void_p(h), _GWL_EXSTYLE)
                if ex & _WS_EX_TRANSPARENT:
                    return True
                rect = _win32_frame_rect(h)
                if rect is None or rect.width < 40 or rect.height < 20:
                    return True
                perch = (
                    not (ex & _WS_EX_TOOLWINDOW)
                    and _win32_class(h) not in _SKIP_CLASSES
                    and rect.width >= 150
                    and rect.height >= 80
                )
                result.append(_WinInfo(h, rect, perch))
            except Exception:  # noqa: BLE001
                pass
            return True

        user32.EnumWindows(proto(_cb), 0)
    except Exception:  # noqa: BLE001
        return []
    return result


def _host_frame(hwnd: int) -> _Rect | None:
    """Границы окна-«лавочки», если оно ещё живо, видимо и не свёрнуто."""
    if not _win32_ready() or not hwnd:
        return None
    try:
        user32 = ctypes.windll.user32
        h = ctypes.c_void_p(hwnd)
        if not user32.IsWindow(h) or not user32.IsWindowVisible(h) or user32.IsIconic(h):
            return None
        if _win32_cloaked(hwnd):
            return None
    except Exception:  # noqa: BLE001
        return None
    return _win32_frame_rect(hwnd)


def _subtract_span(spans: list[tuple[int, int]], lo: int, hi: int) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for a, b in spans:
        if hi <= a or lo >= b:
            out.append((a, b))
            continue
        if lo > a:
            out.append((a, lo))
        if hi < b:
            out.append((hi, b))
    return out


def _perch_surfaces(
    wins: list[_WinInfo], top_min: int, top_max: int, min_width: int
) -> list[dict[str, Any]]:
    """Верхние кромки окон, не закрытые другими окнами: сюда можно сесть."""
    found: list[dict[str, Any]] = []
    for idx, win in enumerate(wins):
        if not win.perch:
            continue
        y = win.rect.top
        if y < top_min or y > top_max:
            continue
        spans = [(win.rect.left, win.rect.right)]
        for above in wins[:idx]:
            if above.rect.top <= y + 1 and above.rect.bottom > y + 2:
                spans = _subtract_span(spans, above.rect.left, above.rect.right)
        for a, b in spans:
            if b - a >= min_width:
                found.append(
                    {"hwnd": win.hwnd, "y": y, "left": a, "right": b}
                )
    return found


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
        self.boost = 1.0  # во сколько раз быстрее обычного (идёт за курсором)
        self.cruise = 1.0  # своя скорость на каждый переход: то быстрее, то медленнее
        self._started = False

    @property
    def moving(self) -> bool:
        return abs(self.vel) > 1.0 or self.target is not None

    def norm(self, height: float) -> float:
        full = self.SPEED_H * max(1.0, height) * max(0.5, self.cruise)
        return max(-1.0, min(1.0, self.vel / full))

    def stop(self, now: float, pause: tuple[float, float] = (2.5, 7.0)) -> None:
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
            self.next_at = now + self.rng.uniform(2.0, 6.0)
        if not self.moving:
            self.x = x
        speed = self.SPEED_H * max(1.0, height) * self.boost * self.cruise
        max_x = right - width
        if not allowed:
            self.target = None
        elif self.target is None and calm and now >= self.next_at:
            span = self.rng.uniform(1.2, 4.0) * height
            sign = self.rng.choice((-1.0, 1.0))
            goal = self.x + sign * span
            if goal < left or goal > max_x:
                sign = -sign
                goal = self.x + sign * span
            goal = max(left, min(goal, max_x))
            if abs(goal - self.x) < 0.4 * height:
                self.next_at = now + 2.0
            else:
                self.cruise = self.rng.uniform(0.82, 1.12)
                self.target = goal
        if self.target is not None and not calm and abs(self.target - self.x) > 0.5 * height:
            # подошли к ней — останавливается поздороваться
            self.target = None
            self.next_at = now + self.rng.uniform(2.0, 4.0)
        desired = 0.0
        if self.target is not None:
            diff = self.target - self.x
            if abs(diff) < 3.0 and abs(self.vel) < 25.0:
                self.target = None
                self.vel = 0.0
                self.next_at = now + self.rng.uniform(2.5, 7.0)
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
        #: текст и громкость озвучки для губ в 2D-режиме
        self._say_text = ""
        self._say_at = 0.0
        self._say_cps = 14.0
        self._speech_level = 0.0
        self._speech_level_at = 0.0
        self._mouth_open: float | None = None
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
        screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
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
        self._update_mouth(now)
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

    def say(self, text: str) -> None:
        """Текст, который сейчас озвучат: губы в 2D двигаются по буквам."""
        self._say_text = str(text or "")
        self._say_at = time.monotonic()

    def set_level(self, level: float) -> None:
        """Реальная громкость озвучки 0..1 (если её отдаёт TTS)."""
        self._speech_level = max(0.0, min(1.0, float(level)))
        self._speech_level_at = time.monotonic()

    def _update_mouth(self, now: float) -> None:
        self._mouth_open = None
        if self.avatar_state != "speaking":
            return
        if now - self._speech_level_at < 0.35:
            self._mouth_open = self._speech_level
            return
        text = self._say_text
        if not text:
            return
        idx = int((now - self._say_at) * self._say_cps)
        if idx < 0 or idx >= len(text):
            self._mouth_open = 0.0
            return
        ch = text[idx].lower()
        if ch.isspace() or ch in ".,!?;:-…":
            self._mouth_open = 0.05 if ch.isspace() else 0.0
        elif ch in "аяоёуюэеиыaeyiouэ":
            self._mouth_open = 0.75
        else:
            self._mouth_open = 0.2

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
        menu.addAction("Скрыть персонажа", self.hide)
        menu.addAction("Закрыть аватар", self._close_avatar)
        menu.exec(pos)

    def _close_avatar(self) -> None:
        """Закрывает окно и останавливает процесс аватара."""
        try:
            mark_closed()
            request_quit()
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
        rect = _win32_frame_rect(hwnd)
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
        mouth_open: float | None = None,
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
            level = (
                abs(math.sin(mouth * 9.0))
                if mouth_open is None
                else max(0.0, min(1.0, mouth_open))
            )
            open_h = (3.0 + 9.0 * level) * s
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
            mouth_open=self._mouth_open,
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
            mouth_open=self._mouth_open,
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
#bubble{position:fixed;left:50%;bottom:0;transform:translateX(-50%) translateY(6px);max-width:230px;width:max-content;
box-sizing:border-box;padding:8px 12px;border-radius:14px;background:rgba(255,255,255,.96);color:#1d2433;
font:13px/1.35 'Segoe UI',system-ui,sans-serif;text-align:center;box-shadow:0 2px 10px rgba(0,0,0,.28);
opacity:0;pointer-events:none;transition:opacity .25s,transform .25s}
#bubble.on{opacity:1;transform:translateX(-50%) translateY(0)}
#bubble::after{content:'';position:absolute;left:50%;bottom:-6px;width:12px;height:12px;background:inherit;
transform:translateX(-50%) rotate(45deg);border-radius:2px}
</style>
<script type="importmap">
{"imports":{
  "three":"/vendor/three.module.js",
  "three/addons/":"/vendor/addons/",
  "@pixiv/three-vrm":"/vendor/three-vrm.module.min.js"
}}
</script></head><body><div id="err"></div><div id="bubble"></div>
<script type="module">
import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { VRMLoaderPlugin } from '@pixiv/three-vrm';

// ============================ НАСТРОЙКИ ПОВЕДЕНИЯ ============================
// Всё, что можно подкрутить под свою модель, собрано здесь.
const CFG = {
  walkFreq: 1.25,      // циклов шага в секунду на полной скорости
  walkSwing: 0.50,      // размах рук при ходьбе, рад
  strideK: 0.30,        // полушаг в долях длины ноги
  sleepAfterIdle: 420,  // секунд без ввода пользователя -> задремать
  enableSit: true,      // садиться (на пол и на кромку окна) и спать сидя
  enableFingers: true,  // расслабленные пальцы (работают и у VRM 0.x)
  modelHeight: 1.62,    // рост модели в сцене; сверху запас под поднятые руки
  floorMargin: 0.05,    // зазор между подошвами и нижним краем окна
  fidgetMin: 3,         // пауза между «житейскими» действиями, сек
  fidgetMax: 8,
  chatter: true,        // короткие реплики в «облачке» над головой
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
  have: false, cx: 0, cy: 0, tx: 0, ty: 0, sx: 0, sy: 0, w: 1, h: 1, inside: false,
  idle: 0, motion: 0, held: false, hvx: 0,
  hasFg: false, fgx: 0, fgy: 0, fgn: -1,
};
let cursorSpeed = 0, cursorMovedAt = -10, lastEnvMs = 0, insideSince = -1;
let extLevel = 0, extAt = -10;

window.setAvatarState = (s) => {
  const prev = state;
  const was = speaking;
  const next = s || 'idle';
  if (next !== prev) {
    state = next;
    S.prevState = prev;
    S.stateChangedAt = clock.elapsedTime;
    if (next === 'listening') {
      S.perkAt = clock.elapsedTime;
      S.perkSide = Math.random() < 0.5 ? 1 : -1;
      S.nodT = Math.max(S.nodT, 0.45);
      S.listenTiltNext = clock.elapsedTime + rand(2.5, 5.5);
    } else if (next === 'speaking') {
      S.nodT = Math.max(S.nodT, 0.35);
      sg.next = clock.elapsedTime + 0.15;
    } else if (next === 'thinking') {
      S.nodT = Math.max(S.nodT, 0.15);
    } else if (next === 'idle' && (prev === 'speaking' || prev === 'listening' || prev === 'thinking')) {
      S.afterglowAt = clock.elapsedTime;
      S.forcedAwakeUntil = Math.max(S.forcedAwakeUntil, clock.elapsedTime + 30);
    }
  }
  speaking = state === 'speaking';
  if (speaking && !was && sp.pending) startSpeechTimeline(clock.elapsedTime);
  if (!speaking) sp.segs = null;
  playStateClip();
};
// где персонаж: на полу или на кромке чужого окна (приходит из Qt)
// low: над кромкой мало места до верха экрана — стоять нельзя, только сидеть
window.setPerch = (kind, low) => {
  const t = clock.elapsedTime;
  const k = kind === 'edge' ? 'edge' : 'floor';
  S.perchLow = k === 'edge' && !!low;
  if (k === S.perch) {
    if (k === 'edge' && CFG.enableSit && !S.follow && S.sitUntil <= t) S.sitUntil = t + 3600;
    return;
  }
  S.perch = k;
  if (k === 'edge') {
    // на кромке окна сидит спокойно, пока её не попросят встать (подъём на другое окно)
    if (CFG.enableSit && !S.follow) S.sitUntil = t + 3600;
    brain.next = Math.min(brain.next, t + 1.2);
    if (Math.random() < 0.5) sayPhrase('perched', 3);
  } else {
    S.sitUntil = 0;
  }
};
window.sitDown = () => { S.sitUntil = clock.elapsedTime + 3600; };
window.setFollow = (on) => {
  S.follow = !!on;
  if (S.follow) { S.sitUntil = 0; S.forcedAwakeUntil = Math.max(S.forcedAwakeUntil, clock.elapsedTime + 60); }
};
window.standUp = () => { S.sitUntil = 0; S.forcedAwakeUntil = Math.max(S.forcedAwakeUntil, clock.elapsedTime + 30); };
window.shrug = () => { startAct('shrug', clock.elapsedTime, true); };
window.setLook = (x, y) => { targetLookX = Number(x) || 0; targetLookY = Number(y) || 0; };
window.setSpeechLevel = (v) => { extLevel = clamp(Number(v) || 0, 0, 1); extAt = clock.elapsedTime; };
window.setEnv = (e) => {
  if (!e) return null;
  const nowMs = performance.now();
  const dtS = Math.max(0.02, (nowMs - lastEnvMs) / 1000);
  const t = clock.elapsedTime;
  if (env.have) {
    const sp = Math.hypot(Number(e.cx) - env.tx, Number(e.cy) - env.ty) / dtS;
    cursorSpeed = damp(cursorSpeed, sp, 8, Math.min(dtS, 0.2));
    if (sp > 25) cursorMovedAt = t;
  }
  lastEnvMs = nowMs;
  if (Number(e.ppw) > 0 && Math.abs(Number(e.ppw) - PPW) > 0.5) { PPW = Number(e.ppw); applyView(); }
  const wasHave = env.have;
  env.have = true;
  env.cx = Number(e.cx) || 0;
  env.cy = Number(e.cy) || 0;
  env.tx = env.cx;
  env.ty = env.cy;
  if (!wasHave) { env.sx = env.tx; env.sy = env.ty; }
  env.w = Math.max(1, Number(e.w) || 1);
  env.h = Math.max(1, Number(e.h) || 1);
  const inside = !!e.inside;
  if (inside && !env.inside) {
    insideSince = t;
    S.cursorEnterAt = t;
    // поднесли курсор — просыпается
    S.forcedAwakeUntil = Math.max(S.forcedAwakeUntil, t + 120);
  }
  if (!inside) insideSince = -1;
  env.inside = inside;
  env.idle = Math.max(0, Number(e.idle) || 0);
  env.motion = clamp(Number(e.motion) || 0, -1, 1);
  env.held = !!e.held;
  env.hvx = Number(e.hvx) || 0;
  // окно, в котором пользователь сейчас работает: на него она смотрит и «подглядывает»
  if (e.fg && typeof e.fg === 'object') {
    env.hasFg = true; env.fgx = Number(e.fg.x) || 0; env.fgy = Number(e.fg.y) || 0;
    const n = Number(e.fg.n) || 0;
    if (env.fgn >= 0 && n !== env.fgn) onForegroundChange(t);
    env.fgn = n;
  } else { env.hasFg = false; }
  return JSON.stringify({ bounds: contentBounds(), walkOk: canWalk(), sitK: +S.sitK.toFixed(3), seatPx: Math.round(seatPx()), ledge: S.sitMode === 'ledge' });
};

// падение окна: в воздухе — руки вверх и ноги поджаты, при касании — присед
let falling = false;
let climbing = false;   // залезает на кромку окна: карабкается по краю
let leaping = false;    // запрыгивает на низкое окно
let fallPose = 0;
let climbPose = 0;
let climbK = 0;      // прогресс подъёма 0..1 (0 — тянется вверх, 1 — уже перелезает кромку)
let landStart = -10;
let landPower = 0;
window.setFall = (on, power) => {
  if (on) {
    falling = true;
  } else {
    falling = false;
    landStart = clock.elapsedTime;
    landPower = Math.max(0, Math.min(1, Number(power) || 0));
    if (landPower > 0.45 && Math.random() < 0.45) sayPhrase('landed', 2);
  }
};
// залезает на окно (не прыгает): поза «карабкается»
window.setClimb = (on) => {
  if (on) { climbing = true; climbK = 0; landPower = 0; return; }
  climbing = false;
  climbK = 0;
  landStart = clock.elapsedTime;
  landPower = 0.25;
};
// прогресс подъёма: Qt присылает его каждый тик
window.setClimbK = (k) => { climbK = clamp(Number(k) || 0, 0, 1); };
// запрыгивает на низкое окно (короткий прыжок, а не подъём по стенке)
window.setLeap = (on) => {
  if (on) { leaping = true; landPower = 0; return; }
  leaping = false;
  landStart = clock.elapsedTime;
  landPower = 0.35;
};
window.wave = () => { S.pokedAt = clock.elapsedTime; wakeNow(clock.elapsedTime); startAct('wave', clock.elapsedTime, true); };

window.avatarDebug = () => ({ S, RIG, CH, act, env, vrmBones, startAct });

window.avatarInfo = () => ({
  model: vrm ? 'vrm' : (head ? 'fallback' : 'none'), bones: !!vrmBones,
  clips: clipList.length, state, happy,
  act: act.name, sleeping: S.sleeping, perch: S.perch, sitMode: S.sitMode, rig: RIG.ready, fingers: vrmFingers ? vrmFingers.L.length + vrmFingers.R.length : 0, sit: +S.sitK.toFixed(2), walk: +S.walkAmt.toFixed(2), climb: +climbPose.toFixed(2), yaw: +S.yaw.toFixed(2),
  gaze: gz.mode, feet: (head ? (() => {
    const b = posedBox();
    const Vh = VH;
    return {
      margin: b.isEmpty() ? null : +(b.min.y - BOTTOM).toFixed(4),
      modelY: +head.position.y.toFixed(4),
    };
  })() : null),
});

// ============================ СЦЕНА ============================
// вид: пикселей на единицу сцены задаёт окно (Qt), низ кадра неподвижен -> окно может
// менять высоту и ширину под фигуру, а размер персонажа на экране не меняется
const VH0 = 2 * Math.tan((32 / 2) * Math.PI / 180) * 3.8;
const BOTTOM = 0.02 - VH0 / 2;
let VH = VH0;
let PPW = 0;
const scene = new THREE.Scene();
const camera = new THREE.PerspectiveCamera(32, window.innerWidth / window.innerHeight, 0.1, 100);
camera.position.set(0, 0.02, 3.8);
let renderer;
try {
  // сглаживание краёв: без MSAA фигура выглядит пиксельной
  renderer = new THREE.WebGLRenderer({ alpha: true, antialias: true });
} catch (e) {
  showError('3D: WebGL недоступен. Выберите 2D-спрайты или 2D-скелет в настройках.');
  throw e;
}
// без программного композитинга каждый лишний пиксель рисовать дорого:
// 1.25 достаточно для гладкости и заметно легче для CPU
renderer.setPixelRatio(Math.min(devicePixelRatio, 1.5));
renderer.setSize(window.innerWidth, window.innerHeight);
function applyView() {
  const h = Math.max(1, window.innerHeight), w = Math.max(1, window.innerWidth);
  if (!PPW) PPW = h / VH0;
  VH = h / PPW;
  camera.fov = 2 * Math.atan(VH / 2 / camera.position.z) * 180 / Math.PI;
  camera.position.y = BOTTOM + VH / 2;
  camera.aspect = w / h;
  camera.updateProjectionMatrix();
  renderer.setSize(w, h);
}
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
  if (S.sleeping) { wakeNow(t); sayPhrase('wakeup', 3.5); return; }
  if (pokes.length >= 4) {
    // тыкают слишком часто — обижается
    S.annoyedUntil = t + 5;
    act.name = null;
    return;
  }
  if (t < S.annoyedUntil) return;
  reactUntil = performance.now() + 2000;
  if (Math.random() < 0.35) sayPhrase('poke', 2.5);
  startAct(pokes.length >= 2 && Math.random() < 0.5 ? 'shrug' : 'wave', t, true);
}

function wakeNow(t) {
  if (S.sleeping || S.sitK > 0.5) {
    // на кромке окна не вскакивает от тычка, на полу — встаёт
    S.sitUntil = S.perch === 'edge' ? Math.max(S.sitUntil, t + 20) : 0;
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
  const Vh = VH;
  const visibleBottom = BOTTOM;
  fallbackLift = (visibleBottom + 0.04) - box.min.y;
  root.position.y = fallbackLift;
}

// ============================ РИГ: оси персонажа и решатели ============================
// Нормализованный скелет three-vrm у VRM 0.x и 1.0 повёрнут по-разному (0.x смотрит в -Z).
// Поэтому ни один угол здесь не зависит от версии: позы задаются в осях ПЕРСОНАЖА
// (CH.L — его левая сторона, CH.U — вверх, CH.F — вперёд), а сами оси определяются
// по скелету при загрузке (левое плечо минус правое).
const CH = { L: new THREE.Vector3(1, 0, 0), U: new THREE.Vector3(0, 1, 0), F: new THREE.Vector3(0, 0, 1) };
let rigRoot = null;
const RIG = { ready: false, k: 1 };
const _qa = new THREE.Quaternion(), _qb = new THREE.Quaternion(), _qc = new THREE.Quaternion(), _qd = new THREE.Quaternion();
const _ra = new THREE.Vector3(), _rb = new THREE.Vector3(), _rc = new THREE.Vector3(), _rd = new THREE.Vector3();

// как Euler XYZ, но вокруг осей персонажа: сперва X (его левая сторона), потом Y (вверх), потом Z (вперёд)
function qChar(out, x, y, z) {
  out.setFromAxisAngle(CH.L, x);
  _qa.setFromAxisAngle(CH.U, y); out.multiply(_qa);
  _qa.setFromAxisAngle(CH.F, z); out.multiply(_qa);
  return out;
}
// точка в системе скелета: l — влево от персонажа, u — вверх, f — вперёд
function P(out, l, u, f) {
  return out.set(0, 0, 0).addScaledVector(CH.L, l).addScaledVector(CH.U, u).addScaledVector(CH.F, f);
}
// поворот кости относительно системы скелета (произведение локальных поворотов от корня)
function rigRotOf(node, out) {
  out.identity();
  for (let n = node; n && n !== rigRoot; n = n.parent) out.premultiply(n.quaternion);
  return out;
}
// положение кости в системе скелета
function rigPosOf(node, out) {
  out.copy(node.position);
  for (let n = node.parent; n && n !== rigRoot; n = n.parent) out.applyQuaternion(n.quaternion).add(n.position);
  return out;
}
// выставить кости поворот R в системе скелета (родитель уже должен стоять в нужной позе)
function setRigRot(node, R) {
  rigRotOf(node.parent, _qd);
  node.quaternion.copy(_qd.invert()).multiply(R);
}
// двухзвенный IK: корень H, длины L1/L2, цель T, колено/локоть смотрит в сторону pole
function ik2(H, L1, L2, T, pole, midOut, endOut) {
  _ra.subVectors(T, H);
  let d = _ra.length();
  if (d < 1e-6) _ra.copy(CH.U).negate(); else _ra.multiplyScalar(1 / d);
  d = clamp(d, Math.abs(L1 - L2) + 1e-3, (L1 + L2) * 0.9995);
  const a = (L1 * L1 - L2 * L2 + d * d) / (2 * d);
  const h = Math.sqrt(Math.max(0, L1 * L1 - a * a));
  _rb.copy(pole).addScaledVector(_ra, -pole.dot(_ra));
  if (_rb.lengthSq() < 1e-6) {
    _rb.copy(CH.F).addScaledVector(_ra, -CH.F.dot(_ra));
    if (_rb.lengthSq() < 1e-6) _rb.copy(CH.L).addScaledVector(_ra, -CH.L.dot(_ra));
  }
  _rb.normalize();
  midOut.copy(H).addScaledVector(_ra, a).addScaledVector(_rb, h);
  endOut.copy(H).addScaledVector(_ra, d);
}

// рука по параметрам [отведение, скрутка, локоть, «фронтальный» сгиб, подъём вперёд]:
// те же числа, что и раньше, но вокруг осей персонажа и с поправкой на скелет, не лежащий в T-позе
function armFK(i, a, sw, extraBend, outU, outL) {
  const s = i === 0 ? 1 : -1;
  const e = clamp(a[2], 0, 1.45) + extraBend;
  qChar(outU, -(a[4] + sw), -s * a[1], -s * (Math.PI / 2 - a[0]));
  qChar(outL, 0, -s * e, s * a[3]);
  if (RIG.tAU) {
    outU.multiply(RIG.tAU[i]);
    outL.premultiply(_qb.copy(RIG.tAU[i]).invert()).multiply(RIG.tAL[i]);
  }
}

function buildRig(b, node) {
  const V = () => new THREE.Vector3();
  const pos = (n) => rigPosOf(n, V());
  // базис персонажа
  const lv = pos(b.lUpper).sub(pos(b.rUpper));
  lv.y = 0;
  if (lv.lengthSq() < 1e-8) lv.set(1, 0, 0);
  CH.L.copy(lv.normalize());
  CH.U.set(0, 1, 0);
  CH.F.crossVectors(CH.L, CH.U).normalize();
  RIG.ready = false;
  const need = ['hips', 'lLower', 'rLower', 'lHand', 'rHand', 'lUpperLeg', 'rUpperLeg', 'lLowerLeg', 'rLowerLeg', 'lFoot', 'rFoot'];
  if (need.some((k) => !b[k])) return;
  const arm = [[b.lUpper, b.lLower, b.lHand], [b.rUpper, b.rLower, b.rHand]];
  const leg = [[b.lUpperLeg, b.lLowerLeg, b.lFoot], [b.rUpperLeg, b.rLowerLeg, b.rFoot]];
  RIG.upperDir = []; RIG.lowerDir = []; RIG.armU = []; RIG.armL = [];
  RIG.thighDir = []; RIG.shinDir = []; RIG.L1 = []; RIG.L2 = [];
  RIG.ankleRest = []; RIG.tAU = []; RIG.tAL = [];
  for (let i = 0; i < 2; i++) {
    const s = i === 0 ? 1 : -1;
    const [u, l, h] = arm[i];
    const pu = pos(u), pl = pos(l), ph = pos(h);
    RIG.armU[i] = pu.distanceTo(pl);
    RIG.armL[i] = pl.distanceTo(ph);
    RIG.upperDir[i] = pl.clone().sub(pu).normalize();
    RIG.lowerDir[i] = ph.clone().sub(pl).normalize();
    const out = CH.L.clone().multiplyScalar(s);
    RIG.tAU[i] = new THREE.Quaternion().setFromUnitVectors(RIG.upperDir[i], out);
    RIG.tAL[i] = new THREE.Quaternion().setFromUnitVectors(RIG.lowerDir[i], out);
    const [ul, ll, ft] = leg[i];
    const a = pos(ul), k = pos(ll), f = pos(ft);
    RIG.L1[i] = a.distanceTo(k);
    RIG.L2[i] = k.distanceTo(f);
    RIG.thighDir[i] = k.clone().sub(a).normalize();
    RIG.shinDir[i] = f.clone().sub(k).normalize();
    RIG.ankleRest[i] = f;
  }
  const legLen = (RIG.L1[0] + RIG.L2[0] + RIG.L1[1] + RIG.L2[1]) / 2;
  const K = clamp(legLen / 0.82, 0.55, 1.8);
  RIG.k = K;
  RIG.legLen = legLen;
  RIG.shoulderHalf = pos(b.lUpper).distanceTo(pos(b.rUpper)) / 2;
  RIG.armLen = (RIG.armU[0] + RIG.armL[0] + RIG.armU[1] + RIG.armL[1]) / 2 + 0.10 * K;
  RIG.ankleH = clamp(RIG.ankleRest[0].y, 0.03, 0.16);
  RIG.legRootY = (pos(b.lUpperLeg).y + pos(b.rUpperLeg).y) / 2;
  RIG.butt = 0.10 * K;                        // от сустава бедра до низа ягодиц
  // высота сустава бедра в разных посадках
  RIG.rootY = {
    ledge: RIG.ankleH + 0.97 * RIG.L2[0] + 0.03 * K,   // ноги свисают, ягодицы на кромке окна
    cross: RIG.butt + 0.005,
    knees: RIG.butt + 0.005,
  };
  RIG.seatLedgeY = RIG.rootY.ledge - RIG.butt;      // высота «сиденья» над подошвами
  RIG.ready = true;
}

function applyArmsRest() {
  const b = vrmBones;
  if (!b) return;
  const qU = new THREE.Quaternion(), qL = new THREE.Quaternion();
  for (let i = 0; i < 2; i++) {
    armFK(i, ARM_DOWN, 0, 0, qU, qL);
    const u = i === 0 ? b.lUpper : b.rUpper, l = i === 0 ? b.lLower : b.rLower;
    if (u) u.quaternion.copy(qU);
    if (l) l.quaternion.copy(qL);
  }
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
  const node = (name) => { try { return h.getNormalizedBoneNode(name); } catch (e) { return null; } };
  const bones = {
    lUpper: node('leftUpperArm'),
    rUpper: node('rightUpperArm'),
    lLower: node('leftLowerArm'),
    rLower: node('rightLowerArm'),
    lHand: node('leftHand'),
    rHand: node('rightHand'),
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
  rigRoot = h.normalizedHumanBonesRoot || (bones.hips && bones.hips.parent) || null;
  // корень скелета обязан быть предком таза
  { let n = bones.hips; while (n && n !== rigRoot) n = n.parent; if (!n) rigRoot = bones.hips ? bones.hips.parent : null; }
  if (bones.hips) bones.hips.userData.basePos = bones.hips.position.clone();
  vrmBones = bones;
  buildRig(bones, node);
  applyArmsRest();
  // пальцы: [проксимальная, средняя, дистальная] фаланги; ось сгиба берём из геометрии скелета
  // (палец -> «вниз к ладони»), поэтому знаки верны и у VRM 0.x, и у 1.0
  vrmFingers = { L: [], R: [] };
  if (CFG.enableFingers && RIG.ready) {
    const fingers = [['Index', 0.16, 0.26, 0.14], ['Middle', 0.22, 0.32, 0.18],
      ['Ring', 0.28, 0.36, 0.20], ['Little', 0.34, 0.40, 0.22]];
    const down = CH.U.clone().negate();
    for (const side of ['left', 'right']) {
      const handBone = side === 'left' ? bones.lHand : bones.rHand;
      for (const f of fingers) {
        const segs = [node(side + f[0] + 'Proximal'), node(side + f[0] + 'Intermediate'),
          node(side + f[0] + 'Distal')];
        if (!segs[0]) continue;
        const p0 = rigPosOf(segs[0], new THREE.Vector3());
        const d = segs[1]
          ? rigPosOf(segs[1], new THREE.Vector3()).sub(p0)
          : p0.clone().sub(rigPosOf(handBone, new THREE.Vector3()));
        if (d.lengthSq() < 1e-10) continue;
        d.normalize();
        const axis = new THREE.Vector3().crossVectors(d, down);
        if (axis.lengthSq() < 1e-6) axis.crossVectors(d, CH.F);
        axis.normalize();
        vrmFingers[side === 'left' ? 'L' : 'R'].push({ segs, base: [f[1], f[2], f[3]], axis });
      }
    }
  }
  // взгляд направляем сами (см. updateGaze), а не на камеру
  if (model.lookAt) model.lookAt.target = gazeObj;
}

// куда персонаж смотрит «вперёд» в мире: если от камеры — разворачиваем модель
function orientModel(sceneObj) {
  if (!rigRoot) return;
  sceneObj.updateWorldMatrix(true, true);
  const fw = CH.F.clone().transformDirection(rigRoot.matrixWorld);
  if (fw.z < 0) {
    sceneObj.rotation.y += Math.PI;
    sceneObj.updateWorldMatrix(true, true);
  }
}

function fitModel(obj) {
  const box = new THREE.Box3().setFromObject(obj);
  const size = box.getSize(new THREE.Vector3());
  const center = box.getCenter(new THREE.Vector3());
  const maxDim = Math.max(size.x, size.y, size.z) || 1;
  // VRM масштабируем по росту (с запасом сверху под поднятые руки), прочие модели — по габариту
  const s = vrm ? CFG.modelHeight / (size.y || 1) : 1.8 / maxDim;
  obj.position.sub(center.multiplyScalar(1));
  obj.scale.setScalar(s);
  obj.updateWorldMatrix(true, true);
  const Vh = VH;
  const visibleBottom = BOTTOM;
  const b2 = new THREE.Box3().setFromObject(obj);
  // стопы стоят на полу у нижнего края окна, с небольшим зазором
  obj.position.y += (visibleBottom + CFG.floorMargin) - b2.min.y;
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

// насколько узким сделать окно, чтобы оно облегало фигуру вместе с руками и коленями
window.avatarFit = () => {
  // у VRM обычные кости догоняют позу только после update
  if (vrm) {
    try { vrm.update(0); } catch (e) { /* ok */ }
  }
  const Vh = VH;
  if (vrmBones && RIG.ready && head) {
    // плечи + рука в сторону/вверх, колени в стороны при посадке, махание и т.п.
    const half = Math.max(RIG.shoulderHalf + RIG.armLen * 0.88, RIG.legLen * 0.58) * head.scale.x;
    const aspect = Math.max(0.5, Math.min(1.0, (half * 2 * 1.06) / Vh));
    return { aspect: +aspect.toFixed(4) };
  }
  const b = posedBox();
  if (b.isEmpty() || !isFinite(b.min.x) || !isFinite(b.max.x)) return null;
  const width = Math.max(0.2, b.max.x - b.min.x);
  // запас на поднятые руки, шаг и покачивание
  const aspect = Math.max(0.26, Math.min(1.25, (width * 1.95) / Vh));
  return { aspect: +aspect.toFixed(4) };
};

// габариты фигуры в пикселях относительно холста (l/r — от центра, t — от нижнего края):
// окно подстраивается под модель в любой позе, а не под одну фиксированную рамку
function contentBounds() {
  if (!head || !vrmBones || !RIG.ready) return null;
  const b = vrmBones, sc = head.scale.x, K = RIG.k;
  const ppw = PPW || window.innerHeight / VH0;
  let minX = 1e9, maxX = -1e9, maxY = -1e9;
  const add = (n, side, up) => {      // side — запас по бокам, up — запас вверх (м, до масштаба)
    if (!n) return;
    n.getWorldPosition(_v);
    minX = Math.min(minX, _v.x - side * K * sc);
    maxX = Math.max(maxX, _v.x + side * K * sc);
    maxY = Math.max(maxY, _v.y + up * K * sc);
  };
  root.updateWorldMatrix(true, true);
  add(b.head, 0.16, 0.27);
  add(b.lHand, 0.13, 0.13); add(b.rHand, 0.13, 0.13);
  add(b.lLower, 0.09, 0.09); add(b.rLower, 0.09, 0.09);
  add(b.lUpper, 0.11, 0.11); add(b.rUpper, 0.11, 0.11);
  add(b.lFoot, 0.14, 0.05); add(b.rFoot, 0.14, 0.05);
  add(b.lLowerLeg, 0.11, 0.05); add(b.rLowerLeg, 0.11, 0.05);
  add(b.hips, 0.20, 0.05);
  if (!isFinite(minX) || !isFinite(maxY)) return null;
  // запас под поднятые руки/болтающиеся ноги, чтобы при перетаскивании и лазании ничего не обрезалось
  if (S.held || S.heldW > 0.02 || falling || climbing || fallPose > 0.05) {
    minX -= 0.14 * K * sc; maxX += 0.14 * K * sc; maxY += 0.22 * K * sc;
  }
  const cx = camera.position.x;
  if (bub.visible && bubbleEl) {
    // облачко над головой: окно подрастает, чтобы оно целиком влезло
    b.head.getWorldPosition(_v);
    const headTop = (_v.y + 0.27 * K * sc - BOTTOM) * ppw;
    bubbleEl.style.bottom = Math.round(headTop + 6) + 'px';
    const bw = bubbleEl.offsetWidth || 200, bh = bubbleEl.offsetHeight || 40;
    maxY = Math.max(maxY, BOTTOM + (headTop + 8 + bh) / ppw);
    minX = Math.min(minX, cx - (bw / 2 + 6) / ppw);
    maxX = Math.max(maxX, cx + (bw / 2 + 6) / ppw);
  }
  return { l: Math.round((minX - cx) * ppw), r: Math.round((maxX - cx) * ppw), t: Math.round((maxY - BOTTOM) * ppw) };
}

// толщина бедра по сетке модели -> на каком расстоянии от сустава бедра сиденье
function calibrateSeat(sceneObj) {
  if (!RIG.ready || !vrm) return;
  try {
    const ul = vrm.humanoid.getRawBoneNode('leftUpperLeg');
    if (!ul) return;
    const midY = RIG.legRootY - RIG.L1[0] * 0.5;
    let lo = 1e9, hi = -1e9;
    sceneObj.traverse((o) => {
      if (!o.isSkinnedMesh || !o.skeleton || !o.geometry) return;
      if (Math.abs(o.scale.x - 1) > 1e-3 || o.position.lengthSq() > 1e-6) return;
      const bi = o.skeleton.bones.indexOf(ul);
      const pos = o.geometry.attributes.position, si = o.geometry.attributes.skinIndex, sw = o.geometry.attributes.skinWeight;
      if (bi < 0 || !pos || !si || !sw) return;
      for (let i = 0; i < pos.count; i++) {
        let w = 0;
        for (let k = 0; k < 4; k++) if (si.getComponent(i, k) === bi) w += sw.getComponent(i, k);
        if (w < 0.6 || Math.abs(pos.getY(i) - midY) > 0.03 * RIG.k) continue;
        const f = pos.getX(i) * CH.F.x + pos.getY(i) * CH.F.y + pos.getZ(i) * CH.F.z;
        if (f < lo) lo = f;
        if (f > hi) hi = f;
      }
    });
    if (hi > lo) {
      RIG.butt = clamp((hi - lo) / 2 + 0.005, 0.05 * RIG.k, 0.15 * RIG.k);
      RIG.rootY.cross = RIG.butt + 0.005;
      RIG.rootY.knees = RIG.butt + 0.005;
      RIG.seatLedgeY = RIG.rootY.ledge - RIG.butt;
    }
  } catch (e) { /* оставляем оценку по росту */ }
}

// высота «сиденья» над нижним краем окна в пикселях — по ней Qt сажает персонажа на кромку окна
function seatPx() {
  if (!RIG.ready || !head) return 0;
  const Vh = VH;
  const bottom = BOTTOM;
  const seatWorld = head.position.y + RIG.seatLedgeY * head.scale.x;
  return Math.max(0, (seatWorld - bottom) * (PPW || window.innerHeight / VH0));
}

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
      vrm = modelVrm;
      setupVrm(vrm);
    }
    root.add(gltf.scene);
    if (vrm) {
      // лицом к камере: определяем по скелету, а не по номеру версии VRM
      if (rigRoot && rigRoot.parent) orientModel(gltf.scene);
      else if (vrm.meta && String(vrm.meta.metaVersion) === '0') gltf.scene.rotation.y = Math.PI;
      calibrateSeat(gltf.scene);
    }
    fitModel(gltf.scene);
    // у VRM с готовым ригом тело ведём сами: клипы модели конфликтуют с IK,
    // удержанием, падением и сном
    if (gltf.animations && gltf.animations.length && !(vrmBones && RIG.ready)) {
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
  held: false, heldSince: -1, petK: 0, greeted: false, fgChangedAt: -100,
  nod: 0, nodT: 0, nodNext: 3,
  perch: 'floor', perchLow: false, follow: false, sitMode: 'knees', heldW: 0, grip: [0, 0],
  swing: 0.6, swingT: 0.6, swingNext: 3,
  prevState: '', stateChangedAt: -10, perkAt: -10, perkSide: 1,
  afterglowAt: -10, cursorEnterAt: -10, pettingPrev: false,
  listenTilt: 0, listenTiltT: 0, listenTiltNext: 2,
  hd: 0, hy: 0, hr: 0,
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
const lip = { cur: null, next: 0, pauseUntil: 0, phraseEnd: 0, tv: { aa: 0, ih: 0, ou: 0, ee: 0, oh: 0 } };
const sg = { next: 2, until: 0, kind: 'beat', hand: 'R', p: [0.4, 0, 0.9, 0, 0.15] };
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
  return !activeAction && !S.sleeping && S.sitK < 0.15 && !S.held && !falling && !climbing && !leaping && landPower <= 0 &&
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
    breath: 0, expr: {}, blink: 0, mouth: 0, gaze: null, finger: { L: 0, R: 0 }, bounce: 0, hipX: 0,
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
  // поправляет причёску / чешет за ушком
  tidy: {
    dur: () => rand(2.6, 3.8), walkOk: false,
    apply(k, u, d, ov, t) {
      const b = bell(u, d);
      setArm(ov, 'R', k, [0.72, 0.35, 1.65, 0, 0.15]);
      ov.headRoll += (0.12 + 0.02 * Math.sin(t * 6)) * b;
      ov.headPitch += 0.04 * b;
      ov.gaze = { mode: 'away', y: 0.25, p: 0.2 };
      addExpr(ov, 'relaxed', 0.25 * k);
      ov.finger.R = 0.12 * k;
    },
  },
  // напевает себе под нос, слегка пританцовывая
  hum: {
    dur: () => rand(4.0, 6.0), walkOk: true,
    apply(k, u, d, ov, t) {
      const s = Math.sin(t * 2.6);
      ov.headRoll += s * 0.06 * k;
      ov.headPitch += 0.02 * Math.sin(t * 5.2) * k;
      ov.bounce = Math.max(ov.bounce, (0.15 + 0.10 * Math.sin(t * 5.2)) * k);
      ov.mouth = Math.max(ov.mouth, 0.12 * k);
      addExpr(ov, 'happy', 0.25 * k);
      addExpr(ov, 'relaxed', 0.2 * k);
      ov.finger.L = 0.08 * k; ov.finger.R = 0.08 * k;
    },
  },
  // мечтательно смотрит вверх и покачивается
  daydream: {
    dur: () => rand(4.5, 6.5), walkOk: true,
    apply(k, u, d, ov, t) {
      const b = bell(u, d);
      ov.gaze = { mode: 'fixed', y: 0.35 * Math.sin(t * 0.5), p: -0.35 };
      ov.headRoll += 0.10 * Math.sin(t * 0.7) * b;
      ov.lean += 0.03 * b;
      addExpr(ov, 'relaxed', 0.3 * k);
      addExpr(ov, 'happy', 0.12 * k);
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
  // работает «вместе с пользователем»: печатает в воздухе, смотрит в его окно
  typeAir: {
    dur: () => rand(5, 8), walkOk: false,
    apply(k, u, d, ov, t) {
      const a = Math.sin(t * 9), b = Math.sin(t * 9 + 2.1);
      setArm(ov, 'L', k, [0.30 + a * 0.02, 0, 1.30 + 0.05 * a, 0, 0.80]);
      setArm(ov, 'R', k, [0.30 + b * 0.02, 0, 1.30 + 0.05 * b, 0, 0.80]);
      ov.finger.L = (0.25 + 0.2 * a) * k; ov.finger.R = (0.25 + 0.2 * b) * k;
      ov.gaze = { mode: 'work' };
      ov.headPitch += 0.08 * k; ov.lean += 0.06 * k;
      addExpr(ov, 'relaxed', 0.2 * k);
    },
  },
  // заглядывает в окно пользователя, наклонив голову
  peek: {
    dur: () => 3.6, walkOk: false,
    apply(k, u, d, ov) {
      const b = bell(u, d);
      setArm(ov, 'R', k, [0.35, 0.55, 1.45, 0, 0]);
      ov.gaze = { mode: 'work' };
      ov.lean += 0.10 * b; ov.headRoll += 0.12 * b; ov.headPitch += 0.05 * b;
      addExpr(ov, 'relaxed', 0.25 * b); ov.finger.R = 0.4 * k;
    },
  },
  checkWatch: {
    dur: () => 3.2, walkOk: false,
    apply(k, u, d, ov) {
      const b = bell(u, d);
      setArm(ov, 'L', k, [0.40, 0.3, 1.5, 0, 0.5]);
      ov.gaze = { mode: 'fixed', y: 0.2, p: -0.45 };
      ov.headPitch += 0.08 * b; ov.finger.L = 0.1 * k;
    },
  },
  clap: {
    dur: () => 2.8, walkOk: false,
    apply(k, u, d, ov, t) {
      const c = (Math.sin(t * 13) + 1) / 2;
      setArm(ov, 'L', k, [0.12, 0.75 + 0.35 * c, 1.25, 0, 0.85]);
      setArm(ov, 'R', k, [0.12, 0.75 + 0.35 * c, 1.25, 0, 0.85]);
      addExpr(ov, 'happy', 0.8 * k); ov.gaze = { mode: 'camera' };
    },
  },
  cheer: {
    dur: () => 2.6, walkOk: false,
    apply(k, u, d, ov, t) {
      const sw = Math.sin(t * 10) * 0.1;
      setArm(ov, 'L', k, [2.3 + sw, 0, 0.15, 0, 0]);
      setArm(ov, 'R', k, [2.3 - sw, 0, 0.15, 0, 0]);
      ov.bounce = Math.max(ov.bounce, Math.abs(Math.sin(t * 9)) * 0.9 * bell(u, d));
      addExpr(ov, 'happy', 0.9 * k); ov.mouth = Math.max(ov.mouth, 0.3 * k);
      ov.gaze = { mode: 'camera' };
    },
  },
  bow: {
    dur: () => 2.4, walkOk: false,
    apply(k, u, d, ov) {
      const b = bell(u, d);
      ov.lean += 0.55 * b; ov.headPitch += 0.15 * b;
      addExpr(ov, 'happy', 0.4 * b);
      setArm(ov, 'L', k, [0.20, 0, 0.35, 0, 0.1]); setArm(ov, 'R', k, [0.20, 0, 0.35, 0, 0.1]);
    },
  },
  // когда пользователя нет рядом — пританцовывает
  dance: {
    dur: () => rand(6, 10), walkOk: false,
    apply(k, u, d, ov, t) {
      const s = Math.sin(t * 4);
      setArm(ov, 'L', k, [0.9 + 0.5 * s, 0, 0.9, 0, 0.2 * s]);
      setArm(ov, 'R', k, [0.9 - 0.5 * s, 0, 0.9, 0, -0.2 * s]);
      ov.hipX = Math.max(ov.hipX, s * k * 1.2);
      ov.bounce = Math.max(ov.bounce, (0.5 + 0.5 * Math.sin(t * 8)) * 0.45 * k);
      ov.headRoll += 0.10 * s * k; addExpr(ov, 'happy', 0.6 * k);
      ov.finger.L = 0.1 * k; ov.finger.R = 0.1 * k;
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
  chatterTick(t);
  if (act.name && t - act.t0 >= act.dur) act.name = null;
  if (act.name && !ACTS[act.name].walkOk && S.walkAmt > 0.2) act.name = null;
  // первое приветствие
  if (!S.greeted && ready && t > 1.6) {
    S.greeted = true;
    if (state === 'idle') { startAct('wave', t, true); sayPhrase('greet', 5); }
  }
  if (S.sleeping || S.held || falling || climbing || leaping) act.name = null;
  if (S.sleeping || S.held || falling || climbing || leaping || state !== 'idle' || t < S.annoyedUntil) {
    brain.next = Math.max(brain.next, t + 3);
    return;
  }
  if (act.name || t < brain.next) return;
  const sitting = S.sitK > 0.5;
  const sl = sleepiness();
  const active = env.have && env.idle < 6;
  const away = env.have && env.idle > 90 && env.idle < 220;
  let w;
  if (sitting) {
    w = { lookAround: 2.5, yawn: 0.5 + sl * 2, scratch: 0.8, inspect: 0.8, sigh: 0.8, neckRoll: 0.8,
      tidy: 0.7, hum: 0.9, daydream: 1.2, ponder: 0.6,
      typeAir: active ? 2.5 : 0, peek: active ? 1 : 0, checkWatch: 0.5,
      standUp: S.perch === 'edge' ? 0 : 1.2 };
  } else if (S.walkAmt > 0.1) {
    w = { lookAround: 2, sigh: 1, neckRoll: 1 };
  } else {
    w = {
      lookAround: 2, stretch: 0.5 + sl, yawn: (away ? 1.2 : 0.3) + sl * 3, scratch: 0.8, inspect: 0.8,
      ponder: 0.8, sigh: 0.8, neckRoll: 0.8, shrug: 0.5, checkWatch: 0.7,
      tidy: 0.7, hum: 0.8, daydream: 1.4,
      typeAir: active ? 1.8 : 0, peek: active ? 1.5 : 0, dance: away ? 1.6 : 0, clap: 0,
      sit: CFG.enableSit && !S.follow ? (S.perch === 'edge' ? 0 : 0.7) : 0,
    };
  }
  const pick = pickW(w);
  brain.next = t + rand(CFG.fidgetMin, CFG.fidgetMax);
  if (pick === 'sit') S.sitUntil = t + (S.perch === 'edge' ? rand(20, 50) : rand(12, 30));
  else if (pick === 'standUp') S.sitUntil = 0;
  else startAct(pick, t);
}

// ============================ ОБЛАЧКО С РЕПЛИКАМИ ============================
const bubbleEl = document.getElementById('bubble');
const bub = { visible: false, until: 0, w: 0, h: 0, speech: false };
const PHRASES = {
  greet: ['Привет! Я Немуся. Я рядом, если что-то понадобится.'],
  back: ['С возвращением!', 'О, ты вернулся!', 'Наконец-то! Я тут немного заскучала.'],
  longWork: ['Ты давно за работой. Давай разомнёмся?', 'Пора сделать паузу — глаза отдохнут.'],
  night: ['Уже поздно. Не засиживайся сегодня.', 'Время позднее… может, продолжишь завтра?'],
  ambient: ['Над чем работаем?', 'Если нужно что-то найти или написать, просто позови.', 'Я на подхвате — только скажи.',
    'Не забывай делать паузы.', 'Тихо работаешь… я не мешаю.', 'Могу помочь с задачей, когда понадобится.'],
  poke: ['Ой!', 'Я тут!', 'Что-то нужно?'],
  held: ['Опусти меня, пожалуйста.', 'Эй, осторожнее!'],
  landed: ['Фух.', 'Ой!'],
  perched: ['Отсюда всё видно!', 'Тут удобно.', 'С этой высоты всё как на ладони!'],
  wakeup: ['Я не сплю! Просто глаза закрыла.', 'А? Что-то случилось?', 'М-м? Я здесь.'],
  pet: ['Мур-р…', 'Ещё чуть-чуть…', 'Щекотно!', 'Хи-хи…'],
};
function showBubble(text, sec, speech) {
  if (!CFG.chatter || !bubbleEl || !bubbleEl.classList || S.perchLow) return;
  bubbleEl.textContent = text;
  bubbleEl.classList.add('on');
  bub.visible = true;
  bub.speech = !!speech;
  bub.until = clock.elapsedTime + (sec || Math.max(3.5, text.length * 0.075));
}
function hideBubble() {
  bub.visible = false;
  if (bubbleEl && bubbleEl.classList) bubbleEl.classList.remove('on');
}
function sayPhrase(kind, sec) {
  const list = PHRASES[kind];
  if (list) showBubble(list[Math.floor(Math.random() * list.length)], sec);
}
window.setChatter = (on) => { CFG.chatter = !!on; if (!on) hideBubble(); };
window.say = (text, sec) => showBubble(String(text || ''), Number(sec) || 0);

const chat = { next: 150, activeSince: -1, longAt: -1e9, nightAt: -1e9, wasAway: false };
function onForegroundChange(t) {
  S.fgChangedAt = t;
  if (S.sleeping || S.held || falling || climbing || leaping || state !== 'idle') return;
  if (act.name && !ACTS[act.name].walkOk) return;
  if (S.sitK < 0.5 && Math.random() < 0.45) startAct('peek', t);
}
// реплики и реакции на то, что делает пользователь
function chatterTick(t) {
  if (bub.visible && t > bub.until) hideBubble();
  if (!env.have) return;
  const idle = env.idle;
  if (idle < 8) { if (chat.activeSince < 0) chat.activeSince = t; }
  else if (idle > 300) chat.activeSince = -1;
  if (idle > 120) chat.wasAway = true;
  if (chat.wasAway && idle < 3) {
    chat.wasAway = false;
    if (!S.held && !falling && !climbing && !leaping) {
      startAct(Math.random() < 0.5 ? 'wave' : 'cheer', t, true);
      sayPhrase('back');
      chat.next = t + rand(240, 480);
    }
    return;
  }
  if (state !== 'idle' || S.held || falling || climbing || leaping || S.sleeping || bub.visible) return;
  const hr = new Date().getHours();
  if (chat.activeSince >= 0 && t - chat.activeSince > 50 * 60 && t - chat.longAt > 50 * 60) {
    chat.longAt = t;
    startAct('stretch', t, true);
    sayPhrase('longWork', 6);
    return;
  }
  if (idle < 20 && (hr >= 23 || hr < 5) && t - chat.nightAt > 40 * 60) {
    chat.nightAt = t;
    sayPhrase('night', 6);
    return;
  }
  if (idle < 30 && t >= chat.next) {
    chat.next = t + rand(240, 480);
    sayPhrase('ambient');
  }
}

// ============================ ВЗГЛЯД ============================
function headWorld(out) {
  if (vrmBones && vrmBones.head) return vrmBones.head.getWorldPosition(out);
  return out.set(0, camera.position.y + 0.3, 0);
}

function cursorAngles() {
  if (!env.have) return [clamp(targetLookX * 0.8, -1.2, 1.2), clamp(-targetLookY * 0.5, -0.7, 0.7)];
  return screenAngles(env.sx, env.sy);
}
// точка прицела (голова) — медленно следует за фигурой, чтобы поворот головы
// не менял угол к курсору и взгляд не дрожал
const _aim = new THREE.Vector3();
let aimReady = false;
// углы взгляда на точку экрана (px относительно окна персонажа)
function screenAngles(px, py) {
  const Vh = VH;
  const asp = env.w / env.h;
  const wx = (px / env.w - 0.5) * Vh * asp;
  const wy = (BOTTOM + Vh) - (py / env.h) * Vh;
  if (!aimReady) { headWorld(_aim); aimReady = true; }
  const dx = wx - _aim.x;
  const dy = wy - _aim.y;
  const depth = 1.15;
  return [clamp(Math.atan2(dx, depth), -1.25, 1.25), clamp(Math.atan2(dy, depth + Math.abs(dx) * 0.5), -0.8, 0.8)];
}
// курсор действительно на фигуре, а не в пустой части окна
function overBody() {
  if (!env.have || !env.w || !env.h || !head) return false;
  const Vh = VH, asp = env.w / env.h;
  const wx = (env.sx / env.w - 0.5) * Vh * asp;
  const wy = (BOTTOM + Vh) - (env.sy / env.h) * Vh;
  headWorld(_v);
  return Math.abs(wx - _v.x) < 0.30 && wy > BOTTOM - 0.03 && wy < _v.y + 0.24;
}

function pickGazeMode(t, ov) {
  const nearCursor = env.have && env.inside;
  let m, dur;
  if (S.sleeping) { m = 'down'; dur = 5; }
  else if (S.petK > 0.55 && state === 'idle') { m = pickW({ camera: 0.5, down: 0.25, away: 0.25 }); dur = rand(1.5, 3.0); }
  else if (state === 'thinking') { m = Math.random() < 0.2 ? 'camera' : 'away'; dur = rand(1.4, 2.8); }
  else if (state === 'alert') { m = 'camera'; dur = 3; }
  else if (state === 'listening') { m = pickW({ camera: 0.55, cursor: 0.35, work: env.hasFg ? 0.1 : 0 }); dur = rand(1.5, 3.5); }
  else if (state === 'speaking') { m = pickW({ camera: 0.5, away: 0.2, cursor: 0.2, work: env.hasFg ? 0.1 : 0 }); dur = rand(1.2, 3.0); }
  else if (t - S.fgChangedAt < 2.5 && env.hasFg) { m = 'work'; dur = 2.5; }
  else if (nearCursor) { m = pickW({ cursor: 0.5, camera: 0.24, wander: 0.08, work: env.hasFg ? 0.18 : 0 }); dur = rand(1.5, 4); }
  else if (env.have && env.idle < 6 && env.hasFg) { m = pickW({ work: 0.45, cursor: 0.25, camera: 0.2, wander: 0.1 }); dur = rand(2, 5); }
  else { m = pickW({ cursor: 0.2, wander: 0.35, camera: 0.25, down: 0.08, work: env.hasFg ? 0.12 : 0 }); dur = rand(1.5, 5); }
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
  // курсор только что зашёл на персонажа — сразу смотрит на него
  if (env.have && env.inside && t - S.cursorEnterAt < 0.9 && state === 'idle' &&
      !S.sleeping && S.walkAmt < 0.1 && !ov.gaze) {
    gz.mode = 'cursor';
    gz.until = Math.max(gz.until, t + rand(1.0, 1.8));
  }
  let mode = gz.mode;
  let by = 0, bp = 0, follow = env.have && env.inside ? 0.6 : 0.5;
  let go = ov.gaze;
  if (go) { mode = go.mode; }
  switch (mode) {
    case 'cursor': { const a = cursorAngles(); by = a[0]; bp = a[1]; break; }
    case 'work': { const a = env.hasFg ? screenAngles(env.fgx, env.fgy) : cursorAngles(); by = a[0]; bp = a[1]; break; }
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
// гласные -> форма рта (русские и латинские)
const VIS_MAP = {
  'а': 'aa', 'я': 'aa', 'о': 'oh', 'ё': 'oh', 'у': 'ou', 'ю': 'ou', 'э': 'ee', 'е': 'ee', 'и': 'ih', 'ы': 'ih',
  'a': 'aa', 'e': 'ee', 'i': 'ih', 'o': 'oh', 'u': 'ou', 'y': 'ih',
};
const LIPS_SHUT = 'бпмbpm';       // губы смыкаются
const PAUSES = '.,!?;:…';
const sp = { text: '', cps: 14, pending: false, segs: null, t0: -1, idx: 0, end: 0 };

// раскладка текста на формы рта по времени (скорость речи — знаков в секунду)
function buildVisemes(text, cps) {
  const per = 1 / clamp(cps || 14, 6, 30);
  const s = String(text || '').toLowerCase();
  const segs = [];
  let tt = 0, last = 'aa', emph = false;
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    const vow = VIS_MAP[ch];
    if (vow) {
      last = vow;
      segs.push({ t: tt, d: per * 1.3, v: vow, a: 0.9, e: emph ? 1 : 0 });
      emph = false;
      tt += per * 1.3;
    } else if (PAUSES.includes(ch)) {
      segs.push({ t: tt, d: per * 3, v: '', a: 0 });
      if (ch === '!' || ch === '?' || ch === '.' || ch === '…' || ch === ';' || ch === ':') emph = true;
      tt += per * 3;
    } else if (ch.trim() === '') {
      segs.push({ t: tt, d: per * 0.5, v: '', a: 0.05 });
      tt += per * 0.5;
    } else if (LIPS_SHUT.includes(ch)) {
      segs.push({ t: tt, d: per * 0.7, v: '', a: 0 });
      tt += per * 0.7;
    } else if (/[0-9]/.test(ch)) {
      segs.push({ t: tt, d: per * 1.1, v: 'ou', a: 0.55 });
      tt += per * 1.1;
    } else if (ch.trim() !== '' && ch !== '-' && ch !== '"' && ch !== "'") {
      // согласная: рот почти не закрывается, остаётся форма соседней гласной
      segs.push({ t: tt, d: per * 0.7, v: last, a: 0.22 });
      tt += per * 0.7;
    }
  }
  return { segs, end: tt };
}
function startSpeechTimeline(t) {
  if (!sp.text) return;
  const r = buildVisemes(sp.text, sp.cps);
  sp.segs = r.segs; sp.end = r.end; sp.t0 = t; sp.idx = 0; sp.pending = false;
}
// текст, который сейчас будут озвучивать (из Python): рот двигается по буквам, а не случайно
window.speakText = (text, cps) => {
  sp.text = String(text || '');
  sp.cps = Number(cps) || 14;
  sp.pending = sp.text !== '';
  sp.segs = null;
  if (!sp.pending) {
    if (bub.speech) hideBubble();
    return;
  }
  if (speaking) startSpeechTimeline(clock.elapsedTime);
  // текст ответа — в облачко над головой (коротко, пока идёт озвучка)
  const line = sp.text.replace(/\\s+/g, ' ').trim();
  if (line) showBubble(line.slice(0, 140) + (line.length > 140 ? '…' : ''),
    Math.max(2.5, Math.min(20, sp.text.length / sp.cps + 0.5)), true);
};

function updateLips(dt, t, ov) {
  const tv = lip.tv;
  for (const k in tv) tv[k] = 0;
  let any = 0;
  if (speaking) {
    const fresh = t - extAt < 0.35;            // приходит реальная громкость озвучки
    let shape = null, amp = 0;
    if (sp.segs && t - sp.t0 < sp.end + 0.05) {
      const el = t - sp.t0;
      const oldIdx = sp.idx;
      while (sp.idx < sp.segs.length - 1 && sp.segs[sp.idx + 1].t <= el) sp.idx++;
      const sg0 = sp.segs[sp.idx];
      shape = sg0.v; amp = sg0.a;
      if (sp.idx !== oldIdx && sg0.e) S.nodT = Math.max(S.nodT, 0.55);
    } else {
      // текста нет или он закончился раньше речи: случайные «слоги»
      if (t >= lip.next) {
        if (t >= lip.phraseEnd) {
          lip.pauseUntil = t + rand(0.25, 0.75);
          lip.phraseEnd = lip.pauseUntil + rand(1.0, 2.8);
        }
        lip.cur = null;
        if (t >= lip.pauseUntil) {
          lip.cur = { v: pickW(VOWELS), a: rand(0.35, 0.95) * (Math.random() < 0.25 ? 0.5 : 1) };
        }
        lip.next = t + rand(0.08, 0.2);
      }
      if (lip.cur) { shape = lip.cur.v; amp = lip.cur.a; }
    }
    if (fresh) {
      // громкость озвучки определяет, насколько открыт рот; тишина — рот закрыт
      const open = extLevel < 0.04 ? 0 : clamp(Math.pow(extLevel, 0.7) * 1.15, 0, 1);
      if (!shape) shape = 'aa';
      amp = open * 0.92;
    }
    if (shape) {
      tv[shape] = amp;
      if (shape === 'aa') tv.oh = amp * 0.12;
    }
  }
  for (const k in tv) {
    const tgt = tv[k] + (k === 'aa' ? ov.mouth : 0);
    exS[k] = damp(exS[k], clamp(tgt, 0, 1), tgt > exS[k] ? 30 : 20, dt);
    any += exS[k];
  }
  return any;
}

function updateExpressions(dt, t, ov) {
  const T = { happy: 0, relaxed: 0, surprised: 0, sad: 0, angry: 0 };
  const hold = S.held;
  const afterglow = S.afterglowAt > 0 ? Math.max(0, 1 - (t - S.afterglowAt) / 2.2) : 0;
  const eyeContact = state === 'idle' && env.have && env.idle < 8 && gz.mode === 'camera' && !S.sleeping;
  const pettingNow = env.have && overBody() && insideSince >= 0 && (t - insideSince) > 2.2 &&
    cursorSpeed < 250 && state === 'idle' && !S.sleeping && t >= S.annoyedUntil && !S.held;
  if (pettingNow && !S.pettingPrev && Math.random() < 0.7) sayPhrase('pet', 2.8);
  S.pettingPrev = pettingNow;
  if (S.startleAt > 0 && t - S.startleAt < 1.0) T.surprised += 0.7 * (1 - (t - S.startleAt));
  if (leaping) T.happy += 0.7;
  else if (climbing) T.relaxed += 0.3;
  else if (falling || landPower > 0.25) T.surprised += 0.85;
  else if (hold) {
    const dur = t - S.heldSince;
    T.surprised += dur < 4 ? 0.6 : 0.2;
    if (dur > 4) T.angry += clamp((dur - 4) * 0.3, 0, 0.35);
  } else if (t < S.annoyedUntil) { T.angry += 0.55; T.sad += 0.1; }
  else if (happy) T.happy += 0.85;
  else if (state === 'alert') T.surprised += 0.85;
  else if (state === 'listening') { T.relaxed += 0.45; T.happy += 0.06; }
  else if (state === 'thinking') { T.relaxed += 0.32; T.happy += 0.04; }
  else if (state === 'locked' || S.sleeping) T.relaxed += 0.35;
  else if (state === 'speaking') {
    T.relaxed += 0.15;
    T.happy += 0.12 + (env.have && env.inside ? 0.06 : 0) + S.petK * 0.15;
  } else {
    // в покое — лёгкая тёплая полуулыбка; рядом с курсором и после разговора теплее
    const mood = 0.5 + 0.5 * noise(t * 0.04, 77);          // настроение медленно плавает
    T.happy += 0.08 + mood * mood * 0.32 + (env.have && env.inside ? 0.08 : 0) +
      S.petK * 0.35 + afterglow * 0.18 + (eyeContact ? 0.10 : 0);
    T.relaxed += 0.10 + (1 - mood) * 0.12 + S.petK * 0.3 + afterglow * 0.08;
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
  // «жестикуляция по смыслу»: короткие «биты», открытые ладони, редкие жесты двумя руками
  if (t >= sg.next) {
    sg.kind = pickW({ beat: 0.38, open: 0.27, point: 0.22, both: 0.13 });
    sg.hand = pickW({ R: 0.55, L: 0.35, B: 0.10 });
    if (sg.kind === 'beat') sg.p = [rand(0.32, 0.48), rand(0.05, 0.2), rand(0.62, 0.9), 0, rand(0.05, 0.2)];
    else if (sg.kind === 'open') sg.p = [rand(0.55, 0.82), rand(0.25, 0.5), rand(0.8, 1.15), 0, rand(0.05, 0.2)];
    else if (sg.kind === 'point') sg.p = [rand(0.45, 0.7), rand(0.1, 0.35), rand(1.0, 1.32), 0, rand(0.1, 0.3)];
    else sg.p = [rand(0.6, 0.85), rand(0.2, 0.45), rand(0.9, 1.25), 0, rand(0.1, 0.3)];
    if (sg.kind === 'both') sg.hand = 'B';
    sg.until = t + (sg.kind === 'beat' ? rand(0.24, 0.45) : rand(0.55, 1.0));
    sg.next = sg.until + (Math.random() < 0.16 ? rand(0.55, 1.05) : rand(0.35, 1.35));
    S.nodT = Math.max(S.nodT, sg.kind === 'point' ? 0.75 : 0.4);
  }
  return t < sg.until;
}

function targetsForState(t, ov) {
  // базовые позы рук по состоянию (A — левая, B — правая); ходьба/сидение накладываются позже
  let L = ARM_DOWN.slice();
  let R = ARM_DOWN.slice();

  if (state === 'listening') { L = [0.30, 0, 0.35, 0, 0.05]; R = [0.30, 0, 0.35, 0, 0.05]; }
  else if (state === 'thinking') { R = [0.35, 0.55, 1.45, 0, 0]; L = [0.30, 0.2, 0.9, 0, 0.2]; }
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
  return { L, R };
}

function mixArm(base, o) {
  if (!o) return base;
  const out = base.slice();
  for (let i = 0; i < 5; i++) out[i] = lerp(base[i], o.p[i], clamp(o.w, 0, 1));
  return out;
}

// --- временные объекты решателя (чтобы не создавать мусор на каждом кадре) ---
const _H = [new THREE.Vector3(), new THREE.Vector3()];     // корни ног (сустав бедра)
const _KN = [new THREE.Vector3(), new THREE.Vector3()];    // колени
const _Pm = new THREE.Vector3(), _Tg = new THREE.Vector3(), _Ts = new THREE.Vector3(), _Tx = new THREE.Vector3(), _Ty = new THREE.Vector3();
const _pole = new THREE.Vector3(), _poleS = new THREE.Vector3(), _sh = new THREE.Vector3();
const _lH = new THREE.Vector3(), _lK = new THREE.Vector3(), _lE = new THREE.Vector3(), _lD = new THREE.Vector3();
const _mid = new THREE.Vector3(), _end = new THREE.Vector3(), _d1 = new THREE.Vector3(), _d2 = new THREE.Vector3();
const _qh = new THREE.Quaternion(), _qs = new THREE.Quaternion(), _qIK = new THREE.Quaternion();
const _fkU = new THREE.Quaternion(), _fkL = new THREE.Quaternion();
const _qP = new THREE.Quaternion(), _qU = new THREE.Quaternion(), _qL = new THREE.Quaternion();
const _qIu = new THREE.Quaternion(), _qIl = new THREE.Quaternion(), _qIh = new THREE.Quaternion();
const _qWu = new THREE.Quaternion(), _qWl = new THREE.Quaternion(), _qHy = new THREE.Quaternion();

function chooseSitMode() {
  if (S.perch === 'edge') S.sitMode = 'ledge';
  else S.sitMode = S.sleeping ? 'knees' : (Math.random() < 0.6 ? 'cross' : 'knees');
}

// нога: стопа в точку T, колено смотрит в pole, стопа ровно на полу (pitch — носок вниз, yaw — носок влево)
function legIK(i, T, pole, pitch, yaw) {
  const b = vrmBones;
  const up = i === 0 ? b.lUpperLeg : b.rUpperLeg;
  const lo = i === 0 ? b.lLowerLeg : b.rLowerLeg;
  const ft = i === 0 ? b.lFoot : b.rFoot;
  rigPosOf(up, _lH);
  ik2(_lH, RIG.L1[i], RIG.L2[i], T, pole, _lK, _lE);
  _lD.subVectors(_lK, _lH).normalize();
  _qIK.setFromUnitVectors(RIG.thighDir[i], _lD);
  setRigRot(up, _qIK);
  _lD.subVectors(_lE, _lK).normalize();
  _qIK.setFromUnitVectors(RIG.shinDir[i], _lD);
  setRigRot(lo, _qIK);
  qChar(_qIK, pitch, yaw, 0);
  setRigRot(ft, _qIK);
  _KN[i].copy(_lK);
}

function updateBody(dt, t, ov) {
  const b = vrmBones;
  const R = RIG.ready;
  const K = R ? RIG.k : 1;
  const tg = targetsForState(t, ov);

  // ---- ходьба / сон / сидение ----
  S.walkSpeed = damp(S.walkSpeed, env.have ? env.motion : 0, 16, dt);
  S.walkAmt = clamp(Math.abs(S.walkSpeed), 0, 1);
  if (Math.abs(S.walkSpeed) > 0.06) S.walkDir = S.walkSpeed > 0 ? 1 : -1;
  const walk = S.walkAmt * (S.held || falling || climbing || leaping ? 0 : 1) * (1 - Math.min(1, S.sitK * 2));
  if (walk > 0.02) S.gait += dt * TAU * CFG.walkFreq * (0.35 + 0.65 * walk);

  const userIdle = env.have ? env.idle : 0;
  const awake = t < S.forcedAwakeUntil;
  if (S.sleeping && overBody()) wakeNow(t);
  const wantSleep = state === 'locked' || (state === 'idle' && userIdle > CFG.sleepAfterIdle && !awake && !S.held);
  if (wantSleep !== S.sleeping) {
    S.sleeping = wantSleep;
    if (!wantSleep) {
      S.startleAt = t;
      if (S.perch !== 'edge') S.sitUntil = 0;
      if (state === 'idle') startAct('stretch', t + 0.8, true);
    }
  }
  S.sleepDepth = damp(S.sleepDepth, S.sleeping ? 1 : 0, S.sleeping ? 0.7 : 3.5, dt);
  const free = !S.held && !falling && !climbing && !leaping;
  const lowSit = S.perch === 'edge' && S.perchLow && free;
  const edgeSit = S.perch === 'edge' && S.sitUntil > t && free && !S.follow;
  const sitWant = CFG.enableSit && (S.sleeping || lowSit || edgeSit ||
    (S.sitUntil > t && state === 'idle' && free && !S.follow));
  if (sitWant && S.sitK < 0.03) chooseSitMode();
  if (S.perch !== 'edge' && S.sitMode === 'ledge') S.sitMode = 'knees';
  S.sitK = damp(S.sitK, sitWant ? 1 : 0, (S.held || falling || climbing || leaping) ? 9 : (sitWant ? 2.2 : 2.8), dt);
  const sit = S.sitK;
  const stand = 1 - sit;

  // ---- «погладили»: курсор долго лежит на ней ----
  const petting = env.have && overBody() && insideSince >= 0 && (t - insideSince) > 2.2 &&
    cursorSpeed < 250 && state === 'idle' && !S.sleeping && t >= S.annoyedUntil && !S.held;
  S.petK = damp(S.petK, petting ? 1 : 0, petting ? 1.2 : 2.5, dt);

  // ---- удержание мышью ----
  if (env.held && !S.held) { S.held = true; S.heldSince = t; act.name = null; }
  if (!env.held && S.held) { S.held = false; }
  S.heldW = damp(S.heldW, S.held ? 1 : 0, 12, dt);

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

  // ---- сидя болтает ногами то сильнее, то почти замирает ----
  if (t >= S.swingNext) { S.swingT = rand(0.2, 1.0); S.swingNext = t + rand(4, 10); }
  S.swing = damp(S.swing, S.swingT, 1.2, dt);

  // ---- лёгкие шумовые покачивания ----
  const nA = noise(t * 0.33, 11), nB = noise(t * 0.27, 12), nC = noise(t * 0.4, 13);

  // ---- таз и корпус ----
  const hipRoll = sway * 0.04;
  let hipYaw = 0, spineYaw = 0, hipBobX = sway * 0.03 + ov.hipX * 0.03, lean = 0;
  let hipDrop = (0.010 + 0.012 * walk) * K * stand;          // колени чуть согнуты
  if (walk > 0.01) {
    const s = Math.sin(S.gait);
    hipYaw = s * 0.14 * walk;
    spineYaw = -s * 0.10 * walk;
    hipDrop += walk * 0.022 * K * (0.5 - 0.5 * Math.cos(2 * S.gait));
    lean += 0.05 * walk;
  }
  const bounce = Math.max(happy ? Math.abs(Math.sin(t * 12)) * 0.16 : 0, ov.bounce);
  hipDrop += bounce * 0.30 * K * stand;                       // радуется: приседает и выпрямляется
  const perkAge = Math.max(0, t - S.perkAt);
  const perk = S.perkAt > 0 ? Math.exp(-perkAge * 3.5) * sstep(perkAge / 0.22) : 0;
  if (state === 'listening' && t >= S.listenTiltNext) {
    S.listenTiltT = (Math.random() < 0.5 ? -1 : 1) * rand(0.07, 0.14);
    S.listenTiltNext = t + rand(2.4, 5.6);
    S.nodT = Math.max(S.nodT, 0.35);
  }
  S.listenTiltT = damp(S.listenTiltT, 0, 0.5, dt);
  S.listenTilt = damp(S.listenTilt, S.listenTiltT, 6, dt);
  if (state === 'alert') { hipDrop += 0.028 * K * stand; lean -= 0.05; }
  else if (state === 'listening') lean += 0.07 + perk * 0.05 + Math.sin(t * 0.6) * 0.008;
  else if (state === 'thinking') lean += 0.03 + Math.sin(t * 0.8) * 0.012;
  if (state === 'speaking') hipYaw += Math.sin(t * 1.7) * 0.04 + (t < sg.until ? Math.sin(t * 5.0) * 0.015 : 0);
  // падение: ноги поджаты, при приземлении — присед; подъём на окно — своя поза
  fallPose += (((falling || leaping) ? 1 : 0) - fallPose) * (1 - Math.exp(-dt * 10));
  climbPose += ((climbing ? 1 : 0) - climbPose) * (1 - Math.exp(-dt * 10));
  if (climbPose > 0.01) {
    const mantle = sstep((climbK - 0.55) / 0.25);
    lean += (0.10 + 0.14 * mantle) * climbPose;
    hipDrop += 0.24 * K * mantle * climbPose;   // приседает, переваливаясь через кромку
  }
  let land = 0;
  if (landPower > 0) {
    const age = t - landStart;
    if (age >= 0 && age < 0.6) {
      land = landPower * Math.min(1, age / 0.05) * Math.pow(1 - age / 0.6, 2);
    } else if (age >= 0.6) {
      landPower = 0;
    }
  }
  if (fallPose > 0.01) lean += -0.08 * fallPose;
  if (land > 0) { hipDrop += land * 0.17 * K; lean += 0.14 * land; }
  // подвешена за шкирку: корпус раскачивается как маятник
  S.roll = damp(S.roll, S.held ? -clamp(env.hvx / 2400, -0.18, 0.18) : 0, 6, dt);
  // сидение: таз опускается до сиденья (пол или кромка окна), корпус наклоняется
  let sitLeanF = 0, hipBack = 0;
  if (sit > 0.001) {
    const mode = S.sitMode;
    if (R) hipDrop += (RIG.legRootY - RIG.rootY[mode]) * sit;
    // садясь и вставая, корпус наклоняется вперёд; сидя — по позе
    sitLeanF = 0.25 * Math.sin(Math.PI * sit) + sit * (mode === 'knees' ? 0.14 : (mode === 'cross' ? 0.07 : -0.03));
    hipBack = -(mode === 'ledge' ? 0.02 : 0.04) * K * sit;
    hipBobX *= stand;
  }
  if (b.hips) {
    qChar(_qh, -fallPose * 0.05, hipYaw + gz.hy * 0.1, sway * 0.04 + nA * 0.004);
    b.hips.quaternion.copy(_qh);
    const base = b.hips.userData.basePos;
    if (base) {
      b.hips.position.copy(base).addScaledVector(CH.L, hipBobX)
        .addScaledVector(CH.U, -hipDrop).addScaledVector(CH.F, hipBack);
    }
  }
  const leanX = lean + sitLeanF + ov.lean + S.sleepDepth * 0.16;
  if (b.spine) { qChar(_qs, -breath * 0.6 + leanX, spineYaw - hipYaw * 0.4, -sway * 0.03 + nB * 0.004); b.spine.quaternion.copy(_qs); }
  if (b.chest) { qChar(_qs, -breath + leanX * 0.5, spineYaw * 0.6, -sway * 0.015); b.chest.quaternion.copy(_qs); }
  // голова: взгляд ведёт голову, поверх — шум, кивки и действия
  S.nodT = damp(S.nodT, 0, 3.2, dt);
  if (state === 'listening' && t >= S.nodNext) { S.nodT = 0.8; S.nodNext = t + rand(2.2, 5.5); }
  S.nod = damp(S.nod, S.nodT, 14, dt);
  let headDown = -gz.hp * 0.9 + S.nod * 0.09 - ov.headPitch + S.sleepDepth * (0.35 + 0.12 * noise(t * 0.3, 5));
  headDown += nA * 0.025 + (S.petK * 0.04) + noise(t * 0.13, 18) * 0.02;
  if (walk > 0.02) headDown += walk * 0.018 * Math.sin(2 * S.gait);
  if (state === 'speaking') headDown += Math.sin(t * 3.1) * 0.012 + (t < sg.until ? 0.03 : 0);
  const headYaw = gz.hy + nB * 0.03 + ov.headYaw + noise(t * 0.09, 17) * 0.03;
  let headRoll = -gz.hy * 0.06 + nC * 0.03 + ov.headRoll + (state === 'thinking' ? -0.10 : 0) +
    (happy ? 0.08 : 0) + S.petK * 0.10 + noise(t * 0.11, 19) * 0.035 + S.listenTilt +
    (state === 'listening' ? Math.sin(t * 0.8) * 0.05 + 0.05 : 0) +
    perk * 0.10 * S.perkSide +
    (walk > 0.02 ? walk * 0.025 * Math.sin(S.gait) : 0) +
    (state === 'speaking' && t < sg.until ? (sg.hand === 'L' ? -0.035 : 0.035) : 0);
  if (S.held) { headRoll += S.roll * 0.4; headDown += 0.05; }
  S.hd = damp(S.hd, headDown, 14, dt);
  S.hy = damp(S.hy, headYaw, 14, dt);
  S.hr = damp(S.hr, headRoll, 14, dt);
  if (b.neck) { qChar(_qs, S.hd * 0.35, S.hy * 0.35, -gz.hy * 0.02); b.neck.quaternion.copy(_qs); }
  if (b.head) { qChar(_qs, S.hd * 0.65, S.hy * 0.65, S.hr); b.head.quaternion.copy(_qs); }

  // ---- плечи (ключицы) ----
  const shr = breath * 0.5 + ov.shoulders - S.sleepDepth * 0.03 - 0.02;
  if (b.lShoulder) { qChar(_qs, 0, 0, shr); b.lShoulder.quaternion.copy(_qs); }
  if (b.rShoulder) { qChar(_qs, 0, 0, -shr); b.rShoulder.quaternion.copy(_qs); }

  // ---- ноги: IK, стопы стоят там, где должны ----
  if (R) {
    rigPosOf(b.lUpperLeg, _H[0]);
    rigPosOf(b.rUpperLeg, _H[1]);
    _Pm.addVectors(_H[0], _H[1]).multiplyScalar(0.5);
    const mode = S.sitMode;
    for (let i = 0; i < 2; i++) {
      const s = i === 0 ? 1 : -1;
      // 1) стоя и на ходу
      const ph = S.gait + (i === 0 ? 0 : Math.PI);
      const sn = Math.sin(ph), cs = Math.cos(ph);
      const A = CFG.strideK * RIG.legLen * walk;
      _Tg.copy(RIG.ankleRest[i]).addScaledVector(CH.F, A * sn)
        .addScaledVector(CH.U, walk * 0.075 * K * Math.max(0, cs));
      const unload = i === 0 ? Math.max(0, -sway) : Math.max(0, sway);   // разгруженная нога чуть вперёд
      _Tg.addScaledVector(CH.F, 0.02 * K * unload).addScaledVector(CH.U, 0.008 * K * unload);
      let pitch = walk * (-0.12 * Math.max(0, sn) + 0.30 * Math.max(0, -sn));
      let yaw = s * 0.10 * stand * (1 - walk);
      P(_pole, s * 0.12, 0, 1);
      // 2) сидя
      if (sit > 0.001) {
        let pitchS, yawS;
        if (mode === 'ledge') {
          // сидит на кромке окна: бёдра горизонтально, голени свисают и покачиваются
          const kp = t * 1.7 + i * 2.1;
          const kick = Math.sin(kp) * 0.07 * K * S.swing;
          P(_Ts, s * 0.015 * K, -0.97 * RIG.L2[i], 0.93 * RIG.L1[i] + kick).add(_H[i]);
          _Ts.addScaledVector(CH.U, 0.03 * K * S.swing * Math.max(0, Math.sin(kp + 1.0)));
          P(_poleS, s * 0.15, 0.3, 1);
          pitchS = 0.38 + 0.2 * Math.sin(kp) * S.swing;
          yawS = s * 0.08;
        } else if (mode === 'cross') {
          // по-турецки: колени в стороны, стопы перед собой одна на другой
          P(_Ts, -s * 0.07 * K, 0, (0.30 - (i === 0 ? 0 : 0.05)) * K).add(_Pm);
          _Ts.y = RIG.ankleH + 0.02 + (i === 0 ? 0 : 0.05 * K);
          P(_poleS, s, 0.45, 0.35);
          pitchS = 0.12; yawS = s * 0.35;
        } else {
          // колени подняты, стопы на полу
          P(_Ts, s * 0.115 * K, 0, 0.33 * K).add(_Pm);
          _Ts.y = RIG.ankleH;
          P(_poleS, s * 0.25, 0.9, 0.55);
          pitchS = 0; yawS = s * 0.15;
        }
        _Tg.lerp(_Ts, sit);
        _pole.lerp(_poleS, sit);
        pitch = lerp(pitch, pitchS, sit);
        yaw = lerp(yaw, yawS, sit);
      }
      // 3) на руках у пользователя: ноги болтаются маятником
      if (S.heldW > 0.001) {
        const hp = t * 2.6 + i * 1.2;
        P(_Tx, s * 0.01 * K, -RIG.legLen * 0.93, 0.03 * K + Math.sin(hp) * 0.10 * K + S.roll * 0.5 * K).add(_H[i]);
        _Tg.lerp(_Tx, S.heldW);
        pitch = lerp(pitch, 0.35, S.heldW);
      }
      // 4) падение: ноги поджаты и болтаются
      if (fallPose > 0.01) {
        const kick = Math.sin(t * 8.0 + i * Math.PI);
        P(_Tx, s * 0.03 * K, -RIG.legLen * 0.84, (-0.04 + 0.10 * kick) * K).add(_H[i]);
        _Tg.lerp(_Tx, fallPose);
        pitch = lerp(pitch, 0.5, fallPose);
      }
      // 5) залезает на кромку окна: сначала колени по очереди ищут опору,
      //    в конце (переваливает через кромку) — ноги поджимаются, шаг замирает
      if (climbPose > 0.01) {
        const mantle = sstep((climbK - 0.62) / 0.25);
        const step = Math.max(0, Math.sin(t * 6.4 + i * Math.PI)) * (1 - mantle);
        P(_Tx, s * 0.03 * K, -RIG.legLen * (0.72 - 0.18 * step), (0.10 - 0.12 * step) * K).add(_H[i]);
        _Ty.copy(_H[i]).addScaledVector(CH.L, s * 0.06 * K)
          .addScaledVector(CH.U, -RIG.legLen * 0.42).addScaledVector(CH.F, 0.24 * K);
        _Tx.lerp(_Ty, mantle);
        _Tg.lerp(_Tx, climbPose);
        pitch = lerp(pitch, 0.45 + 0.25 * mantle, climbPose);
      }
      legIK(i, _Tg, _pole, pitch, yaw);
    }
  }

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
  if (S.sleepDepth > 0.01) {
    LL = LL.map((v, i) => lerp(v, [0.34, 0.05, 0.7, 0, 0.5][i], S.sleepDepth));
    RR = RR.map((v, i) => lerp(v, [0.34, 0.05, 0.7, 0, 0.5][i], S.sleepDepth));
  }
  // залезает на окно: 1) руки по очереди хватаются сверху, 2) подтягивается на согнутых
  // руках, 3) в конце опирается руками о кромку (а не держит их наверху)
  if (climbPose > 0.01) {
    const sw = Math.sin(t * 6.4);
    const k = climbK;
    const wReach = 1 - sstep((k - 0.22) / 0.22);
    const wPull = sstep((k - 0.22) / 0.22) * (1 - sstep((k - 0.56) / 0.22));
    const wMantle = sstep((k - 0.56) / 0.22);
    const tot = Math.max(1e-4, wReach + wPull + wMantle);
    const C0 = [2.55, 0.02, 0.25, 0, 0.15];     // хват сверху (руки почти вертикально)
    const C1 = [2.25, 0.02, 1.05, 0.10, 0.30];  // подтягивается: руки ещё вверху, локти согнуты
    const C2 = [0.55, 0.05, 0.45, 0.35, 0.55];  // опирается о кромку
    const LC = [], RC = [];
    for (let j = 0; j < 5; j++) {
      const v = (C0[j] * wReach + C1[j] * wPull + C2[j] * wMantle) / tot;
      const s = j === 0 ? 0.26 * sw * (wReach + wPull) / tot : 0;
      LC.push(v + s);
      RC.push(v - s);
    }
    LL = LL.map((v, i) => lerp(v, LC[i], climbPose));
    RR = RR.map((v, i) => lerp(v, RC[i], climbPose));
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
  const swing = [walk * CFG.walkSwing * 0.8 * -Math.sin(S.gait), walk * CFG.walkSwing * 0.8 * Math.sin(S.gait)];
  for (let i = 0; i < 2; i++) {
    const s = i === 0 ? 1 : -1;
    const u = i === 0 ? b.lUpper : b.rUpper;
    const l = i === 0 ? b.lLower : b.rLower;
    const h = i === 0 ? b.lHand : b.rHand;
    const ovw = ov[i === 0 ? 'L' : 'R'] ? clamp(ov[i === 0 ? 'L' : 'R'].w, 0, 1) : 0;
    armFK(i, i === 0 ? armS.L : armS.R, swing[i], walk * 0.25 + Math.max(0, swing[i]) * 0.4, _fkU, _fkL);
    // сидя руки опираются: на кромку окна, на колени, обнимают колени (IK), если нет жеста;
    // в конце подъёма (переваливает через кромку) руки тоже переходят на кромку
    const climbArmW = climbPose * sstep((climbK - 0.60) / 0.24);
    const sitArmW = sit * (1 - ovw) * (1 - Math.max(S.heldW, fallPose, climbPose));
    const ikW = R ? Math.max(sitArmW, climbArmW * (1 - ovw)) : 0;
    S.grip[i] = 0;
    if (ikW > 0.001) {
      const mode = (sitArmW < 0.01 && climbArmW > 0.01) ? 'ledge' : S.sitMode;
      let handYaw, grip;
      if (mode === 'ledge') {
        P(_Tg, s * 0.205 * K, -RIG.butt + 0.025 * K, 0.09 * K).add(_Pm);
        P(_pole, s * 0.55, -0.15, -0.8);
        handYaw = -s * Math.PI / 2; grip = 0.9;
      } else if (mode === 'cross') {
        P(_Tg, 0, 0.055 * K, 0).add(_KN[i]);
        P(_pole, s * 0.8, -0.3, -0.5);
        handYaw = -s * (Math.PI / 2 + 0.3); grip = 0.12;
      } else {
        P(_Tg, -s * 0.06 * K, 0, 0.09 * K).add(_KN[i]);
        P(_pole, s * 0.7, -0.3, -0.4);
        handYaw = -s * (Math.PI / 2 + 0.3); grip = 0.3;
      }
      S.grip[i] = grip * ikW;
      rigRotOf(u.parent, _qP);
      rigPosOf(u, _sh);
      ik2(_sh, RIG.armU[i], RIG.armL[i], _Tg, _pole, _mid, _end);
      _d1.subVectors(_mid, _sh).normalize();
      _qU.setFromUnitVectors(RIG.upperDir[i], _d1);
      _d2.subVectors(_end, _mid).normalize();
      _qL.setFromUnitVectors(RIG.lowerDir[i], _d2);
      // верхняя часть: смешиваем FK и IK в локальных поворотах
      _qIu.copy(_qP).invert().multiply(_qU);
      _fkU.slerp(_qIu, ikW);
      u.quaternion.copy(_fkU);
      _qWu.copy(_qP).multiply(_fkU);
      // предплечье
      _qIl.copy(_qWu).invert().multiply(_qL);
      _fkL.slerp(_qIl, ikW);
      l.quaternion.copy(_fkL);
      // кисть: ладонью вниз, пальцами вперёд
      _qWl.copy(_qWu).multiply(_fkL);
      _qHy.setFromAxisAngle(CH.U, handYaw);
      _qIh.copy(_qWl).invert().multiply(_qHy);
      h.quaternion.identity().slerp(_qIh, ikW);
    } else {
      u.quaternion.copy(_fkU);
      if (l) l.quaternion.copy(_fkL);
      if (h) h.quaternion.identity();
    }
  }

  // ---- пальцы ----
  if (vrmFingers && (vrmFingers.L.length || vrmFingers.R.length)) {
    for (const side of ['L', 'R']) {
      const target = clamp(ov.finger[side] + S.grip[side === 'L' ? 0 : 1], -0.3, 1.3);
      fingerCurl[side] = damp(fingerCurl[side], target, 8, dt);
      let i = 0;
      for (const f of vrmFingers[side]) {
        const n = noise(t * 0.4 + i * 3.1, 40 + i);
        for (let k = 0; k < 3; k++) {
          const seg = f.segs[k];
          if (!seg) continue;
          const v = Math.max(0, f.base[k] * (1 + fingerCurl[side]) + n * 0.03 + fingerCurl[side] * 0.25);
          seg.quaternion.setFromAxisAngle(f.axis, v);
        }
        i++;
      }
    }
  }
}

// ============================ ГЛАВНЫЙ ЦИКЛ ============================
function animate() {
  requestAnimationFrame(animate);
  const dt = Math.min(clock.getDelta(), 0.05);
  const t = clock.elapsedTime;
  // «слушаю/думаю», зависшее дольше разумного (микрофон или ответчик застрял),
  // не должно выключать всю жизнь персонажа
  if ((state === 'listening' && t - S.stateChangedAt > 30) ||
      (state === 'thinking' && t - S.stateChangedAt > 90)) {
    window.setAvatarState('idle');
  }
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
  // курсор приходит из Qt 25 раз в секунду: сглаживаем, чтобы голова и тело не дёргались
  env.sx = damp(env.sx, env.tx, 20, dt);
  env.sy = damp(env.sy, env.ty, 20, dt);
  if (vrmBones && vrmBones.head) {
    headWorld(_v);
    if (!aimReady) { _aim.copy(_v); aimReady = true; }
    _aim.lerp(_v, 1 - Math.exp(-dt * 1.5));
  }
  updateGaze(dt, t, ov);
  updateBlink(dt, t, ov);
  updateLips(dt, t, ov);
  updateExpressions(dt, t, ov);

  if (vrm) {
    if (vrmBones && !activeAction) {
      updateBody(dt, t, ov);
      S.yaw = damp(S.yaw, bodyYawTarget(), (climbing || leaping) ? 7 : 4.5, dt);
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
          const Vh2 = VH;
          const vBottom = BOTTOM;
          head.position.y += (vBottom + CFG.floorMargin) - pb.min.y;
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
  // карабкается на окно лицом к окну (спиной к нам), на кромке и на полу — лицом к нам
  if (climbing) return Math.PI;
  if (S.sleeping || S.sitK > 0.6) return 0;
  if (S.walkAmt > 0.06) return S.walkDir * 0.95;
  if (clock.elapsedTime < S.annoyedUntil) return (S.walkDir >= 0 ? -1 : 1) * 0.55;
  // стоя поворачивается корпусом к тому, на что смотрит
  return clamp(gz.yaw * 0.25, -0.35, 0.35);
}

// запасной персонаж: те же глаза/моргание, жесты рук по состоянию
function updateFallbackState(dt, t) {
  const userIdle = env.have ? env.idle : 0;
  const awake = t < S.forcedAwakeUntil;
  if (S.sleeping && overBody()) { S.forcedAwakeUntil = t + 90; S.startleAt = t; }
  const wantSleep = state === 'locked' || (state === 'idle' && userIdle > CFG.sleepAfterIdle && !awake && !S.held);
  if (wantSleep !== S.sleeping) {
    S.sleeping = wantSleep;
    if (!wantSleep) S.startleAt = t;
  }
  S.sleepDepth = damp(S.sleepDepth, S.sleeping ? 1 : 0, S.sleeping ? 0.7 : 3.5, dt);
  const petting = env.have && overBody() && insideSince >= 0 && (t - insideSince) > 2.2 &&
    cursorSpeed < 250 && state === 'idle' && !S.sleeping && t >= S.annoyedUntil && !S.held;
  S.petK = damp(S.petK, petting ? 1 : 0, petting ? 1.2 : 2.5, dt);
  const free = !S.held && !falling && !climbing && !leaping;
  const sitWant = CFG.enableSit && free && (
    S.sleeping || (S.perch === 'edge' && (S.perchLow || S.sitUntil > t)) ||
    (S.sitUntil > t && state === 'idle' && !S.follow));
  S.sitK = damp(S.sitK, sitWant ? 1 : 0, sitWant ? 2.2 : 2.8, dt);
  S.sitMode = S.perch === 'edge' ? 'ledge' : 'knees';
  if (state === 'listening' && t >= S.listenTiltNext) {
    S.listenTiltT = (Math.random() < 0.5 ? -1 : 1) * rand(0.07, 0.14);
    S.listenTiltNext = t + rand(2.4, 5.6);
  }
  S.listenTiltT = damp(S.listenTiltT, 0, 0.5, dt);
  S.listenTilt = damp(S.listenTilt, S.listenTiltT, 6, dt);
}

function animateFallback(dt, t, ov) {
  updateFallbackState(dt, t);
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
  S.walkSpeed = damp(S.walkSpeed, env.have ? env.motion : 0, 16, dt);
  S.walkAmt = Math.abs(S.walkSpeed);
  if (Math.abs(S.walkSpeed) > 0.06) S.walkDir = S.walkSpeed > 0 ? 1 : -1;
  S.gait += dt * TAU * CFG.walkFreq * S.walkAmt;
  bob += Math.abs(Math.sin(S.gait)) * 0.04 * S.walkAmt;
  tilt += Math.sin(S.gait) * 0.05 * S.walkAmt;
  if (env.held && !S.held) { S.held = true; S.heldSince = t; }
  if (!env.held && S.held) S.held = false;

  const tgt = (falling || climbing || leaping) ? ARM_TARGETS.fall : (happy ? ARM_TARGETS.happy : (ARM_TARGETS[state] || ARM_TARGETS.idle));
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
  if (S.sleepDepth > 0.01) {
    bob *= 1 - S.sleepDepth;
    tilt += S.sleepDepth * 0.30;
  }
  S.yaw = damp(S.yaw, bodyYawTarget(), 5, dt);
  root.rotation.y = S.yaw + Math.sin(t * 0.45) * 0.03;
  root.position.y = bob + fallbackLift - S.sitK * 0.55;
  head.rotation.z = tilt + S.listenTilt;
}

animate();

window.addEventListener('resize', applyView);
</script></body></html>
"""


class _Handler(BaseHTTPRequestHandler):
    """Отдаёт страницу 3D-окна и файл модели с localhost."""

    page_bytes: bytes = b""
    model_bytes: bytes | None = None
    vendor_root: str = ""

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def _serve_vendor(self, rel: str) -> None:
        root = Path(self.vendor_root) if self.vendor_root else None
        if root is None:
            self.send_response(404)
            self.end_headers()
            return
        rel = rel.split("?", 1)[0].replace("\\", "/")
        try:
            path = (root / rel).resolve()
            if not path.is_relative_to(root.resolve()) or not path.is_file():
                raise OSError
            data = path.read_bytes()
        except (OSError, ValueError):
            self.send_response(404)
            self.end_headers()
            return
        ctype = (
            "text/javascript; charset=utf-8"
            if path.suffix.lower() == ".js"
            else "application/octet-stream"
        )
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=3600")
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            pass

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/vendor/"):
            self._serve_vendor(self.path[len("/vendor/"):])
            return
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
            try:
                self.wfile.write(data)
            except OSError:
                pass
            return
        self.send_response(404)
        self.end_headers()


class _ModelServer:
    """Маленький HTTP-сервер для 3D-окна (Three.js грузит модель по same-origin)."""

    def __init__(self, model_bytes: bytes | None) -> None:
        handler = type(
            "AvatarHandler",
            (_Handler,),
            {
                "page_bytes": _PAGE_HTML.encode("utf-8"),
                "model_bytes": model_bytes,
                "vendor_root": str(Path(__file__).resolve().parent / "avatar_vendor"),
            },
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
    # второе 3D-окно поверх первого даёт мерцание — запускаем только одно
    if not acquire_3d_lock():
        return 0
    from PySide6.QtCore import QCoreApplication, QUrl
    from PySide6.QtGui import QColor, QCursor
    from PySide6.QtWebEngineWidgets import QWebEngineView

    # на Windows Qt6 WebEngine с WebGL мигает/пропадает при GPU-нагрузке
    # (например, рядом открыт другой 3D-редактор); программный композитинг
    # убирает это, WebGL при этом продолжает работать
    flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
    if "--disable-gpu-compositing" in flags:
        os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = flags.replace(
            "--disable-gpu-compositing", ""
        ).strip()
    # Qt Quick внутри WebEngine на D3D11 не успевает синхронизироваться с Chromium
    # и мерцает даже без движения; с OpenGL этого нет
    os.environ.setdefault("QSG_RHI_BACKEND", "opengl")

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
    # рост персонажа на экране = size пикселей; сцена рассчитана на 1.62 единицы роста.
    # Окно потом подстраивается под фактические габариты фигуры в любой позе.
    ch = max(160, size)
    ppw = ch / 1.62
    h0 = int(math.ceil(2.1798 * ppw))
    window.setMinimumSize(60, 60)
    window.resize(max(120, int(h0 * 0.45)), h0)
    screen = app.screenAt(QCursor.pos()) or app.primaryScreen()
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
    life: dict[str, Any] = {
        "autonomy": bool(autonomy),
        "walk_ok": False,
        "idle": 0.0,
        "sit_k": 0.0,
        "seat_px": 0.0,
        "next_hop": time.monotonic() + random.uniform(25.0, 70.0),
        "hop_goal": None,
        "hop_goal_at": 0.0,
        "follow": False,
        "follow_hop_at": 0.0,
        "chatter": True,
        "fg_seen": 0,
    }
    wanderer = _Wanderer()
    own_pid = os.getpid()
    # небольшой журнал действий 3D-окна (отладка посадки/лазания)
    dlog_path = Path(PROJECT_ROOT) / "data" / "avatar_3d.log"

    def dlog(msg: str) -> None:
        try:
            if dlog_path.exists() and dlog_path.stat().st_size > 200_000:
                dlog_path.unlink()
            with dlog_path.open("a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
        except OSError:
            pass
    # «лавочка»: окно приложения, на кромке которого она сидит/стоит
    perch: dict[str, Any] = {
        "hwnd": None, "dx": 0.0, "stand_since": None, "stand_for": 30.0, "check": 0.0,
        "low": False, "leave_at": 0.0, "miss": 0, "seated": False,
    }
    climb: dict[str, Any] = {"active": False}
    climb_timer = QTimer(window)
    climb_timer.setInterval(16)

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
        follow_act = menu.addAction(
            "Не следовать за мышью" if life["follow"] else "Следовать за мышью"
        )
        chat_act = menu.addAction("Не болтать" if life["chatter"] else "Болтать (реплики)")
        perch_act = None
        if _win32_ready():
            if perch["hwnd"] is not None:
                perch_act = menu.addAction("Слезть с окна")
            else:
                perch_act = menu.addAction("Залезть на окно")
        close_act = menu.addAction("Закрыть")
        chosen = menu.exec(global_pos)
        if chosen is wave_act:
            send_avatar_js("window.wave && window.wave()")
        elif chosen is follow_act:
            set_follow(not life["follow"])
        elif chosen is chat_act:
            life["chatter"] = not life["chatter"]
            send_avatar_js(f"window.setChatter && window.setChatter({'true' if life['chatter'] else 'false'})")
        elif perch_act is not None and chosen is perch_act:
            if perch["hwnd"] is not None:
                end_perch(True, skip=perch["hwnd"], why="menu")
            else:
                plan_hop(force=True)
        elif chosen is walk_act:
            life["autonomy"] = not life["autonomy"]
            wanderer.stop(time.monotonic(), (2.0, 5.0))
        elif chosen is corner_act:
            wanderer.stop(time.monotonic())
            move_to_corner()
        elif chosen is close_act:
            mark_closed()
            request_quit()
            window.close()

    # перетаскивание окна за тело персонажа мышью + гравитация при отпускании
    drag: dict[str, Any] = {"offset": None, "moved": False, "px": 0, "t": 0.0, "vx": 0.0,
                            "gx": 0, "gy": 0, "wx": 0, "wy": 0}
    fall: dict[str, Any] = {"vy": 0.0, "last": 0.0, "target": 0, "air": False, "perch": None}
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

    def clamp_pos(x: int, y: int, y_min: int | None = None) -> tuple[int, int]:
        area = area_rect()
        if area is None:
            return x, y
        x = max(area.x(), min(x, area.x() + area.width() - window.width()))
        ground = area.y() + area.height() - window.height() - 2
        lo = area.y() if y_min is None else min(area.y(), y_min)
        y = max(lo, min(y, ground))
        return x, y

    def send_avatar_js(code: str) -> None:
        try:
            view.page().runJavaScript(code)
        except Exception:  # noqa: BLE001
            pass

    def foot_margin() -> float:
        """Зазор между подошвами и нижним краем окна (0.05 единицы сцены)."""
        return 0.05 * ppw

    def set_follow(on: bool) -> None:
        life["follow"] = bool(on)
        wanderer.boost = 1.5 if on else 1.0
        wanderer.target = None
        wanderer.stop(time.monotonic(), (1.0, 3.0) if on else (4.0, 10.0))
        life["hop_goal"] = None
        send_avatar_js(f"window.setFollow && window.setFollow({'true' if on else 'false'})")

    fg_cache: dict[str, Any] = {
        "t": 0.0, "ok": False, "hwnd": 0, "n": 0, "changed_at": 0.0, "cx": 0.0, "cy": 0.0,
    }

    def fg_refresh() -> None:
        """Окно, в котором сейчас работает пользователь (раз в 0.4 с)."""
        now = time.monotonic()
        if now - fg_cache["t"] < 0.4:
            return
        fg_cache["t"] = now
        res = _foreground_window(own_pid) if _win32_ready() else None
        if res is None:
            fg_cache["ok"] = False
            return
        hwnd, rect = res
        frame = _win32_frame_rect(hwnd) or rect
        if hwnd != fg_cache["hwnd"]:
            fg_cache["hwnd"] = hwnd
            fg_cache["n"] += 1
            fg_cache["changed_at"] = now
        fg_cache["cx"] = (frame.left + frame.right) / 2
        fg_cache["cy"] = frame.top + min(frame.height * 0.35, 180)
        fg_cache["ok"] = True

    # окно облегает фигуру: растёт сразу, сжимается с задержкой (чтобы не дёргалось)
    fit_hist: list[tuple[float, int, int]] = []

    def apply_size(w: int, h: int) -> None:
        old_x, old_y = window.x(), window.y()
        cx = old_x + window.width() / 2
        bottom = old_y + window.height()
        nx, ny = int(round(cx - w / 2)), int(bottom - h)
        window.setGeometry(nx, ny, int(w), int(h))
        view.resize(int(w), int(h))
        if drag["offset"] is not None:
            # окно выросло под фигуру: сдвигаем захват, чтобы тело осталось под курсором
            drag["offset"] += QPoint(old_x - nx, old_y - ny)
            drag["px"] += nx - old_x
            drag["wx"] += nx - old_x
            drag["wy"] += ny - old_y

    def fit_update(bounds: dict[str, Any]) -> None:
        try:
            need_w = int(2 * max(abs(float(bounds["l"])), abs(float(bounds["r"]))) + 14)
            need_h = int(float(bounds["t"]) + 8)
        except (KeyError, TypeError, ValueError):
            return
        now = time.monotonic()
        fit_hist.append((now, need_w, need_h))
        while fit_hist and now - fit_hist[0][0] > 2.5:
            fit_hist.pop(0)
        tw = min(int(3 * ch), max(int(0.5 * ch), max(e[1] for e in fit_hist)))
        th = min(int(2.6 * ch), max(int(0.9 * ch), max(e[2] for e in fit_hist)))
        if fall_timer.isActive() or climb["active"]:
            return
        dragging = drag["offset"] is not None and drag["moved"]
        cw, chh = window.width(), window.height()
        grow = tw > cw or th > chh
        # на кромке и при перетаскивании окно только растёт (иначе фигура дёргается)
        shrink = (
            not dragging and perch["hwnd"] is None and not wanderer.moving
            and (tw < cw - 10 or th < chh - 10)
        )
        if grow or shrink:
            apply_size(tw, th)

    def stand_y(top: int) -> int:
        """Y окна, когда она стоит на кромке с вертикальной координатой ``top``."""
        return int(round(top - window.height() + foot_margin()))

    def seat_px_now() -> float:
        """Высота сиденья над нижним краем окна, px."""
        margin = foot_margin()
        seat = float(life["seat_px"]) if float(life["seat_px"]) > 0 else margin + 0.27 * ch
        return max(margin, seat)

    def perch_y(top: int) -> int:
        """Y окна на кромке: сидя окно опускается так, что ноги свисают перед хозяином."""
        if perch.get("seated"):
            # подъём закончился уже на сиденье — окно не прыгает вверх при посадке
            return seat_y(top)
        margin = foot_margin()
        k = max(0.0, min(1.0, float(life["sit_k"])))
        seat = seat_px_now()
        return int(round(top - window.height() + margin + (seat - margin) * k))

    def seat_y(top: int) -> int:
        """Y окна в позе сидения на кромке (без учёта плавного sit_k)."""
        return int(round(top - window.height() + seat_px_now()))

    def surfaces(min_width: int | None = None) -> list[dict[str, Any]]:
        area = area_rect()
        if area is None or not _win32_ready():
            return []
        wins = _enum_windows(own_pid)
        found = _perch_surfaces(
            wins,
            int(area.y() + 0.12 * ch),
            int(area.y() + area.height() - 0.3 * ch),
            int(0.25 * ch) if min_width is None else min_width,
        )
        for sf in found:
            # над кромкой мало места до верха экрана: стоять нельзя (голова
            # обрезалась бы), можно только сидеть — свесив ноги с кромки
            sf["low"] = sf["y"] < area.y() + 1.05 * ch
        return found

    def pick_landing(cx: float, feet_y: float, skip: int | None) -> dict[str, Any] | None:
        """Кромка, на которую она приземлится: самая высокая из лежащих под ногами."""
        reach = ch * 0.35
        best: dict[str, Any] | None = None
        for sf in surfaces():
            if skip is not None and sf["hwnd"] == skip:
                continue
            if sf["y"] < feet_y - reach or not (sf["left"] <= cx <= sf["right"]):
                continue
            if best is None or sf["y"] < best["y"]:
                best = sf
        return best

    def begin_perch(sf: dict[str, Any]) -> None:
        frame = _host_frame(int(sf["hwnd"]))
        left = frame.left if frame is not None else int(sf["left"])
        perch["hwnd"] = int(sf["hwnd"])
        perch["dx"] = window.x() + window.width() / 2 - left
        perch["miss"] = 0
        perch["stand_since"] = None
        perch["stand_for"] = random.uniform(15.0, 35.0)
        perch["check"] = time.monotonic() + 0.6
        perch["low"] = bool(sf.get("low"))
        # сама с окна не слезает: сидит, пока окно не закроют или её не заберут
        perch["leave_at"] = float("inf")
        wanderer.vel = 0.0
        wanderer.stop(time.monotonic(), (3.0, 9.0))
        low = "true" if perch["low"] else "false"
        dlog(f"begin_perch hwnd={perch['hwnd']} low={low} dx={perch['dx']:.0f}")
        send_avatar_js(f"window.setPerch && window.setPerch('edge', {low})")

    def end_perch(fall_down: bool = True, skip: int | None = None, why: str = "") -> None:
        had = perch["hwnd"] is not None
        if had:
            dlog(f"end_perch hwnd={perch['hwnd']} why={why} fall={fall_down}")
        perch["hwnd"] = None
        perch["seated"] = False
        perch["stand_since"] = None
        if had:
            send_avatar_js("window.setPerch && window.setPerch('floor')")
            if fall_down:
                start_fall(skip)

    def finish_landing() -> None:
        sf = fall.get("perch")
        fall["perch"] = None
        if sf is not None:
            begin_perch(sf)
        else:
            send_avatar_js("window.setPerch && window.setPerch('floor')")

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
        target = int(fall["target"])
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
                finish_landing()
        else:
            window.move(x, int(round(y)))

    fall_timer.timeout.connect(fall_tick)

    def start_fall(skip: int | None = None) -> None:
        x, y = clamp_pos(window.x(), window.y())
        window.move(x, y)
        landing = None
        if _win32_ready():
            landing = pick_landing(
                x + window.width() / 2, y + window.height() - foot_margin(), skip
            )
        if landing is not None:
            target = stand_y(int(landing["y"]))
        else:
            target = ground_y()
        fall["perch"] = landing
        fall["vy"] = 0.0
        fall["last"] = time.monotonic()
        fall["target"] = target
        if y >= target:
            # уже на нужной высоте (или ниже) — просто приземляем с приседом
            window.move(x, target)
            set_falling(False, 0.45)
            fall["air"] = False
            fall_timer.stop()
            finish_landing()
            return
        fall["air"] = True
        set_falling(True)
        fall_timer.start()

    def on_view_event(obj: Any, ev: Any) -> bool:
        et = ev.type()
        if et == QEvent.Type.MouseButtonPress:
            if ev.button() == Qt.MouseButton.LeftButton:
                grabbed_in_air = fall_timer.isActive() or bool(fall["air"])
                fall_timer.stop()
                fall["air"] = False
                fall["vy"] = 0.0
                fall["perch"] = None
                if grabbed_in_air:
                    # схватили в полёте: снимаем позу падения, не роняя тушку
                    set_falling(False, 0.0)
                if climb["active"]:
                    on = "window.setLeap" if climb.get("jump") else "window.setClimb"
                    climb["active"] = False
                    climb_timer.stop()
                    send_avatar_js(f"{on} && {on}(false)")
                    send_avatar_js("window.setFall && window.setFall(false, 0)")
                life["hop_goal"] = None
                wanderer.stop(time.monotonic(), (3.0, 8.0))
                wanderer.vel = 0.0
                cur = QCursor.pos()
                drag["gx"] = cur.x()
                drag["gy"] = cur.y()
                drag["wx"] = window.x()
                drag["wy"] = window.y()
                drag["offset"] = QPoint(cur.x() - window.x(), cur.y() - window.y())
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
                # позиция — по реальному курсору и от точки захвата: события мыши
                # приходят с запозданием и дают дрожание окна при перетаскивании
                cur = QCursor.pos()
                cx, cy = clamp_pos(
                    drag["wx"] + cur.x() - drag["gx"],
                    drag["wy"] + cur.y() - drag["gy"],
                    y_min=int(drag["wy"]),
                )
                if not drag["moved"]:
                    drag["moved"] = True
                    # потащили: только теперь отцепляемся от окна-лавочки
                    end_perch(False, why="grab")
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

    incoming: list[Any] = []
    lock = threading.Lock()

    def read_stdin() -> None:
        try:
            for line in sys.stdin:
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                if "level" in data:
                    try:
                        lvl = max(0.0, min(1.0, float(data.get("level") or 0.0)))
                    except (TypeError, ValueError):
                        lvl = 0.0
                    with lock:
                        incoming.append(("js", f"window.setSpeechLevel && window.setSpeechLevel({lvl:.3f})"))
                    continue
                if "say" in data:
                    raw_say = str(data.get("say") or "")
                    text = json.dumps(raw_say, ensure_ascii=True)
                    cps = float(data.get("cps") or 14.0)
                    dlog(f"say: {raw_say[:60]!r}")
                    with lock:
                        incoming.append(("js", f"window.speakText && window.speakText({text}, {cps:.1f})"))
                    continue
                value = str(data.get("state") or "idle")
                dlog(f"state: {value}")
                with lock:
                    incoming.append(value)
        except Exception:  # noqa: BLE001
            pass
        # родитель закрыл канал — окно больше не нужно
        with lock:
            incoming.append("quit")

    threading.Thread(target=read_stdin, name="avatar-3d-stdin", daemon=True).start()

    poll_count = {"n": 0}

    def poll_stdin() -> None:
        with lock:
            states = incoming[:]
            incoming.clear()
        # громкость приходит часто — из пачки берём только последнюю
        last_level: str | None = None
        for value in states:
            if isinstance(value, tuple):
                if "setSpeechLevel" in value[1]:
                    last_level = value[1]
                else:
                    view.page().runJavaScript(value[1])
                continue
            if value == "quit":
                window.close()
                return
            view.page().runJavaScript(
                f"window.setAvatarState && window.setAvatarState({json.dumps(value)})"
            )
        if last_level is not None:
            view.page().runJavaScript(last_level)
        poll_count["n"] += 1
        push_env()

    def on_env(res: Any) -> None:
        try:
            data = json.loads(res) if isinstance(res, str) else res
            life["walk_ok"] = bool(isinstance(data, dict) and data.get("walkOk"))
            if isinstance(data, dict):
                life["sit_k"] = float(data.get("sitK") or 0.0)
                life["seat_px"] = float(data.get("seatPx") or 0.0)
                if isinstance(data.get("bounds"), dict):
                    fit_update(data["bounds"])
        except (TypeError, ValueError):
            life["walk_ok"] = False

    def push_env() -> None:
        """Отдаёт странице курсор, простой пользователя, скорость ходьбы."""
        try:
            pos = QCursor.pos()
            geo = window.geometry()
            fg_refresh()
            drag["vx"] *= 0.85
            life["idle"] = _user_idle_seconds()
            env = {
                "cx": pos.x() - geo.x(),
                "cy": pos.y() - geo.y(),
                "w": geo.width(),
                "h": geo.height(),
                "inside": bool(geo.contains(pos)),
                "idle": round(life["idle"], 1),
                "motion": round(wanderer.norm(ch), 3),
                "ppw": round(ppw, 3),
                "fg": (
                    {"x": round(fg_cache["cx"] - geo.x()), "y": round(fg_cache["cy"] - geo.y()),
                     "n": fg_cache["n"]}
                    if fg_cache["ok"] else None
                ),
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

    def place_on_perch(frame: Any) -> None:
        w = window.width()
        nx = int(round(frame.left + perch["dx"] - w / 2))
        ny = perch_y(int(frame.top))
        if nx != window.x() or ny != window.y():
            window.move(nx, ny)

    def plan_hop(force: bool = False, prefer: int | None = None) -> None:
        """Выбирает окно, на которое можно запрыгнуть (с пола или с другого окна), и идёт к нему."""
        now = time.monotonic()
        life["next_hop"] = now + random.uniform(30.0, 90.0)
        if not _win32_ready():
            return
        host = _host_frame(int(perch["hwnd"])) if perch["hwnd"] is not None else None
        if host is not None:
            feet = float(host.top)
        else:
            feet = window.y() + window.height() - foot_margin()
        # окна на столбце обычно выше её роста в 2–4 раза — дотягивается до кромки
        reach_up = (7.0 if force else (5.5 if prefer else 4.5)) * ch
        cx = window.x() + window.width() / 2
        cands = []
        for sf in surfaces():
            if prefer is not None and sf["hwnd"] != prefer:
                continue
            if host is not None:
                if sf["hwnd"] == perch["hwnd"] or sf["y"] < feet - reach_up:
                    continue
            elif not (feet - reach_up <= sf["y"] <= feet - 0.3 * ch):
                continue
            cands.append(sf)
        if not cands:
            if force:
                dlog("plan_hop: подходящих кромок нет")
                send_avatar_js("window.shrug && window.shrug()")  # не нашлось, куда залезть
            return
        cands.sort(key=lambda sf: abs((sf["left"] + sf["right"]) / 2 - cx))
        sf = cands[0] if (force or prefer is not None) else random.choice(cands[:3])
        dlog(f"plan_hop: цель hwnd={sf['hwnd']} y={sf['y']} x={sf['left']}..{sf['right']}")
        life["hop_goal"] = sf
        life["hop_goal_at"] = now
        send_avatar_js("window.standUp && window.standUp()")
        span = sf["right"] - sf["left"]
        if host is None and not (sf["left"] + 0.1 * span <= cx <= sf["right"] - 0.1 * span):
            # сначала подходит к окну
            centre = (sf["left"] + sf["right"]) / 2
            area = area_rect()
            goal = centre - window.width() / 2
            if area is not None:
                goal = max(area.x(), min(goal, area.x() + area.width() - window.width()))
            wanderer.target = goal

    def start_climb(sf: dict[str, Any]) -> None:
        """Начинает залезать на кромку окна: карабкается по краю, пока не заберётся."""
        now = time.monotonic()
        life["hop_goal"] = None
        hwnd = int(sf["hwnd"])
        frame = _host_frame(hwnd)
        if frame is None:
            dlog(f"start_climb: окно hwnd={hwnd} пропало")
            return
        w = window.width()
        cx = window.x() + w / 2
        span = max(1, frame.right - frame.left)
        dx = max(0.08 * span, min(cx - frame.left, 0.92 * span))
        # на сколько пикселей ниже кромки она сейчас: при движении окна эта разница сохраняется
        rise = max(0.0, -(stand_y(int(frame.top)) - window.y()))
        # в конце подъёма окно встаёт сразу в позу сидения: тело не уезжает за верх экрана
        off0 = seat_y(int(frame.top)) - window.y()
        # низкое окно (кромка не выше её роста): можно просто запрыгнуть, без долгого подъёма
        jumping = rise <= 0.85 * ch
        dlog(f"start_climb hwnd={hwnd} jump={jumping} rise={rise:.0f} dx={dx:.0f} top={frame.top}")
        wanderer.vel = 0.0
        wanderer.target = None
        if jumping:
            climb.update(
                active=True, jump=True, t0=now, hwnd=hwnd, dx=dx, off0=off0,
                dur=0.42 + 0.28 * math.sqrt(rise / max(1.0, ch)),
                peak=max(0.14 * ch, 0.22 * rise),
            )
            send_avatar_js("window.setLeap && window.setLeap(true)")
        else:
            climb.update(
                active=True, jump=False, t0=now, hwnd=hwnd, dx=dx, off0=off0,
                dur=1.3 + 0.5 * math.sqrt(rise / max(1.0, ch)),
                peak=0.0,
            )
            send_avatar_js("window.setClimb && window.setClimb(true)")
        climb_timer.start()

    def climb_tick() -> None:
        if not climb["active"]:
            climb_timer.stop()
            return
        hwnd = int(climb["hwnd"])
        jumping = bool(climb.get("jump"))
        off_fn = f"window.{'setLeap' if jumping else 'setClimb'}"
        frame = _host_frame(hwnd)
        if frame is None:
            # окно исчезло/свернулось, пока она лезла — падает
            dlog(f"climb: окно hwnd={hwnd} пропало — падаю")
            climb["active"] = False
            climb_timer.stop()
            send_avatar_js(f"{off_fn} && {off_fn}(false)")
            start_fall()
            return
        w = window.width()
        span = max(1, frame.right - frame.left)
        dx = max(0.08 * span, min(float(climb["dx"]), 0.92 * span))
        u = (time.monotonic() - climb["t0"]) / climb["dur"]
        k = min(1.0, u)
        k = k * k * (3 - 2 * k)
        # цель каждый тик берётся от текущего положения окна: если его двигают, она лезет за ним
        y = seat_y(int(frame.top)) - float(climb["off0"]) * (1.0 - k)
        x = frame.left + dx - w / 2
        if jumping:
            # короткая дуга прыжка
            y -= 4.0 * float(climb.get("peak") or 0.0) * k * (1.0 - k)
        else:
            x += math.sin(k * math.pi * 3.0) * 0.015 * ch * (1.0 - abs(2 * k - 1))
        if u >= 1.0:
            climb["active"] = False
            climb_timer.stop()
            send_avatar_js(f"{off_fn} && {off_fn}(false)")
            area = area_rect()
            low = area is not None and frame.top < area.y() + 1.05 * ch
            nx = int(round(frame.left + dx - w / 2))
            ny = seat_y(int(frame.top))
            if nx != window.x() or ny != window.y():
                window.move(nx, ny)
            dlog(f"climb: финиш hwnd={hwnd} top={frame.top} low={low} jump={jumping}")
            perch["seated"] = True
            fall["perch"] = {
                "hwnd": hwnd, "y": int(frame.top), "left": int(frame.left),
                "right": int(frame.right), "low": bool(low),
            }
            finish_landing()
            return
        if not jumping:
            send_avatar_js(f"window.setClimbK && window.setClimbK({k:.3f})")
        window.move(int(round(x)), int(round(y)))

    climb_timer.timeout.connect(climb_tick)

    def follow_step(now: float, frame: Any, on_floor: bool) -> None:
        """Идёт за курсором; если курсор над окном — запрыгивает на него, если ушёл — слезает."""
        cur = QCursor.pos()
        w = window.width()
        cx = window.x() + w / 2
        feet = window.y() + window.height() - foot_margin()
        standoff = 0.55 * ch
        wanderer.next_at = max(wanderer.next_at, now + 3.0)
        if frame is None:
            if on_floor and cur.y() < feet - 0.9 * ch and life["walk_ok"] and now >= float(life["follow_hop_at"]):
                life["follow_hop_at"] = now + 2.0
                ups = [
                    sf for sf in surfaces()
                    if sf["left"] - 0.2 * ch <= cur.x() <= sf["right"] + 0.2 * ch
                    and feet - 6 * ch <= sf["y"] <= feet - 0.3 * ch and sf["y"] >= cur.y() - 0.3 * ch
                ]
                if ups:
                    sf = min(ups, key=lambda s_: s_["y"] - cur.y())
                    life["hop_goal"] = sf
                    life["hop_goal_at"] = now
                    span = sf["right"] - sf["left"]
                    centre = min(max(cur.x(), sf["left"] + 0.15 * span), sf["right"] - 0.15 * span)
                    wanderer.target = centre - w / 2
                    return
            lo_b, hi_b = None, None
        else:
            lo_b = frame.left + 0.08 * frame.width
            hi_b = frame.right - 0.08 * frame.width
            gone = (
                cur.x() < frame.left - 0.2 * ch or cur.x() > frame.right + 0.2 * ch
                or cur.y() > frame.bottom + 0.2 * ch
            )
            if gone and now >= float(life["follow_hop_at"]) and not perch["low"]:
                life["follow_hop_at"] = now + 2.0
                end_perch(True, skip=int(perch["hwnd"]), why="follow_gone")
                return
        want = float(cur.x())
        if lo_b is not None and hi_b is not None:
            want = min(max(want, lo_b), hi_b)
        dx = want - cx
        if abs(dx) > standoff:
            goal = want - math.copysign(standoff, dx) - w / 2
            area = area_rect()
            if area is not None and frame is None:
                goal = max(area.x(), min(goal, area.x() + area.width() - w))
            wanderer.target = goal
        elif abs(dx) < 0.8 * standoff and wanderer.target is not None and abs(wanderer.vel) < 30:
            wanderer.target = None

    def walk_tick() -> None:
        now = time.monotonic()
        dt = max(0.001, min(0.05, now - walk_state["last"]))
        walk_state["last"] = now
        busy = drag["offset"] is not None or fall_timer.isActive() or climb["active"]
        area = area_rect()
        if area is None:
            return
        geo = window.geometry()
        pos = QCursor.pos()
        # близко = курсор рядом с самой фигурой, а не с пустыми краями окна
        cxw = geo.x() + geo.width() / 2
        bottom = geo.y() + geo.height()
        nb_x = max(cxw - 0.30 * ch - pos.x(), 0.0, pos.x() - (cxw + 0.30 * ch))
        nb_y = max(bottom - 1.85 * ch - pos.y(), 0.0, pos.y() - bottom)
        near = math.hypot(nb_x, nb_y) < 0.35 * ch
        frame = _host_frame(int(perch["hwnd"])) if perch["hwnd"] is not None else None
        if perch["hwnd"] is not None and frame is None:
            return  # окно-лавочку потеряли: разберётся perch_tick
        on_floor = geo.y() >= ground_y() - 3
        hopping = life["hop_goal"] is not None
        following = bool(life["follow"])
        # по кромке окна не гуляет: только идёт к цели подъёма или за курсором
        allowed = bool(
            (life["autonomy"] or hopping or following) and life["walk_ok"] and not busy
            and (on_floor or (frame is not None and (following or hopping)))
        )
        if following and not busy and not hopping:
            follow_step(now, frame, on_floor)
            hopping = life["hop_goal"] is not None
        if frame is not None:
            left_b = float(frame.left + 0.08 * frame.width - geo.width() / 2)
            right_b = float(frame.right - 0.08 * frame.width + geo.width() / 2)
        else:
            left_b, right_b = float(area.x()), float(area.x() + area.width())
        new_x = wanderer.update(
            now, dt, float(geo.x()), float(geo.width()), float(ch),
            left_b, right_b, allowed, (not near) or hopping or following,
        )
        if wanderer.moving and not busy:
            nx = int(round(new_x))
            if frame is not None:
                perch["dx"] = nx + geo.width() / 2 - frame.left
                place_on_perch(frame)
            elif nx != geo.x():
                window.move(nx, ground_y())
        # подъём на окно: идёт к кромке, цель всё время обновляется (окно могут двигать)
        goal = life["hop_goal"]
        if goal is not None and not busy:
            fresh = [sf for sf in surfaces() if sf["hwnd"] == goal["hwnd"]]
            if not fresh:
                # окно-цель пропало или уехало
                life["hop_goal"] = None
                if frame is not None:
                    send_avatar_js("window.sitDown && window.sitDown()")
                wanderer.target = None
            elif now - float(life["hop_goal_at"]) > 45.0:
                life["hop_goal"] = None
                if frame is not None:
                    send_avatar_js("window.sitDown && window.sitDown()")
            elif frame is not None:
                if life["walk_ok"]:
                    start_climb(fresh[0])
                else:
                    life["hop_goal"] = fresh[0]
            else:
                sf = fresh[0]
                life["hop_goal"] = sf
                span = sf["right"] - sf["left"]
                cx = window.x() + window.width() / 2
                if sf["left"] <= cx <= sf["right"]:
                    # уже под кромкой — лезет
                    if life["walk_ok"]:
                        start_climb(sf)
                    elif now - float(life.get("dbg_wait", 0.0)) > 2.0:
                        life["dbg_wait"] = now
                        dlog(f"goal: под окном hwnd={sf['hwnd']} y={sf['y']} жду walk_ok (sit_k={life['sit_k']})")
                elif life["walk_ok"]:
                    # идёт к середине кромки; окно двигают — новая цель
                    centre = (sf["left"] + sf["right"]) / 2
                    goal_x = centre - window.width() / 2
                    if abs(goal_x - wanderer.x) > 4.0:
                        wanderer.target = goal_x
                        life["hop_goal_at"] = now
        elif (
            life["autonomy"] and life["walk_ok"] and not busy and frame is None and on_floor
            and not near and goal is None and not following
            and now >= float(life["next_hop"])
        ):
            plan_hop()
        # держится рядом с тем окном, в котором работает пользователь
        if (
            life["autonomy"] and not following and not busy and life["hop_goal"] is None
            and fg_cache["ok"] and fg_cache["n"] != life["fg_seen"]
            and now - float(fg_cache["changed_at"]) > 3.0
        ):
            life["fg_seen"] = fg_cache["n"]
            if (
                fg_cache["hwnd"] != perch["hwnd"] and random.random() < 0.6 and life["walk_ok"]
                and (frame is not None or on_floor)
            ):
                plan_hop(prefer=int(fg_cache["hwnd"]))

    def perch_tick() -> None:
        """Держит её на кромке окна, пока окно двигают; роняет, если окна не стало."""
        hwnd = perch["hwnd"]
        if hwnd is None or drag["offset"] is not None or fall_timer.isActive() or climb["active"]:
            return
        now = time.monotonic()
        frame = _host_frame(int(hwnd))
        area = area_rect()
        # окно на миг пропало (свёртка, перерисовка) — падаем только если это надолго
        bad = frame is None or area is None
        if not bad and (frame.top < area.y() + 0.1 * ch or frame.top > area.y() + area.height() - 0.3 * ch):
            bad = True
        if bad:
            perch["miss"] = int(perch.get("miss", 0)) + 1
            if perch["miss"] >= 6:
                end_perch(True, skip=int(hwnd), why="host_gone")
            return
        perch["miss"] = 0
        low = frame.top < area.y() + 1.05 * ch
        if low != perch["low"]:
            perch["low"] = low
            send_avatar_js(f"window.setPerch && window.setPerch('edge', {'true' if low else 'false'})")
        perch["dx"] = max(0.06 * frame.width, min(float(perch["dx"]), 0.94 * frame.width))
        # окно-лавочку накрыли другим окном в том месте, где она сидит — падает
        spot_x = int(round(frame.left + float(perch["dx"])))
        spot_y = int(round(frame.top + 4))
        under = _window_under_point(spot_x, spot_y, own_pid)
        if under is not None and int(under[0]) != int(hwnd):
            end_perch(True, skip=int(hwnd), why="occluded")
            return
        place_on_perch(frame)
        # посидела/постояла на кромке — спрыгивает сама
        if now >= float(perch["leave_at"]):
            end_perch(True, skip=int(hwnd), why="leave_at")
            return
        if life["sit_k"] < 0.1 and life["walk_ok"]:
            if perch["stand_since"] is None:
                perch["stand_since"] = now
            elif (life["autonomy"] and not life["follow"] and life["hop_goal"] is None
                  and now - float(perch["stand_since"]) > float(perch["stand_for"])):
                end_perch(True, skip=int(hwnd), why=f"stand_for sit_k={life['sit_k']}")
        else:
            perch["stand_since"] = None

    walk_timer = QTimer(window)
    walk_timer.setInterval(16)
    walk_timer.setTimerType(Qt.TimerType.PreciseTimer)
    walk_timer.timeout.connect(walk_tick)
    walk_timer.start()

    perch_timer = QTimer(window)
    perch_timer.setInterval(50)
    perch_timer.timeout.connect(perch_tick)
    perch_timer.start()

    poller = QTimer(window)
    poller.setInterval(40)
    poller.timeout.connect(poll_stdin)
    poller.start()

    def cleanup() -> None:
        poller.stop()
        walk_timer.stop()
        perch_timer.stop()
        climb_timer.stop()
        server.stop()
        release_3d_lock()
        try:
            request_quit()
        except Exception:  # noqa: BLE001
            pass

    app.aboutToQuit.connect(cleanup)
    window.show()
    view.show()
    attach_proxy()
    code = app.exec()
    server.stop()
    release_3d_lock()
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
            "1" if bool(cfg.autonomy) else "0",
        ]
        # без pythonw у дочернего процесса появилось бы окно консоли
        proc.setProgram(windowless_python())
        proc.setArguments(args)
        # логи Chromium/WebEngine никто не читает — иначе канал переполнится
        proc.setStandardOutputFile(QProcess.nullDevice())
        proc.setStandardErrorFile(QProcess.nullDevice())
        proc.finished.connect(self._on_process_finished)
        proc.start()
        if not proc.waitForStarted(2000):
            return False
        self._process = proc
        self._mode = "3d"
        self._send_3d(self._state)
        return True

    def _on_process_finished(self, *_args: Any) -> None:
        """3D-окно закрылось само (креш или меню): будим демон, GUI решит, что делать."""
        if self._process is None:
            return
        self._process = None
        logger.warning("Аватар 3D: процесс окна завершился.")
        try:
            request_quit()
        except Exception:  # noqa: BLE001
            pass

    def _send_3d(self, state: str) -> None:
        self._send_json({"state": state})

    def _send_json(self, payload: dict[str, Any]) -> None:
        proc = self._process
        if proc is None:
            return
        try:
            proc.write((json.dumps(payload, ensure_ascii=True) + "\n").encode("utf-8"))
        except Exception:  # noqa: BLE001
            pass

    def say(self, text: str) -> None:
        """Текст озвучки: персонаж двигает губами по буквам."""
        if self._window is not None:
            self._window.say(text)
        self._send_json({"say": text, "cps": 14.0})

    def set_level(self, level: float) -> None:
        """Реальная громкость озвучки 0..1 (если её присылает TTS)."""
        if self._window is not None:
            self._window.set_level(level)
        self._send_json({"level": round(float(level), 3)})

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
        self._paused_by_game = False
        self._timer: QTimer | None = None

    @property
    def active(self) -> bool:
        return bool(self._active and lock_pid() is not None)

    @property
    def paused_by_game(self) -> bool:
        """Аватар не запущен, потому что включён игровой режим."""
        return bool(self._paused_by_game)

    def start(self, cfg: AvatarConfig) -> None:
        """Включает окно персонажа, если включено в настройках."""
        self.cfg = cfg
        self._state = "idle"
        if not cfg.enabled:
            self.stop()
            return
        try:
            from nemus.core import game_mode

            if game_mode.is_active():
                # в игровом режиме окно не запускаем
                self._active = False
                self._paused_by_game = True
                return
        except Exception:  # noqa: BLE001
            pass
        clear_quit()
        clear_closed_marker()
        if not ensure_process():
            logger.warning("Аватар: не удалось запустить окно персонажа.")
            self._active = False
            return
        self._active = True
        self._paused_by_game = False
        write_state(self._state)
        if self._timer is None:
            self._timer = QTimer(self.parent) if self.parent is not None else QTimer()
            self._timer.setInterval(2500)
            self._timer.timeout.connect(self._heartbeat)
        self._timer.start()

    def restart(self, cfg: AvatarConfig) -> None:
        """Перезапускает окно, чтобы применились новые настройки."""
        self.stop()
        self.start(cfg)

    def _heartbeat(self) -> None:
        if not self._active:
            return
        if lock_pid() is None:
            try:
                from nemus.core import game_mode

                if game_mode.is_active():
                    # игровой режим сам остановил аватар — не перезапускаем
                    return
            except Exception:  # noqa: BLE001
                pass
            if take_closed_marker():
                logger.info("Аватар: окно закрыто пользователем.")
                self._active = False
                if self._timer is not None:
                    self._timer.stop()
                return
            logger.warning("Аватар: окно пропало — перезапускаю.")
            if ensure_process():
                write_state(self._state)
                return
            self._active = False
            if self._timer is not None:
                self._timer.stop()
            return
        write_state(self._state)

    def say(self, text: str) -> None:
        """Сообщает окну персонажа, что сейчас будут озвучивать этот текст."""
        if self._active:
            write_say(text)

    def set_speech_level(self, level: float) -> None:
        """Громкость озвучки 0..1 — вызывать из цикла воспроизведения TTS (~20 раз/с)."""
        if self._active:
            write_level(level)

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
    clear_quit()
    clear_closed_marker()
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
    last_say = read_say()[0]
    last_level = -1.0
    timer = QTimer()
    level_timer = QTimer()

    def poll_level() -> None:
        nonlocal last_level
        if last_state != "speaking":
            if last_level > 0.0:
                last_level = 0.0
                host.set_level(0.0)
            return
        level = read_level()
        if abs(level - last_level) >= 0.01:
            last_level = level
            host.set_level(level)

    level_timer.timeout.connect(poll_level)
    level_timer.setInterval(40)
    level_timer.start()

    def poll() -> None:
        nonlocal last_state, last_say
        if quit_requested():
            clear_quit()
            timer.stop()
            level_timer.stop()
            host.stop()
            app.quit()
            return
        current = read_state()
        if current == "quit":
            timer.stop()
            level_timer.stop()
            host.stop()
            app.quit()
            return
        say_id, say_text = read_say()
        if say_id != last_say:
            last_say = say_id
            host.say(say_text)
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