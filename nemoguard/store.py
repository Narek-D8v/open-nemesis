"""Файлы и состояние NemoGuard: ``data/nemoguard/``.

Раскладка:
* ``secret.bin`` — DPAPI-блоб с хешами пароля и кода восстановления;
* ``local.key`` — DPAPI-блоб со случайным ключом подписи локальных команд;
* ``state.json`` — флаг блокировки на диске (watchdog читает его при старте);
* ``requests/`` — подписанные заявки на блокировку от Немуси/CLI;
* ``audit.jsonl`` — журнал событий (кто просил, что вышло, когда);
* ``daemon.pid`` — PID работающего сторожа.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import dpapi

PROJECT_ROOT = Path(__file__).resolve().parent.parent

SECRET_FILE = "secret.bin"
KEY_FILE = "local.key"
STATE_FILE = "state.json"
AUDIT_FILE = "audit.jsonl"
PID_FILE = "daemon.pid"
LAST_REQUEST_FILE = "last_request.json"
REQUESTS_DIR = "requests"

_ENTROPY_SECRET = b"NemoGuard-secret-v1"
_ENTROPY_KEY = b"NemoGuard-local-key-v1"


def data_dir() -> Path:
    """Папка данных. Env ``NEMOGUARD_DATA_DIR`` нужен для проверок."""
    override = os.environ.get("NEMOGUARD_DATA_DIR", "").strip()
    return Path(override) if override else PROJECT_ROOT / "data" / "nemoguard"


def ensure_dir() -> Path:
    folder = data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def requests_dir() -> Path:
    folder = ensure_dir() / REQUESTS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    return folder


# ------------------------------------------------------------------ JSON
def atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# ------------------------------------------------------------- секреты
def save_secret(record: dict[str, Any]) -> None:
    folder = ensure_dir()
    raw = json.dumps(record, ensure_ascii=False).encode("utf-8")
    (folder / SECRET_FILE).write_bytes(dpapi.protect(raw, _ENTROPY_SECRET))


def load_secret() -> dict[str, Any] | None:
    path = data_dir() / SECRET_FILE
    if not path.is_file():
        return None
    try:
        raw = dpapi.unprotect(path.read_bytes(), _ENTROPY_SECRET)
        record = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, dpapi.DpapiError):
        return None
    return record if isinstance(record, dict) else None


def local_key() -> bytes:
    """Ключ подписи локальных заявок (создаётся при первом обращении)."""
    path = data_dir() / KEY_FILE
    if path.is_file():
        try:
            raw = dpapi.unprotect(path.read_bytes(), _ENTROPY_KEY)
            data = json.loads(raw.decode("utf-8"))
            key = bytes.fromhex(str(data["key"]))
            if len(key) >= 16:
                return key
        except (OSError, ValueError, KeyError, dpapi.DpapiError):
            pass
    key = os.urandom(32)
    ensure_dir()
    raw = json.dumps({"key": key.hex()}).encode("utf-8")
    path.write_bytes(dpapi.protect(raw, _ENTROPY_KEY))
    return key


# --------------------------------------------------------------- состояние
def get_state() -> dict[str, Any]:
    state = read_json(data_dir() / STATE_FILE, {})
    if not isinstance(state, dict):
        state = {}
    return {
        "locked": bool(state.get("locked", False)),
        "locked_at": state.get("locked_at"),
        "reason": str(state.get("reason") or ""),
        "source": str(state.get("source") or ""),
    }


def set_locked(locked: bool, *, reason: str = "", source: str = "") -> dict[str, Any]:
    state: dict[str, Any] = {"locked": bool(locked)}
    if locked:
        state["locked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        state["reason"] = reason
        state["source"] = source
    atomic_write_json(data_dir() / STATE_FILE, state)
    return state


# ----------------------------------------------------------------- аудит
def audit(event: str, **fields: Any) -> None:
    """Дописывает событие в ``audit.jsonl`` одной строкой."""
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "event": event,
        **fields,
    }
    try:
        folder = ensure_dir()
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with open(folder / AUDIT_FILE, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


# ------------------------------------------------------------------ PID
def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        k32.GetExitCodeProcess.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_uint32(0)
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def process_creation_time(pid: int) -> float | None:
    """Время создания процесса в секундах Unix или None (не Windows)."""
    if pid <= 0:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class _FileTime(ctypes.Structure):
            _fields_ = [
                ("dwLowDateTime", wintypes.DWORD),
                ("dwHighDateTime", wintypes.DWORD),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.GetProcessTimes.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_FileTime),
            ctypes.POINTER(_FileTime),
            ctypes.POINTER(_FileTime),
            ctypes.POINTER(_FileTime),
        ]
        k32.GetProcessTimes.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
        if not handle:
            return None
        try:
            creation = _FileTime()
            exit_time = _FileTime()
            kernel = _FileTime()
            user = _FileTime()
            ok = k32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_time),
                ctypes.byref(kernel),
                ctypes.byref(user),
            )
            if not ok:
                return None
            value = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
            # FILETIME: 100 нс с 1601 года
            return value / 10_000_000 - 11644473600.0
        finally:
            k32.CloseHandle(handle)
    return None


def pid_from_file(path: Path) -> int:
    """PID из файла, если процесс жив и это тот же самый процесс.

    После перезагрузки Windows старый PID может достаться другому процессу.
    Поэтому сверяем время создания процесса с записанным при запуске.
    """
    data = read_json(path, {})
    try:
        pid = int(data.get("pid", 0)) if isinstance(data, dict) else 0
    except (TypeError, ValueError):
        pid = 0
    if pid <= 0 or not pid_alive(pid):
        return 0
    if isinstance(data, dict) and data.get("created") is not None:
        try:
            recorded = float(data["created"])
        except (TypeError, ValueError):
            recorded = None
        actual = process_creation_time(pid)
        if recorded is not None and actual is not None and abs(actual - recorded) > 2.0:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return 0
    return pid


def write_pid_file(path: Path, pid: int | None = None) -> None:
    target = os.getpid() if pid is None else int(pid)
    atomic_write_json(
        path,
        {
            "pid": target,
            "ts": time.time(),
            "created": process_creation_time(target),
        },
    )


def daemon_pid() -> int:
    return pid_from_file(data_dir() / PID_FILE)


def write_daemon_pid() -> None:
    write_pid_file(data_dir() / PID_FILE)


def clear_daemon_pid() -> None:
    pid = daemon_pid()
    if pid in (0, os.getpid()):
        try:
            (data_dir() / PID_FILE).unlink(missing_ok=True)
        except OSError:
            pass
