"""Мгновенные системные команды без LLM (~0.1 с).

Распознаёт короткие фразы вроде «который час», «громче», «пауза»,
«заблокируй экран», «открой блокнот» и выполняет их напрямую, не тратя
токены модели. Если фраза не подошла — возвращает None, и запрос идёт
обычным путём (сценарии → агент).
"""

from __future__ import annotations

import ctypes
import platform
import re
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
    "заблокируй систему",
}


def _lock_command(text: str) -> str | None:
    if text not in _LOCK_PHRASES:
        return None
    if not _WINDOWS:
        return None
    try:
        ctypes.windll.user32.LockWorkStation()
    except Exception as exc:  # noqa: BLE001
        return f"Не получилось заблокировать экран: {exc}"
    return "Экран заблокирован."


# ---------------------------------------------------------- запуск программ
_OPEN_RE = re.compile(r"^(?:открой|запусти|включи|стартуй)\s+(.+)$")
_OPEN_SKIP = re.compile(
    r"(?i)(файл|папк|директор|сайт|ссылк|вкладк|музык|видео|фото|документ|"
    r"страниц|каталог|архив|http|\.\w{2,4}\b|[\\/])"
)


def _open_command(text: str) -> str | None:
    m = _OPEN_RE.fullmatch(text)
    if not m:
        return None
    target = m.group(1).strip().strip("«»\"'")
    if not target or len(target) > 40 or _OPEN_SKIP.search(target):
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
    return None


def try_fast_command(text: str) -> str | None:
    """Возвращает мгновенный ответ или None, если команда не распознана."""
    raw = (text or "").strip()
    if not raw or len(raw) > 80:
        return None
    norm = _norm(raw)
    if norm in _TIME_EXACT:
        return _time_reply()
    if norm in _DATE_EXACT:
        return _date_reply()
    for handler in (
        _volume_command,
        _media_command,
        _lock_command,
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
