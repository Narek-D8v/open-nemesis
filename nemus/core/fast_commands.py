"""Мгновенные системные команды без LLM (~0.1 с).

Распознаёт короткие фразы вроде «который час», «громче», «пауза»,
«заблокируй экран», «открой блокнот» и выполняет их напрямую, не тратя
токены модели. Если фраза не подошла — возвращает None, и запрос идёт
обычным путём (сценарии → агент).
"""

from __future__ import annotations

import ctypes
import os
import platform
import re
import threading
from datetime import datetime
from typing import Any

_WINDOWS = platform.system() == "Windows"

#: фразы «сколько времени»
_TIME_EXACT = {
    "время", "который час", "сколько времени", "сколько сейчас времени",
    "скажи время", "скажи который час", "текущее время", "время сейчас",
}
#: фразы «какое число»
_DATE_EXACT = {
    "какое сегодня число", "какая сегодня дата", "какое число",
    "какая дата", "какой сегодня день", "какое сегодня число и день",
    "скажи дату", "скажи какое сегодня число", "сегодняшняя дата",
}

_MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)
_WEEKDAYS = (
    "понедельник", "вторник", "среда", "четверг",
    "пятница", "суббота", "воскресенье",
)


def _norm(text: str) -> str:
    text = (text or "").strip().lower().replace("ё", "е")
    text = re.sub(r"[!?.,;:]+$", "", text)
    text = re.sub(r"\s+", " ", text)
    return text


def _time_reply() -> str:
    now = datetime.now()
    return f"Сейчас {now:%H:%M}."


def _date_reply() -> str:
    now = datetime.now()
    return (
        f"Сегодня {_WEEKDAYS[now.weekday()]}, "
        f"{now.day} {_MONTHS[now.month - 1]} {now.year} года."
    )


# ------------------------------------------------------------------ громкость
def _volume_command(text: str) -> str | None:
    try:
        from nemus.core.tools import volume as vol
    except Exception:  # noqa: BLE001
        return None
    if not vol.available():
        return None
    try:
        m = re.fullmatch(
            r"(?:установи |поставь |сделай )?громкость(?: на)?\s+(\d{1,3})\s*%?",
            text,
        )
        if m:
            level = vol.set_volume(max(0, min(100, int(m.group(1)))))
            return f"Громкость {level}%."
        if text in ("громче", "сделай громче", "погромче", "увеличь громкость",
                    "прибавь звук", "прибавь громкость", "сделай погромче"):
            return f"Громкость {vol.change_volume(10)}%."
        m = re.fullmatch(r"(?:сделай |на )?громче на (\d{1,2})\s*%?", text)
        if m:
            return f"Громкость {vol.change_volume(int(m.group(1)))}%."
        if text in ("тише", "сделай тише", "потише", "уменьши громкость",
                    "убавь звук", "убавь громкость", "сделай потише"):
            return f"Громкость {vol.change_volume(-10)}%."
        m = re.fullmatch(r"(?:сделай |на )?тише на (\d{1,2})\s*%?", text)
        if m:
            return f"Громкость {vol.change_volume(-int(m.group(1)))}%."
        if text in ("выключи звук", "без звука", "замьють", "выключи громкость",
                    "выключи звук полностью"):
            vol.set_mute(True)
            return "Звук выключен."
        if text in ("включи звук", "верни звук", "размьють", "включи громкость"):
            vol.set_mute(False)
            return "Звук включён."
        if text in ("какая громкость", "какой уровень звука", "громкость"):
            level = vol.get_volume()
            if level is None:
                return None
            muted = vol.is_muted()
            suffix = " (выключен)" if muted else ""
            return f"Громкость {level}%{suffix}."
    except Exception as exc:  # noqa: BLE001
        return f"Не получилось изменить громкость: {exc}"
    return None


# ---------------------------------------------------------------------- медиа
_MEDIA_KEYS = {
    "pause": 0xB3,
    "play": 0xB3,
    "play_pause": 0xB3,
    "next": 0xB0,
    "previous": 0xB1,
    "stop": 0xB2,
}
_MEDIA_PHRASES = {
    "пауза": "pause",
    "поставь на паузу": "pause",
    "приостанови": "pause",
    "продолжи": "play",
    "продолжи воспроизведение": "play",
    "плей": "play",
    "включи воспроизведение": "play",
    "следующий трек": "next",
    "следующая песня": "next",
    "переключи трек": "next",
    "предыдущий трек": "previous",
    "предыдущая песня": "previous",
    "останови музыку": "stop",
    "стоп музыка": "stop",
}


