"""Перевод выделенного мышкой текста в реальном времени.

Фоновый поток следит за левой кнопкой мыши. Пока пользователь тянет
выделение (текст синий), OCR читает выделение рядом с курсором и отправляет
текст в окно переводчика. Окно живёт отдельным процессом, обновляет перевод
на каждом изменении выделения.

Для перевода окна (в игровом режиме, когда ничего не выделено) публикуются
текстовые блоки с координатами (``mode: blocks``): окно ставит перевод
поверх каждого исходного текста и не следует за мышкой.

Обмен идёт через файл ``data/translate_live.json``.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from nemus.config import PROJECT_ROOT
from nemus.utils.logger import logger

STATE_FILE = "data/translate_live.json"
PID_FILE = "data/translate_popup.pid"

_WINDOWS = platform.system() == "Windows"

_VK_LBUTTON = 0x01
_DRAG_PX = 8
_OCR_EVERY = 0.25

_lock = threading.Lock()
#: когда буфер обмена менялся в последний раз (не нами)
_clipboard_ts = 0.0
#: до какого времени не считать изменения буфера «пользовательскими»
_ignore_clip_until = 0.0


def state_path() -> Path:
    return Path(PROJECT_ROOT) / STATE_FILE


def pid_path() -> Path:
    return Path(PROJECT_ROOT) / PID_FILE


# ------------------------------------------------------------- буфер обмена
def mark_self_clipboard(seconds: float = 2.5) -> None:
    """Отметить, что буфер сейчас меняет сам переводчик (не считать свежим)."""
    global _ignore_clip_until
    _ignore_clip_until = time.time() + seconds


def clipboard_fresh(seconds: float = 120.0) -> bool:
    """Пользователь копировал текст в буфер недавно?"""
    return bool(_clipboard_ts) and (time.time() - _clipboard_ts) <= seconds


def _clipboard_seq() -> int:
    try:
        import win32clipboard

        return int(win32clipboard.GetClipboardSequenceNumber())
    except Exception:  # noqa: BLE001
        return 0


# ----------------------------------------------------------- окно переводчика
def _popup_alive() -> bool:
    try:
        pid = int(pid_path().read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFO
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return False


def _ensure_popup(target: str) -> bool:
    if _popup_alive():
        return True
    try:
        python = sys.executable
        try:
            from nemus.utils.avatar_state import windowless_python

            python = windowless_python() or python
        except Exception:  # noqa: BLE001
            pass
        args = [python, "-m", "nemus.gui.translator", "--live", "--target", target or "auto"]
        flags = 0
        if _WINDOWS:
            flags = 0x00000008 | 0x08000000  # DETACHED_PROCESS | CREATE_NO_WINDOW
        proc = subprocess.Popen(
            args,
            creationflags=flags,
            close_fds=True,
            cwd=str(PROJECT_ROOT),
        )
        try:
            path = pid_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(proc.pid), encoding="utf-8")
        except OSError:
            pass
        return True
    except Exception:  # noqa: BLE001
        logger.exception("Живой перевод: окно не запущено")
        return False


def _seq_read() -> int:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
        return int(data.get("seq", 0))
    except (OSError, ValueError, TypeError):
        return 0


def publish(text: str, target: str = "auto", force: bool = False) -> None:
    """Отправляет новый текст в окно переводчика (обновляет/запускает его).

    ``force=True`` — показать окно даже с пустым текстом (подсказка).
    """
    clean = (text or "").strip()
    if not clean and not force:
        return
    with _lock:
        seq = _seq_read() + 1
        data: dict[str, Any] = {
            "seq": seq,
            "mode": "text",
            "text": clean,
            "target": target or "auto",
        }
        _write_state(data)
        _ensure_popup(target)


def _write_state(data: dict[str, Any]) -> bool:
    """Пишет состояние для окна переводчика атомарно."""
    try:
        path = state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError as exc:
        logger.warning(f"Живой перевод: не удалось записать текст: {exc}")
        return False


def publish_blocks(
    blocks: list[dict[str, Any]],
    target: str = "auto",
    hwnd: int = 0,
    sig: bytes | None = None,
) -> None:
    """Отправляет окно переводчика текст окна блоками с координатами.

    Каждый блок — ``{"text": str, "rect": [x1, y1, x2, y2]}`` в координатах
    экрана. Окно ставит перевод поверх исходного текста, а не у мышки.
    """
    clean_blocks = [
        {
            "text": str(b.get("text") or "").strip(),
            "rect": [int(v) for v in (b.get("rect") or [])][:4],
        }
        for b in (blocks or [])
        if str(b.get("text") or "").strip() and len(b.get("rect") or []) >= 4
    ]
    if not clean_blocks:
        return
    target = target or "auto"
    with _lock:
        seq = _seq_read() + 1
        data: dict[str, Any] = {
            "seq": seq,
            "mode": "blocks",
            "blocks": clean_blocks,
            "hwnd": int(hwnd or 0),
            "target": target,
            "text": "",
            "sig": bytes(sig).hex() if sig else "",
        }
        _write_state(data)
        _ensure_popup(target)


# ------------------------------------------------------------------ наблюдатель
def run_watcher(stop_event: threading.Event, target: str = "auto") -> threading.Thread:
    """Следит за выделением мышкой и публикует текст для перевода."""

    def _loop() -> None:
        global _clipboard_ts
        import ctypes
        from ctypes import wintypes

        from nemus.core import ocr, uia

        user32 = ctypes.windll.user32
        last_clip_seq = _clipboard_seq()

        def _selection() -> str:
            """Сначала точный выделенный текст (UIA), потом OCR."""
            try:
                text = uia.selected_text()
                if text:
                    return text
            except Exception:  # noqa: BLE001
                pass
            try:
                return ocr.selected_text()
            except Exception:  # noqa: BLE001
                return ""

        def _down() -> bool:
            return bool(user32.GetAsyncKeyState(_VK_LBUTTON) & 0x8000)

        def _cursor() -> tuple[int, int]:
            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            return (pt.x, pt.y)

        was_down = False
        dragging = False
        start: tuple[int, int] | None = None
        last_text = ""
        last_ocr = 0.0
        was_alive = False
        while not stop_event.is_set():
            stop_event.wait(0.05)
            now = time.time()
            # свежесть буфера обмена
            seq = _clipboard_seq()
            if seq != last_clip_seq:
                last_clip_seq = seq
                if now >= _ignore_clip_until:
                    _clipboard_ts = now
            down = _down()
            if down and not was_down:
                start = _cursor()
                dragging = False
                last_text = ""
                last_ocr = 0.0
            elif down and start is not None:
                cx, cy = _cursor()
                if not dragging and (
                    abs(cx - start[0]) > _DRAG_PX or abs(cy - start[1]) > _DRAG_PX
                ):
                    dragging = True
                if dragging and now - last_ocr >= _OCR_EVERY:
                    last_ocr = now
                    text = _selection()
                    if text and text != last_text:
                        last_text = text
                        publish(text, target)
            elif was_down and not down and dragging and start is not None:
                dragging = False
                start = None
                stop_event.wait(0.06)
                text = _selection()
                if text and text != last_text:
                    last_text = text
                    publish(text, target)
            was_down = down
            # окно закрыли — при следующем выделении откроется снова
            if was_alive and not _popup_alive():
                was_alive = False
                last_text = ""
            elif not was_alive and _popup_alive():
                was_alive = True

    logger.info("Живой перевод: слежу за выделением мышкой.")
    thread = threading.Thread(target=_loop, name="live-translate-watch", daemon=True)
    thread.start()
    return thread


__all__ = [
    "PID_FILE",
    "STATE_FILE",
    "clipboard_fresh",
    "mark_self_clipboard",
    "pid_path",
    "publish",
    "publish_blocks",
    "run_watcher",
    "state_path",
]
