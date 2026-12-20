"""Автоустановка недостающих Python-пакетов при запуске программы."""

from __future__ import annotations

import importlib
import importlib.util
import subprocess
import sys


def has_module(module: str) -> bool:
    """Есть ли модуль в текущем окружении (без его импорта)."""
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def ensure_package(module: str, spec: str, label: str = "") -> bool:
    """Ставит пакет через pip, если модуль ``module`` не найден.

    ``spec`` — строка для ``pip install`` (например ``PySide6>=6.7,<7``).
    Возвращает True, если модуль доступен после проверки/установки.
    """
    if has_module(module):
        return True
    name = label or spec
    if getattr(sys, "frozen", False):
        print(
            f"Не найден пакет «{name}». В собранной версии установка недоступна.",
            file=sys.stderr,
        )
        return False
    if not has_module("pip"):
        subprocess.run(
            [sys.executable, "-m", "ensurepip", "--upgrade"],
            check=False,
        )
    print(f"Не хватает пакета «{name}». Устанавливаю: {spec} ...", flush=True)
    result = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", spec],
        check=False,
    )
    if result.returncode != 0 and sys.prefix == sys.base_prefix:
        # системный Python без прав администратора: ставим в профиль пользователя
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--user",
                spec,
            ],
            check=False,
        )
    if result.returncode != 0:
        print(
            f"Не удалось установить «{name}». Установите вручную: "
            f'{sys.executable} -m pip install "{spec}"',
            file=sys.stderr,
        )
        return False
    importlib.invalidate_caches()
    if not has_module(module):
        print(
            f"Пакет «{name}» установлен, но модуль {module} не найден. "
            "Перезапустите программу.",
            file=sys.stderr,
        )
        return False
    print(f"Пакет «{name}» установлен.", flush=True)
    return True
