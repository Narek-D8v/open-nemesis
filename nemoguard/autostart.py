"""Автозапуск сторожа NemoGuard при входе в Windows.

Сторож прописывается в ``HKCU\\...\\CurrentVersion\\Run``. После перезагрузки
он стартует сам, читает ``state.json`` и сразу показывает замок, если экран
был заблокирован. Без автозапуска перезагрузка снимала бы замок молча.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from . import store

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "NemoGuard"
_LAUNCHER = Path(__file__).resolve().parent / "_autostart.pyw"


def supported() -> bool:
    return sys.platform == "win32" or os.name == "nt"


def _pythonw() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        candidate = exe.with_name("pythonw.exe")
        if candidate.is_file():
            return str(candidate)
    return str(exe)


def command() -> str:
    """Команда для ключа Run: pythonw и скрытый лаунчер-скрипт."""
    return f'"{_pythonw()}" "{_LAUNCHER}"'


def is_installed() -> bool:
    if not supported():
        return False
    try:
        import winreg  # noqa: PLC0415

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _kind = winreg.QueryValueEx(key, VALUE_NAME)
    except OSError:
        return False
    return str(value or "").strip() == command()


def install() -> bool:
    """Прописывает автозапуск. Возвращает True, если запись на месте."""
    if not supported() or not _LAUNCHER.is_file():
        return False
    try:
        import winreg  # noqa: PLC0415

        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, command())
    except OSError:
        return False
    store.audit("autostart_installed")
    return True


def remove() -> bool:
    if not supported():
        return False
    try:
        import winreg  # noqa: PLC0415

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.DeleteValue(key, VALUE_NAME)
    except OSError:
        return False
    store.audit("autostart_removed")
    return True


__all__ = ["command", "install", "is_installed", "remove", "supported"]
