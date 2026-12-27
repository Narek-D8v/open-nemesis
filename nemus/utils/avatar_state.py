"""Общее состояние окна аватара между процессами (GUI/демон -> окно).

Окно персонажа живёт отдельным процессом (``python -m nemus.gui.avatar
--avatar-daemon``) и переживает закрытие GUI. Управляющие процессы (GUI,
Telegram-демон) пишут текущее состояние в ``data/avatar_state.json`` и
держат его свежим (heartbeat); окно читает файл. Замок ``data/avatar.lock``
не даёт запустить два окна одновременно.

Модуль без Qt: его можно импортировать в headless-режиме.
"""

from __future__ import annotations

import array
import ctypes
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from nemus.config import PROJECT_ROOT

#: файл состояния и замок одного экземпляра
STATE_FILE = "data/avatar_state.json"
LOCK_FILE = "data/avatar.lock"
#: замок самого 3D-окна — не даёт остаться двум окнам после перезапуска
LOCK3D_FILE = "data/avatar3d.lock"
#: громкость озвучки (0..1, пишется ~20 раз в секунду) и текст, который сейчас озвучивают
LEVEL_FILE = "data/avatar_level.json"
SAY_FILE = "data/avatar_say.json"
#: команда «закрыться» отдельным файлом, чтобы heartbeat не мог её перезаписать
QUIT_FILE = "data/avatar_quit.json"
#: отметка «пользователь закрыл окно сам» — чтобы не перезапускать его сразу
CLOSED_FILE = "data/avatar_closed.json"
#: громкость старше этого (сек) считается тишиной
LEVEL_MAX_AGE = 0.4

#: сколько секунд состояние считается свежим (heartbeat идёт чаще)
STATE_MAX_AGE = 8.0
#: сколько секунд команда «quit» остаётся действительной
QUIT_MAX_AGE = 10.0

_VALID_STATES = ("idle", "listening", "thinking", "speaking", "alert", "locked")


def normalize_state(value: Any) -> str:
    """Переводит AssistState/строку в имя состояния персонажа."""
    text = str(getattr(value, "value", value) or "").strip().lower()
    if text == "quit":
        return "quit"
    if text in _VALID_STATES:
        return text
    if text in ("error", "failed"):
        return "alert"
    return "idle"


def state_path() -> Path:
    return Path(PROJECT_ROOT) / STATE_FILE


def lock_path() -> Path:
    return Path(PROJECT_ROOT) / LOCK_FILE


def lock3d_path() -> Path:
    return Path(PROJECT_ROOT) / LOCK3D_FILE


def write_state(value: Any, ts: float | None = None) -> bool:
    """Пишет состояние атомарно (с повторами и запасным путём для Windows)."""
    data = {
        "state": normalize_state(value),
        "ts": time.time() if ts is None else float(ts),
    }
    return _atomic_write(state_path(), data)


def _atomic_write(p: Path, data: dict[str, Any]) -> bool:
    payload = json.dumps(data, ensure_ascii=False)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(payload, encoding="utf-8")
    except OSError:
        return False
    for attempt in range(4):
        try:
            os.replace(tmp, p)
            return True
        except OSError:
            time.sleep(0.03 * (attempt + 1))
    try:
        p.write_text(payload, encoding="utf-8")
        try:
            tmp.unlink()
        except OSError:
            pass
        return True
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def request_quit() -> bool:
    """Просит окно/демон аватара закрыться (живёт QUIT_MAX_AGE секунд)."""
    return _atomic_write(Path(PROJECT_ROOT) / QUIT_FILE, {"ts": time.time()})


def quit_requested() -> bool:
    """Есть ли свежая команда закрыться."""
    p = Path(PROJECT_ROOT) / QUIT_FILE
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        ts = float(data.get("ts") or 0.0)
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    if ts > 0 and time.time() - ts <= QUIT_MAX_AGE:
        return True
    try:
        p.unlink()
    except OSError:
        pass
    return False


def clear_quit() -> None:
    try:
        (Path(PROJECT_ROOT) / QUIT_FILE).unlink()
    except OSError:
        pass


