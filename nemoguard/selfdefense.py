"""Самозащита сторожа NemoGuard.

Два уровня:
* скрытый процесс-хранитель ``_watchdog.pyw`` — проверяет PID сторожа
  каждые 3 секунды и поднимает его заново, если процесс убили;
* задача планировщика ``NemoGuardWatchdog`` раз в минуту запускает тот же
  лаунчер (если Windows разрешает создать задачу без администратора).

Хранитель не мешает обычному перезапуску: если сторож жив, он ничего не
делает. Остановить его можно файлом ``watchdog.stop`` в папке данных.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from . import autostart, store

WATCHDOG_PID_FILE = "watchdog.pid"
WATCHDOG_STOP_FILE = "watchdog.stop"
WATCHDOG_SCRIPT = Path(__file__).resolve().parent / "_watchdog.pyw"
TASK_NAME = "NemoGuardWatchdog"


def supported() -> bool:
    return sys.platform == "win32" or os.name == "nt"


def _pythonw() -> str:
    exe = Path(sys.executable)
    if os.name == "nt" and exe.name.lower() == "python.exe":
        candidate = exe.with_name("pythonw.exe")
        if candidate.is_file():
            return str(candidate)
    return str(exe)


# ------------------------------------------------------------ PID хранителя
def watchdog_pid() -> int:
    return store.pid_from_file(store.data_dir() / WATCHDOG_PID_FILE)


def write_watchdog_pid() -> None:
    store.write_pid_file(store.data_dir() / WATCHDOG_PID_FILE)


def clear_watchdog_pid() -> None:
    pid = watchdog_pid()
    if pid in (0, os.getpid()):
        try:
            (store.data_dir() / WATCHDOG_PID_FILE).unlink(missing_ok=True)
        except OSError:
            pass


def watchdog_alive() -> bool:
    return bool(watchdog_pid())


def ensure_watchdog() -> bool:
    """Запускает хранителя, если его ещё нет."""
    if not supported() or not WATCHDOG_SCRIPT.is_file():
        return False
    if watchdog_pid():
        return True
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        flags |= getattr(subprocess, "DETACHED_PROCESS", 0)
        subprocess.Popen(  # noqa: S603
            [_pythonw(), str(WATCHDOG_SCRIPT)],
            cwd=str(store.PROJECT_ROOT),
            creationflags=flags,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return False
    import time

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if watchdog_pid():
            return True
        time.sleep(0.1)
    return False


# ---------------------------------------------------- задача планировщика
def _decode(data: bytes) -> str:
    if os.name == "nt":
        for enc in ("oem", "mbcs", "utf-8"):
            try:
                return data.decode(enc)
            except (LookupError, UnicodeDecodeError):
                continue
    return data.decode("utf-8", "replace")


def _schtasks(args: list[str], timeout: float = 10.0) -> tuple[int, str]:
    if not supported():
        return 1, ""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(  # noqa: S603
            ["schtasks", *args],
            capture_output=True,
            timeout=timeout,
            creationflags=flags,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    output = _decode((result.stderr or b"") + (result.stdout or b"")).strip()
    return int(result.returncode), output


def task_installed() -> bool:
    if not supported():
        return False
    code, _out = _schtasks(["/Query", "/TN", TASK_NAME])
    return code == 0


def install_task() -> tuple[bool, str]:
    """Создаёт задачу «раз в минуту». Без прав администратора может не выйти."""
    if not supported():
        return False, "не Windows"
    code, output = _schtasks(
        [
            "/Create",
            "/TN",
            TASK_NAME,
            "/TR",
            autostart.command(),
            "/SC",
            "MINUTE",
            "/MO",
            "1",
            "/F",
        ]
    )
    if code == 0:
        store.audit("selfdefense_task_installed")
        return True, ""
    detail = output[:300] or f"код {code}"
    store.audit("selfdefense_failed", error=detail)
    return False, detail


def remove_task() -> bool:
    if not supported():
        return False
    code, _out = _schtasks(["/Delete", "/TN", TASK_NAME, "/F"])
    return code == 0


def status() -> dict[str, object]:
    return {
        "watchdog": watchdog_alive(),
        "watchdog_pid": watchdog_pid(),
        "task": task_installed(),
    }


__all__ = [
    "TASK_NAME",
    "WATCHDOG_PID_FILE",
    "WATCHDOG_SCRIPT",
    "WATCHDOG_STOP_FILE",
    "clear_watchdog_pid",
    "ensure_watchdog",
    "install_task",
    "remove_task",
    "status",
    "supported",
    "task_installed",
    "watchdog_alive",
    "watchdog_pid",
    "write_watchdog_pid",
]
