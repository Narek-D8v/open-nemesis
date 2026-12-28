"""Скрытый хранитель NemoGuard: поднимает сторож, если его закрыли."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nemoguard import auth, client, selfdefense, store  # noqa: E402


def main() -> int:
    if os.name != "nt":
        return 0
    other = selfdefense.watchdog_pid()
    if other and other != os.getpid():
        return 0
    try:
        selfdefense.write_watchdog_pid()
    except OSError:
        return 1
    stop_file = store.data_dir() / selfdefense.WATCHDOG_STOP_FILE
    try:
        store.audit("watchdog_started", pid=os.getpid())
        while not stop_file.exists():
            try:
                if auth.is_configured() and not store.daemon_pid():
                    client.ensure_daemon_running()
            except Exception as exc:  # noqa: BLE001
                store.audit(
                    "watchdog_error", error=f"{type(exc).__name__}: {exc}"
                )
            time.sleep(3.0)
    finally:
        selfdefense.clear_watchdog_pid()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
