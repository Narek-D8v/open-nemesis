"""Ловушка для шифровальщика.

В папке документов создаётся скрытая папка с файлами-приманками (договор,
фото, таблица, архив). NemoGuard запоминает их SHA-256. Если файл изменился,
пропал или в папке появился лишний файл (например, с расширением шифрования),
сторож пишет событие, показывает уведомление и блокирует экран.

Ловушка не заменяет резервные копии: она даёт заметить атаку в первые
секунды и успеть остановить процесс.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import subprocess
from pathlib import Path
from typing import Any, Callable

from . import store

HONEYPOT_FILE = "honeypot.json"
TRAP_FOLDER_NAME = "NemoGuard Trap"
_FILE_ATTRIBUTE_HIDDEN = 0x2
_FILE_ATTRIBUTE_SYSTEM = 0x4

#: имя файла и размер в байтах
DECOYS: tuple[tuple[str, int], ...] = (
    ("Договор аренды.pdf", 18_000),
    ("Личные фото.jpg", 24_000),
    ("Пароли и доступы.xlsx", 12_000),
    ("Список покупок.docx", 9_000),
    ("Резервная копия.zip", 32_000),
)

_HEADERS = {
    ".pdf": b"%PDF-1.4\n",
    ".jpg": b"\xff\xd8\xff\xe0",
    ".xlsx": b"PK\x03\x04",
    ".docx": b"PK\x03\x04",
    ".zip": b"PK\x03\x04",
}
_IGNORED_NAMES = {"desktop.ini", "thumbs.db"}


def _hash_file(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def documents_dir() -> Path:
    fallback = Path.home() / "Documents"
    if fallback.is_dir():
        return fallback
    russian = Path.home() / "Документы"
    if russian.is_dir():
        return russian
    return Path.home()


def trap_dir() -> Path:
    override = os.environ.get("NEMOGUARD_HONEYPOT_DIR", "").strip()
    if override:
        return Path(override)
    return documents_dir() / TRAP_FOLDER_NAME


def _set_hidden(path: Path) -> None:
    if os.name != "nt":
        return
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.SetFileAttributesW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
        k32.SetFileAttributesW.restype = ctypes.c_int
        k32.SetFileAttributesW(
            str(path), _FILE_ATTRIBUTE_HIDDEN | _FILE_ATTRIBUTE_SYSTEM
        )
    except Exception:  # noqa: BLE001
        pass


def _make_decoy(path: Path, size: int) -> None:
    header = _HEADERS.get(path.suffix.lower(), b"")
    payload_size = max(256, size - len(header))
    payload = header + os.urandom(payload_size)
    path.write_bytes(payload)


def _run_hidden(args: list[str], timeout: float = 8.0) -> str:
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
    raw = result.stdout or b""
    for enc in ("utf-8", "oem", "mbcs"):
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "replace")


def _suspect_processes() -> list[str]:
    """Недавние пользовательские процессы — возможные виновники."""
    script = (
        "Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath "
        "-and $_.ExecutablePath -notlike 'C:\\Windows\\*' "
        "-and $_.ExecutablePath -notlike 'C:\\Program Files\\*' "
        "-and $_.ExecutablePath -notlike 'C:\\Program Files (x86)\\*' "
        "-and $_.CreationDate -gt (Get-Date).AddMinutes(-15) } | "
        "Select-Object -First 10 Name,ProcessId | ForEach-Object { "
        "$_.Name + '(' + $_.ProcessId + ')' }"
    )
    text = _run_hidden(
        ["powershell", "-NoProfile", "-Command", script], timeout=8.0
    )
    if not text:
        return []
    suspects: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if line and len(line) <= 160:
            suspects.append(line)
    return suspects[:10]


def _notification(event: str, fields: dict[str, Any]) -> tuple[str, str] | None:
    if event == "ransomware_detected":
        file_name = fields.get("file", "")
        return (
            "NemoGuard",
            f"Обнаружено шифрование файлов: {file_name}. Экран заблокирован.",
        )
    if event == "honeypot_reset":
        return "NemoGuard", "Приманки ловушки восстановлены."
    return None


class Honeypot:
    """Приманки в документах и их эталонные хеши."""

    def __init__(
        self,
        *,
        audit: Callable[..., None] | None = None,
        notify: Callable[[str, str], None] | None = None,
    ) -> None:
        self._audit = audit or store.audit
        self._notify = notify
        self._state = self._load()

    def _path(self) -> Path:
        return store.data_dir() / HONEYPOT_FILE

    def _load(self) -> dict[str, Any]:
        data = store.read_json(self._path(), {})
        if not isinstance(data, dict):
            data = {}
        if not isinstance(data.get("files"), dict):
            data["files"] = {}
        return data

    def _save(self) -> None:
        try:
            store.atomic_write_json(self._path(), self._state)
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

    def _create_files(self, folder: Path) -> dict[str, Any]:
        folder.mkdir(parents=True, exist_ok=True)
        # скрываем папку, но не сами файлы: скрытые файлы Windows не даёт
        # перезаписать обычным приложением, а нам нужны честные хеши
        _set_hidden(folder)
        files: dict[str, Any] = {}
        for name, size in DECOYS:
            path = folder / name
            try:
                _make_decoy(path, size)
            except OSError:
                continue
            digest = _hash_file(path)
            if digest:
                files[name] = {"sha256": digest, "size": path.stat().st_size}
        return files

    def ensure(self) -> bool:
        """Создаёт приманки при первом запуске. True — приманки на месте."""
        if self._state.get("files"):
            return True
        folder = trap_dir()
        files = self._create_files(folder)
        if not files:
            return False
        self._state = {
            "dir": str(folder),
            "files": files,
            "triggered": False,
        }
        self._save()
        self._emit("honeypot_created", count=len(files))
        return True

    def reset(self) -> int:
        """Удаляет старые приманки (включая переименованные) и создаёт новые."""
        folder = Path(str(self._state.get("dir") or trap_dir()))
        try:
            if folder.is_dir():
                for child in folder.iterdir():
                    if child.is_file():
                        try:
                            child.unlink()
                        except OSError:
                            pass
        except OSError:
            pass
        files = self._create_files(folder)
        self._state = {
            "dir": str(folder),
            "files": files,
            "triggered": False,
        }
        self._save()
        self._emit("honeypot_reset", count=len(files))
        return len(files)

    def reload(self) -> None:
        """Перечитывает состояние ловушки (GUI мог восстановить приманки)."""
        self._state = self._load()

    def check(self) -> dict[str, Any] | None:
        """Проверяет приманки. При атаке возвращает событие и ставит метку."""
        self.reload()
        if self._state.get("triggered"):
            return None
        if not self._state.get("files"):
            self.ensure()
            return None
        folder = Path(str(self._state.get("dir") or trap_dir()))
        files: dict[str, Any] = self._state["files"]
        issue: dict[str, Any] | None = None
        affected = 0
        extra: list[str] = []
        for name, info in files.items():
            path = folder / name
            if not path.is_file():
                affected += 1
                if issue is None:
                    issue = {"file": name, "reason": "missing"}
                continue
            digest = _hash_file(path)
            if digest != str(info.get("sha256") or ""):
                affected += 1
                if issue is None:
                    issue = {"file": name, "reason": "changed"}
        if folder.is_dir():
            for child in folder.iterdir():
                if not child.is_file():
                    continue
                if child.name in files or child.name.lower() in _IGNORED_NAMES:
                    continue
                extra.append(child.name)
            if extra:
                affected += len(extra)
                if issue is None:
                    issue = {"file": extra[0], "reason": "extra"}
        if issue is None:
            return None
        suspects = _suspect_processes()
        issue["suspects"] = suspects
        issue["affected"] = affected
        self._state["triggered"] = True
        self._save()
        self._emit("ransomware_detected", **issue)
        return issue

    def status(self) -> dict[str, Any]:
        return {
            "active": bool(self._state.get("files")),
            "files": len(self._state.get("files") or {}),
            "triggered": bool(self._state.get("triggered")),
            "dir": str(self._state.get("dir") or trap_dir()),
        }


def ensure_trap() -> bool:
    return Honeypot().ensure()


def reset_trap() -> int:
    return Honeypot().reset()


def check_trap() -> dict[str, Any] | None:
    return Honeypot().check()


def status() -> dict[str, Any]:
    return Honeypot().status()


__all__ = [
    "DECOYS",
    "HONEYPOT_FILE",
    "Honeypot",
    "TRAP_FOLDER_NAME",
    "check_trap",
    "documents_dir",
    "ensure_trap",
    "reset_trap",
    "status",
    "trap_dir",
]
