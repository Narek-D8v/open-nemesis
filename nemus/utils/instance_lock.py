"""Межпроцессные метки запущенных экземпляров Немуси.

Два ядра (GUI и headless-автозапуск) одновременно поднимали по экземпляру
одного и того же модуля, и два бота с одним ником выкидывали друг друга из
внешней среды. Telegram-замок защищал только polling, поэтому здесь
появилась отдельная метка GUI: как только открывается окно, headless-процесс
штатно завершается и освобождает ресурсы модуля.

Метка — обычный JSON-файл с PID. ОС не держит его открытым, поэтому
«вечных» блокировок нет: если процесс умер, ``pid_alive`` это увидит и
метку можно перезаписать.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from nemus.config import DATA_DIR
from nemus.utils.logger import logger

#: метка GUI: headless видит её и уступает управление
GUI_LOCK = "gui.lock"
#: метка headless: GUI может предупредить, что автозапуск уже работает
HEADLESS_LOCK = "headless.lock"
#: метка считается протухшей, если процесс не подаёт признаков неделю.
#: GUI может быть открыт сутками, а ложное «GUI не запущен» безопаснее
#: ложного «GUI запущен»: от второго headless просто не поднимется.
LOCK_MAX_AGE = 7 * 24 * 3600.0


def _as_number(value: object) -> float:
    """Число из значения JSON-метки; мусор и ``None`` дают 0."""
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return 0.0


def _lock_path(name: str) -> Path:
    return Path(DATA_DIR) / name


def pid_alive(pid: int) -> bool:
    """Проверяет, существует ли процесс (Windows и POSIX)."""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        # os.kill(pid, 0) на Windows не годится: он даёт WinError 87
        # для чужого процесса, и замки «вечно протухают».
        import ctypes

        SYNCHRONIZE = 0x00100000
        WAIT_TIMEOUT = 0x00000102
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            # Нет доступа — процесс существует, но с другим уровнем прав.
            return kernel32.GetLastError() == 5
        try:
            return kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Процесс есть, но принадлежит другому пользователю.
        return True
    except OSError:
        return False
    return True


def read_lock(name: str) -> dict[str, object] | None:
    """Читает метку; возвращает ``None``, если файла нет или он битый."""
    try:
        raw = _lock_path(name).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def lock_pid(name: str) -> int | None:
    """PID живого владельца метки или ``None``."""
    data = read_lock(name)
    if not data:
        return None
    try:
        pid = int(_as_number(data.get("pid")))
        stamp = _as_number(data.get("at"))
    except (TypeError, ValueError):
        return None
    if not pid_alive(pid):
        return None
    if stamp and time.time() - stamp > LOCK_MAX_AGE:
        return None
    return pid


def write_lock(name: str, role: str) -> bool:
    """Пишет метку текущего процесса. ``False`` — не удалось."""
    path = _lock_path(name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps(
                {"pid": os.getpid(), "role": role, "at": time.time()},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning(f"Не удалось записать метку {name}: {exc}")
        return False
    return True


def remove_lock(name: str) -> None:
    """Удаляет метку, если она принадлежит текущему процессу."""
    data = read_lock(name)
    if data:
        try:
            if int(_as_number(data.get("pid"))) != os.getpid():
                return
        except (TypeError, ValueError):
            pass
    try:
        _lock_path(name).unlink()
    except OSError:
        pass


def gui_running() -> int | None:
    """PID живого GUI-процесса или ``None``."""
    return lock_pid(GUI_LOCK)


def acquire_gui_lock() -> bool:
    """Захватывает метку GUI. ``False`` — уже открыто другое окно."""
    holder = gui_running()
    if holder and holder != os.getpid():
        logger.warning(f"GUI уже запущен (pid {holder}).")
        return False
    return write_lock(GUI_LOCK, "gui")


def release_gui_lock() -> None:
    remove_lock(GUI_LOCK)


def headless_running() -> int | None:
    """PID живого headless-процесса или ``None``."""
    return lock_pid(HEADLESS_LOCK)


def acquire_headless_lock() -> bool:
    """Метка headless. Нужна только для диагностики, не блокирует запуск."""
    return write_lock(HEADLESS_LOCK, "headless")


def release_headless_lock() -> None:
    remove_lock(HEADLESS_LOCK)
