"""Наблюдение за ПК для NemoGuard.

Работает внутри сторожа (демона) и без новых библиотек:
* автозагрузка Windows (реестр и папки «Автозагрузка») и задачи планировщика;
* подключение и отключение съёмных дисков; запрет автозапуска с USB;
* сеть Wi-Fi и DNS;
* кто сейчас использует камеру, микрофон и экран (данные Windows + известные
  программы записи экрана).

События пишутся в общий аудит ``audit.jsonl``. Первый запуск запоминает
текущее состояние как образец и не шлёт ложных тревог. Снимок хранится в
``monitor.json``, поэтому после перезапуска сторожа тревоги не повторяются.
"""

from __future__ import annotations

import csv
import ctypes
import io
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import store

MONITOR_FILE = "monitor.json"
AUTORUN_BLOCKED_VALUE = 0xFF

#: события, которые показываются в журнале безопасности в GUI
SECURITY_EVENTS = {
    "autostart_added",
    "autostart_changed",
    "autostart_removed",
    "scheduled_task_added",
    "scheduled_task_removed",
    "usb_connected",
    "usb_disconnected",
    "usb_autorun_blocked",
    "wifi_connected",
    "wifi_disconnected",
    "dns_changed",
    "access_started",
    "access_stopped",
    "monitor_error",
    "integrity_baseline_created",
    "integrity_baseline_updated",
    "file_changed",
    "file_missing",
    "file_added",
    "file_restored",
    "honeypot_created",
    "honeypot_reset",
    "ransomware_detected",
    "selfdefense_task_installed",
    "selfdefense_failed",
    "watchdog_started",
    "watchdog_error",
    "unlock_request",
    "remote_unlock",
    "remote_unlock_failed",
    "unlock_request_ignored",
    "unlock_denied",
    "unlock_rejected",
    "unlock_rate_limited",
}

#: процессы, которые умеют записывать экран (эвристика для классических
#: программ: Windows не всегда показывает их в реестре разрешений)
SCREEN_RECORDERS = {
    "obs.exe",
    "obs32.exe",
    "obs64.exe",
    "bandicam.exe",
    "bdcam.exe",
    "sharex.exe",
    "action.exe",
    "camtasiarecorder.exe",
    "camtasiastudio.exe",
    "screentogif.exe",
    "snippingtool.exe",
    "screenrec.exe",
}

