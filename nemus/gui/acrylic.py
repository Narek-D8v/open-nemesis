"""Нативное размытие фона окна (акрил) для Windows 10/11.

Использует недокументированный ``SetWindowCompositionAttribute``: окно
становится полупрозрачным, а DWM размывает то, что под ним. Если Windows
не поддерживает эффект (или мы не на Windows), функции возвращают False,
и тема работает как обычная тёмная палитра.
"""

from __future__ import annotations

import ctypes
import sys

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QWidget

_ACCENT_DISABLED = 0
_ACCENT_ENABLE_ACRYLICBLURBEHIND = 4
_WCA_ACCENT_POLICY = 19

#: тонировка DWM почти нулевая (0xAABBGGRR): плотность фона задаёт только QSS,
#: иначе ползунок прозрачности упирается во второй, неизменный слой
_GRADIENT_COLOR = 0x01202020

# Windows 11 22H2+: официальный системный акрил
_WIN11_BACKDROP_BUILD = 22621
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_SYSTEMBACKDROP_TYPE = 38
_DWMSBT_NONE = 1
_DWMSBT_TRANSIENTWINDOW = 3


class _Margins(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_int),
        ("right", ctypes.c_int),
        ("top", ctypes.c_int),
        ("bottom", ctypes.c_int),
    ]


class _AccentPolicy(ctypes.Structure):
    _fields_ = [
        ("AccentState", ctypes.c_uint),
        ("AccentFlags", ctypes.c_uint),
        ("GradientColor", ctypes.c_uint),
        ("AnimationId", ctypes.c_uint),
    ]


class _CompositionAttribData(ctypes.Structure):
    _fields_ = [
        ("Attribute", ctypes.c_int),
        ("Data", ctypes.c_void_p),
        ("SizeOfData", ctypes.c_size_t),
    ]


def _hwnd(window: QWidget) -> int:
    try:
        return int(window.winId())
    except Exception:  # noqa: BLE001 — окно ещё не создано
        return 0


def _set_policy(hwnd: int, policy: _AccentPolicy) -> bool:
    user32 = ctypes.windll.user32
    data = _CompositionAttribData(
        _WCA_ACCENT_POLICY,
        ctypes.cast(ctypes.pointer(policy), ctypes.c_void_p),
        ctypes.sizeof(policy),
    )
    try:
        return bool(user32.SetWindowCompositionAttribute(ctypes.c_void_p(hwnd), ctypes.byref(data)))
    except Exception:  # noqa: BLE001 — старые версии Windows
        return False


def _use_system_backdrop(window: QWidget) -> bool:
    """Системный акрил есть на Win11 22H2+ и требует обычной рамки окна."""
    frameless = bool(window.windowFlags() & Qt.WindowType.FramelessWindowHint)
    return sys.getwindowsversion().build >= _WIN11_BACKDROP_BUILD and not frameless


def _set_backdrop(hwnd: int, enabled: bool) -> bool:
    """Включает или выключает системный акрил через DWM."""
    try:
        dwmapi = ctypes.windll.dwmapi
        handle = ctypes.c_void_p(hwnd)

        def set_attr(attribute: int, value: int) -> int:
            data = ctypes.c_int(value)
            return dwmapi.DwmSetWindowAttribute(
                handle, attribute, ctypes.byref(data), ctypes.sizeof(data)
            )

        side = -1 if enabled else 0  # -1: растянуть эффект на всё окно
        margins = _Margins(side, side, side, side)
        if dwmapi.DwmExtendFrameIntoClientArea(handle, ctypes.byref(margins)):
            return False
        set_attr(_DWMWA_USE_IMMERSIVE_DARK_MODE, 1)
        kind = _DWMSBT_TRANSIENTWINDOW if enabled else _DWMSBT_NONE
        return set_attr(_DWMWA_SYSTEMBACKDROP_TYPE, kind) == 0
    except (AttributeError, OSError):
        return False


def is_supported() -> bool:
    """Есть ли смысл пробовать акрил в текущем окружении."""
    if sys.platform != "win32":
        return False
    app = QApplication.instance()
    if app is not None and app.platformName() == "offscreen":
        return False
    return True


def apply_accent(window: QWidget, enabled: bool) -> bool:
    """Включает или выключает акриловое размытие у окна."""
    if not is_supported():
        return False
    if enabled:
        # на видимом окне Qt не умеет включать прозрачность: будет системный фон
        if window.isVisible():
            return False
        # важно до первого winId(): иначе Qt создаст окно без прозрачности
        window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    hwnd = _hwnd(window)
    if not hwnd:
        if enabled:
            window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        return False
    modern = _use_system_backdrop(window)
    if enabled:
        if modern:
            ok = _set_backdrop(hwnd, True)
        else:
            ok = _set_policy(
                hwnd,
                _AccentPolicy(
                    _ACCENT_ENABLE_ACRYLICBLURBEHIND, 2, _GRADIENT_COLOR, 0
                ),
            )
        if not ok:
            window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        return ok
    window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
    if modern:
        _set_backdrop(hwnd, False)
    else:
        _set_policy(hwnd, _AccentPolicy(_ACCENT_DISABLED, 0, 0, 0))
    return True


__all__ = ["apply_accent", "is_supported"]
