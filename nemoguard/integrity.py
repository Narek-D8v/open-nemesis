"""Контроль целостности файлов NemoGuard.

Следит за ``hosts``, ``config/config.yaml`` и кодом самого NemoGuard
(``nemoguard/*.py``). Эталонные SHA-256 лежат в ``integrity.json`` рядом с
остальными данными NemoGuard. При изменении, пропаже или появлении нового
файла пишется событие в аудит и показывается уведомление.

Эталон обновляется только явно: кнопкой в настройках NemoGuard или командой
``python -m nemoguard integrity --update``. Так правка кода или ``hosts``
не проходит незаметно.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any, Callable

from . import store

INTEGRITY_FILE = "integrity.json"
_CHUNK = 1024 * 1024


def _hash_file(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _hosts_path() -> Path:
    root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    return Path(root) / "System32" / "drivers" / "etc" / "hosts"


def tracked_files() -> list[Path]:
    """Файлы, за которыми следит контроль целостности."""
    files: list[Path] = []
    hosts = _hosts_path()
    if hosts.is_file():
        files.append(hosts)
    config = store.PROJECT_ROOT / "config" / "config.yaml"
    if config.is_file():
        files.append(config)
    guard_dir = store.PROJECT_ROOT / "nemoguard"
    if guard_dir.is_dir():
        for pattern in ("*.py", "*.pyw"):
            files.extend(
                sorted(p for p in guard_dir.glob(pattern) if p.is_file())
            )
    return files


def display_name(path: Path) -> str:
    try:
        rel = path.resolve().relative_to(store.PROJECT_ROOT.resolve())
        return rel.as_posix()
    except (OSError, ValueError):
        return path.name


def _notification(event: str, fields: dict[str, Any]) -> tuple[str, str] | None:
    name = fields.get("file", "")
    if event == "file_changed":
        return "NemoGuard", f"Изменён файл: {name}"
    if event == "file_missing":
        return "NemoGuard", f"Пропал файл: {name}"
    if event == "file_added":
        return "NemoGuard", f"Появился новый файл: {name}"
    return None


class IntegrityMonitor:
    """Снимок SHA-256 файлов и сравнение с эталоном."""

    def __init__(
        self,
        *,
        audit: Callable[..., None] | None = None,
        notify: Callable[[str, str], None] | None = None,
    ) -> None:
        self._audit = audit or store.audit
        self._notify = notify
        self._data = self._load()

    def _path(self) -> Path:
        return store.data_dir() / INTEGRITY_FILE

    def _load(self) -> dict[str, Any]:
        data = store.read_json(self._path(), {})
        if not isinstance(data, dict):
            data = {}
        if not isinstance(data.get("files"), dict):
            data["files"] = {}
        if not isinstance(data.get("reported"), dict):
            data["reported"] = {}
        return data

    def _save(self) -> None:
        try:
            store.atomic_write_json(self._path(), self._data)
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

    def reload(self) -> None:
        """Перечитывает эталон с диска (его мог обновить GUI или CLI)."""
        self._data = self._load()

    def has_baseline(self) -> bool:
        return bool(self._data.get("files"))

    def update_baseline(self, *, audit: bool = True) -> int:
        """Запоминает текущие файлы как эталон."""
        files: dict[str, dict[str, Any]] = {}
        for path in tracked_files():
            digest = _hash_file(path)
            if digest is None:
                continue
            key = str(path.resolve())
            files[key] = {
                "file": display_name(path),
                "sha256": digest,
                "size": path.stat().st_size if path.exists() else 0,
            }
        self._data = {"files": files, "reported": {}}
        self._save()
        if audit:
            self._emit("integrity_baseline_updated", count=len(files))
        return len(files)

    def check(self) -> list[tuple[str, dict[str, Any]]]:
        """Сверяет файлы с эталоном. Первый запуск создаёт эталон."""
        self.reload()
        if not self.has_baseline():
            count = self.update_baseline(audit=False)
            self._emit("integrity_baseline_created", count=count)
            return [("integrity_baseline_created", {"count": count})]

        baseline: dict[str, Any] = self._data["files"]
        reported: dict[str, str] = self._data["reported"]
        issues: list[tuple[str, dict[str, Any]]] = []
        changed = False

        for key, info in baseline.items():
            path = Path(key)
            name = str(info.get("file") or display_name(path))
            expected = str(info.get("sha256") or "")
            actual = _hash_file(path)
            if actual is None:
                marker = "missing"
                if reported.get(key) != marker:
                    reported[key] = marker
                    changed = True
                    fields = {"file": name}
                    self._emit("file_missing", **fields)
                    issues.append(("file_missing", fields))
                continue
            if actual != expected:
                if reported.get(key) != actual:
                    reported[key] = actual
                    changed = True
                    fields = {"file": name}
                    self._emit("file_changed", **fields)
                    issues.append(("file_changed", fields))
            elif key in reported:
                del reported[key]
                changed = True
                fields = {"file": name}
                self._emit("file_restored", **fields)
                issues.append(("file_restored", fields))

        current_keys = set()
        for path in tracked_files():
            try:
                key = str(path.resolve())
            except OSError:
                continue
            current_keys.add(key)
            if key in baseline:
                continue
            digest = _hash_file(path) or ""
            marker = f"added:{digest}"
            if reported.get(key) == marker:
                continue
            reported[key] = marker
            changed = True
            fields = {"file": display_name(path)}
            self._emit("file_added", **fields)
            issues.append(("file_added", fields))

        if changed:
            self._save()
        return issues


def update_baseline() -> int:
    """Короткая обёртка для CLI и GUI."""
    return IntegrityMonitor().update_baseline()


def check_once() -> list[tuple[str, dict[str, Any]]]:
    return IntegrityMonitor().check()


def status_summary() -> dict[str, Any]:
    """Сколько файлов на эталоне и есть ли он вообще."""
    data = store.read_json(store.data_dir() / INTEGRITY_FILE, {})
    files = data.get("files") if isinstance(data, dict) else None
    return {"baseline": bool(files), "count": len(files) if isinstance(files, dict) else 0}


__all__ = [
    "INTEGRITY_FILE",
    "IntegrityMonitor",
    "check_once",
    "display_name",
    "status_summary",
    "tracked_files",
    "update_baseline",
]