_RUN_KEYS = (
    ("HKCU Run", "HKCU", r"Software\Microsoft\Windows\CurrentVersion\Run"),
    ("HKCU RunOnce", "HKCU", r"Software\Microsoft\Windows\CurrentVersion\RunOnce"),
    ("HKLM Run", "HKLM", r"Software\Microsoft\Windows\CurrentVersion\Run"),
    ("HKLM RunOnce", "HKLM", r"Software\Microsoft\Windows\CurrentVersion\RunOnce"),
    (
        "HKLM Run (32)",
        "HKLM",
        r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run",
    ),
    (
        "HKLM RunOnce (32)",
        "HKLM",
        r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\RunOnce",
    ),
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _command_env(name: str) -> str:
    return os.environ.get(name, "")


def _decode(data: bytes) -> str:
    if os.name == "nt":
        for enc in ("oem", "mbcs", "utf-8"):
            try:
                return data.decode(enc)
            except (LookupError, UnicodeDecodeError):
                continue
    return data.decode("utf-8", "replace")


def _run_hidden(args: list[str], timeout: float = 8.0) -> str:
    """Запускает системную команду без окна и возвращает текст вывода."""
    if os.name != "nt":
        return ""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(  # noqa: S603
            args,
            capture_output=True,
            timeout=timeout,
            creationflags=flags,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return _decode(result.stdout or b"")


# ------------------------------------------------------------ автозагрузка
def _winreg():
    import winreg

    return winreg


def _startup_folders() -> list[tuple[str, Path]]:
    folders: list[tuple[str, Path]] = []
    appdata = _command_env("APPDATA")
    if appdata:
        folders.append(
            (
                "Автозагрузка пользователя",
                Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup",
            )
        )
    programdata = _command_env("PROGRAMDATA")
    if programdata:
        folders.append(
            (
                "Автозагрузка всех пользователей",
                Path(programdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup",
            )
        )
    return folders


def _collect_autostart() -> dict[str, dict[str, str]]:
    entries: dict[str, dict[str, str]] = {}
    if os.name != "nt":
        return entries
    try:
        winreg = _winreg()
    except ImportError:
        return entries
    roots = {
        "HKCU": winreg.HKEY_CURRENT_USER,
        "HKLM": winreg.HKEY_LOCAL_MACHINE,
    }
    for label, root_name, path in _RUN_KEYS:
        try:
            with winreg.OpenKey(roots[root_name], path) as key:
                index = 0
                while True:
                    try:
                        name, value, _kind = winreg.EnumValue(key, index)
                    except OSError:
                        break
                    index += 1
                    if not isinstance(value, str) or not name:
                        continue
                    entries[f"{label}|{name}"] = {
                        "source": label,
                        "name": str(name),
                        "command": value[:500],
                    }
        except OSError:
            continue
    for label, folder in _startup_folders():
        try:
            children = list(folder.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.is_file():
                continue
            if child.name.lower() == "desktop.ini":
                continue
            entries[f"{label}|{child.name}"] = {
                "source": label,
                "name": child.name,
                "command": str(child)[:500],
            }
    return entries


def _collect_tasks() -> list[str]:
    """Задачи планировщика, кроме встроенных задач Microsoft Windows."""
    text = _run_hidden(["schtasks", "/query", "/fo", "csv", "/nh"])
    if not text.strip():
        return []
    names: set[str] = set()
    for row in csv.reader(io.StringIO(text)):
        if not row:
            continue
        name = row[0].strip()
        if not name.startswith("\\"):
            continue
        low = name.lower()
        if low.startswith("\\microsoft\\windows\\") or low == "\\microsoft\\windows":
            continue
        names.add(name)
    return sorted(names)


# ------------------------------------------------------------------- USB
def _drive_label(root: str) -> str:
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetVolumeInformationW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_wchar_p,
            ctypes.c_uint32,
        ]
        k32.GetVolumeInformationW.restype = ctypes.c_int
        label_buf = ctypes.create_unicode_buffer(261)
        volume_buf = ctypes.create_unicode_buffer(261)
        serial = ctypes.c_uint32(0)
        max_len = ctypes.c_uint32(0)
        flags = ctypes.c_uint32(0)
        ok = k32.GetVolumeInformationW(
            root,
            label_buf,
            261,
            ctypes.byref(serial),
            ctypes.byref(max_len),
            ctypes.byref(flags),
            volume_buf,
            261,
        )
        if ok:
            label = label_buf.value.strip()
            if label:
                return label
    except Exception:  # noqa: BLE001
        pass
    return ""


def _collect_drives() -> dict[str, str]:
    """Съёмные диски: ``{"E:\\": "Метка"}``."""
    if os.name != "nt":
        return {}
    drives: dict[str, str] = {}
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetLogicalDrives.restype = ctypes.c_uint32
        k32.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
        k32.GetDriveTypeW.restype = ctypes.c_uint
        mask = int(k32.GetLogicalDrives())
        for index in range(26):
            if not (mask & (1 << index)):
                continue
            root = f"{chr(65 + index)}:\\"
            if int(k32.GetDriveTypeW(root)) != 2:  # DRIVE_REMOVABLE
                continue
            drives[root] = _drive_label(root)
    except Exception:  # noqa: BLE001
        return {}
    return drives


def _set_dword(winreg: Any, key: Any, name: str, value: int) -> bool:
    """Пишет DWORD, только если значение отличается. True — было изменено."""
    try:
        current, _kind = winreg.QueryValueEx(key, name)
        if int(current) == int(value):
            return False
    except OSError:
        pass
    winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, int(value))
    return True


def _block_usb_autorun() -> bool:
    """Запрещает автозапуск с USB для текущего пользователя.

    Основной путь — политика HKCU: NoDriveTypeAutoRun = 0xFF и
    NoAutoplayfornonVolume = 1. Если раздел «Policies» защищён Windows,
    включаем DisableAutoplay = 1 в настройках AutoPlay пользователя.
    Права администратора не нужны.
    """
    if os.name != "nt":
        return False
    try:
        winreg = _winreg()
    except ImportError:
        return False
    changed = False
    access = winreg.KEY_SET_VALUE | getattr(winreg, "KEY_READ", 0)
    policy = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"
    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, policy, 0, access
        ) as key:
            changed |= _set_dword(
                winreg, key, "NoDriveTypeAutoRun", AUTORUN_BLOCKED_VALUE
            )
            changed |= _set_dword(winreg, key, "NoAutoplayfornonVolume", 1)
    except OSError:
        pass
    autoplay = (
        r"Software\Microsoft\Windows\CurrentVersion\Explorer\AutoplayHandlers"
    )
    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, autoplay, 0, access
        ) as key:
            changed |= _set_dword(winreg, key, "DisableAutoplay", 1)
    except OSError:
        pass
    return changed


