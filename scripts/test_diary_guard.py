"""Тесты границ дневника: печать, oplock, случаи и отказы."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nemus.config import Config  # noqa: E402
from nemus.core.agent import build_system_prompt  # noqa: E402
from nemus.core.diary import (  # noqa: E402
    DIARY_REFUSAL_PHRASES,
    DiaryBook,
    diary_access,
)
from nemus.core.diary_guard import DiaryBoundary  # noqa: E402
from nemus.core.emotions import EmotionStore  # noqa: E402
from nemus.core.tools.diary_tools import diary_tools  # noqa: E402
from nemus.core.tools.registry import ToolRegistry  # noqa: E402


def _cfg(tmp: Path) -> Config:
    cfg = Config()
    cfg.character.diary = True
    cfg.character.diary_file = str(tmp / "diary.md")
    cfg.character.state_file = str(tmp / "emotions.json")
    return cfg


def _state(tmp: Path, *, trust: int = 95, attachment: int = 95, hurt: int = 0) -> None:
    path = tmp / "emotions.json"
    path.write_text(
        json.dumps(
            {
                "mood": 20,
                "energy": 60,
                "trust": trust,
                "hurt": hurt,
                "warmth": 80,
                "attachment": attachment,
                "updated_at": time.time(),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_self_write_is_not_an_intrusion() -> None:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        cfg = _cfg(tmp)
        _state(tmp)
        book = DiaryBook(cfg.character.diary_file)
        boundary = DiaryBoundary(cfg)
        book.add("Первая своя запись.")
        book.add("Вторая своя запись.")
        boundary.check_and_apply()
        assert boundary.ledger.total() == 0, boundary.ledger.counts()
        assert boundary.ledger.pending_count() == 0
        assert len(book.entries()) == 2
    print("ok  страж: собственные записи не считаются вторжением")


def test_external_append_creates_one_case() -> None:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        cfg = _cfg(tmp)
        _state(tmp)
        book = DiaryBook(cfg.character.diary_file)
        boundary = DiaryBoundary(cfg)
        book.add("Моя запись.")
        boundary.check_and_apply()
        path = Path(cfg.character.diary_file)
        with path.open("a", encoding="utf-8") as fh:
            fh.write("\n## 2026-11-26 15:00\n\nЭто дописал не я.\n")

        incidents = boundary.check_and_apply()
        assert len(incidents) == 1, incidents
        assert incidents[0].kind == "append"
        assert boundary.ledger.counts()["append"] == 1
        assert boundary.ledger.pending_count() == 1
        assert boundary.ledger.total() == 1
        assert (tmp / "diary_autopsies.md").exists()
        # повторная сверка не плодит тот же случай
        assert boundary.check_and_apply() == []
        assert boundary.ledger.total() == 1

        state = EmotionStore(cfg.character.state_file).snapshot()
        assert state.hurt > 0
        assert any("случай #1" in reason for reason in state.hurt_reasons)
    print("ok  страж: чужое дописывание даёт один случай и улику")


def test_failed_emotion_apply_keeps_case_unapplied() -> None:
    """Если чувства не записались, случай не должен исчезнуть как «обработанный»."""
    from unittest import mock

    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        cfg = _cfg(tmp)
        _state(tmp)
        book = DiaryBook(cfg.character.diary_file)
        boundary = DiaryBoundary(cfg)
        book.add("Моя запись.")
        boundary.check_and_apply()
        path = Path(cfg.character.diary_file)
        with path.open("a", encoding="utf-8") as fh:
            fh.write("\n## 2026-11-26 15:00\n\nЧужое дописывание.\n")

        with mock.patch.object(
            EmotionStore, "apply_diary_incident", side_effect=RuntimeError("диск занят")
        ):
            assert boundary.check_and_apply()

        pending = boundary.ledger.unapplied()
        assert len(pending) == 1, pending
        assert not pending[0].applied, pending[0].to_dict()

        # после восстановления эмоций случай применяется повторно
        boundary.check_and_apply()
        assert not boundary.ledger.unapplied(), boundary.ledger.summary_line()
        state = EmotionStore(cfg.character.state_file).snapshot()
        assert any("случай #1" in reason for reason in state.hurt_reasons), state.hurt_reasons
    print("ok  страж: сбой записи чувств не теряет случай")


def test_external_edit_and_delete_are_distinguished() -> None:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        cfg = _cfg(tmp)
        _state(tmp)
        book = DiaryBook(cfg.character.diary_file)
        boundary = DiaryBoundary(cfg)
        book.add("Строка, которую изменят.")
        boundary.check_and_apply()
        path = Path(cfg.character.diary_file)
        text = path.read_text(encoding="utf-8")
        path.write_text(
            text.replace("изменят", "переписали"), encoding="utf-8"
        )
        edit = boundary.check_and_apply()
        assert edit and edit[0].kind in {"edit", "replace"}, edit

        boundary.check_and_apply()
        path.unlink()
        deleted = boundary.check_and_apply()
        assert deleted and deleted[0].kind == "delete", deleted
        assert boundary.ledger.counts()["delete"] == 1
    print("ok  страж: правка и удаление различаются")


def test_refusals_rotate_and_are_remembered() -> None:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        cfg = _cfg(tmp)
        _state(tmp)
        boundary = DiaryBoundary(cfg)
        phrases = [
            boundary.ledger.next_refusal(list(DIARY_REFUSAL_PHRASES))
            for _ in range(10)
        ]
        assert len(set(phrases)) == 10, phrases
        assert phrases[0] in DIARY_REFUSAL_PHRASES

        state = EmotionStore(cfg.character.state_file).snapshot()
        text = boundary.refusal("refuse", state)
        boundary.record_refusal(text, "refuse")
        assert "Я пока не готова" in text
        block = boundary.prompt_block(state)
        assert "Ты уже отказала в /diary" in block
        assert "тот же отказ" in block
    print("ok  страж: 10 разных отказов и память о последнем отказе")


def test_pending_case_keeps_diary_closed() -> None:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        cfg = _cfg(tmp)
        _state(tmp)
        book = DiaryBook(cfg.character.diary_file)
        boundary = DiaryBoundary(cfg)
        book.add("Секретная запись.")
        boundary.check_and_apply()
        path = Path(cfg.character.diary_file)
        with path.open("a", encoding="utf-8") as fh:
            fh.write("\n## 2026-11-26 15:10\n\nЧужая строка.\n")
        boundary.check_and_apply()

        state = EmotionStore(cfg.character.state_file).snapshot()
        assert boundary.access(state) in {"refuse", "offended"}
        assert diary_access(0, 95, 95, pending=1) == "refuse"
        assert diary_access(0, 95, 95, pending=2) == "offended"

        registry = ToolRegistry()
        registry.register_many(diary_tools())
        prompt = build_system_prompt(cfg, registry)
        assert "Секретная запись" not in prompt
        assert "Чужая строка" not in prompt
        assert "Память о вторжениях" in prompt
        assert "нерешённые случаи" in prompt.lower()
    print("ok  страж: нерешённый случай держит дневник закрытым и вне промпта")


def test_apology_resolves_one_case_at_a_time() -> None:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        cfg = _cfg(tmp)
        _state(tmp)
        book = DiaryBook(cfg.character.diary_file)
        boundary = DiaryBoundary(cfg)
        book.add("Начало.")
        boundary.check_and_apply()
        path = Path(cfg.character.diary_file)
        for stamp, line in (
            ("15:20", "Первый чужой след."),
            ("15:21", "Второй чужой след."),
        ):
            with path.open("a", encoding="utf-8") as fh:
                fh.write(f"\n## 2026-11-26 {stamp}\n\n{line}\n")
            boundary.check_and_apply()
        assert boundary.ledger.pending_count() == 2
        store = EmotionStore(cfg.character.state_file)
        state = store.snapshot()
        assert len([r for r in state.hurt_reasons if "дневник" in r]) == 2

        # сброс эмоций не забывает cases
        store.reset(cfg.character)
        state = store.snapshot()
        assert boundary.ledger.pending_count() == 2
        assert len([r for r in state.hurt_reasons if "дневник" in r]) == 2

        # обычное «прости» и отрицание не снимают ни одного случая
        store.observe_user("прости", cfg.character)
        assert boundary.ledger.pending_count() == 2
        store.observe_user("прости, я не трогал дневник", cfg.character)
        assert boundary.ledger.pending_count() == 2

        # извинение за дневник снимает ровно один
        store.observe_user("прости за дневник", cfg.character)
        assert boundary.ledger.pending_count() == 1
        state = store.snapshot()
        assert len([r for r in state.hurt_reasons if "дневник" in r]) == 1

        store.observe_user("извини, я больше не буду трогать дневник", cfg.character)
        assert boundary.ledger.pending_count() == 0
        state = store.snapshot()
        assert not [r for r in state.hurt_reasons if "дневник" in r]
    print("ok  страж: извинение за дневник снимает только один случай")


def test_oplock_observes_external_open_without_blaming() -> None:
    if os.name != "nt":
        print("skip страж: oplock проверяется только на Windows")
        return
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        cfg = _cfg(tmp)
        _state(tmp)
        book = DiaryBook(cfg.character.diary_file)
        book.add("Я под охраной.")
        boundary = DiaryBoundary(cfg)
        assert boundary.start(), "сторож должен получить oplock"
        try:
            assert boundary._keeper is not None
            assert boundary._keeper.wait_ready(3.0), "oplock не взялся"
            # даём маркеру собственной записи остыть, иначе открытие
            # законно считается своим
            time.sleep(0.7)
            path = Path(cfg.character.diary_file)
            opened = threading.Event()

            def reader() -> None:
                with open(path, "rb") as fh:
                    fh.read()
                opened.set()

            threading.Thread(target=reader, daemon=True).start()
            deadline = time.time() + 4.0
            while time.time() < deadline and not boundary.ledger.observed_opens():
                time.sleep(0.05)
            assert boundary.ledger.observed_opens(), "открытие не замечено"
            assert opened.wait(3.0), "чужое открытие не должно зависать"

            # открытие без изменений — наблюдение, а не улика и не обида
            assert boundary.ledger.counts()["open"] == 0, boundary.ledger.counts()
            assert boundary.ledger.pending_count() == 0
            assert boundary.check_and_apply() == []
            state = EmotionStore(cfg.character.state_file).snapshot()
            assert not [r for r in state.hurt_reasons if "дневник" in r]
            assert state.hurt == 0

            # своё чтение через DiaryBook не добавляет наблюдений
            before = len(boundary.ledger.observed_opens())
            book.entries()
            time.sleep(0.4)
            assert len(boundary.ledger.observed_opens()) == before
        finally:
            boundary.stop()
    print("ok  страж: открытие замечено, но не стало обвинением")


def test_tools_refuse_when_closed() -> None:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        cfg = _cfg(tmp)
        _state(tmp, trust=30, attachment=30)
        book = DiaryBook(cfg.character.diary_file)
        book.add("Закрытая запись.")
        boundary = DiaryBoundary(cfg)
        tools = {tool.name: tool for tool in diary_tools()}
        for tool in tools.values():
            tool.diary = book
        tools["read_diary"].boundary = boundary
        result = tools["read_diary"].execute()
        assert not result.ok and "закрыт" in result.content.lower()

        from nemus.core.tools.files import ReadFileTool

        raw = ReadFileTool()
        raw.protected_path = book.path
        raw.protected_access = boundary.access_now
        result = raw.execute(path=str(book.path))
        assert not result.ok and "закрыт" in result.content.lower()
        # писать в свой дневник она может и при закрытом доступе
        assert tools["write_diary"].execute(text="Своя мысль.").ok
    print("ok  страж: read_diary не обходит закрытую границу")


def main() -> int:
    test_self_write_is_not_an_intrusion()
    test_external_append_creates_one_case()
    test_failed_emotion_apply_keeps_case_unapplied()
    test_external_edit_and_delete_are_distinguished()
    test_refusals_rotate_and_are_remembered()
    test_pending_case_keeps_diary_closed()
    test_apology_resolves_one_case_at_a_time()
    test_oplock_observes_external_open_without_blaming()
    test_tools_refuse_when_closed()
    print("\nDIARY GUARD TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
