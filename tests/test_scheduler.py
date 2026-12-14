"""Планировщик: расписание, повторы, сохранение состояния."""

from __future__ import annotations

import time
from datetime import datetime
from types import SimpleNamespace

from nemus.core.scheduler import Scheduler, next_daily


def make_config(tmp_path, **overrides):
    cfg = SimpleNamespace(
        enabled=True,
        state_file=str(tmp_path / "scheduler.json"),
        poll_seconds=20,
        max_parallel=1,
        max_minutes=30,
        retry_attempts=1,
        retry_delay_minutes=10,
    )
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return SimpleNamespace(scheduler=cfg)


def test_interval_task_runs_and_reschedules(tmp_path):
    calls: list[str] = []
    scheduler = Scheduler(make_config(tmp_path), runner=lambda task: calls.append(task.prompt) or "ok")
    task = scheduler.add("проверь сайт", interval_minutes=30)
    assert task.next_run > time.time() + 25 * 60
    assert scheduler.due() == []

    assert scheduler.tick(now=task.next_run + 1) == [task.id]
    assert calls == ["проверь сайт"]
    refreshed = scheduler.find(task.id)
    assert refreshed is not None
    assert refreshed.run_count == 1
    assert refreshed.last_status == "ok"
    assert refreshed.next_run >= task.next_run


def test_daily_schedule_next_occurrence(tmp_path):
    scheduler = Scheduler(make_config(tmp_path))
    task = scheduler.add("сводка дня", at="09:30")
    assert task.kind == "daily"
    moment = datetime.fromtimestamp(task.next_run)
    assert (moment.hour, moment.minute) == (9, 30)
    assert task.next_run > time.time() - 60


def test_next_daily_rolls_to_tomorrow():
    now = datetime(2026, 1, 1, 12, 0).timestamp()
    assert datetime.fromtimestamp(next_daily("09:00", now)).day == 2
    assert datetime.fromtimestamp(next_daily("13:00", now)).day == 1


def test_once_disables_after_run(tmp_path):
    scheduler = Scheduler(make_config(tmp_path), runner=lambda task: "готово")
    task = scheduler.add("напомни", once=True)
    assert task.next_run <= time.time() + 1
    scheduler.tick(now=task.next_run)
    assert scheduler.find(task.id).enabled is False
    assert scheduler.list() == []


def test_failure_retries_then_gives_up(tmp_path):
    attempts: list[int] = []

    def runner(task):
        attempts.append(1)
        raise RuntimeError("сеть недоступна")

    scheduler = Scheduler(make_config(tmp_path, retry_attempts=1, retry_delay_minutes=5), runner=runner)
    task = scheduler.add("мониторинг", interval_minutes=10)
    scheduler.tick(now=task.next_run + 1)
    after_first = scheduler.find(task.id)
    assert after_first.last_status == "error"
    assert "сеть" in after_first.last_error
    assert after_first.retry_count == 1
    assert after_first.next_run > time.time() + 4 * 60

    scheduler.tick(now=after_first.next_run + 1)
    after_second = scheduler.find(task.id)
    assert after_second.retry_count == 0
    assert len(attempts) == 2
    assert after_second.next_run > time.time() + 9 * 60


def test_state_survives_restart(tmp_path):
    config = make_config(tmp_path)
    first = Scheduler(config, runner=lambda task: "ok")
    task = first.add("утренняя сводка", at="08:00", chat_id=42)
    second = Scheduler(config, runner=lambda task: "ok")
    loaded = second.find(task.id)
    assert loaded is not None
    assert loaded.prompt == "утренняя сводка"
    assert loaded.chat_id == 42
    assert loaded.at == "08:00"


def test_cancel_and_describe(tmp_path):
    scheduler = Scheduler(make_config(tmp_path), runner=lambda task: "ok")
    task = scheduler.add("проверка", interval_minutes=15)
    assert task.id in scheduler.describe()
    assert scheduler.cancel(task.id) is True
    assert scheduler.cancel(task.id) is False
    assert "нет" in scheduler.describe()


def test_empty_prompt_rejected(tmp_path):
    scheduler = Scheduler(make_config(tmp_path))
    try:
        scheduler.add("   ")
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("пустая задача должна отклоняться")
