"""Прогон задачи через локальную модель в простом режиме.

Запуск: venv/Scripts/python.exe scripts/try_simple_local.py "текст задачи"
Проверяет: модель видит простой промпт, разбирает ВЫЗОВ:, доводит задачу.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nemus.config import get_config  # noqa: E402
from nemus.core.agent import Agent  # noqa: E402
from nemus.core.factory import build_core  # noqa: E402
from nemus.core.permissions import PermissionManager  # noqa: E402

TASK = sys.argv[1] if len(sys.argv) > 1 else (
    "Создай файл data/simple_local_test.txt и запиши в него три строки: "
    "раз, два, три."
)


def main() -> int:
    cfg = get_config(reload=True)
    cfg.assistant.simple_mode = "on"
    cfg.llm.default_provider = "llama_cpp"
    cfg.llm.default_model = "llama_cpp/nemus-local"
    cfg.llm.fallback = []
    cfg.llm.max_tokens = 1024
    cfg.llm.request_timeout = 300
    core = build_core(cfg)
    try:
        core.llm.update(cfg) if hasattr(core.llm, "update") else None
        perms = PermissionManager(cfg)
        perms.set_mode("auto") if hasattr(perms, "set_mode") else None
        agent = Agent(cfg, core.llm, core.registry, perms)
        agent.confirm = lambda tool, args: True
        print("simple:", agent.simple, flush=True)
        print("system chars:", len(str(agent.history[0].content)), flush=True)
        started = time.monotonic()
        final = ""
        for event in agent.run(TASK):
            kind = getattr(event, "kind", "?")
            if kind == "tool_call":
                print(
                    f"[{time.monotonic() - started:.1f}s] tool {event.tool_name} "
                    f"{event.tool_args}",
                    flush=True,
                )
            elif kind == "tool_result":
                print(f"  -> {str(event.result)[:300]}", flush=True)
            elif kind == "final":
                final = event.text or ""
                print(f"[{time.monotonic() - started:.1f}s] final: {final[:400]}", flush=True)
            elif kind == "error":
                print(f"ERROR: {event.error}", flush=True)
        workspace = Path(cfg.tools.workspace)
        newest = sorted(
            (p for p in workspace.rglob("*") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:3]
        for path in newest:
            print(f"свежий файл: {path}", flush=True)
        return 0
    finally:
        close = getattr(core, "close", None)
        if callable(close):
            close()


if __name__ == "__main__":
    raise SystemExit(main())
