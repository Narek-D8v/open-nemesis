"""Нативные опросы: один вопрос, один голос, одна тема.

Опрос — не замена ``ask_user``. ``ask_user`` спрашивает одного собеседника по
ходу задачи, а опрос нужен, когда хочется зафиксировать выбор по одной теме:
куда идти, какой вариант оставить, что важнее. Поэтому здесь нет нескольких
вопросов, рейтингов и анонимности: один вопрос и 2–10 вариантов.
"""

from __future__ import annotations

#: Bot API: вопрос до 300 символов, вариант — до 100
QUESTION_LIMIT = 300
OPTION_LIMIT = 100
MIN_OPTIONS = 2
MAX_OPTIONS = 10


def validate_poll(question: str, options: list[str]) -> tuple[bool, str]:
    """Проверяет опрос до отправки; возвращает (ок, сообщение)."""
    body = (question or "").strip()
    items = [str(item).strip() for item in options if str(item).strip()]
    if not 5 <= len(body) <= QUESTION_LIMIT:
        return False, f"Вопрос должен быть от 5 до {QUESTION_LIMIT} символов."
    if not MIN_OPTIONS <= len(items) <= MAX_OPTIONS:
        return False, (
            f"Нужно от {MIN_OPTIONS} до {MAX_OPTIONS} вариантов ответа."
        )
    if len(set(items)) != len(items):
        return False, "Варианты не должны повторяться."
    if any(len(item) > OPTION_LIMIT for item in items):
        return False, f"Каждый вариант — до {OPTION_LIMIT} символов."
    return True, ""


__all__ = [
    "MAX_OPTIONS",
    "MIN_OPTIONS",
    "OPTION_LIMIT",
    "QUESTION_LIMIT",
    "validate_poll",
]
