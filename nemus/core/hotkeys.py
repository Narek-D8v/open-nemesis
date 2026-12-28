"""Глобальные горячие клавиши через Win32 RegisterHotKey.

Работают, даже когда окно Немуси не в фокусе (например, в игре).
Поддерживается только Windows; на других системах функции возвращают None.
"""

from __future__ import annotations

import ctypes
import platform
import threading
import time
from typing import Callable

from nemus.utils.logger import logger

_WINDOWS = platform.system() == "Windows"

WM_HOTKEY = 0x0312

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

_MODS = {
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "alt": MOD_ALT,
    "shift": MOD_SHIFT,
    "win": MOD_WIN,
}

_SPECIAL_VK = {
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74, "f6": 0x75,
    "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
    "space": 0x20, "tab": 0x09, "insert": 0x2D, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pagedown": 0x22,
}


def parse_hotkey(text: str) -> tuple[int, int] | None:
    """Разбирает «ctrl+alt+g» → (модификаторы, виртуальный код клавиши)."""
    parts = [p.strip().lower() for p in str(text or "").split("+") if p.strip()]
    if not parts:
        return None
    mods = 0
    key = ""
    for part in parts:
        if part in _MODS:
            mods |= _MODS[part]
        else:
            key = part
    if not key:
        return None
    if len(key) == 1 and key.isalpha():
        vk = ord(key.upper())
    elif len(key) == 1 and key.isdigit():
        vk = ord(key)
    elif key in _SPECIAL_VK:
        vk = _SPECIAL_VK[key]
    else:
        return None
    return mods | MOD_NOREPEAT, vk


def _safe_call(callback: Callable[[], None], name: str) -> None:
    try:
        callback()
    except Exception:  # noqa: BLE001
        logger.exception(f"Горячая клавиша «{name}»: ошибка обработчика")


def start_hotkeys(
    bindings: dict[str, str],
    handlers: dict[str, Callable[[], None]],
) -> threading.Thread | None:
    """Регистрирует глобальные клавиши ``bindings {имя: "ctrl+alt+g"}``.

    Обработчики ``handlers[имя]`` вызываются в отдельном потоке на каждое
    нажатие, чтобы долгая работа не тормозила обработку клавиш.
    Возвращает поток слушателя или None (не Windows / нечего слушать).
    """
    if not _WINDOWS:
        return None
    entries: list[tuple[int, str, int, int]] = []
    for index, (name, combo) in enumerate(bindings.items(), start=1):
        if not (combo or "").strip() or name not in handlers:
            continue
        parsed_combo = parse_hotkey(combo)
        if parsed_combo is None:
            logger.warning(
                f"Горячая клавиша «{combo}» для «{name}» непонятна — пропускаю."
            )
            continue
        mods, vk = parsed_combo
        entries.append((index, name, mods, vk))
    if not entries:
        return None

    def _loop() -> None:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        registered: dict[int, str] = {}
        pending = list(entries)
        # Headless-демон при открытии GUI выходит с задержкой до пары секунд.
        # Пока он держит клавиши, повторяем попытку, а не сдаёмся навсегда.
        deadline = time.monotonic() + 120.0
        next_retry = 0.0
        reported_success = False
        reported_fail = False
        msg = wintypes.MSG()
        try:
            while True:
                now = time.monotonic()
                if pending and now >= next_retry:
                    for entry in list(pending):
                        index, name, mods, vk = entry
                        if user32.RegisterHotKey(None, index, mods, vk):
                            registered[index] = name
                            pending.remove(entry)
                    if not pending:
                        if not reported_success:
                            reported_success = True
                            logger.info(
                                "Горячие клавиши: "
                                + ", ".join(
                                    f"{bindings[n]} — {n}"
                                    for n in registered.values()
                                )
                            )
                        next_retry = 0.0
                    else:
                        if now >= deadline and not reported_fail:
                            reported_fail = True
                            if registered and not reported_success:
                                reported_success = True
                                logger.info(
                                    "Горячие клавиши: "
                                    + ", ".join(
                                        f"{bindings[n]} — {n}"
                                        for n in registered.values()
                                    )
                                )
                            for entry in pending:
                                logger.warning(
                                    "Не удалось занять горячую клавишу "
                                    f"{bindings[entry[1]]}."
                                )
                        next_retry = now + (1.0 if now < deadline else 30.0)
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    if msg.message != WM_HOTKEY:
                        continue
                    name = registered.get(int(msg.wParam))
                    callback = handlers.get(name) if name else None
                    if callback is not None:
                        threading.Thread(
                            target=_safe_call,
                            args=(callback, name or ""),
                            daemon=True,
                            name=f"hotkey-{name}",
                        ).start()
                if not pending and not registered:
                    return
                time.sleep(0.01 if pending else 0.02)
        except Exception:  # noqa: BLE001
            logger.exception("Горячие клавиши: цикл сообщений упал")
        finally:
            for index in registered:
                try:
                    user32.UnregisterHotKey(None, index)
                except Exception:  # noqa: BLE001
                    pass

    thread = threading.Thread(target=_loop, name="global-hotkeys", daemon=True)
    thread.start()
    return thread


__all__ = ["parse_hotkey", "start_hotkeys"]