# ------------------------------------------------------- камера/микрофон/экран
def _consent_root(kind: str) -> str:
    return (
        r"Software\Microsoft\Windows\CurrentVersion"
        r"\CapabilityAccessManager\ConsentStore" + "\\" + kind
    )


def _app_from_key(key_name: str) -> str:
    if "#" in key_name:
        tail = key_name.replace("#", "\\").rsplit("\\", 1)[-1]
        return tail or key_name
    if "_" in key_name and key_name.lower().endswith((".exe",)) is False:
        return key_name.split("_", 1)[0]
    return key_name


def _iter_consent_values(winreg: Any, key: Any):
    """Перебирает подразделы приложений и отдаёт (имя, объект ключа)."""
    try:
        count = winreg.QueryInfoKey(key)[0]
    except OSError:
        return
    for index in range(count):
        try:
            name = winreg.EnumKey(key, index)
        except OSError:
            break
        try:
            with winreg.OpenKey(key, name) as sub:
                if name.lower() == "nonpackaged":
                    try:
                        inner_count = winreg.QueryInfoKey(sub)[0]
                    except OSError:
                        inner_count = 0
                    for inner_index in range(inner_count):
                        try:
                            inner_name = winreg.EnumKey(sub, inner_index)
                        except OSError:
                            break
                        try:
                            with winreg.OpenKey(sub, inner_name) as inner:
                                yield _app_from_key(inner_name), inner
                        except OSError:
                            continue
                else:
                    yield _app_from_key(name), sub
        except OSError:
            continue


def _is_active(winreg: Any, key: Any) -> bool:
    try:
        start, _kind = winreg.QueryValueEx(key, "LastUsedTimeStart")
        start_val = int(start)
    except (OSError, TypeError, ValueError):
        return False
    try:
        stop, _kind = winreg.QueryValueEx(key, "LastUsedTimeStop")
        stop_val = int(stop)
    except (OSError, TypeError, ValueError):
        stop_val = 0
    return start_val > 0 and (stop_val == 0 or start_val > stop_val)


def _collect_consent(kind: str) -> dict[str, str]:
    """Активные приложения из реестра разрешений Windows: {app: app}."""
    if os.name != "nt":
        return {}
    keys = {
        "camera": ("webcam",),
        "microphone": ("microphone",),
        "screen": ("graphicsCaptureProgrammatic", "graphicsCaptureWithoutBorder"),
    }.get(kind, (kind,))
    try:
        winreg = _winreg()
    except ImportError:
        return {}
    found: dict[str, str] = {}
    for base in keys:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _consent_root(base)) as root:
                for app, sub in _iter_consent_values(winreg, root):
                    if not app:
                        continue
                    if _is_active(winreg, sub):
                        found[app] = app
        except OSError:
            continue
    return found


def _collect_processes() -> set[str]:
    """Имена процессов в нижнем регистре."""
    text = _run_hidden(["tasklist", "/fo", "csv", "/nh"])
    names: set[str] = set()
    if not text.strip():
        return names
    try:
        for row in csv.reader(io.StringIO(text)):
            if row and row[0].strip():
                names.add(row[0].strip().lower())
    except csv.Error:
        pass
    return names


def _collect_access() -> dict[str, dict[str, str]]:
    """Кто сейчас использует камеру, микрофон и экран.

    Ключ — ``вид:приложение``, значение — ``{"kind": ..., "app": ...}``.
    Для экрана к данным Windows добавляются известные программы записи.
    """
    active: dict[str, dict[str, str]] = {}
    for kind in ("camera", "microphone", "screen"):
        for app in _collect_consent(kind):
            active[f"{kind}:{app}"] = {"kind": kind, "app": app}
    if os.name == "nt":
        for process in sorted(_collect_processes()):
            if process in SCREEN_RECORDERS:
                active[f"screen:{process}"] = {"kind": "screen", "app": process}
    return active


# ------------------------------------------------------------------ сеть
def _collect_wifi() -> str:
    text = _run_hidden(["netsh", "wlan", "show", "interfaces"])
    if not text:
        return ""
    ssid = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        lowered = stripped.lower()
        if lowered.startswith("bssid"):
            continue
        match = re.match(r"^SSID\s*:\s*(.+)$", stripped, re.IGNORECASE)
        if match:
            ssid = match.group(1).strip()
            if ssid:
                break
    return ssid


