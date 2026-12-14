"""Телеметрия: прогон, запись в JSONL, сводка."""

from __future__ import annotations

import json
import time

from nemus.core import telemetry


def test_trace_writes_single_jsonl_record(tmp_path):
    path = tmp_path / "telemetry.jsonl"
    store = telemetry.TelemetryStore(path)
    old = telemetry.STORE
    telemetry.STORE = store
    try:
        with telemetry.trace_run(label="test", session="s1"):
            telemetry.record_llm(
                telemetry.LLMSpan(
                    provider="groq",
                    model="groq/openai/gpt-oss-120b",
                    prompt_tokens=100,
                    completion_tokens=20,
                    total_tokens=120,
                    ttft_ms=50.0,
                    duration_ms=1500.0,
                )
            )
            telemetry.record_tool(
                telemetry.ToolSpan(name="calculate", duration_ms=3.0, ok=True, args_chars=7)
            )
            time.sleep(0.01)
    finally:
        telemetry.STORE = old

    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["label"] == "test"
    assert record["session"] == "s1"
    assert record["ok"] is True
    assert record["prompt_tokens"] == 100
    assert record["completion_tokens"] == 20
    assert record["llm"][0]["ttft_ms"] == 50.0
    assert record["tools"][0]["name"] == "calculate"
    assert record["duration_ms"] >= 0


def test_failed_run_is_marked_and_recorded(tmp_path):
    path = tmp_path / "telemetry.jsonl"
    store = telemetry.TelemetryStore(path)
    old = telemetry.STORE
    telemetry.STORE = store
    try:
        try:
            with telemetry.trace_run(label="broken"):
                raise RuntimeError("нет ключа")
        except RuntimeError:
            pass
    finally:
        telemetry.STORE = old

    record = json.loads(path.read_text(encoding="utf-8").strip())
    assert record["ok"] is False
    assert "нет ключа" in record["error"]


def test_context_is_cleared_after_run(tmp_path):
    old = telemetry.STORE
    telemetry.STORE = telemetry.TelemetryStore(tmp_path / "t.jsonl")
    try:
        with telemetry.trace_run(label="one"):
            assert telemetry.current() is not None
        assert telemetry.current() is None
    finally:
        telemetry.STORE = old


def test_summary_percentiles_and_success_rate(tmp_path):
    path = tmp_path / "telemetry.jsonl"
    store = telemetry.TelemetryStore(path)
    runs = [
        {
            "id": "a",
            "label": "chat",
            "duration_ms": 1000.0,
            "ok": True,
            "llm": [{"model": "m", "prompt_tokens": 10, "completion_tokens": 5, "ttft_ms": 100}],
            "tools": [{"name": "t", "duration_ms": 10.0, "ok": True}],
        },
        {
            "id": "b",
            "label": "chat",
            "duration_ms": 3000.0,
            "ok": False,
            "llm": [{"model": "m", "prompt_tokens": 30, "completion_tokens": 15, "ttft_ms": 300}],
            "tools": [{"name": "t", "duration_ms": 30.0, "ok": False}],
        },
    ]
    path.write_text("\n".join(json.dumps(run) for run in runs) + "\n", encoding="utf-8")
    summary = store.summary()
    assert summary["runs"] == 2
    assert summary["ok_runs"] == 1
    assert summary["duration_ms"]["p50"] == 1000.0
    assert summary["duration_ms"]["p95"] == 3000.0
    assert summary["tokens"] == {"prompt": 40, "completion": 20}
    assert summary["tools"]["success_rate"] == 0.5
    assert summary["models"]["m"]["calls"] == 2
    assert "Телеметрия" in telemetry.format_summary(summary)


def test_disabled_store_writes_nothing(tmp_path):
    path = tmp_path / "telemetry.jsonl"
    store = telemetry.TelemetryStore(path, enabled=False)
    store.append(telemetry.RunTrace(label="x"))
    assert not path.exists()
