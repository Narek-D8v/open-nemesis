"""Чистка ответа и снятие черновика.

Регресс к 14.12.2026: ответ пришёл как «Чем зай、мёмся?» — иероглифическая
запятая внутри слова, а точки «печатает…» остались после ответа.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from nemus.core.telegram_bot.progress import _DraftProgress
from nemus.core.telegram_format import clean_reply


def test_stray_cjk_comma_is_removed():
    assert clean_reply("На месте, Нар! Чем зай、мёмся?") == (
        "На месте, Нар! Чем займёмся?"
    )


def test_normal_text_is_kept():
    text = "Готово: файл сохранён… Проверь, пожалуйста!"
    assert clean_reply(text) == text


def test_fullwidth_and_invisible_chars_are_removed():
    assert clean_reply("Привет， мир！") == "Привет мир"
    assert clean_reply("При\u200bвет") == "Привет"


def test_extra_spaces_are_collapsed():
    assert clean_reply("два   пробела\nи  ещё") == "два пробела\nи ещё"


def test_empty_stays_empty():
    assert clean_reply("") == ""
    assert clean_reply("   ") == ""


class _FlakyDraftApi:
    """Первый вызов снятия черновика падает, второй проходит."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def send_message_draft(self, chat_id: int, draft_id: int, text: str) -> bool:
        self.calls.append(text)
        if len(self.calls) == 1:
            raise RuntimeError("Timed out")
        return True


def test_draft_close_retries_after_failure():
    api = _FlakyDraftApi()
    draft = _DraftProgress(api, SimpleNamespace(), 1)
    draft._base = "⏳ Думаю…"
    asyncio.run(draft.close())
    # первая попытка упала, вторая сняла черновик
    assert api.calls == ["", ""]


def test_draft_close_is_idempotent():
    api = _FlakyDraftApi()
    draft = _DraftProgress(api, SimpleNamespace(), 1)
    asyncio.run(draft.close())
    before = len(api.calls)
    asyncio.run(draft.close())
    assert len(api.calls) == before