def _collect_dns() -> list[str]:
    if os.name != "nt":
        return []
    try:
        winreg = _winreg()
    except ImportError:
        return []
    servers: set[str] = set()
    base = r"SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as root:
            count = winreg.QueryInfoKey(root)[0]
            for index in range(count):
                try:
                    name = winreg.EnumKey(root, index)
                except OSError:
                    break
                try:
                    with winreg.OpenKey(root, name) as key:
                        raw = ""
                        for value_name in ("NameServer", "DhcpNameServer"):
                            try:
                                value, _kind = winreg.QueryValueEx(key, value_name)
                            except OSError:
                                continue
                            if isinstance(value, str) and value.strip():
                                raw = value
                                break
                except OSError:
                    continue
                for part in re.split(r"[\s,;]+", raw.strip()):
                    part = part.strip()
                    if part and part not in {"0.0.0.0", "::"}:
                        servers.add(part)
    except OSError:
        return []
    return sorted(servers)


def _collect_network() -> dict[str, Any]:
    return {"ssid": _collect_wifi(), "dns": _collect_dns()}


# ---------------------------------------------------------------- события
def _notification(event: str, fields: dict[str, Any]) -> tuple[str, str] | None:
    """Короткий текст всплывающего уведомления Windows."""
    if event == "autostart_added":
        return "NemoGuard", f"Новая автозагрузка: {fields.get('name', '')}"
    if event == "autostart_changed":
        return "NemoGuard", f"Изменена автозагрузка: {fields.get('name', '')}"
    if event == "usb_connected":
        label = f" ({fields.get('label')})" if fields.get("label") else ""
        return "NemoGuard", f"Подключён съёмный диск {fields.get('drive', '')}{label}"
    if event == "wifi_connected":
        return "NemoGuard", f"Новая сеть Wi-Fi: {fields.get('ssid', '')}"
    if event == "dns_changed":
        servers = fields.get("servers") or []
        return "NemoGuard", "Сменились DNS: " + (", ".join(servers) or "—")
    if event == "access_started":
        kind = fields.get("kind", "")
        app = fields.get("app", "")
        if kind == "camera":
            return "NemoGuard", f"Камера используется: {app}"
        if kind == "microphone":
            return "NemoGuard", f"Микрофон используется: {app}"
        if kind == "screen":
            return "NemoGuard", f"Возможна запись экрана: {app}"
    if event == "usb_autorun_blocked":
        return "NemoGuard", "Автозапуск с USB отключён."
    return None