def _media_command(text: str) -> str | None:
    action = _MEDIA_PHRASES.get(text)
    if action is None:
        return None
    if not _WINDOWS:
        return None
    try:
        vk = _MEDIA_KEYS[action]
        user32 = ctypes.windll.user32
        user32.keybd_event(vk, 0, 0, 0)
        user32.keybd_event(vk, 0, 2, 0)
    except Exception as exc:  # noqa: BLE001
        return f"Не получилось нажать медиа-клавишу: {exc}"
    labels = {
        "pause": "Пауза.",
        "play": "Продолжаю.",
        "next": "Следующий трек.",
        "previous": "Предыдущий трек.",
        "stop": "Остановила.",
    }
    return labels[action]


# ------------------------------------------------------------- блокировка
_LOCK_PHRASES = {
    "заблокируй компьютер", "заблокируй экран", "заблокируй пк",
    "блокировка", "заблокируй", "запри компьютер", "запри экран",
    "заблокируй систему", "заблокируй ноут", "заблокируй ноутбук",
    "запри ноут", "запри ноутбук", "залочь ноут",
    "заблокируй рабочий стол",
}


def _lock_nemoguard() -> str | None:
    """Замок NemoGuard с паролем Немуси, если он настроен.

    Работает и на ноутбуке без пароля Windows. Если NemoGuard не
    настроен — возвращает None, и срабатывает системная блокировка.
    """
    try:
        from nemoguard import client as guard
    except Exception:  # noqa: BLE001
        return None
    try:
        if not guard.is_configured():
            return None
        ok, message = guard.request_lock("nemus", "голос или команда")
    except Exception as exc:  # noqa: BLE001
        from nemus.utils.logger import logger

        logger.warning(f"NemoGuard: заявка на блокировку не ушла: {exc}")
        return f"Не получилось включить NemoGuard: {exc}"
    if ok:
        return "Блокирую экран NemoGuard."
    return f"Не получилось включить NemoGuard: {message}"


def _lock_command(text: str) -> str | None:
    if text not in _LOCK_PHRASES:
        return None
    if not _WINDOWS:
        return None
    guard_reply = _lock_nemoguard()
    if guard_reply:
        return guard_reply
    try:
        ctypes.windll.user32.LockWorkStation()
    except Exception as exc:  # noqa: BLE001
        return f"Не получилось заблокировать экран: {exc}"
    from nemus.utils.logger import logger

    logger.warning(
        "NemoGuard не настроен: сработала системная блокировка Windows. "
        "Если в Windows нет пароля, она ничего не защищает — "
        "задай пароль NemoGuard: python -m nemoguard set-password."
    )
    return "Экран заблокирован средствами Windows."


# ---------------------------------------------------------- запуск программ
#: частые сайты: открываем сразу в браузере, без LLM и поиска приложений
_SITE_URLS: dict[str, tuple[str, str]] = {
    "гугл": ("https://www.google.com", "Google"),
    "google": ("https://www.google.com", "Google"),
    "ютуб": ("https://www.youtube.com", "YouTube"),
    "youtube": ("https://www.youtube.com", "YouTube"),
    "яндекс": ("https://ya.ru", "Яндекс"),
    "yandex": ("https://ya.ru", "Яндекс"),
    "вк": ("https://vk.com", "ВК"),
    "vk": ("https://vk.com", "ВК"),
    "вконтакте": ("https://vk.com", "ВК"),
    "почта": ("https://mail.google.com", "почту"),
    "gmail": ("https://mail.google.com", "Gmail"),
}

_OPEN_RE = re.compile(r"^(?:открой|запусти|включи|стартуй)\s+(.+)$")
_OPEN_SKIP = re.compile(
    r"(?i)(файл|папк|директор|сайт|ссылк|вкладк|музык|видео|фото|документ|"
    r"страниц|каталог|архив|http|\.\w{2,4}\b|[\\/])"
)


_WINDOW_MIN_RE = re.compile(
    r"^(?:"
    r"(?:сверн\w*|убери)(?:\s+(?:все|всё|свои))?\s+окн\w*"
    r"|сверни(?:\s+(?:все|всё))?"
    r"|свернуть(?:\s+(?:все|всё))?"
    r"|покажи рабочий стол"
    r")$"
)


