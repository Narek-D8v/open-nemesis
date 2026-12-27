"""Роутинг запросов по сложности.

Простые вопросы (короткие, без кода, рассуждений и действий на компьютере)
идут в лёгкую/дешёвую модель через быстрый путь. Код, отладка, сложные
рассуждения и любые действия (открыть, найти, скачать, напомнить) остаются
на старшей модели с полным агентским циклом и инструментами.

Замер до/после — по ``telemetry.jsonl``: в трассе запроса видно модель и
длительность; сравни среднюю длительность и долю обращений к старшей модели.
"""

from __future__ import annotations

import re

from nemus.core.language import CREATION_ACTIONS, is_simple_request

#: признаки кода/отладки — всегда старшая модель
_CODE_MARKERS = (
    "код", "программ", "скрипт", "функци", "класс ", "def ", "class ", "sql",
    "html", "css", "javascript", "python", "regex", "регулярк", "traceback",
    "ошибк", "исключени", "баг", "debug", "рефактор", "api", "json", "библиотек",
    "ооп", "алгоритм", "сложност", "оптимизац", "тест", "юнит",
)
#: признаки рассуждений/больших задач — старшая модель
_REASONING_MARKERS = (
    "почему", "объясни", "докажи", "сравни", "проанализируй", "аргумент",
    "спроектируй", "архитектур", "стратег", "план", "исследуй", "подробно",
    "развернуто", "эссе", "статья", "сочини", "придумай", "реши задачу",
    "математик", "формул", "интеграл", "уравнени", "переведи текст",
)
#: действия на компьютере/в интернете — нужны инструменты, не быстрый путь
_ACTION_MARKERS = (
    "открой", "запусти", "включи", "выключи", "поставь", "найди", "поищи",
    "скачай", "загрузи", "установи", "создай", "удали", "переименуй",
    "напомни", "запиши", "сохрани", "покажи", "посмотри", "проверь",
    "погода", "курс", "новости", "расписан", "почт", "сообщени", "позвони",
    "переведи файл", "озвучь", "скажи голосом", "голосов",
    "прочитай", "посчитай", "вычисли", "сложи", "раздели", "узнай",
    "файл", "выражени", "время", "дата", "число", "note",
    "позови", "инструмент", "вызови", "tool",
    "сверн", "разверн", "закрой", "закры", "переключ", "отключ",
    "подключ", "перезагруз", "заблокируй", "убери", "нажми", "сделай",
    "перемест", "измени",
)
_SENTENCE_RE = re.compile(r"[^\n]{1,160}")


def route_complexity(text: str) -> str:
    """Возвращает ``"simple"`` или ``"complex"``."""
    raw = (text or "").strip()
    if not raw or len(raw) > 160 or "\n" in raw:
        return "complex"
    low = raw.lower()
    if is_simple_request(raw):
        return "simple"
    if any(marker in low for marker in _CODE_MARKERS):
        return "complex"
    if any(marker in low for marker in _REASONING_MARKERS):
        return "complex"
    if any(marker in low for marker in _ACTION_MARKERS):
        return "complex"
    words = re.findall(r"[a-zа-яё]+", low)
    if any(word in CREATION_ACTIONS for word in words):
        return "complex"
    # короткий вопрос/реплика без признаков сложности
    if len(low) <= 140 and (low.endswith("?") or len(words) <= 18):
        return "simple"
    return "complex"


def route_model(config: object) -> str | None:
    """Какую лёгкую модель использовать для простых вопросов (или None)."""
    llm = getattr(config, "llm", None)
    if llm is None:
        return None
    simple = (getattr(llm, "simple_model", "") or "").strip()
    fast = (getattr(llm, "fast_model", "") or "").strip()
    return simple or fast or None


__all__ = ["route_complexity", "route_model"]
