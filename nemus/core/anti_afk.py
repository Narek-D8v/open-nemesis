"""Анти-АФК Немуси через Windows API.

Два режима:
* ``display`` — ``SetThreadExecutionState`` не даёт Windows выключить экран и
  уйти в сон;
* ``input`` — ``SendInput`` раз в интервал делает микросдвиг мыши на 1 px и
  сразу обратно (для игр и клиентов, где важен ввод);
* ``both`` — оба режима вместе.

Поток отдельный: состояние сна привязано к потоку Windows, и при остановке
он гарантированно возвращает ``ES_CONTINUOUS``.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import random
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from nemus.utils.logger import logger

_WINDOWS = platform.system() == "Windows"

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

_MOUSEEVENTF_MOVE = 0x0001
_INPUT_MOUSE = 0


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = (
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_void_p),
    )


class _INPUTUNION(ctypes.Union):
    _fields_ = (("mi", _MOUSEINPUT),)


class _INPUT(ctypes.Structure):
    _fields_ = (
        ("type", ctypes.c_ulong),
        ("u", _INPUTUNION),
    )


_lock = threading.Lock()
_state_lock = threading.Lock()
_thread: threading.Thread | None = None
_stop_event: threading.Event | None = None
_overlay_proc: subprocess.Popen[bytes] | None = None
_active = False
_mode = ""
_next_tick = 0.0

_MODE_LABELS = {
    "display": "экран",
    "input": "ввод",
    "both": "экран и ввод",
}


def normalize_mode(mode: str) -> str:
    value = str(mode or "both").strip().lower()
    return value if value in _MODE_LABELS else "both"


def next_delay(
    interval_sec: float, jitter_sec: float, rng: Any = None
) -> float:
    """Случайная пауза до следующего микросдвига (секунды)."""
    try:
        interval = max(1.0, float(interval_sec or 60))
    except (TypeError, ValueError):
        interval = 60.0
    try:
        jitter = max(0.0, float(jitter_sec or 0))
    except (TypeError, ValueError):
        jitter = 0.0
    if jitter <= 0:
        return interval
    source = rng or random
    return max(1.0, interval + source.uniform(-jitter, jitter))


def window_matches(title: str, substring: str) -> bool:
    """Подходит ли заголовок активного окна под фильтр."""
    needle = (substring or "").strip().lower()
    if not needle:
        return True
    return needle in (title or "").lower()


def _foreground_title() -> str:
    if not _WINDOWS:
        return ""
    try:
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(ctypes.c_void_p(hwnd))
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(ctypes.c_void_p(hwnd), buffer, length + 1)
        return buffer.value
    except Exception:  # noqa: BLE001
        return ""


def _set_execution_state(keep_awake: bool) -> bool:
    if not _WINDOWS:
        return False
    flags = (
        ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
        if keep_awake
        else ES_CONTINUOUS
    )
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.SetThreadExecutionState.argtypes = [ctypes.c_ulong]
        kernel32.SetThreadExecutionState.restype = ctypes.c_ulong
        return bool(kernel32.SetThreadExecutionState(flags))
    except Exception:  # noqa: BLE001
        logger.debug("Анти-АФК: SetThreadExecutionState не сработал", exc_info=True)
        return False


def _send_micro_move() -> bool:
    """Микросдвиг мыши на 1 px и сразу обратно через SendInput."""
    if not _WINDOWS:
        return False
    try:
        user32 = ctypes.windll.user32
        events = (_INPUT * 2)()
        for index, dx in enumerate((1, -1)):
            events[index].type = _INPUT_MOUSE
            events[index].u.mi.dx = dx
            events[index].u.mi.dy = 0
            events[index].u.mi.mouseData = 0
            events[index].u.mi.dwFlags = _MOUSEEVENTF_MOVE
            events[index].u.mi.time = 0
            events[index].u.mi.dwExtraInfo = None
        user32.SendInput.argtypes = [
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        user32.SendInput.restype = ctypes.c_uint
        sent = user32.SendInput(
            2,
            ctypes.cast(ctypes.byref(events), ctypes.c_void_p),
            ctypes.sizeof(_INPUT),
        )
        return int(sent) == 2
    except Exception:  # noqa: BLE001
        logger.debug("Анти-АФК: SendInput не сработал", exc_info=True)
        return False


def state_path() -> Path:
    """Файл состояния для оверлея ``anti_afk_overlay``."""
    return Path(__file__).resolve().parents[2] / "data" / "anti_afk.json"


def _write_state(
    active: bool,
    mode: str = "",
    interval_sec: float = 60.0,
    next_tick_epoch: float = 0.0,
) -> None:
    data = {
        "active": bool(active),
        "mode": mode,
        "interval_sec": float(interval_sec),
        "next_tick": float(next_tick_epoch),
        "updated_at": time.time(),
        "pid": os.getpid(),
    }
    with _state_lock:
        try:
            path = state_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            logger.debug("Анти-АФК: не удалось записать состояние", exc_info=True)


def _ensure_overlay() -> None:
    """Запускает маленькое окно статуса (один раз на процесс)."""
    global _overlay_proc
    if not _WINDOWS:
        return
    if _overlay_proc is not None and _overlay_proc.poll() is None:
        return
    try:
        root = Path(__file__).resolve().parents[2]
        flags = 0x08000000  # CREATE_NO_WINDOW: не показывать консоль
        _overlay_proc = subprocess.Popen(
            [sys.executable, "-m", "nemus.gui.anti_afk_overlay"],
            cwd=str(root),
            creationflags=flags,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:  # noqa: BLE001
        logger.debug("Анти-АФК: оверлей не запущен", exc_info=True)


def _loop(
    stop_event: threading.Event,
    mode: str,
    interval_sec: float,
    jitter_sec: float,
    target_window: str,
    initial_delay: float,
) -> None:
    global _active, _thread, _stop_event, _next_tick
    display = mode in ("display", "both")
    use_input = mode in ("input", "both")
    delay = initial_delay
    with _lock:
        _next_tick = time.monotonic() + delay
    _write_state(True, mode, interval_sec, time.time() + delay)
    try:
        if display:
            _set_execution_state(True)
        while not stop_event.is_set():
            with _lock:
                _next_tick = time.monotonic() + delay
            _write_state(True, mode, interval_sec, time.time() + delay)
            if stop_event.wait(delay):
                break
            if use_input:
                title = _foreground_title()
                if window_matches(title, target_window):
                    if not _send_micro_move():
                        logger.debug("Анти-АФК: микросдвиг мыши не отправлен.")
            if display:
                _set_execution_state(True)
            delay = next_delay(interval_sec, jitter_sec)
    except Exception:  # noqa: BLE001
        logger.exception("Анти-АФК: цикл остановился с ошибкой")
    finally:
        if display:
            _set_execution_state(False)
        _write_state(False, mode, interval_sec, 0.0)
        with _lock:
            if _thread is threading.current_thread():
                _active = False
                _thread = None
                _stop_event = None
                _next_tick = 0.0
        logger.info("Анти-АФК выключен, режим сна Windows возвращён.")


def is_active() -> bool:
    with _lock:
        return _active


def status() -> dict[str, Any]:
    """Текущее состояние: включён, режим, секунд до следующего тика."""
    with _lock:
        left = max(0.0, _next_tick - time.monotonic()) if _active else 0.0
        return {
            "active": _active,
            "mode": _mode,
            "interval_left": round(left, 1),
        }


def start(config: Any) -> tuple[bool, str]:
    """Включает анти-АФК по настройкам ``AntiAfkConfig``."""
    global _active, _thread, _stop_event, _mode
    if not _WINDOWS:
        return False, "анти-АФК работает только в Windows"
    with _lock:
        if _active:
            return True, "анти-АФК уже включён"
        mode = normalize_mode(getattr(config, "mode", "both"))
        try:
            interval = float(getattr(config, "interval_sec", 60) or 60)
        except (TypeError, ValueError):
            interval = 60.0
        try:
            jitter = float(getattr(config, "jitter_sec", 20) or 0)
        except (TypeError, ValueError):
            jitter = 0.0
        interval = max(1.0, interval)
        jitter = max(0.0, min(jitter, interval - 1.0)) if interval > 1.0 else 0.0
        target = str(getattr(config, "target_window_substring", "") or "")
        initial_delay = next_delay(interval, jitter)
        stop_event = threading.Event()
        _stop_event = stop_event
        _active = True
        _mode = mode
        thread = threading.Thread(
            target=_loop,
            args=(stop_event, mode, interval, jitter, target, initial_delay),
            name="anti-afk",
            daemon=True,
        )
        _thread = thread
    _write_state(True, mode, interval, time.time() + initial_delay)
    _ensure_overlay()
    thread.start()
    label = _MODE_LABELS.get(mode, mode)
    target_note = f", окно «{target}»" if target.strip() else ""
    logger.info(
        f"Анти-АФК включён: {label}, интервал {interval:g} с "
        f"± {jitter:g} с{target_note}."
    )
    return True, (
        f"включён ({label}), интервал ~{interval:g} с{target_note}. "
        "Выключить: Ctrl+Alt+X."
    )


def stop(source: str = "") -> bool:
    """Выключает анти-АФК и снимает запрет сна."""
    with _lock:
        active = _active
        stop_event = _stop_event
        thread = _thread
    if not active and stop_event is None:
        return False
    if stop_event is not None:
        stop_event.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=2.0)
    logger.info(
        "Анти-АФК: запрошено выключение"
        + (f" ({source})" if source else "")
        + "."
    )
    return True


__all__ = [
    "is_active",
    "next_delay",
    "normalize_mode",
    "start",
    "status",
    "stop",
    "window_matches",
]
