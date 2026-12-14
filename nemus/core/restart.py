"""Перезапуск процесса Немуси по кнопке из GUI или Mini App.

Оба интерфейса запускают ту же копию с теми же аргументами и завершают
текущий процесс. Новая копия стартует с небольшой задержкой: за это время
текущий процесс успевает отпустить замки (бот, GUI) и закрыть базы.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from nemus.config import PROJECT_ROOT
from nemus.utils.logger import logger

#: пауза перед стартом новой копии, секунды
RESTART_DELAY = 3.0

#: маленький запускатор: спит, затем отцепляет новую копию от текущей
_HELPER = (
    "import subprocess, sys, time\n"
    "time.sleep(float(sys.argv[1]))\n"
    "cwd = sys.argv[2]\n"
    "flags = getattr(subprocess, 'DETACHED_PROCESS', 0) | "
    "getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)\n"
    "subprocess.Popen(\n"
    "    sys.argv[3:], cwd=cwd, stdin=subprocess.DEVNULL,\n"
    "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
    "    close_fds=True, creationflags=flags,\n"
    ")\n"
)


def _executable() -> str:
    """Python без консольного окна, если он есть рядом."""
    exe = sys.executable
    if sys.platform.startswith("win") and not exe.lower().endswith("pythonw.exe"):
        candidate = Path(exe).with_name("pythonw.exe")
        if candidate.is_file():
            return str(candidate)
    return exe


def launch_command() -> list[str]:
    """Команда запуска той же копии с теми же аргументами."""
    if getattr(sys, "frozen", False):
        return [sys.executable, *sys.argv[1:]]
    return [_executable(), "-m", "nemus", *sys.argv[1:]]


def spawn_replacement(delay: float = RESTART_DELAY) -> bool:
    """Запускает новую копию через ``delay`` секунд, не дожидаясь её.

    Возвращает ``False``, только если не удалось запустить сам запускатор;
    ошибки уже стартовавшей копии видны в ``data/nemus.log``.
    """
    command = launch_command()
    try:
        subprocess.Popen(
            [sys.executable, "-c", _HELPER, str(delay), str(PROJECT_ROOT), *command],
            cwd=str(PROJECT_ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=(
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            ),
        )
    except OSError as exc:
        logger.error(f"Перезапуск: не удалось запустить новую копию: {exc}")
        return False
    logger.info(
        f"Перезапуск: новая копия стартует через {delay:g} с — "
        + " ".join(command[1:])
    )
    return True


def relaunch_process(delay: float = RESTART_DELAY) -> None:
    """Запускает новую копию и завершает текущий процесс.

    Нужна демону: останавливать и ждать больше нечего — всё уже сделано
    вызывающим кодом. Для GUI есть свой путь с мягким завершением.
    """
    if not spawn_replacement(delay):
        raise RuntimeError("не удалось запустить новую копию Немуси")
    try:
        from loguru import logger as loguru_logger

        loguru_logger.complete()
    except Exception:  # noqa: BLE001
        pass
    os._exit(0)
