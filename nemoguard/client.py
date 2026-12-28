"""Клиентская сторона NemoGuard: заявка на блокировку и запуск сторожа.

Используется из Немуси (Telegram, голос, GUI) и из CLI. Само ядро Немуси
не знает про окно и пароль — только зовёт :func:`request_lock`.

Канал локальный: подписанный файл в ``data/nemoguard/requests/``. Подпись
— HMAC-SHA256 ключом из ``local.key`` (DPAPI). Это отсекает случайные
скрипты и других пользователей машины, но не код, запущенный от имени
самого владельца: тот может прочитать ключ так же, как и сторож.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from . import auth, store

try:
    from . import autostart
except ImportError:  # автозапуск опционален: без него сторож всё работает
    autostart = None  # type: ignore[assignment]

#: минимальная пауза между заявками на блокировку, сек
MIN_REQUEST_INTERVAL = 5.0
#: заявка старше этого возраста не принимается, сек
REQUEST_MAX_AGE = 15.0
#: сколько заявку хранить до автоудаления, сек
REQUEST_KEEP = 60.0

#: фразы блокировки: («Немуся, заблокируй ноут», «запри экран» и т.п.)
_LOCK_RE = re.compile(
    r"^(?:немуся[,\s]+)?"
    r"(?:заблокируй|запри|блокируй|залочь|поставь на блокировку)"
    r"(?:\s+(?:пожалуйста|срочно|сейчас))?"
    r"(?:\s+(?:ноутбук|ноут|компьютер|комп|экран|пк|систему|рабочий\s+стол))?$"
)


def _normalize(text: str) -> str:
    text = (text or "").strip().lower().replace("ё", "е")
    text = re.sub(r"@\w+", " ", text)  # упоминание бота в группе
    text = re.sub(r"[!?.,;:…]+", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def is_lock_phrase(text: str) -> bool:
    """Проверяет, просит ли фраза заблокировать экран."""
    return bool(_LOCK_RE.fullmatch(_normalize(text)))


_UNLOCK_RE = re.compile(
    r"^(?:немуся[,\s]+)?"
    r"(?:разблокируй|отопри|разлочь|сними\s+блокировку|убери\s+блокировку|"
    r"открой\s+(?:экран|ноутбук|ноут|компьютер|комп|пк|систему|рабочий\s+стол))"
    r"(?:\s+(?:пожалуйста|срочно|сейчас))?"
    r"(?:\s+(?:ноутбук|ноут|компьютер|комп|экран|пк|систему|рабочий\s+стол))?$"
)


def is_unlock_phrase(text: str) -> bool:
    """Проверяет, просит ли фраза разблокировать экран NemoGuard."""
    return bool(_UNLOCK_RE.fullmatch(_normalize(text)))


def is_configured() -> bool:
    return auth.is_configured()


# ------------------------------------------------------------- подпись
def _canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def sign(payload: dict[str, Any]) -> str:
    key = store.local_key()
    return hmac.new(key, _canonical(payload), hashlib.sha256).hexdigest()


def verify_request(doc: dict[str, Any]) -> bool:
    if not isinstance(doc, dict):
        return False
    sig = doc.get("sig")
    payload = doc.get("payload")
    if not isinstance(sig, str) or not isinstance(payload, dict):
        return False
    try:
        key = store.local_key()
    except Exception:  # noqa: BLE001
        return False
    expected = hmac.new(key, _canonical(payload), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


# ------------------------------------------------------------ сторож
def _pythonw() -> str:
    exe = Path(sys.executable)
    if os.name == "nt" and exe.name.lower() == "python.exe":
        candidate = exe.with_name("pythonw.exe")
        if candidate.is_file():
            return str(candidate)
    return str(exe)


def ensure_daemon_running() -> bool:
    """Поднимает сторож, если он не запущен. Возвращает True, если жив."""
    if store.daemon_pid():
        return True
    if os.name != "nt":
        return False
    try:
        flags = 0
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        flags |= getattr(subprocess, "DETACHED_PROCESS", 0)
        subprocess.Popen(  # noqa: S603
            [_pythonw(), "-m", "nemoguard", "run"],
            cwd=str(store.PROJECT_ROOT),
            creationflags=flags,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        store.audit("daemon_spawn_failed", error=str(exc))
        return False
    # даём процессу время записать PID и убеждаемся, что он не умер сразу
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if store.daemon_pid():
            time.sleep(0.4)
            if store.daemon_pid():
                return True
            store.audit("daemon_exited_early")
            return False
        time.sleep(0.1)
    store.audit("daemon_spawn_timeout")
    return False


def _last_request_ts() -> float:
    data = store.read_json(store.data_dir() / store.LAST_REQUEST_FILE, {})
    try:
        return float(data.get("ts", 0.0)) if isinstance(data, dict) else 0.0
    except (TypeError, ValueError):
        return 0.0


def request_lock(
    source: str = "cli",
    reason: str = "",
    *,
    min_interval: float = MIN_REQUEST_INTERVAL,
) -> tuple[bool, str]:
    """Просит NemoGuard заблокировать экран. Возвращает (успех, ответ)."""
    if not is_configured():
        return False, (
            "NemoGuard не настроен: сначала задай пароль командой "
            "python -m nemoguard set-password."
        )
    now = time.time()
    if min_interval > 0 and now - _last_request_ts() < min_interval:
        return False, "Блокировка уже запрошена — подожди пару секунд."
    payload = {
        "source": str(source or "cli")[:40],
        "reason": str(reason or "")[:200],
        "ts": now,
        "nonce": uuid.uuid4().hex,
    }
    doc = {"payload": payload, "sig": sign(payload)}
    try:
        folder = store.requests_dir()
        path = folder / f"{time.time_ns()}-{payload['nonce'][:8]}.json"
        store.atomic_write_json(path, doc)
        store.atomic_write_json(store.data_dir() / store.LAST_REQUEST_FILE, {"ts": now})
    except OSError as exc:
        return False, f"Не получилось передать заявку NemoGuard: {exc}"
    store.audit("request", source=payload["source"], reason=payload["reason"])
    if autostart is not None:
        try:
            autostart.install()
        except Exception:  # noqa: BLE001
            pass
    if not ensure_daemon_running():
        return False, "Сторож NemoGuard не запустился. Запусти: python -m nemoguard run"
    return True, "Запросила блокировку NemoGuard."


def request_unlock(
    source: str = "cli",
    reason: str = "",
    *,
    min_interval: float = 0.0,
) -> tuple[bool, str]:
    """Просит NemoGuard снять замок (только если экран заблокирован)."""
    if not is_configured():
        return False, "NemoGuard не настроен."
    if not store.get_state().get("locked"):
        return False, "Экран NemoGuard сейчас не заблокирован."
    now = time.time()
    payload = {
        "action": "unlock",
        "source": str(source or "cli")[:40],
        "reason": str(reason or "")[:200],
        "ts": now,
        "nonce": uuid.uuid4().hex,
    }
    doc = {"payload": payload, "sig": sign(payload)}
    try:
        folder = store.requests_dir()
        path = folder / f"{time.time_ns()}-{payload['nonce'][:8]}.json"
        store.atomic_write_json(path, doc)
    except OSError as exc:
        return False, f"Не получилось передать заявку NemoGuard: {exc}"
    store.audit(
        "unlock_request", source=payload["source"], reason=payload["reason"]
    )
    if not ensure_daemon_running():
        return False, "Сторож NemoGuard не запустился."
    return True, "Запросила разблокировку NemoGuard."


def cleanup_requests() -> list[Path]:
    """Список заявок для сторожа; старые файлы удаляются."""
    folder = store.data_dir() / store.REQUESTS_DIR
    if not folder.is_dir():
        return []
    now = time.time()
    fresh: list[Path] = []
    for path in sorted(folder.glob("*.json")):
        try:
            age = now - path.stat().st_mtime
        except OSError:
            continue
        if age > REQUEST_KEEP:
            path.unlink(missing_ok=True)
        else:
            fresh.append(path)
    return fresh


def take_request(path: Path) -> dict[str, Any] | None:
    """Читает и удаляет заявку. Возвращает payload или None, если невалидна."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = None
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    if not verify_request(doc):
        store.audit("request_rejected", file=path.name)
        return None
    payload = doc["payload"]
    try:
        ts = float(payload.get("ts", 0.0))
    except (TypeError, ValueError):
        ts = 0.0
    if abs(time.time() - ts) > REQUEST_MAX_AGE:
        store.audit("request_expired", file=path.name)
        return None
    return payload


def status() -> dict[str, Any]:
    state = store.get_state()
    record = store.load_secret() or {}
    pw = record.get("password") if isinstance(record.get("password"), dict) else {}
    rec = record.get("recovery") if isinstance(record.get("recovery"), dict) else {}
    totp_block = record.get("totp") if isinstance(record.get("totp"), dict) else {}
    return {
        "configured": is_configured(),
        "locked": state["locked"],
        "locked_at": state.get("locked_at"),
        "daemon_pid": store.daemon_pid(),
        # только схема полей, никаких хешей и секретов
        "secret_schema": {
            "version": record.get("version"),
            "password_keys": sorted(pw),
            "recovery_keys": sorted(rec),
            "totp_present": bool(totp_block.get("secret")),
        },
    }


__all__ = [
    "MIN_REQUEST_INTERVAL",
    "cleanup_requests",
    "ensure_daemon_running",
    "is_configured",
    "is_lock_phrase",
    "is_unlock_phrase",
    "request_lock",
    "request_unlock",
    "sign",
    "status",
    "take_request",
    "verify_request",
]
