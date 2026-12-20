"""Общее состояние окна аватара между процессами (GUI/демон -> окно).

Окно персонажа живёт отдельным процессом (``python -m nemus.gui.avatar
--avatar-daemon``) и переживает закрытие GUI. Управляющие процессы (GUI,
Telegram-демон) пишут текущее состояние в ``data/avatar_state.json`` и
держат его свежим (heartbeat); окно читает файл. Замок ``data/avatar.lock``
не даёт запустить два окна одновременно.

Модуль без Qt: его можно импортировать в headless-режиме.
"""

from __future__ import annotations

import ctypes
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from nemus.config import PROJECT_ROOT

#: файл состояния и замок одного экземпляра
STATE_FILE = "data/avatar_state.json"
LOCK_FILE = "data/avatar.lock"

#: сколько секунд состояние считается свежим (heartbeat идёт чаще)
STATE_MAX_AGE = 8.0
#: сколько секунд команда «quit» остаётся действительной
QUIT_MAX_AGE = 10.0

_VALID_STATES = ("idle", "listening", "thinking", "speaking", "alert", "locked")


def normalize_state(value: Any) -> str:
    """Переводит AssistState/строку в имя состояния персонажа."""
    text = str(getattr(value, "value", value) or "").strip().lower()
    if text == "quit":
        return "quit"
    if text in _VALID_STATES:
        return text
    if text in ("error", "failed"):
        return "alert"
    return "idle"


def state_path() -> Path:
    return Path(PROJECT_ROOT) / STATE_FILE


def lock_path() -> Path:
    return Path(PROJECT_ROOT) / LOCK_FILE


def write_state(value: Any, ts: float | None = None) -> bool:
    """Пишет состояние атомарно (с повторами и запасным путём для Windows)."""
    data = {
        "state": normalize_state(value),
        "ts": time.time() if ts is None else float(ts),
    }
    p = state_path()
    payload = json.dumps(data, ensure_ascii=False)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(payload, encoding="utf-8")
    except OSError:
        return False
    for attempt in range(4):
        try:
            os.replace(tmp, p)
            return True
        except OSError:
            time.sleep(0.03 * (attempt + 1))
    try:
        p.write_text(payload, encoding="utf-8")
        try:
            tmp.unlink()
        except OSError:
            pass
        return True
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def read_raw_state() -> tuple[str, float]:
    """Возвращает (состояние, время записи) без проверки устаревания."""
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return str(data.get("state") or "idle"), float(data.get("ts") or 0.0)
    except (OSError, ValueError, TypeError):
        pass
    return "idle", 0.0


def read_state(max_age: float = STATE_MAX_AGE) -> str:
    """Текущее состояние для окна: устаревшее считается покоем."""
    state, ts = read_raw_state()
    age = time.time() - ts
    if state == "quit":
        return "quit" if age <= QUIT_MAX_AGE else "idle"
    if age > max_age:
        return "idle"
    return normalize_state(state)


# ------------------------------------------------------------------- процессы
def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            finally:
                kernel32.CloseHandle(handle)
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def kill_pid(pid: int) -> None:
    if pid <= 0:
        return
    try:
        if sys.platform == "win32":
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x0001, False, int(pid))  # TERMINATE
            if handle:
                try:
                    kernel32.TerminateProcess(handle, 1)
                finally:
                    kernel32.CloseHandle(handle)
        else:
            os.kill(pid, signal.SIGTERM)
    except Exception:  # noqa: BLE001
        pass


def lock_pid() -> int | None:
    """PID живого процесса аватара или None (замок протух — убираем)."""
    p = lock_path()
    try:
        raw = p.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        pid = int(raw)
    except ValueError:
        # PID ещё не записан — считаем занятым, если замок свежий
        try:
            age = time.time() - p.stat().st_mtime
        except OSError:
            return None
        return -1 if age < 5.0 else None
    if pid_alive(pid):
        return pid
    try:
        p.unlink()
    except OSError:
        pass
    return None


def acquire_lock() -> bool:
    """Захватывает замок одного экземпляра окна аватара."""
    p = lock_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        if lock_pid() is not None:
            return False
        try:
            p.unlink()
        except OSError:
            return False
        try:
            fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except OSError:
            return False
    except OSError:
        return False
    try:
        os.write(fd, str(os.getpid()).encode("ascii"))
    finally:
        os.close(fd)
    return True


def release_lock() -> None:
    p = lock_path()
    try:
        raw = p.read_text(encoding="utf-8").strip()
    except OSError:
        return
    if raw == str(os.getpid()):
        try:
            p.unlink()
        except OSError:
            pass


def windowless_python() -> str:
    """pythonw.exe рядом с текущим python — запуск без окна консоли."""
    exe = sys.executable
    if sys.platform == "win32" and exe:
        cand = Path(exe).with_name("pythonw.exe")
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            pass
    return exe


def ensure_process(config_path: str | None = None) -> bool:
    """Запускает окно аватара отдельным процессом, если его ещё нет."""
    if lock_pid() is not None:
        return True
    # сбрасываем возможную старую команду «quit», иначе новый процесс сразу выйдет
    write_state("idle")
    cmd = [windowless_python(), "-m", "nemus.gui.avatar", "--avatar-daemon"]
    if config_path:
        cmd += ["--config", str(config_path)]
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    try:
        if sys.platform == "win32":
            kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED | NEW_GROUP
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(cmd, **kwargs)
    except OSError:
        return False
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        if lock_pid() is not None:
            return True
        time.sleep(0.1)
    return False


def stop_process(timeout: float = 4.0) -> None:
    """Просит окно аватара закрыться и ждёт выхода процесса."""
    pid = lock_pid()
    if pid is None:
        try:
            state_path().unlink()
        except OSError:
            pass
        return
    write_state("quit")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.1)
        if lock_pid() is None and not pid_alive(pid):
            break
    else:
        left = lock_pid()
        target = left if (left is not None and left > 0) else pid
        kill_pid(target)
        deadline = time.monotonic() + 1.0
        while pid_alive(target) and time.monotonic() < deadline:
            time.sleep(0.05)
        try:
            lock_path().unlink()
        except OSError:
            pass
    try:
        state_path().unlink()
    except OSError:
        pass