class PcMonitor:
    """Снимки состояния ПК и события безопасности для сторожа."""

    def __init__(
        self,
        *,
        notify: Callable[[str, str], None] | None = None,
        audit: Callable[..., None] | None = None,
    ) -> None:
        self._notify = notify
        self._audit = audit or store.audit
        self._state = self._load_state()

    # ----------------------------------------------------------- состояние
    def _state_path(self) -> Path:
        return store.data_dir() / MONITOR_FILE

    def _load_state(self) -> dict[str, Any]:
        data = store.read_json(self._state_path(), {})
        return data if isinstance(data, dict) else {}

    def _save_state(self) -> None:
        self._state["updated_at"] = _now_iso()
        try:
            store.atomic_write_json(self._state_path(), self._state)
        except OSError:
            pass

    def _emit(self, event: str, **fields: Any) -> None:
        try:
            self._audit(event, **fields)
        except Exception:  # noqa: BLE001
            pass
        if self._notify is not None:
            message = _notification(event, fields)
            if message is not None:
                try:
                    self._notify(message[0], message[1])
                except Exception:  # noqa: BLE001
                    pass

    # -------------------------------------------------------------- быстрые
    def tick_fast(self) -> None:
        changed = False
        changed |= self._check_drives()
        changed |= self._check_access()
        if changed:
            self._save_state()

    def tick_slow(self) -> None:
        changed = False
        try:
            if _block_usb_autorun():
                self._emit("usb_autorun_blocked")
        except Exception as exc:  # noqa: BLE001
            self._error("usb_autorun", exc)
        for check in (
            self._check_autostart,
            self._check_tasks,
            self._check_network,
        ):
            try:
                changed |= bool(check())
            except Exception as exc:  # noqa: BLE001
                self._error(check.__name__, exc)
        if changed:
            self._save_state()

    def _error(self, check: str, exc: Exception) -> None:
        self._audit(
            "monitor_error",
            check=check,
            error=f"{type(exc).__name__}: {exc}",
        )

    def _check_drives(self) -> bool:
        current = _collect_drives()
        if "drives" not in self._state or not isinstance(self._state["drives"], dict):
            self._state["drives"] = current
            return True
        previous = self._state["drives"]
        if current == previous:
            return False
        for drive, label in sorted(current.items()):
            if drive not in previous:
                self._emit("usb_connected", drive=drive, label=label)
            elif previous.get(drive) != label:
                self._emit("usb_connected", drive=drive, label=label)
        for drive, label in sorted(previous.items()):
            if drive not in current:
                self._emit("usb_disconnected", drive=drive, label=label)
        self._state["drives"] = current
        return True

    def _check_access(self) -> bool:
        current = _collect_access()
        if "access" not in self._state or not isinstance(self._state["access"], dict):
            self._state["access"] = current
            return True
        previous = self._state["access"]
        if current == previous:
            return False
        for key, info in sorted(current.items()):
            if key not in previous:
                self._emit(
                    "access_started",
                    kind=info.get("kind", ""),
                    app=info.get("app", ""),
                )
        for key, info in sorted(previous.items()):
            if key not in current:
                self._emit(
                    "access_stopped",
                    kind=info.get("kind", ""),
                    app=info.get("app", ""),
                )
        self._state["access"] = current
        return True

    # -------------------------------------------------------------- медленные
    def _check_autostart(self) -> bool:
        current = _collect_autostart()
        if "autostart" not in self._state or not isinstance(
            self._state["autostart"], dict
        ):
            self._state["autostart"] = current
            return True
        previous = self._state["autostart"]
        if current == previous:
            return False
        for key, item in sorted(current.items()):
            if key not in previous:
                self._emit(
                    "autostart_added",
                    source=item.get("source", ""),
                    name=item.get("name", ""),
                    command=item.get("command", ""),
                )
            elif previous.get(key) != item:
                self._emit(
                    "autostart_changed",
                    source=item.get("source", ""),
                    name=item.get("name", ""),
                    command=item.get("command", ""),
                )
        for key, item in sorted(previous.items()):
            if key not in current:
                self._emit(
                    "autostart_removed",
                    source=item.get("source", ""),
                    name=item.get("name", ""),
                )
        self._state["autostart"] = current
        return True

    def _check_tasks(self) -> bool:
        current = _collect_tasks()
        if "tasks" not in self._state or not isinstance(self._state["tasks"], list):
            self._state["tasks"] = current
            return True
        previous = self._state["tasks"]
        if current == previous:
            return False
        previous_set = set(previous)
        current_set = set(current)
        for name in sorted(current_set - previous_set):
            self._emit("scheduled_task_added", name=name)
        for name in sorted(previous_set - current_set):
            self._emit("scheduled_task_removed", name=name)
        self._state["tasks"] = current
        return True

    def _check_network(self) -> bool:
        current = _collect_network()
        changed = False
        ssid = str(current.get("ssid") or "")
        previous_ssid = self._state.get("wifi")
        if not isinstance(previous_ssid, str):
            self._state["wifi"] = ssid
            changed = True
        elif ssid and ssid != previous_ssid:
            self._emit("wifi_connected", ssid=ssid, previous=previous_ssid)
            self._state["wifi"] = ssid
            changed = True
        dns = [str(x) for x in (current.get("dns") or []) if str(x)]
        previous_dns = self._state.get("dns")
        if not isinstance(previous_dns, list):
            self._state["dns"] = dns
            changed = True
        elif dns and dns != previous_dns:
            self._emit("dns_changed", servers=dns, previous=previous_dns)
            self._state["dns"] = dns
            changed = True
        return changed


# ---------------------------------------------------------------- для GUI
def read_monitor_state() -> dict[str, Any]:
    """Последний снимок наблюдения (его пишет сторож)."""
    data = store.read_json(store.data_dir() / MONITOR_FILE, {})
    return data if isinstance(data, dict) else {}


def recent_events(limit: int = 80) -> list[dict[str, Any]]:
    """Последние события безопасности из аудита, старые выше новых."""
    path = store.data_dir() / store.AUDIT_FILE
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    events: list[dict[str, Any]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("event") not in SECURITY_EVENTS:
            continue
        events.append(entry)
    return events[-max(1, int(limit)) :]


def snapshot() -> dict[str, Any]:
    """Текущее состояние без записи в файлы — для проверок и отладки."""
    return {
        "autostart": _collect_autostart(),
        "tasks": _collect_tasks(),
        "drives": _collect_drives(),
        "access": _collect_access(),
        "network": _collect_network(),
    }


__all__ = [
    "AUTORUN_BLOCKED_VALUE",
    "PcMonitor",
    "SECURITY_EVENTS",
    "read_monitor_state",
    "recent_events",
    "snapshot",
]
