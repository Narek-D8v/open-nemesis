"""Регрессии Немуси: маршруты, фильтр инструментов, промпт, память, ночь.

Быстрый офлайн-прогон (без сети и без Telegram): перед сменой модели,
промпта или конфига он показывает, не сломались ли ключевые решения.
Запуск: venv/Scripts/python.exe scripts/eval_nemus.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nemus.config import Config, get_config  # noqa: E402
from nemus.core.language import (  # noqa: E402
    claims_completed_action,
    is_creation_request,
    is_direct_action_request,
    is_task_substitution,
    looks_like_access_denial,
)
from nemus.core.notes import NoteBook  # noqa: E402

FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"ok   {name}")
    else:
        FAILURES.append(f"{name}{' — ' + detail if detail else ''}")
        print(f"FAIL {name}{' — ' + detail if detail else ''}")


def test_direct_actions() -> None:
    direct = [
        "Запусти Роблокс, будем вместе учится водить машину",
        "открой ютуб",
        "сделай громче",
        "сделай скриншот",
        "запусти блокнот",
    ]
    work = [
        "сделай сайт",
        "открой файл и исправь баг",
        "открой ютуб и найди видео про котов",
        "напиши скрипт",
    ]
    for text in direct:
        check(f"прямое действие: {text!r}", is_direct_action_request(text))
    for text in work:
        check(f"не одно действие: {text!r}", not is_direct_action_request(text))
    check("сайт — создание", is_creation_request("сделай сайт"))


def test_substitution_and_claims() -> None:
    ask = "Запусти Роблокс, будем вместе учится водить машину"
    stale = (
        "Готово! Я написала и запустила анти-афк скрипт на Python (antiafk.py). "
        "Путь: D:/Nemesis/data/workspace/antiafk.py"
    )
    check("подмена задачи ловится", is_task_substitution(ask, stale))
    check(
        "ответ по просьбе не ловится",
        not is_task_substitution(ask, "Запустила Roblox, окно открыто."),
    )
    check(
        "про скрипт просили — не подмена",
        not is_task_substitution("напиши и запусти скрипт", stale),
    )
    check("отчёт о действии", claims_completed_action("Готово, открыла Roblox."))
    check("вопрос — не отчёт", not claims_completed_action("Открыть Roblox?"))
    check(
        "отказ — не отчёт",
        not claims_completed_action("Не смогла открыть, не нашла ярлык."),
    )
    check(
        "выдуманный отказ ловится",
        looks_like_access_denial("У меня нет доступа к твоему компьютеру."),
    )


def test_prompt_and_tools() -> None:
    from nemus.core.agent import Agent, build_system_prompt
    from nemus.core.factory import build_core
    from nemus.core.permissions import PermissionManager

    cfg = get_config(reload=True)
    core = build_core(cfg)
    try:
        prompt = build_system_prompt(cfg, core.registry)
        check(
            "промпт уложился в бюджет",
            len(prompt) < 45_000,
            f"{len(prompt)} символов",
        )
        check(
            "каталог скиллов без описаний",
            "Здесь только имена" in prompt,
            "описания всё ещё в промпте",
        )
        check(
            "эмоции в конце промпта (стабильный префикс)",
            prompt.find("ХАРАКТЕР И ЧУВСТВА") > len(prompt) // 2,
        )
        agent = Agent(cfg, core.llm, core.registry, PermissionManager(cfg))
        chat = agent._schemas_for("Открой ютуб")
        media = agent._schemas_for("Создай видео про кота")
        names = {str(s["function"]["name"]) for s in chat}
        media_names = {str(s["function"]["name"]) for s in media}
        blob = len(json.dumps(chat, ensure_ascii=False))
        full = len(json.dumps(core.registry.schemas(), ensure_ascii=False))
        check(
            "чат видит меньше схем, чем всего",
            len(chat) < len(core.registry.schemas()),
            f"{len(chat)} из {len(core.registry.schemas())}",
        )
        check(
            "схемы чата легче полного набора",
            blob < full * 0.7,
            f"{blob} из {full} символов",
        )
        check("open_application всегда доступен", "open_application" in names)
        check("create_video не мешает в чате", "create_video" not in names)
        agent._direct_action = True
        check(
            "директива простого действия в промпте",
            "ПРОСТОЕ ДЕЙСТВИЕ" in str(agent._system_for_model().content),
        )
        agent._direct_action = False
        check(
            "без действия директивы нет",
            "ПРОСТОЕ ДЕЙСТВИЕ" not in str(agent._system_for_model().content),
        )
        check(
            "видео-запрос возвращает create_video",
            "create_video" in media_names,
        )
    finally:
        close = getattr(core, "close", None)
        if callable(close):
            close()


def test_notes_compact() -> None:
    folder = Path(tempfile.mkdtemp(prefix="nemus_eval_"))
    path = folder / "notes.md"
    path.write_text(
        "# Заметки о пользователе\n\n"
        "* старая техзаметка про Spotify\n"
        "* ещё одна\n"
        "- 2026-11-10 00:00 — Пользователя зовут Нарек\n"
        "- 2026-11-10 00:00 — Пользователя зовут Нарек\n"
        "- 2026-11-11 12:00 — Любит кофе без сахара\n",
        encoding="utf-8",
    )
    result = NoteBook(path).compact()
    notes = NoteBook(path).notes()
    check("уборка заметок: дубль убран", len(notes) == 2, str(result))
    check("уборка заметок: техстроки в архиве", (folder / "notes-technical.md").exists())


def test_git_hints() -> None:
    """Git-темы должны поднимать ветку схем инструментов из MCP."""
    from nemus.core.agent import Agent

    phrases = [
        "закоммить изменения",
        "сделай ветку под фичу",
        "запушь в репозиторий",
        "покажи дифф",
        "смержи ветки",
    ]
    for text in phrases:
        low = text.lower().replace("е", "е")
        check(
            f"git-хинт: {text!r}",
            any(word in low for word in Agent._GIT_HINTS),
        )
    check(
        "обычный чат не просит git-схемы",
        not any(word in "открой ютуб" for word in Agent._GIT_HINTS),
    )


def test_remember_and_stats() -> None:
    """«запомни, что …» и разделение входа в /stats."""
    from nemus.core.telegram_bot import REMEMBER_RE, TelegramBot

    cases = {
        "запомни, что я люблю кофе": "я люблю кофе",
        "Запомни: машина на парковке Б": "машина на парковке Б",
        "запиши в заметки завтра экзамен": "завтра экзамен",
    }
    for text, expected in cases.items():
        match = REMEMBER_RE.match(text)
        check(
            f"команда запоминания: {text!r}",
            bool(match) and match.group(1) == expected,
        )
    for text in ("запомни", "напомни мне про кофе", "запомнить ничего"):
        check(f"не команда запоминания: {text!r}", REMEMBER_RE.match(text) is None)

    folder = Path(tempfile.mkdtemp(prefix="nemus_eval_"))
    log = folder / "nemus.log"
    day = datetime.now().strftime("%Y-%m-%d")
    log.write_text(
        f"{day} 10:00:00 | INFO | x:y - LLM gemini/gemini-3.5-flash: "
        "вход 30000, выход 50, всего 30050 токенов\n"
        f"{day} 10:00:03 | INFO | nemus.core.agent:_stream_response:20 - "
        "LLM gemini/gemini-3.5-flash: вход 20000, выход 40, всего 20040 "
        "токенов\n"
        f"{day} 10:00:05 | INFO | x - LLM gemini/gemini-3.5-flash-lite: "
        "вход 5000, выход 20, всего 5020 токенов\n",
        encoding="utf-8",
    )
    cfg = Config()
    cfg.llm.fast_model = "gemini/gemini-3.5-flash-lite"
    cfg.logging.file = str(log)
    bot = object.__new__(TelegramBot)
    bot.config = cfg
    text = bot._stats_text()
    check("stats: разделён вход шага задачи", "шаги задачи: 1 вызовов, средний вход 20 000" in text, text)
    check(
        "stats: разделён вход коротких вызовов",
        "короткие вызовы: 2 вызовов, средний вход 17 500" in text,
        text,
    )
    check("stats: виден максимум", "максимум 30 000" in text, text)


def test_notes_command() -> None:
    """`/notes`: разбор номеров и удаление записей из журнала."""
    from nemus.core.telegram_bot import _note_line_text, _note_numbers

    check("номера заметок: один", _note_numbers(["2"], 5) == [2])
    check("номера заметок: через запятую", _note_numbers(["2,5"], 5) == [2, 5])
    check("номера заметок: диапазон", _note_numbers(["2-4"], 5) == [2, 3, 4])
    check("номера заметок: мусор отброшен", _note_numbers(["abc", "0", "9"], 5) == [])
    check(
        "строка заметки без даты",
        _note_line_text("- 2026-11-10 00:00 — Пользователя зовут Нарек")
        == "10.11 — Пользователя зовут Нарек",
    )

    folder = Path(tempfile.mkdtemp(prefix="nemus_eval_"))
    path = folder / "notes.md"
    path.write_text(
        "# Заметки о пользователе\n\n# комментарий остаётся\n"
        "- 2026-11-10 00:00 — Первая\n"
        "- 2026-11-11 00:00 — Вторая\n"
        "- 2026-11-12 00:00 — Третья\n",
        encoding="utf-8",
    )
    book = NoteBook(path)
    removed = book.delete(2)
    check("удаление заметки по номеру", removed is not None and "Вторая" in removed)
    check("остались нужные записи", [n.split("— ")[-1] for n in book.notes()] == ["Первая", "Третья"])
    check("комментарии не стёрты", "# комментарий остаётся" in path.read_text(encoding="utf-8"))
    check("удаление несуществующей — None", book.delete(9) is None)
    check("отрицательный номер — None", book.delete(0) is None)


def test_night_mode() -> None:
    from nemus.core.rituals import RitualScheduler

    folder = Path(tempfile.mkdtemp(prefix="nemus_eval_"))
    cfg = Config()
    cfg.rituals.enabled = True
    cfg.rituals.morning = "09:30"
    cfg.rituals.evening = "22:30"
    cfg.rituals.night_start = "23:30"
    cfg.rituals.night_end = "07:30"
    cfg.rituals.dreams = False
    cfg.rituals.state_file = str(folder / "rituals.json")
    clock = [datetime(2026, 11, 27, 22, 31)]
    scheduler = RitualScheduler(cfg, llm=None, now_func=lambda: clock[0])
    scheduler.go_to_sleep()
    check("ночью спит", scheduler.is_asleep())
    clock[0] = datetime(2026, 11, 28, 4, 0)
    check("под утро ещё спит", scheduler.is_asleep())
    clock[0] = datetime(2026, 11, 28, 8, 0)
    check("08:00 — ждёт утреннего ритуала", scheduler.is_asleep())
    clock[0] = datetime(2026, 11, 28, 12, 0)
    check("днём проснулась", not scheduler.is_asleep())
    # зависший флаг с датой из будущего не должен усыплять на сутки
    clock[0] = datetime(2026, 11, 28, 12, 0)
    scheduler.go_to_sleep(datetime(2026, 11, 29, 23, 0))
    check("зависший сон сброшен днём", not scheduler.is_asleep())


def main() -> int:
    test_direct_actions()
    test_substitution_and_claims()
    test_prompt_and_tools()
    test_notes_compact()
    test_git_hints()
    test_remember_and_stats()
    test_notes_command()
    test_night_mode()
    print()
    if FAILURES:
        print(f"Провалено: {len(FAILURES)}")
        for item in FAILURES:
            print(" -", item)
        return 1
    print("ВСЕ РЕГРЕССИИ ПРОШЛИ")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
