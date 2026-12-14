"""Голосовые ответы в Telegram: текст для речи и интонация.

Голосовое сообщение — это не «прочитать весь ответ вслух». В речь идёт
короткая живая версия: без блоков кода, ссылок, разметки и служебных строк,
иначе синтез читает `**`, `https://` и таблицы. Интонация (скорость, громкость,
высота) считается от текущего состояния Немуси — так голос совпадает с
настроением, а не звучит одинаково всегда.
"""

from __future__ import annotations

import re

from nemus.core.telegram_format import strip_html

#: больше этого в одно голосовое не кладём: длинную речь никто не слушает
VOICE_TEXT_LIMIT = 700
#: ниже этого — не озвучиваем; короткое «ок» лучше прочитать глазами
VOICE_MIN_CHARS = 8

#: прямая просьба озвучить ответ — единственный случай, кроме голосового ввода
#: «гс» само по себе слишком часто встречается не в просьбе — только с
#: глаголом: «скинь гс», «ответь гс», «хочу гс»
_VOICE_REQUEST = re.compile(
    r"(?i)(?:"
    r"(?:^|[^\wа-яё])(?:голосом|голос|голосово[ей]|голосовы[ймхе]|"
    r"голосовух\w*|озвуч\w*|вслух|проговори\w*|"
    r"произнеси\w*|услыш\w*|послуша\w*|говори)(?:[^\wа-яё]|$)"
    r"|(?:скинь|пришли|прислать|отправь|запиши|включи|давай|хочу|можно|"
    r"ответь)[^.!?\n]{0,20}\bгс\b"
    r")"
)

_CODE_FENCE = re.compile(r"```.*?```", re.S)
_INLINE_CODE = re.compile(r"`([^`]+)`")
_MARKDOWN_LINK = re.compile(r"\[([^\]]+)\]\((?:https?://|tg://)[^)]+\)")
_URL = re.compile(r"https?://\S+", re.I)
_HEADING = re.compile(r"(?m)^\s{0,3}#{1,6}\s*")
_LIST = re.compile(r"(?m)^\s*(?:[-*+•]|\d+[.)])\s+")
_TABLE = re.compile(r"(?m)^\s*\|.*\|\s*$")
_EMPHASIS = re.compile(r"(?<!\w)(\*\*|__|\*|_|~~)(\S.*?)\1(?!\w)")
_SPACES = re.compile(r"[ \t]{2,}")
_LINES = re.compile(r"\n{2,}")


def strip_for_speech(text: str) -> str:
    """Оставляет только то, что нормально звучит вслух.

    Код, ссылки и таблицы выбрасываются целиком: синтезатор читает их
    посимвольно и превращает ответ в мусор. Если после чистки ничего не
    осталось, вызывающий код не отправляет голосовое.
    """
    body = strip_html(text or "")
    body = _CODE_FENCE.sub(" ", body)
    body = _INLINE_CODE.sub(r"\1", body)
    body = _MARKDOWN_LINK.sub(r"\1", body)
    body = _URL.sub("", body)
    body = _TABLE.sub(" ", body)
    body = _HEADING.sub("", body)
    body = _LIST.sub("", body)
    body = _EMPHASIS.sub(r"\2", body)
    body = body.replace("|", " ").replace("→", " ").replace("—", " — ")
    body = _SPACES.sub(" ", body)
    body = _LINES.sub("\n", body).strip()
    return body


def asks_for_voice(text: str) -> bool:
    """Просит ли человек ответить голосом прямо в этом сообщении.

    Голосовое по умолчанию — не «каждое сообщение озвучивается», а ответ на
    голосовой ввод или на явную просьбу («скажи голосом», «озвучь», «гс»).
    """
    return bool(_VOICE_REQUEST.search((text or "").strip()))


def clip_for_speech(text: str, limit: int = VOICE_TEXT_LIMIT) -> str:
    """Обрезает речь по границе предложения, а не посреди слова."""
    body = " ".join(strip_for_speech(text).split())
    if len(body) <= limit:
        return body
    cut = body[:limit]
    for mark in (". ", "! ", "? ", "… ", "; ", ", "):
        index = cut.rfind(mark)
        if index >= limit // 2:
            return cut[: index + 1].strip()
    return cut.rsplit(" ", 1)[0].strip()


def speech_style(
    mood: int = 0,
    energy: int = 60,
    hurt: int = 0,
    *,
    base_rate: str = "+0%",
    base_volume: str = "+0%",
) -> tuple[str, str, str]:
    """Возвращает ``(rate, volume, pitch)`` для edge-tts по состоянию.

    Плохое настроение и обида делают голос тише, медленнее и ниже; энергия
    добавляет скорости и высоты. Дельты ограничены, чтобы голос не срывался в
    мультяшный или неразборчивый.
    """
    mood_delta = max(-1.0, min(1.0, mood / 100.0))
    energy_delta = max(-1.0, min(1.0, (energy - 60) / 40.0))
    hurt_delta = max(0.0, min(1.0, hurt / 100.0))
    rate = _percent(base_rate) + round(
        mood_delta * 8 + energy_delta * 6 - hurt_delta * 8
    )
    volume = _percent(base_volume) + round(
        mood_delta * 4 + energy_delta * 4 - hurt_delta * 6
    )
    pitch = round(mood_delta * 12 + energy_delta * 8 - hurt_delta * 10)
    rate = max(-35, min(35, rate))
    volume = max(-35, min(20, volume))
    pitch = max(-30, min(30, pitch))
    return f"{rate:+d}%", f"{volume:+d}%", f"{pitch:+d}Hz"


def _percent(raw: str | int | None) -> int:
    try:
        return int(str(raw or 0).strip().rstrip("%").replace("+", ""))
    except (TypeError, ValueError):
        return 0


__all__ = [
    "VOICE_MIN_CHARS",
    "VOICE_TEXT_LIMIT",
    "asks_for_voice",
    "clip_for_speech",
    "speech_style",
    "strip_for_speech",
]
