"""Точка входа: ``python -m nemus`` (GUI), ``--telegram`` или ``--cleanup``."""

from __future__ import annotations

import sys


def main() -> int:
    """Запускает GUI, headless-бота или локальный llama.cpp сервер."""
    args = sys.argv[1:]
    if "--llama-server" in args:
        # В собранном exe нет отдельного python.exe, поэтому llama.cpp сервер
        # поднимается этим же бинарником: аргументы дальше — уже CLI
        # llama_cpp.server (--model, --port, ...).
        args = [arg for arg in sys.argv[1:] if arg != "--llama-server"]
        sys.argv = [sys.argv[0], *args]
        import runpy

        runpy.run_module("llama_cpp.server", run_name="__main__")
        return 0
    if "--modules" in args:
        argv = [arg for arg in args if arg != "--modules"]
        from nemus.core.modules.cli import main as modules_main

        return modules_main(argv)
    from nemus.deps import ensure_package

    if "--telegram" in args:
        if not ensure_package("telegram", "python-telegram-bot>=21.0,<23"):
            return 1
        argv = [arg for arg in args if arg != "--telegram"]
        from nemus.telegram_main import main as telegram_main

        return telegram_main(argv)
    if "--cleanup" in args:
        argv = [arg for arg in args if arg != "--cleanup"]
        from nemus.cleanup_main import main as cleanup_main

        return cleanup_main(argv)
    # GUI работает на Qt (PySide6): пакет ставится до импорта nemus.app
    if not ensure_package("PySide6", "PySide6>=6.7,<7", "PySide6 (Qt-интерфейс)"):
        return 1
    from nemus.app import main as gui_main

    return gui_main()


if __name__ == "__main__":
    raise SystemExit(main())