def mark_closed() -> bool:
    """Отметить, что пользователь сам закрыл окно аватара."""
    return _atomic_write(Path(PROJECT_ROOT) / CLOSED_FILE, {"ts": time.time()})


def take_closed_marker(max_age: float = 15.0) -> bool:
    """True и съесть отметку, если окно закрыли недавно."""
    p = Path(PROJECT_ROOT) / CLOSED_FILE
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        ts = float(data.get("ts") or 0.0)
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    try:
        p.unlink()
    except OSError:
        pass
    return ts > 0 and time.time() - ts <= max_age


def clear_closed_marker() -> None:
    try:
        (Path(PROJECT_ROOT) / CLOSED_FILE).unlink()
    except OSError:
        pass


def write_level(level: float) -> bool:
    """Громкость озвучки 0..1: по ней двигается рот персонажа (если TTS её отдаёт)."""
    value = max(0.0, min(1.0, float(level)))
    return _atomic_write(Path(PROJECT_ROOT) / LEVEL_FILE, {"v": round(value, 3), "ts": time.time()})


def read_level(max_age: float = LEVEL_MAX_AGE) -> float:
    """Свежая громкость озвучки; устаревшая — 0 (тишина)."""
    try:
        data = json.loads((Path(PROJECT_ROOT) / LEVEL_FILE).read_text(encoding="utf-8"))
        if isinstance(data, dict) and time.time() - float(data.get("ts") or 0.0) <= max_age:
            return max(0.0, min(1.0, float(data.get("v") or 0.0)))
    except (OSError, ValueError, TypeError):
        pass
    return 0.0


def write_say(text: str) -> bool:
    """Текст, который сейчас озвучат: рот двигается по буквам, пока нет реальной громкости."""
    return _atomic_write(
        Path(PROJECT_ROOT) / SAY_FILE,
        {"id": time.time_ns(), "text": str(text or "")[:4000], "ts": time.time()},
    )


