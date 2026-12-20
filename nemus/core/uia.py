"""Чтение интерфейса Windows через UI Automation (UIA).

Вместо скриншота в Vision-модель отдаём имена кнопок, полей и списков
активного окна — это дешевле по токенам и точнее по координатам.
Используется ``comtypes`` (уже в зависимостях проекта), без установки
дополнительных пакетов.

Предохранители:

* :func:`focused_is_password` — если фокус в поле пароля, снимок экрана не
  делается (пароль не может уйти в облако даже картинкой);
* :func:`emergency_escape_pressed` — двойное нажатие Esc за 1.5 секунды
  считается аварийной остановкой автоматизации.
"""

from __future__ import annotations

import ctypes
import platform
import sys
import threading
import time
from typing import Any

_WINDOWS = platform.system() == "Windows"

#: ControlType UIA → короткое имя для модели
_CONTROL_TYPES: dict[int, str] = {
    50000: "button",
    50002: "checkbox",
    50003: "combobox",
    50004: "edit",
    50005: "link",
    50007: "listitem",
    50009: "menu",
    50011: "menuitem",
    50013: "radio",
    50015: "slider",
    50016: "spinner",
    50019: "tab",
    50024: "treeitem",
    50029: "dataitem",
    50030: "document",
    50031: "splitbutton",
    50017: "statusbar",
    50033: "pane",
    50034: "header",
}
#: какие типы полезны для управления (остальные не тратят токены)
_INTERACTIVE_TYPES = frozenset(
    {
        "button",
        "checkbox",
        "combobox",
        "edit",
        "link",
        "listitem",
        "menuitem",
        "radio",
        "slider",
        "spinner",
        "tab",
        "treeitem",
        "dataitem",
        "splitbutton",
        "document",
    }
)

_local = threading.local()
_esc_presses: list[float] = []
_esc_lock = threading.Lock()


class _UiError(RuntimeError):
    pass


def _co_init() -> None:
    if not _WINDOWS:
        raise _UiError("UI Automation доступен только на Windows.")
    try:
        import comtypes

        comtypes.CoInitialize()
    except Exception:  # noqa: BLE001
        pass


def _get_uia() -> Any:
    uia = getattr(_local, "uia", None)
    if uia is not None:
        return uia
    _co_init()
    import comtypes
    import comtypes.client as cc

    module = cc.GetModule("UIAutomationCore.dll")
    uia = comtypes.CoCreateInstance(
        module.CUIAutomation._reg_clsid_, interface=module.IUIAutomation
    )
    _local.module = module
    _local.uia = uia
    return uia


def available() -> bool:
    if not _WINDOWS:
        return False
    try:
        _get_uia()
        return True
    except Exception:  # noqa: BLE001
        return False


def _foreground_hwnd() -> int:
    try:
        return int(ctypes.windll.user32.GetForegroundWindow())
    except Exception:  # noqa: BLE001
        return 0


def _title(hwnd: int) -> str:
    try:
        user32 = ctypes.windll.user32
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value.strip()
    except Exception:  # noqa: BLE001
        return ""


def _load_typed_rect(rect: Any) -> tuple[int, int, int, int]:
    return (
        int(getattr(rect, "left", 0)),
        int(getattr(rect, "top", 0)),
        int(getattr(rect, "right", 0)),
        int(getattr(rect, "bottom", 0)),
    )


