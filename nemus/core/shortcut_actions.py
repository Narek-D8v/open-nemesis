"""Действия глобальных горячих клавиш Немуси.

Модуль не зависит от Qt: его используют и GUI-приложение, и headless-демон.
Каждое действие короткое: снимок экрана/вопрос агенту, стоп-кран, повтор
макроса, озвучка и заметка по выделению, объяснение кода, проверка файла,
копирование чистого пути/команды и палитра команд.
"""

from __future__ import annotations

import ctypes
import platform
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

from nemus.utils.logger import logger

_WINDOWS = platform.system() == "Windows"

LOOK_PROMPT = (
    "Посмотри на экран через see_screen и коротко скажи, что здесь происходит "
    "и есть ли ошибка. Без лишних слов."
)
EXPLAIN_SYSTEM = (
    "Ты — опытный программист. Объясни причину бага и дай короткую правку. "
    "Без воды, только по делу. Не используй markdown-обёртки и лишние пояснения."
)

_stop_event = threading.Event()

_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/][^\s\"'<>|]+|(?:~?\.{0,2}/|\\\\[^\s]+)[^\s\"'<>|]*)"
)
_PROMPT_PREFIX = re.compile(
    r"^\s*(?:\$|>|PS\s+[^>]*>|(?:[A-Za-z]:\\[^>]*>)|\([^)]*\)\s*\$)\s*"
)


def stop_requested() -> bool:
    """Пользователь нажал стоп-кран — операции должны остановиться."""
    return _stop_event.is_set()


def reset_stop() -> None:
    _stop_event.clear()


def release_all_keys() -> None:
    """Отпускает зажатые клавиши, чтобы управление экраном не залипло."""
    if not _WINDOWS:
        return
    try:
        user32 = ctypes.windll.user32
        # модификаторы, буквы, цифры, пробел, стрелки, F-клавиши
        vks = [0x10, 0x11, 0x12, 0x5B, 0x5C, 0x20, 0x25, 0x26, 0x27, 0x28, 0x09]
        vks += list(range(0x30, 0x3A)) + list(range(0x41, 0x5B))
        vks += list(range(0x70, 0x7C))
        for vk in vks:
            try:
                user32.keybd_event(vk, 0, 0x0002, 0)  # KEYEVENTF_KEYUP
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    try:
        import pyautogui

        for key in list(getattr(pyautogui, "KEYBOARD_KEYS", []) or []):
            try:
                pyautogui.keyUp(key)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass


def request_stop() -> None:
    """Мгновенный стоп-кран: флаг отмены + отпустить все клавиши."""
    _stop_event.set()
    release_all_keys()


def active_window_title() -> str:
    if not _WINDOWS:
        return ""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(max(1, length + 1))
        user32.GetWindowTextW(hwnd, buf, len(buf))
        return buf.value.strip()
    except Exception:  # noqa: BLE001
        return ""


def _clipboard_text() -> str:
    try:
        import pyperclip

        return pyperclip.paste() or ""
    except Exception:  # noqa: BLE001
        return ""


def _clipboard_set(text: str) -> bool:
    try:
        import pyperclip

        pyperclip.copy(text)
        return True
    except Exception:  # noqa: BLE001
        return False


