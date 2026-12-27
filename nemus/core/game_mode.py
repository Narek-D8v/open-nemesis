"""Игровой режим: тишина, ничего лишнего в фоне и буст игры.

Состояние хранится в общем файле ``data/game_mode.json`` — его читают
процессы Немуси (демон, GUI). При включении:

* голосовое прослушивание и аватар останавливаются (освобождают микрофон и
  процессор/видеокарту);
* фоновые службы (автопилот, ритуалы, эмоции, самовосстановление, планировщик)
  ставятся на паузу;
* процессами Немуси понижается приоритет, а процессу игры на переднем плане —
  повышается (если Windows это позволяет).

Переводчик в игровом режиме вызывается горячей клавишей (по умолчанию
Ctrl+Alt+T): переводит выделенный текст или буфер обмена.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import threading
import time
from pathlib import Path
from typing import Any, Callable

from nemus.config import PROJECT_ROOT
from nemus.utils.logger import logger

STATE_FILE = "data/game_mode.json"

_WINDOWS = platform.system() == "Windows"

#: классы приоритета Windows (kernel32.SetPriorityClass)
_PRIO_NORMAL = 0x20
_PRIO_BELOW_NORMAL = 0x4000
_PRIO_HIGH = 0x80
_PROCESS_SET_INFORMATION = 0x0200

_lock = threading.Lock()
#: какие процессы мы понизили и какой процесс игры подняли (для отката)
_lowered: set[int] = set()
_boosted_game: set[int] = set()


def state_path() -> Path:
    """Путь к файлу состояния игрового режима."""
    return Path(PROJECT_ROOT) / STATE_FILE


def read_state() -> dict[str, Any]:
    """Текущее состояние из файла (пустой словарь, если файла нет)."""
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def is_active() -> bool:
    """Включён ли сейчас игровой режим."""
    return bool(read_state().get("enabled"))


def set_active(enabled: bool, source: str = "") -> dict[str, Any]:
    """Включает или выключает игровой режим, записывает состояние в файл."""
    data: dict[str, Any] = {
        "enabled": bool(enabled),
        "since": time.time() if enabled else 0.0,
        "source": str(source or ""),
    }
    with _lock:
        path = state_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            logger.warning(f"Игровой режим: не удалось записать состояние: {exc}")
    logger.info(
        "Игровой режим " + ("включён" if enabled else "выключен")
        + (f" ({source})" if source else "") + "."
    )
    return data


def toggle(source: str = "") -> dict[str, Any]:
    """Переключает игровой режим и возвращает новое состояние."""
    return set_active(not is_active(), source)


# ------------------------------------------------------------------ буст
def _set_priority(pid: int, cls: int) -> bool:
    """Меняет класс приоритета процесса Windows (мягко, без исключений)."""
    if not _WINDOWS:
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(_PROCESS_SET_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            return bool(kernel32.SetPriorityClass(handle, int(cls)))
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return False


def _own_pids() -> set[int]:
    """PID процессов Немуси (сам демон, аватар, его WebEngine)."""
    pids: set[int] = set()
    try:
        import psutil
    except Exception:  # noqa: BLE001
        return pids
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            cmdline = " ".join(proc.info.get("cmdline") or [])
        except Exception:  # noqa: BLE001
            continue
        if name == "qtwebengineprocess.exe":
            pids.add(int(proc.info["pid"]))
        elif ("python" in name or name.endswith(".exe")) and "nemus" in cmdline:
            pids.add(int(proc.info["pid"]))
    return pids


def _foreground_pid() -> int:
    """PID процесса окна на переднем плане (игра)."""
    if not _WINDOWS:
        return 0
    try:
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return 0
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(
            ctypes.c_void_p(hwnd), ctypes.byref(pid)
        )
        return int(pid.value)
    except Exception:  # noqa: BLE001
        return 0


def apply_boost(enabled: bool) -> dict[str, Any]:
    """Понижает приоритет Немуси и поднимает приоритет игры (Windows)."""
    if not _WINDOWS:
        return {"ok": False, "reason": "не Windows"}
    own = _own_pids()
    if enabled:
        lowered = 0
        for pid in own:
            if _set_priority(pid, _PRIO_BELOW_NORMAL):
                _lowered.add(pid)
                lowered += 1
        game_pid = _foreground_pid()
        boosted = False
        if game_pid and game_pid not in own:
            if _set_priority(game_pid, _PRIO_HIGH):
                _boosted_game.add(game_pid)
                boosted = True
        logger.info(
            f"Игровой режим: приоритет Немуси понижен у {lowered} процессов, "
            f"игра на переднем плане: {'да' if boosted else 'нет'}."
        )
        return {"ok": True, "lowered": lowered, "game": boosted}
    restored = 0
    for pid in list(_lowered):
        if _set_priority(pid, _PRIO_NORMAL):
            restored += 1
        _lowered.discard(pid)
    for pid in list(_boosted_game):
        _set_priority(pid, _PRIO_NORMAL)
        _boosted_game.discard(pid)
    logger.info(f"Игровой режим: приоритеты восстановлены ({restored}).")
    return {"ok": True, "restored": restored}


def refresh_boost() -> dict[str, Any]:
    """Обновляет буст: новая игра на переднем плане тоже получает приоритет."""
    if not _WINDOWS or not is_active():
        return {"ok": False}
    own = _own_pids()
    with _lock:
        for pid in own:
            if pid not in _lowered and _set_priority(pid, _PRIO_BELOW_NORMAL):
                _lowered.add(pid)
    game_pid = _foreground_pid()
    boosted = False
    with _lock:
        for pid in list(_boosted_game):
            if pid != game_pid:
                _set_priority(pid, _PRIO_NORMAL)
                _boosted_game.discard(pid)
        if game_pid and game_pid not in own and game_pid not in _boosted_game:
            if _set_priority(game_pid, _PRIO_HIGH):
                _boosted_game.add(game_pid)
                boosted = True
                logger.info(
                    f"Игровой режим: приоритет игры повышен (PID {game_pid})."
                )
    return {"ok": True, "game": bool(_boosted_game), "changed": boosted}


def run_boost_keeper(
    stop_event: threading.Event, interval: float = 5.0
) -> threading.Thread:
    """Фоновый поток: пока игровой режим включён, следит за игрой на экране."""

    def _loop() -> None:
        while not stop_event.is_set():
            try:
                refresh_boost()
            except Exception:  # noqa: BLE001
                logger.exception("Игровой режим: не удалось обновить буст")
            stop_event.wait(interval)

    thread = threading.Thread(target=_loop, name="game-mode-boost", daemon=True)
    thread.start()
    return thread


# --------------------------------------------------------------- наблюдатель
def run_watcher(
    on_change: Callable[[bool], None],
    stop_event: threading.Event,
    interval: float = 0.5,
) -> threading.Thread:
    """Запускает фоновый поток, который следит за файлом состояния.

    ``on_change(True/False)`` вызывается при каждом изменении состояния,
    включая старт процесса, если игровой режим уже был включён. Исключения
    внутри обработчика не убивают поток.
    """
    applied: dict[str, bool | None] = {"value": None}

    def _loop() -> None:
        while not stop_event.is_set():
            value = is_active()
            if value != applied["value"]:
                applied["value"] = value
                try:
                    on_change(value)
                except Exception:  # noqa: BLE001
                    logger.exception("Игровой режим: ошибка применения")
            stop_event.wait(interval)

    thread = threading.Thread(target=_loop, name="game-mode-watch", daemon=True)
    thread.start()
    return thread


__all__ = [
    "STATE_FILE",
    "apply_boost",
    "is_active",
    "read_state",
    "refresh_boost",
    "run_boost_keeper",
    "run_watcher",
    "set_active",
    "state_path",
    "toggle",
]