def read_say() -> tuple[int, str]:
    """(id, текст) последней озвучиваемой фразы; id растёт с каждой новой."""
    try:
        data = json.loads((Path(PROJECT_ROOT) / SAY_FILE).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return int(data.get("id") or 0), str(data.get("text") or "")
    except (OSError, ValueError, TypeError):
        pass
    return 0, ""


def rms_level(pcm: bytes, sample_width: int = 2, gain: float = 4.0) -> float:
    """Громкость блока PCM (int16 или float32) в 0..1 — удобно вызывать из цикла воспроизведения TTS."""
    if not pcm:
        return 0.0
    try:
        if sample_width == 4:
            samples = array.array("f")
            full = 1.0
        else:
            samples = array.array("h")
            full = 32768.0
        usable = len(pcm) - (len(pcm) % samples.itemsize)
        samples.frombytes(pcm[:usable])
    except (ValueError, TypeError):
        return 0.0
    if not samples:
        return 0.0
    step = max(1, len(samples) // 512)
    picked = samples[::step]
    mean_sq = sum(float(v) * float(v) for v in picked) / len(picked)
    return max(0.0, min(1.0, (mean_sq ** 0.5) / full * gain))


def read_raw_state() -> tuple[str, float]:
    """Возвращает (состояние, время записи) без проверки устаревания."""
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return str(data.get("state") or "idle"), float(data.get("ts") or 0.0)
    except (OSError, ValueError, TypeError):
        pass
    return "idle", 0.0


def read_state(max_age: float = STATE_MAX_AGE) -> str:
    """Текущее состояние для окна: устаревшее считается покоем."""
    state, ts = read_raw_state()
    age = time.time() - ts
    if state == "quit":
        return "quit" if age <= QUIT_MAX_AGE else "idle"
    if age > max_age:
        return "idle"
    return normalize_state(state)


# ------------------------------------------------------------------- процессы
def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            finally:
                kernel32.CloseHandle(handle)
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def kill_pid(pid: int) -> None:
    if pid <= 0:
        return
    try:
        if sys.platform == "win32":
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x0001, False, int(pid))  # TERMINATE
            if handle:
                try:
                    kernel32.TerminateProcess(handle, 1)
                finally:
                    kernel32.CloseHandle(handle)
        else:
            os.kill(pid, signal.SIGTERM)
    except Exception:  # noqa: BLE001
        pass


def lock_pid() -> int | None:
    """PID живого процесса аватара или None (замок протух — убираем)."""
    return _lock_pid(lock_path())


def lock3d_pid() -> int | None:
    """PID живого 3D-окна или None (замок протух — убираем)."""
    return _lock_pid(lock3d_path())


def _lock_pid(p: Path) -> int | None:
    try:
        raw = p.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        pid = int(raw)
    except ValueError:
        # PID ещё не записан — считаем занятым, если замок свежий
        try:
            age = time.time() - p.stat().st_mtime
        except OSError:
            return None
        return -1 if age < 5.0 else None
    if pid_alive(pid):
        return pid
    try:
        p.unlink()
    except OSError:
        pass
    return None


def _acquire_lock(p: Path) -> bool:
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        if _lock_pid(p) is not None:
            return False
        try:
            p.unlink()
        except OSError:
            return False
        try:
            fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except OSError:
            return False
    except OSError:
        return False
    try:
        os.write(fd, str(os.getpid()).encode("ascii"))
    finally:
        os.close(fd)
    return True


def _release_lock(p: Path) -> None:
    try:
        raw = p.read_text(encoding="utf-8").strip()
    except OSError:
        return
    if raw == str(os.getpid()):
        try:
            p.unlink()
        except OSError:
            pass


def acquire_lock() -> bool:
    """Захватывает замок одного экземпляра окна аватара."""
    return _acquire_lock(lock_path())


def release_lock() -> None:
    _release_lock(lock_path())


def acquire_3d_lock() -> bool:
    """Захватывает замок одного экземпляра 3D-окна."""
    return _acquire_lock(lock3d_path())


def release_3d_lock() -> None:
    _release_lock(lock3d_path())


def _kill_orphan_3d() -> None:
    """Убивает 3D-окно, оставшееся без демона (иначе два окна мерцают друг над другом)."""
    pid = lock3d_pid()
    if pid is not None and pid > 0:
        kill_pid(pid)
        deadline = time.monotonic() + 1.0
        while pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
    try:
        lock3d_path().unlink()
    except OSError:
        pass


def windowless_python() -> str:
    """pythonw.exe рядом с текущим python — запуск без окна консоли."""
    exe = sys.executable
    if sys.platform == "win32" and exe:
        cand = Path(exe).with_name("pythonw.exe")
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            pass
    return exe


def ensure_process(config_path: str | None = None) -> bool:
    """Запускает окно аватара отдельным процессом, если его ещё нет."""
    if lock_pid() is not None:
        return True
    # демона нет — подчищаем 3D-окно, которое могло остаться от старого запуска
    _kill_orphan_3d()
    # сбрасываем возможную старую команду закрыться, иначе новый процесс сразу выйдет
    clear_quit()
    write_state("idle")
    cmd = [windowless_python(), "-m", "nemus.gui.avatar", "--avatar-daemon"]
    if config_path:
        cmd += ["--config", str(config_path)]
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    try:
        if sys.platform == "win32":
            kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED | NEW_GROUP
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(cmd, **kwargs)
    except OSError:
        return False
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        if lock_pid() is not None:
            return True
        time.sleep(0.1)
    return False


def stop_process(timeout: float = 4.0) -> None:
    """Просит окно аватара закрыться и ждёт выхода процесса."""
    pid = lock_pid()
    if pid is None:
        _kill_orphan_3d()
        clear_quit()
        try:
            state_path().unlink()
        except OSError:
            pass
        return
    request_quit()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.1)
        if lock_pid() is None and not pid_alive(pid):
            break
    else:
        left = lock_pid()
        target = left if (left is not None and left > 0) else pid
        kill_pid(target)
        deadline = time.monotonic() + 1.0
        while pid_alive(target) and time.monotonic() < deadline:
            time.sleep(0.05)
        try:
            lock_path().unlink()
        except OSError:
            pass
    # демон мог не успеть закрыть своё 3D-окно — добиваем его
    _kill_orphan_3d()
    clear_quit()
    try:
        state_path().unlink()
    except OSError:
        pass
