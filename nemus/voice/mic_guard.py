"""Правило «один активный слушатель».

Когда микрофон включён вручную (кнопка «Слушать» в окне или Realtime),
фоновый wake-слушатель (в GUI или в headless-демоне) замолкает и не
обрабатывает звук. После ручного выключения фоновый слушатель возвращается
через небольшую паузу (по умолчанию 8 секунд), чтобы не ловить эхо и не
дублировать запросы.

Состояние хранится в небольшом JSON-файле: GUI и демон — разные процессы,
и им нужен общий признак «микрофон сейчас занят вручную».
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from nemus.config import DATA_DIR

STATE_PATH = DATA_DIR / "mic_owner.json"
#: пауза перед возвратом фонового слушателя после ручного выключения
COOLDOWN_S = 8.0
#: сколько секунд ручное владение считается живым без обновления
STALE_S = 6 * 3600.0


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import psutil  # type: ignore

        return psutil.pid_exists(pid)
    except Exception:  # noqa: BLE001
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


def _read() -> dict[str, Any]:
    try:
        raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write(data: dict[str, Any]) -> None:
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, STATE_PATH)
    except OSError:
        pass


def claim_manual(owner: str) -> None:
    """Ручной микрофон включён: фоновые слушатели должны замолчать."""
    _write(
        {
            "manual": True,
            "owner": owner,
            "pid": os.getpid(),
            "ts": time.time(),
        }
    )


def heartbeat(owner: str) -> None:
    """Продлевает ручное владение (на случай долгого разговора)."""
    data = _read()
    if data.get("manual") and data.get("owner") == owner:
        data["ts"] = time.time()
        _write(data)


def release_manual(owner: str) -> None:
    """Ручной микрофон выключен: запускаем паузу перед возвратом фона."""
    data = _read()
    if data.get("manual") and data.get("owner") not in (None, owner):
        # чужое ручное владение не трогаем
        return
    _write(
        {
            "manual": False,
            "owner": owner,
            "pid": 0,
            "released": time.time(),
        }
    )


def manual_owner(now: float | None = None) -> str | None:
    """Имя владельца ручного микрофона или None."""
    now = time.time() if now is None else now
    data = _read()
    if not data.get("manual"):
        return None
    ts = float(data.get("ts") or 0.0)
    if now - ts > STALE_S:
        return None
    pid = int(data.get("pid") or 0)
    if pid and not _pid_alive(pid):
        return None
    return str(data.get("owner") or "manual")


def wake_allowed(owner: str = "", now: float | None = None) -> bool:
    """Можно ли фоновому wake-слушателю обрабатывать звук."""
    now = time.time() if now is None else now
    busy = manual_owner(now)
    if busy and busy != owner:
        return False
    data = _read()
    if data.get("manual"):
        return True
    released = float(data.get("released") or 0.0)
    if released and now - released < COOLDOWN_S:
        return False
    return True


__all__ = [
    "STATE_PATH",
    "COOLDOWN_S",
    "claim_manual",
    "heartbeat",
    "release_manual",
    "manual_owner",
    "wake_allowed",
]