def foreground_elements(limit: int = 60, hwnd: int | None = None) -> list[dict[str, Any]]:
    """Интерактивные элементы активного окна: имя, тип, центр, фокус."""
    uia = _get_uia()
    target = hwnd or _foreground_hwnd()
    if not target:
        return []
    try:
        root = uia.ElementFromHandle(target)
        condition = uia.CreateTrueCondition()
        found = root.FindAll(4, condition)  # TreeScope_Descendants
    except Exception as exc:  # noqa: BLE001
        raise _UiError(f"UIA: не удалось прочитать окно: {exc}") from exc
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int, int]] = set()
    try:
        count = int(found.Length)
    except Exception:  # noqa: BLE001
        return []
    for index in range(min(count, 400)):
        if len(items) >= limit:
            break
        try:
            element = found.GetElement(index)
            kind = _CONTROL_TYPES.get(int(element.CurrentControlType or 0), "")
            if kind not in _INTERACTIVE_TYPES:
                continue
            name = str(element.CurrentName or "").strip()
            if not name or len(name) > 120:
                continue
            left, top, right, bottom = _load_typed_rect(element.CurrentBoundingRectangle)
            width, height = right - left, bottom - top
            if width < 2 or height < 2:
                continue
            if right <= 0 or bottom <= 0:
                continue
            cx, cy = (left + right) // 2, (top + bottom) // 2
            key = (kind, name.lower(), cx // 8, cy // 8)
            if key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "kind": kind,
                    "name": name,
                    "cx": cx,
                    "cy": cy,
                    "rect": [left, top, right, bottom],
                    "password": bool(element.CurrentIsPassword),
                    "focused": bool(element.CurrentHasKeyboardFocus),
                }
            )
        except Exception:  # noqa: BLE001
            continue
    return items


def describe_foreground(limit: int = 60) -> str:
    """Текст для модели: список элементов активного окна через UIA."""
    try:
        hwnd = _foreground_hwnd()
        title = _title(hwnd)
        items = foreground_elements(limit=limit, hwnd=hwnd)
    except Exception as exc:  # noqa: BLE001
        return f"UI Automation недоступен: {exc}"
    if not items:
        return "UI Automation: интерактивных элементов в активном окне не найдено."
    lines = [f"Элементы интерфейса (UI Automation), окно «{title}»:"]
    for index, item in enumerate(items, 1):
        focus = " *фокус*" if item["focused"] else ""
        lines.append(
            f"  {index}. [{item['kind']}] «{item['name']}» → ({item['cx']}, {item['cy']}){focus}"
        )
    lines.append(
        "Нажать элемент можно: control_screen(action='click_uia', text='имя кнопки')."
    )
    return "\n".join(lines)


def find_element(name: str, kind: str = "", limit: int = 150) -> dict[str, Any] | None:
    """Ищет элемент по имени (точное совпадение, затем вхождение)."""
    needle = (name or "").strip().lower()
    if not needle:
        return None
    try:
        items = foreground_elements(limit=limit)
    except Exception:  # noqa: BLE001
        return None
    best: dict[str, Any] | None = None
    for item in items:
        if kind and item["kind"] != kind:
            continue
        label = item["name"].lower()
        if label == needle:
            return item
        if needle in label and (best is None or len(label) < len(best["name"])):
            best = item
    return best


def focused_is_password() -> bool:
    """True, если клавиатурный фокус сейчас в поле пароля."""
    if not _WINDOWS:
        return False
    try:
        uia = _get_uia()
        focused = uia.GetFocusedElement()
        if focused is not None and bool(focused.CurrentIsPassword):
            return True
    except Exception:  # noqa: BLE001
        pass
    # запасной путь: любое поле пароля в активном окне с фокусом
    try:
        for item in foreground_elements(limit=200):
            if item.get("password") and item.get("focused"):
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def password_field_active() -> bool:
    """True, если в активном окне есть поле пароля (без проверки фокуса)."""
    if not _WINDOWS:
        return False
    try:
        return any(item.get("password") for item in foreground_elements(limit=200))
    except Exception:  # noqa: BLE001
        return False


def emergency_escape_pressed(window_s: float = 1.5) -> bool:
    """Двойное нажатие Esc за ``window_s`` секунд — аварийная остановка."""
    if not _WINDOWS:
        return False
    try:
        pressed = bool(ctypes.windll.user32.GetAsyncKeyState(0x1B) & 0x0001)
    except Exception:  # noqa: BLE001
        return False
    if not pressed:
        return False
    now = time.monotonic()
    with _esc_lock:
        _esc_presses.append(now)
        while _esc_presses and now - _esc_presses[0] > window_s:
            _esc_presses.pop(0)
        return len(_esc_presses) >= 2


def reset_escape() -> None:
    with _esc_lock:
        _esc_presses.clear()


__all__ = [
    "available",
    "describe_foreground",
    "emergency_escape_pressed",
    "find_element",
    "focused_is_password",
    "foreground_elements",
    "password_field_active",
    "reset_escape",
]