def selected_text() -> str:
    """Выделенный текст (без буфера обмена)."""
    try:
        from nemus.core import translator

        return (translator.selected_or_clipboard_text() or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def clean_invocation(text: str) -> str:
    """Убирает обёртку терминала/промпта и лишние переносы строк."""
    value = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    value = value.strip("`").strip()
    lines = [ln.strip() for ln in value.splitlines() if ln.strip()]
    if not lines:
        return ""
    value = " ".join(lines)
    value = _PROMPT_PREFIX.sub("", value).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    # путь Windows с прямыми или косыми слэшами — приводим к обратным
    if re.match(r"^[A-Za-z]:[\\/]", value):
        value = value.replace("/", "\\")
    return value


def extract_path(text: str) -> str:
    """Находит путь в строке (выделение, буфер, команда)."""
    cleaned = clean_invocation(text)
    if not cleaned:
        return ""
    for candidate in (cleaned, cleaned.strip('"\'')):
        try:
            if Path(candidate).expanduser().exists():
                return candidate
        except OSError:
            pass
    match = _PATH_RE.search(cleaned)
    return match.group(0).strip('"\'') if match else ""


class ShortcutActions:
    """Набор действий для горячих клавиш с колбэками конкретного интерфейса."""

    def __init__(
        self,
        core: Any,
        *,
        notify: Callable[[str, str], None] | None = None,
        ask: Callable[[str], None] | None = None,
        speak: Callable[[str], None] | None = None,
        ptt: Callable[[], None] | None = None,
        palette: Callable[[], None] | None = None,
        stop_agent: Callable[[], None] | None = None,
    ) -> None:
        self.core = core
        self._notify = notify
        self._ask = ask
        self._speak = speak
        self._ptt = ptt
        self._palette = palette
        self._stop_agent = stop_agent

    def handlers(self) -> dict[str, Callable[[], None]]:
        return {
            "look": self.look,
            "stop": self.stop,
            "repeat_macro": self.repeat_macro,
            "ptt": self.push_to_talk,
            "speak_selection": self.speak_selection,
            "note_selection": self.note_selection,
            "explain_code": self.explain_code,
            "scan_file": self.scan_file,
            "copy_clean": self.copy_clean,
            "palette": self.palette,
            "anti_afk": self.toggle_anti_afk,
        }

    def notify(self, title: str, message: str) -> None:
        if self._notify is None:
            logger.info(f"Горячая клавиша «{title}»: {message}")
            return
        try:
            self._notify(title, message)
        except Exception:  # noqa: BLE001
            logger.exception("Горячая клавиша: ошибка уведомления")

    # ------------------------------------------------------------- действия
    def look(self) -> None:
        if self._ask is None:
            self.notify("Экран", "Быстрый вопрос агенту недоступен.")
            return
        try:
            self._ask(LOOK_PROMPT)
        except Exception as exc:  # noqa: BLE001
            self.notify("Экран", f"Не удалось спросить: {exc}")

    def stop(self) -> None:
        request_stop()
        # стоп-кран обязательно выключает анти-АФК и возвращает режим сна
        try:
            from nemus.core import anti_afk

            anti_afk.stop("стоп-кран")
        except Exception:  # noqa: BLE001
            logger.exception("Горячая клавиша: не удалось выключить анти-АФК")
        if self._stop_agent is not None:
            try:
                self._stop_agent()
            except Exception:  # noqa: BLE001
                logger.exception("Горячая клавиша: ошибка стоп-крана")

    def toggle_anti_afk(self) -> None:
        """Включает или выключает анти-АФК (горячая клавиша/палитра)."""
        try:
            from nemus.core import anti_afk

            if anti_afk.is_active():
                anti_afk.stop("горячая клавиша")
                self.notify("Анти-АФК", "Выключен, Windows снова может уснуть.")
                return
            config = getattr(self.core, "config", None)
            cfg = getattr(config, "anti_afk", None)
            if cfg is None:
                from nemus.config import AntiAfkConfig

                cfg = AntiAfkConfig()
            ok, message = anti_afk.start(cfg)
            self.notify("Анти-АФК", message if ok else f"Не включён: {message}")
        except Exception as exc:  # noqa: BLE001
            logger.exception("Анти-АФК: ошибка переключения")
            self.notify("Анти-АФК", f"Ошибка: {exc}")

    def push_to_talk(self) -> None:
        if self._ptt is None:
            self.notify("Микрофон", "Голосовой ввод недоступен.")
            return
        try:
            self._ptt()
        except Exception as exc:  # noqa: BLE001
            self.notify("Микрофон", f"Не удалось включить запись: {exc}")

    def palette(self) -> None:
        if self._palette is None:
            self.notify("Палитра", "Палитра команд доступна в окне Немуси.")
            return
        try:
            self._palette()
        except Exception as exc:  # noqa: BLE001
            self.notify("Палитра", f"Не удалось открыть: {exc}")

    def speak_selection(self) -> None:
        text = selected_text()
        if not text:
            self.notify("Озвучка", "Нет выделенного текста.")
            return
        if self._speak is None:
            self.notify("Озвучка", "Синтез речи недоступен.")
            return
        try:
            self._speak(text)
        except Exception as exc:  # noqa: BLE001
            self.notify("Озвучка", f"Не удалось озвучить: {exc}")

    def note_selection(self) -> None:
        text = selected_text()
        if not text:
            self.notify("Заметка", "Нет выделенного текста.")
            return
        title = active_window_title()
        note = f"[{title}] {text}" if title else text
        registry = getattr(self.core, "registry", None)
        saved = False
        if registry is not None and "write_note" in registry:
            try:
                result = registry.execute("write_note", {"text": note})
                saved = bool(getattr(result, "ok", False))
            except Exception:  # noqa: BLE001
                saved = False
        if not saved:
            try:
                from nemus.config import load_config
                from nemus.core.notes import NoteBook

                cfg = load_config()
                if getattr(cfg.memory, "notes", True):
                    NoteBook(cfg.memory.notes_file).add(note)
                    saved = True
            except Exception:  # noqa: BLE001
                saved = False
        if saved:
            self.notify("Заметка", "Сохранено в заметки.")
        else:
            self.notify("Заметка", "Не удалось сохранить заметку.")

    def explain_code(self) -> None:
        text = selected_text()
        if not text:
            self.notify("Код", "Нет выделенного кода.")
            return
        try:
            cfg = getattr(self.core, "config", None)
            client = getattr(self.core, "llm", None)
            if cfg is None or client is None:
                self.notify("Код", "Модель недоступна.")
                return
            from nemus.core.providers import Message

            model = getattr(cfg.llm, "fast_model", "") or None
            auto_free = bool(getattr(cfg.llm, "auto_free_fallback", True))
            response = client.complete(
                [
                    Message(role="system", content=EXPLAIN_SYSTEM),
                    Message(
                        role="user",
                        content="Код:\n" + text[:3000],
                    ),
                ],
                model=model,
                budget=20.0,
                attempts=1,
                fallback=auto_free,
                max_tokens=900,
                temperature=0.2,
            )
            answer = str(getattr(response, "content", "") or "").strip()
            if not answer:
                answer = "Модель не дала ответ."
            self.notify("Код", answer[:1800])
        except Exception as exc:  # noqa: BLE001
            self.notify("Код", f"Не удалось объяснить: {exc}")

    def scan_file(self) -> None:
        text = selected_text() or _clipboard_text()
        path = extract_path(text)
        if not path:
            self.notify("Проверка", "Выделите путь к файлу или скопируйте его.")
            return
        registry = getattr(self.core, "registry", None)
        if registry is None or "scan_file" not in registry:
            self.notify("Проверка", "Инструмент scan_file недоступен.")
            return
        try:
            result = registry.execute("scan_file", {"path": path})
            content = str(getattr(result, "content", "") or "").strip()
            ok = bool(getattr(result, "ok", False))
            verdict = "Чисто" if ok else "Есть проблема"
            short = content[:400] if content else path
            self.notify("Проверка", f"{verdict}: {short}")
        except Exception as exc:  # noqa: BLE001
            self.notify("Проверка", f"Ошибка проверки: {exc}")

    def copy_clean(self) -> None:
        text = selected_text() or _clipboard_text()
        cleaned = clean_invocation(text)
        if not cleaned:
            self.notify("Копирование", "Нет пути или команды.")
            return
        if _clipboard_set(cleaned):
            preview = cleaned if len(cleaned) <= 80 else cleaned[:79] + "…"
            self.notify("Копирование", f"Скопировано: {preview}")
        else:
            self.notify("Копирование", "Буфер обмена недоступен.")

    def repeat_macro(self) -> None:
        registry = getattr(self.core, "registry", None)
        if registry is None or "run_macro" not in registry:
            self.notify("Макрос", "Инструмент run_macro недоступен.")
            return
        tool = registry.get("run_macro")
        name = ""
        workspace = Path(getattr(tool, "workspace", "data/workspace") or "data/workspace")
        last_file = workspace / "last_macro.txt"
        try:
            name = last_file.read_text(encoding="utf-8").strip()
        except OSError:
            name = ""
        if not name:
            try:
                folder = workspace / "macros"
                files = sorted(
                    folder.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True
                )
                name = files[0].stem if files else ""
            except OSError:
                name = ""
        if not name:
            self.notify("Макрос", "Сохранённых макросов нет.")
            return
        reset_stop()
        try:
            result = registry.execute("run_macro", {"action": "run", "name": name})
            content = str(getattr(result, "content", "") or "").strip()
            ok = bool(getattr(result, "ok", False))
            self.notify(
                "Макрос",
                content[:300] if content else (f"Запущен «{name}»" if ok else "Ошибка"),
            )
        except Exception as exc:  # noqa: BLE001
            self.notify("Макрос", f"Не удалось запустить «{name}»: {exc}")


def wait_stop(seconds: float, step: float = 0.05) -> bool:
    """Ждёт ``seconds`` короткими шагами. True — пришёл стоп-кран."""
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if stop_requested():
            return True
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(step, left))


__all__ = [
    "LOOK_PROMPT",
    "ShortcutActions",
    "active_window_title",
    "clean_invocation",
    "extract_path",
    "release_all_keys",
    "request_stop",
    "reset_stop",
    "selected_text",
    "stop_requested",
    "wait_stop",
]
