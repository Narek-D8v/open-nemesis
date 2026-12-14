"""Сценарный прогон агента с таблицей замеров по шагам.

Запуск:  venv\\Scripts\\python.exe scripts/run_scenarios.py

Прогоняет типовые сценарии (см. ``tests/test_scenarios.py``) через агентский
цикл: реальное время инструментов и шагов — настоящее, модель подменена
скриптом, поэтому токены в отчёте — тестовые (120/30 на вызов). Живые прогоны
пишутся в ``data/telemetry.jsonl`` самим агентом и видны в ``telemetry``.
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

from nemus.core import telemetry  # noqa: E402
from tests.test_scenarios import (  # noqa: E402
    SCENARIOS,
    final_text,
    run_scenario,
)


def main() -> int:
    rows: list[tuple[str, float, int, str, bool]] = []
    failed = 0
    with tempfile.TemporaryDirectory() as tmp:
        for name, prompt, turns, expected in SCENARIOS:
            workdir = Path(tmp) / name
            workdir.mkdir(parents=True, exist_ok=True)
            started = time.perf_counter()
            try:
                events, _agent, _llm = run_scenario(workdir, prompt, turns)
                text = final_text(events)
                tools = [event for event in events if event.kind == "tool_result"]
                ok = bool(text) and len(tools) == expected
            except Exception as exc:  # noqa: BLE001
                text, tools, ok = f"{type(exc).__name__}: {exc}", [], False
            elapsed = (time.perf_counter() - started) * 1000.0
            failed += 0 if ok else 1
            rows.append((name, elapsed, len(tools), text[:40].replace("\n", " "), ok))

        print(f"{'сценарий':<18}{'мс':>9}{'шагов':>7}  итог")
        print("-" * 58)
        for name, elapsed, steps, text, ok in rows:
            mark = "ok" if ok else "FAIL"
            print(f"{name:<18}{elapsed:>9.0f}{steps:>7}  {mark}  {text}")

        records: list[dict] = []
        for name, *_rest in SCENARIOS:
            path = Path(tmp) / name / "telemetry.jsonl"
            if path.exists():
                records.extend(
                    telemetry.TelemetryStore(path).runs()
                )
        if records:
            combined = Path(tmp) / "telemetry.jsonl"
            combined.write_text(
                "\n".join(json.dumps(record, ensure_ascii=False) for record in records)
                + "\n",
                encoding="utf-8",
            )
            print()
            print(telemetry.format_summary(telemetry.TelemetryStore(combined).summary()))
    print()
    print(f"Итого: {len(rows) - failed}/{len(rows)} сценариев успешно.")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