def _window_command(text: str) -> str | None:
    """«Сверни все окна» — горячая клавиша Win+D, без LLM."""
    if not _WINDOWS or not _WINDOW_MIN_RE.fullmatch(text):
        return None
    try:
        user32 = ctypes.windll.user32
        vk_lwin, vk_d = 0x5B, 0x44
        user32.keybd_event(vk_lwin, 0, 0, 0)
        user32.keybd_event(vk_d, 0, 0, 0)
        user32.keybd_event(vk_d, 0, 2, 0)
        user32.keybd_event(vk_lwin, 0, 2, 0)
    except Exception as exc:  # noqa: BLE001
        return f"Не получилось свернуть окна: {exc}"
    return "Свернула все окна."


#: для этих слов сначала пробуем открыть приложение на компьютере,
#: а сайт открываем только если приложение не найдено
_APP_FIRST: dict[str, tuple[str, str, str]] = {
    "телеграм": ("telegram", "https://web.telegram.org", "Telegram"),
    "телеграмм": ("telegram", "https://web.telegram.org", "Telegram"),
    "telegram": ("telegram", "https://web.telegram.org", "Telegram"),
}


def _open_app(name: str) -> bool:
    """Пробует запустить установленное приложение по имени."""
    try:
        from nemus.core.tools.system import OpenApplicationTool

        result: Any = OpenApplicationTool().execute(path=name)
    except Exception:  # noqa: BLE001
        return False
    return bool(getattr(result, "ok", False))


def _open_command(text: str) -> str | None:
    m = _OPEN_RE.fullmatch(text)
    if not m:
        return None
    target = m.group(1).strip().strip("«»\"'")
    if not target or len(target) > 40:
        return None
    app = _APP_FIRST.get(target)
    if app is not None:
        app_name, url, label = app
        if _open_app(app_name):
            return f"Открываю приложение {label}."
        site = (url, label)
    else:
        site = _SITE_URLS.get(target)
    if site is not None:
        url, label = site
        try:
            if _WINDOWS:
                os.startfile(url)  # type: ignore[attr-defined]  # noqa: S606
            else:
                import webbrowser

                webbrowser.open(url)
        except Exception:  # noqa: BLE001
            return None
        return f"Открываю {label}."
    if _OPEN_SKIP.search(target):
        return None
    if len(target.split()) > 3:
        return None
    try:
        from nemus.core.tools.system import OpenApplicationTool

        result: Any = OpenApplicationTool().execute(path=target)
    except Exception:  # noqa: BLE001
        return None
    if getattr(result, "ok", False):
        return f"Открываю: {target}."
    return f"Не нашла приложение «{target}»."


def _game_mode_command(norm: str) -> str | None:
    """Игровой режим голосом: «включи игровой режим» и т.п."""
    if norm in (
        "игровой режим", "режим игры", "включи игровой режим",
        "включи режим игры", "вруби игровой режим",
    ):
        from nemus.core import game_mode

        if game_mode.is_active():
            return "Игровой режим уже включён."
        # даём договорить ответ, потом выключаем микрофон и всё лишнее
        threading.Timer(
            1.6, lambda: game_mode.set_active(True, "voice")
        ).start()
        return "Включаю игровой режим. Переводчик — Control Alt T."
    if norm in (
        "выключи игровой режим", "выключи режим игры",
        "отключи игровой режим", "отключи режим игры",
    ):
        from nemus.core import game_mode

        game_mode.set_active(False, "voice")
        return "Игровой режим выключен."
    if norm in ("игровой режим включён", "статус игрового режима"):
        from nemus.core import game_mode

        return (
            "Игровой режим включён."
            if game_mode.is_active()
            else "Игровой режим выключен."
        )
    return None


def try_fast_command(text: str) -> str | None:
    """Возвращает мгновенный ответ или None, если команда не распознана."""
    raw = (text or "").strip()
    if not raw or len(raw) > 80:
        return None
    # STT часто оставляет в начале «Нимус, открой Google» — снимаем слово
    # активации, иначе быстрая команда не совпадает и уходит в агента
    try:
        from nemus.config import get_config
        from nemus.voice.wakeword import strip_wake_prefix

        words = get_config().voice.wake_word.words or []
        stripped = strip_wake_prefix(raw, words)
        if stripped:
            raw = stripped
    except Exception:  # noqa: BLE001
        pass
    norm = _norm(raw)
    if norm in _TIME_EXACT:
        return _time_reply()
    if norm in _DATE_EXACT:
        return _date_reply()
    for handler in (
        _volume_command,
        _media_command,
        _lock_command,
        _game_mode_command,
        _window_command,
        _open_command,
    ):
        try:
            reply = handler(norm)
        except Exception:  # noqa: BLE001
            reply = None
        if reply:
            return reply
    return None


__all__ = ["try_fast_command"]
