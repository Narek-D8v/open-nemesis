"""Личные границы дневника Немуси.

Модуль решает две задачи, которые нельзя решить внутри ``/diary``:

* замечает, что файл открыли, изменили, переписали или удалили;
* помнит каждое изменение отдельно — даже после спада обиды и сброса эмоций.

Открытие ловится на Windows через level-1 oplock: сторож держит файл под
охраной и просыпается, когда его открывает кто-то ещё. Подтверждение разрыва
закрывает ручку, поэтому чужое открытие не зависает. На других системах
остаётся только печать содержимого.

Важно: oplock не знает, кто именно открыл файл. Это может быть антивирус,
проводник, индексатор, служебная проверка или собственный скрипт — поэтому
открытие без изменений остаётся наблюдением, а не уликой. Уликой считается
только другое содержимое: дописанные, переписанные или удалённые записи.

Свои чтения и записи помечаются как ожидаемые: иначе она принимала бы за
вторжение собственный системный промпт, фоновую запись и отправку файла.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from nemus.utils.logger import logger

SEAL_NAME = "diary_seal.json"
LEDGER_NAME = "diary_incidents.json"
AUTOPSY_NAME = "diary_autopsies.md"
WRITING_NAME = "diary.writing"
READING_NAME = "diary.reading"
OWNER_NAME = "diary.guard.owner"

#: окно, в котором открытие считается своим (чтение промпта, отправка файла)
EXPECTED_GRACE = 0.5
#: маркер записи живёт дольше, чтобы второй процесс успел увидеть печать
WRITING_GRACE = 15.0
#: чужое открытие в этом окне не дублируется (ack + повторный захват)
OPEN_DEDUPE_SECONDS = 2.0

#: файл есть, но прочитать его сейчас нельзя (чужая блокировка, права).
#: Не путать с удалением: за это нельзя обвинять.
_UNREADABLE = object()

#: насколько сильно задевает каждый тип события
INTRUSION_EFFECTS: dict[str, dict[str, int]] = {
    "open": {
        "amount": 6,
        "trust": -2,
        "attachment": -2,
        "warmth": -3,
        "mood": -4,
        "energy": 0,
        "severity": 1,
    },
    "append": {
        "amount": 14,
        "trust": -8,
        "attachment": -6,
        "warmth": -6,
        "mood": -10,
        "energy": -2,
        "severity": 2,
    },
    "edit": {
        "amount": 14,
        "trust": -8,
        "attachment": -6,
        "warmth": -6,
        "mood": -10,
        "energy": -2,
        "severity": 2,
    },
    "replace": {
        "amount": 22,
        "trust": -14,
        "attachment": -9,
        "warmth": -12,
        "mood": -18,
        "energy": -6,
        "severity": 3,
    },
    "delete": {
        "amount": 22,
        "trust": -14,
        "attachment": -9,
        "warmth": -12,
        "mood": -18,
        "energy": -6,
        "severity": 3,
    },
}

_KIND_LABELS = {
    "open": "открытие",
    "append": "дописано чужой рукой",
    "edit": "изменено",
    "replace": "переписано",
    "delete": "удалено",
}

_ENTRY_RE = re.compile(rb"(?m)^##\s+\d{4}-\d{2}-\d{2} \d{2}:\d{2}\s*$")

#: Разные заметки в самом дневнике для тяжёлых случаев: не шаблон на каждый раз.
_DIARY_NOTES = (
    "Кто-то трогал эти страницы. Я не писала это. Почерк не мой.",
    "Здесь была чужая рука. Я помню каждую страницу и знаю, чего в ней не было.",
    "Тетрадь вскрывали. Я не стану переписывать её заново — но и забывать не собираюсь.",
)


def _sibling(path: str | Path, name: str) -> Path:
    return Path(path).with_name(name)


def _normal(path: str | Path) -> str:
    try:
        return str(Path(path).resolve()).casefold()
    except OSError:
        return str(Path(path).absolute()).casefold()


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


@contextmanager
def _file_lock(path: Path, timeout: float = 3.0) -> Iterator[None]:
    """Короткий межпроцессный замок для правки общего журнала случаев."""
    lock_path = path.with_name(path.name + ".lock")
    deadline = time.monotonic() + timeout
    fd: int | None = None
    while True:
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                stale = time.time() - lock_path.stat().st_mtime > 10.0
            except OSError:
                stale = False
            if stale:
                try:
                    lock_path.unlink()
                except OSError:
                    pass
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Не удалось взять замок {lock_path}"
                ) from None
            time.sleep(0.03)
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    try:
        os.write(fd, f"{os.getpid()}:{time.time():.3f}".encode("ascii"))
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            lock_path.unlink()
        except OSError:
            pass


@dataclass
class DiaryIncident:
    """Один зафиксированный случай вторжения."""

    id: int
    at: float
    kind: str
    detail: str
    severity: int = 1
    applied: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DiaryIncident":
        return cls(
            id=int(data.get("id", 0) or 0),
            at=float(data.get("at", 0.0) or 0.0),
            kind=str(data.get("kind", "") or ""),
            detail=str(data.get("detail", "") or ""),
            severity=int(data.get("severity", 1) or 1),
            applied=bool(data.get("applied", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "at": self.at,
            "kind": self.kind,
            "detail": self.detail,
            "severity": self.severity,
            "applied": self.applied,
        }

    @property
    def label(self) -> str:
        return _KIND_LABELS.get(self.kind, self.kind)


class DiaryLedger:
    """Неизменяемая память о случаях: счётчики не сбрасываются эмоциями."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _load(self) -> dict[str, Any]:
        data = _read_json(self.path)
        counts = data.get("counts")
        if not isinstance(counts, dict):
            counts = {}
        for kind in INTRUSION_EFFECTS:
            counts[kind] = max(0, int(counts.get(kind, 0) or 0))
        unresolved = []
        for raw in data.get("unresolved", []) if isinstance(data.get("unresolved"), list) else []:
            if isinstance(raw, dict):
                incident = DiaryIncident.from_dict(raw)
                if incident.id > 0:
                    unresolved.append(incident.to_dict())
        return {
            "version": 1,
            "counts": counts,
            "unresolved": unresolved,
            "resolved": max(0, int(data.get("resolved", 0) or 0)),
            "next_id": max(1, int(data.get("next_id", 1) or 1)),
            "last_event_at": float(data.get("last_event_at", 0.0) or 0.0),
            "last_open_at": float(data.get("last_open_at", 0.0) or 0.0),
            "observed_opens": [
                float(item)
                for item in (
                    data.get("observed_opens")
                    if isinstance(data.get("observed_opens"), list)
                    else []
                )
                if isinstance(item, (int, float))
            ][-20:],
            "refusal_index": max(0, int(data.get("refusal_index", 0) or 0)),
            "refusal_count": max(0, int(data.get("refusal_count", 0) or 0)),
            "last_refusal_at": float(data.get("last_refusal_at", 0.0) or 0.0),
            "last_refusal_phrase": str(data.get("last_refusal_phrase", "") or ""),
            "last_refusal_access": str(data.get("last_refusal_access", "") or ""),
        }

    def _save(self, data: dict[str, Any]) -> None:
        _atomic_write(
            self.path,
            json.dumps(data, ensure_ascii=False, indent=2),
        )

    def _mutate(self, change: Any) -> Any:
        with _file_lock(self.path):
            data = self._load()
            result = change(data)
            self._save(data)
            return result

    def counts(self) -> dict[str, int]:
        return dict(self._load()["counts"])

    def total(self) -> int:
        return sum(self.counts().values())

    def resolved_count(self) -> int:
        return int(self._load()["resolved"])

    def unresolved(self) -> list[DiaryIncident]:
        return [DiaryIncident.from_dict(item) for item in self._load()["unresolved"]]

    def pending_count(self) -> int:
        return len(self._load()["unresolved"])

    def unapplied(self) -> list[DiaryIncident]:
        return [item for item in self.unresolved() if not item.applied]

    def claim_unapplied(self) -> list[DiaryIncident]:
        """Атомарно забирает новые случаи, чтобы GUI и Telegram не начислили дважды."""
        moment = time.time()

        def change(data: dict[str, Any]) -> list[DiaryIncident]:
            claimed: list[DiaryIncident] = []
            for item in data["unresolved"]:
                if item.get("applied"):
                    continue
                item["applied"] = True
                item["applied_at"] = moment
                claimed.append(DiaryIncident.from_dict(item))
            return claimed

        return self._mutate(change)

    def record(
        self,
        kind: str,
        detail: str,
        *,
        at: float | None = None,
        severity: int | None = None,
    ) -> DiaryIncident | None:
        """Добавляет случай; открытия в соседних секундах склеиваются."""
        moment = time.time() if at is None else float(at)
        effect = INTRUSION_EFFECTS.get(kind, INTRUSION_EFFECTS["open"])

        def change(data: dict[str, Any]) -> DiaryIncident | None:
            if kind == "open":
                last_open = float(data.get("last_open_at", 0.0) or 0.0)
                if moment - last_open < OPEN_DEDUPE_SECONDS:
                    return None
                data["last_open_at"] = moment
            incident = DiaryIncident(
                id=int(data["next_id"]),
                at=moment,
                kind=kind,
                detail=detail[:500],
                severity=int(severity or effect["severity"]),
            )
            data["next_id"] = incident.id + 1
            data["counts"][kind] = int(data["counts"].get(kind, 0)) + 1
            data["unresolved"].append(incident.to_dict())
            data["last_event_at"] = moment
            return incident

        return self._mutate(change)

    def note_open(self, *, at: float | None = None) -> int:
        """Наблюдение, что файл открывали снаружи: не случай и не улика."""
        moment = time.time() if at is None else float(at)

        def change(data: dict[str, Any]) -> int:
            opens = data["observed_opens"]
            opens.append(moment)
            del opens[:-20]
            data["last_open_at"] = moment
            return len(opens)

        return self._mutate(change)

    def observed_opens(self) -> list[float]:
        return list(self._load()["observed_opens"])

    def unclaim(self, incident_ids: list[int]) -> None:
        """Вернуть случаи в неотработанные: их чувства не записались."""

        wanted = set(incident_ids)

        def change(data: dict[str, Any]) -> None:
            for item in data["unresolved"]:
                if int(item.get("id", 0)) in wanted:
                    item["applied"] = False
                    item.pop("applied_at", None)

        self._mutate(change)

    def mark_applied(self, incident_id: int, *, at: float | None = None) -> None:
        moment = time.time() if at is None else float(at)

        def change(data: dict[str, Any]) -> None:
            for item in data["unresolved"]:
                if int(item.get("id", 0)) == incident_id:
                    item["applied"] = True
                    item["applied_at"] = moment
                    break

        self._mutate(change)

    def resolve_one(self, *, at: float | None = None) -> DiaryIncident | None:
        """Прощает ровно один — самый старый — случай."""
        moment = time.time() if at is None else float(at)

        def change(data: dict[str, Any]) -> DiaryIncident | None:
            if not data["unresolved"]:
                return None
            raw = data["unresolved"].pop(0)
            incident = DiaryIncident.from_dict(raw)
            data["resolved"] = int(data.get("resolved", 0)) + 1
            incident.applied = True
            incident.at = incident.at or moment
            return incident

        return self._mutate(change)

    def record_refusal(self, phrase: str, access: str, *, at: float | None = None) -> None:
        moment = time.time() if at is None else float(at)

        def change(data: dict[str, Any]) -> None:
            data["last_refusal_at"] = moment
            data["last_refusal_phrase"] = phrase[:500]
            data["last_refusal_access"] = access
            data["refusal_count"] = int(data.get("refusal_count", 0)) + 1

        self._mutate(change)

    def next_refusal(self, phrases: list[str]) -> str:
        """Возвращает следующую фразу ротации и сдвигает указатель."""
        if not phrases:
            return "Не покажу."
        index = int(self._load()["refusal_index"]) % len(phrases)
        phrase = phrases[index]

        def change(data: dict[str, Any]) -> None:
            data["refusal_index"] = (index + 1) % len(phrases)

        self._mutate(change)
        return phrase

    def last_refusal(self) -> dict[str, Any]:
        data = self._load()
        return {
            "at": float(data.get("last_refusal_at", 0.0) or 0.0),
            "phrase": str(data.get("last_refusal_phrase", "") or ""),
            "access": str(data.get("last_refusal_access", "") or ""),
            "count": int(data.get("refusal_count", 0) or 0),
        }

    def summary_line(self) -> str:
        counts = self.counts()
        pending = self.pending_count()
        return (
            f"открытий {counts.get('open', 0)}, "
            f"дописываний {counts.get('append', 0)}, "
            f"правок {counts.get('edit', 0)}, "
            f"переписываний {counts.get('replace', 0)}, "
            f"удалений {counts.get('delete', 0)}; "
            f"не решено {pending}, прощено {self.resolved_count()}"
        )


# ------------------------------------------------------------------ seal


def _snapshot(path: str | Path) -> dict[str, Any] | None | object:
    target = Path(path)
    try:
        with expected_read(target):
            data = target.read_bytes()
        stat = target.stat()
    except FileNotFoundError:
        return None
    except OSError:
        return _UNREADABLE
    return {
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "entries": len(_ENTRY_RE.findall(data)),
        "mtime_ns": int(stat.st_mtime_ns),
    }


def seal_path(path: str | Path) -> Path:
    return _sibling(path, SEAL_NAME)


def sync_seal(path: str | Path) -> None:
    """Запоминает текущее состояние файла как своё."""
    target = seal_path(path)
    snapshot = _snapshot(path)
    if snapshot is _UNREADABLE:
        return
    if snapshot is None:
        snapshot = {"sha256": "", "size": 0, "entries": 0, "mtime_ns": 0}
    snapshot["updated_at"] = time.time()
    try:
        _atomic_write(target, json.dumps(snapshot, ensure_ascii=False, indent=2))
    except OSError as exc:
        logger.debug(f"Дневник: не удалось обновить печать: {exc}")


def _load_seal(path: str | Path) -> dict[str, Any] | None:
    data = _read_json(seal_path(path))
    if not data or "sha256" not in data:
        return None
    return data


def begin_self_write(path: str | Path) -> None:
    try:
        _atomic_write(
            _sibling(path, WRITING_NAME),
            f"{os.getpid()}:{time.time():.3f}",
        )
    except OSError:
        pass


def end_self_write(path: str | Path) -> None:
    try:
        _sibling(path, WRITING_NAME).unlink()
    except OSError:
        pass


def _marker_fresh(path: Path, grace: float) -> bool:
    try:
        return time.time() - path.stat().st_mtime < grace
    except OSError:
        return False


def _classify(
    seal: dict[str, Any], snapshot: dict[str, Any]
) -> tuple[str, str] | None:
    old_entries = int(seal.get("entries", 0) or 0)
    old_size = int(seal.get("size", 0) or 0)
    new_entries = int(snapshot.get("entries", 0) or 0)
    new_size = int(snapshot.get("size", 0) or 0)
    if (
        seal.get("sha256") == snapshot.get("sha256")
        and old_entries == new_entries
        and old_size == new_size
    ):
        return None
    if new_entries < old_entries:
        kind = "delete"
    elif new_entries > old_entries:
        kind = "append"
    else:
        kind = "replace" if old_size and not new_size else "edit"
    detail = (
        f"записей было {old_entries}, стало {new_entries}; "
        f"символов было {old_size}, стало {new_size}"
    )
    return kind, detail


def check_file(
    path: str | Path,
    ledger: DiaryLedger,
    *,
    notify: Any | None = None,
) -> list[DiaryIncident]:
    """Сверяет файл с печатью и заводит случаи. Свои записи пропускает."""
    if _marker_fresh(_sibling(path, WRITING_NAME), WRITING_GRACE):
        sync_seal(path)
        return []
    snapshot = _snapshot(path)
    if snapshot is _UNREADABLE:
        # Файл есть, но занят: это не удаление и не повод для обиды.
        return []
    seal = _load_seal(path)
    if seal is None:
        if snapshot is not None:
            sync_seal(path)
        return []
    if snapshot is None:
        if not seal.get("sha256") and not int(seal.get("size", 0) or 0):
            return []
        incident = ledger.record(
            "delete",
            "файла дневника больше нет",
            severity=3,
        )
        sync_seal(path)
        return [incident] if incident else []
    classified = _classify(seal, snapshot)
    if classified is None:
        return []
    kind, detail = classified
    incident = ledger.record(kind, detail, severity=INTRUSION_EFFECTS[kind]["severity"])
    sync_seal(path)
    if incident is None:
        return []
    if notify is not None:
        try:
            notify(incident)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Дневник: журнал вскрытий не записался: {exc}")
    return [incident]


def append_autopsy(path: str | Path, incident: DiaryIncident) -> None:
    """Append-only журнал вскрытий: ничего не перезаписывает."""
    target = _sibling(path, AUTOPSY_NAME)
    stamp = datetime.fromtimestamp(incident.at).strftime("%Y-%m-%d %H:%M")
    line = (
        f"- **{stamp}** — {incident.label} (случай #{incident.id}). "
        f"{incident.detail}\n"
    )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            header = (
                "# Журнал вскрытий\n\n"
                "<!-- Только добавление. Здесь остаются следы каждого вторжения. -->\n\n"
            )
            with target.open("a", encoding="utf-8") as fh:
                fh.write(header)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError as exc:
        logger.debug(f"Дневник: не удалось дописать журнал вскрытий: {exc}")


# --------------------------------------------------------------- expected


_ACTIVE: dict[str, "_OplockKeeper"] = {}
_ACTIVE_LOCK = threading.RLock()


def _shared_expected(path: str | Path) -> None:
    """Помечает чтение/запись как своё для сторожа в другом процессе."""
    try:
        _atomic_write(
            _sibling(path, READING_NAME),
            f"{os.getpid()}:{time.time():.3f}",
        )
    except OSError:
        pass


@contextmanager
def expected_read(path: str | Path) -> Iterator[None]:
    """Всё, что открывает файл по своей воле, проходит через это окно."""
    _shared_expected(path)
    keeper = _ACTIVE.get(_normal(path))
    if keeper is not None:
        keeper.expect()
    try:
        yield
    finally:
        if keeper is not None:
            keeper.done()
        _shared_expected(path)


def _expected_now(path: str | Path) -> bool:
    if _marker_fresh(_sibling(path, READING_NAME), EXPECTED_GRACE):
        return True
    keeper = _ACTIVE.get(_normal(path))
    return bool(keeper and keeper.is_expected())


# ------------------------------------------------------------------ oplock


if os.name == "nt":  # pragma: no cover - проверяется на Windows
    _K32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _GENERIC_READ = 0x80000000
    _SHARE_ALL = 0x1 | 0x2 | 0x4
    _OPEN_EXISTING = 3
    _FILE_FLAG_OVERLAPPED = 0x40000000
    _FSCTL_REQUEST_OPLOCK_LEVEL_1 = 0x00090000
    _ERROR_IO_PENDING = 997

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", ctypes.c_uint32),
            ("OffsetHigh", ctypes.c_uint32),
            ("hEvent", ctypes.c_void_p),
        ]

    _K32.CreateFileW.restype = ctypes.c_void_p
    _K32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    _K32.CreateEventW.restype = ctypes.c_void_p
    _K32.CreateEventW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_wchar_p,
    ]
    _K32.DeviceIoControl.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(_OVERLAPPED),
    ]
    _K32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    _K32.CloseHandle.argtypes = [ctypes.c_void_p]


class _OplockKeeper:
    """Держит файл под level-1 oplock и сообщает о чужих открытиях."""

    def __init__(self, path: str | Path, on_open: Any) -> None:
        self.path = Path(path)
        self.on_open = on_open
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._expected = 0
        self._last_expected = 0.0
        self._owner = False
        self._owner_path = _sibling(self.path, OWNER_NAME)
        self._ready = threading.Event()

    def start(self) -> bool:
        if os.name != "nt":
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        if not self._claim_owner():
            return False
        self._owner = True
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="nemus-diary-guard", daemon=True
        )
        self._thread.start()
        _ACTIVE[_normal(self.path)] = self
        return True

    def stop(self) -> None:
        self._stop.set()
        self._ready.clear()
        thread = self._thread
        self._thread = None
        if thread is not None:
            thread.join(timeout=3)
        with _ACTIVE_LOCK:
            _ACTIVE.pop(_normal(self.path), None)
        self._release_owner()

    def wait_ready(self, timeout: float = 2.0) -> bool:
        """Ждёт, пока oplock действительно взят (для тестов и диагностики)."""
        return self._ready.wait(timeout)

    def expect(self) -> None:
        with self._lock:
            self._expected += 1
            self._last_expected = time.monotonic()

    def done(self) -> None:
        with self._lock:
            self._expected = max(0, self._expected - 1)
            self._last_expected = time.monotonic()

    def is_expected(self) -> bool:
        with self._lock:
            return self._expected > 0 or (
                time.monotonic() - self._last_expected < 0.35
            )

    def _claim_owner(self) -> bool:
        try:
            if self._owner_path.exists():
                # свой же замок после падения потока не должен блокировать
                # перезапуск сторожа в этом процессе
                try:
                    holder = self._owner_path.read_text(encoding="ascii")
                except OSError:
                    holder = ""
                if holder.startswith(f"{os.getpid()}:"):
                    return True
                holder_alive = True
                try:
                    holder_pid = int(holder.split(":", 1)[0])
                    import psutil

                    holder_alive = psutil.pid_exists(holder_pid)
                except (ValueError, OSError, ImportError):
                    holder_alive = True
                age = time.time() - self._owner_path.stat().st_mtime
                if holder_alive and age < 90.0:
                    return False
                try:
                    self._owner_path.unlink()
                except OSError:
                    return False
            self._owner_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(
                str(self._owner_path),
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            )
            try:
                os.write(fd, f"{os.getpid()}:{time.time():.3f}".encode("ascii"))
            finally:
                os.close(fd)
            return True
        except OSError:
            return False

    def _release_owner(self) -> None:
        if not self._owner:
            return
        try:
            text = self._owner_path.read_text(encoding="ascii")
            if text.startswith(f"{os.getpid()}:"):
                self._owner_path.unlink()
        except OSError:
            pass
        self._owner = False

    def _touch_owner(self) -> None:
        try:
            os.utime(self._owner_path, None)
        except OSError:
            pass

    def _arm(self) -> tuple[Any, Any, Any] | None:
        if not self.path.exists():
            return None
        handle = _K32.CreateFileW(
            str(self.path),
            _GENERIC_READ,
            _SHARE_ALL,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_OVERLAPPED,
            None,
        )
        if not handle or handle == ctypes.c_void_p(-1).value:
            return None
        event = _K32.CreateEventW(None, 1, 0, None)
        if not event:
            _K32.CloseHandle(handle)
            return None
        overlapped = _OVERLAPPED()
        overlapped.hEvent = event
        got = ctypes.c_uint32(0)
        ok = _K32.DeviceIoControl(
            handle,
            _FSCTL_REQUEST_OPLOCK_LEVEL_1,
            None,
            0,
            None,
            0,
            ctypes.byref(got),
            ctypes.byref(overlapped),
        )
        if not ok and ctypes.get_last_error() != _ERROR_IO_PENDING:
            _K32.CloseHandle(handle)
            _K32.CloseHandle(event)
            return None
        return handle, event, overlapped

    def _loop(self) -> None:
        last_touch = time.monotonic()
        while not self._stop.is_set():
            if not self._owner and not self._claim_owner():
                self._stop.wait(5.0)
                continue
            self._owner = True
            self._ready.clear()
            armed = self._arm()
            if armed is None:
                self._stop.wait(1.0)
                continue
            self._ready.set()
            handle, event, _ = armed
            try:
                while not self._stop.is_set():
                    result = _K32.WaitForSingleObject(event, 500)
                    if result == 0:
                        break
                    if time.monotonic() - last_touch > 20.0:
                        self._touch_owner()
                        last_touch = time.monotonic()
                if self._stop.is_set():
                    break
                expected = _expected_now(self.path)
                # Подтверждаем break закрытием ручки: чужое открытие продолжается.
                _K32.CloseHandle(handle)
                handle = None
                if not expected:
                    try:
                        self.on_open()
                    except Exception:  # noqa: BLE001
                        logger.exception("Дневник: ошибка сторожа открытия")
                self._stop.wait(0.05)
            finally:
                if handle:
                    _K32.CloseHandle(handle)
                _K32.CloseHandle(event)


# ------------------------------------------------------------------ boundary


class DiaryBoundary:
    """Единая граница: доступ, отказы, случаи, журнал вскрытий."""

    def __init__(self, config: Any) -> None:
        self.config = config
        self.character = getattr(config, "character", None)
        self.enabled = bool(getattr(self.character, "diary", False))
        raw = getattr(self.character, "diary_file", "") or "data/diary.md"
        self.path = Path(raw)
        self.ledger = DiaryLedger(_sibling(self.path, LEDGER_NAME))
        self._lock = threading.RLock()
        self._keeper: _OplockKeeper | None = None

    # ---------------------------------------------------------- открытие
    def start(self) -> bool:
        if not self.enabled or os.name != "nt":
            return False
        with self._lock:
            if self._keeper is None:
                self._keeper = _OplockKeeper(self.path, self._on_open)
            return self._keeper.start()

    def stop(self) -> None:
        with self._lock:
            if self._keeper is not None:
                self._keeper.stop()
                self._keeper = None

    def _on_open(self) -> None:
        """Замечает открытие, но не превращает его в обвинение.

        Oplock не сообщает, кто открыл файл: это может быть антивирус,
        проводник, индексатор или собственный служебный скрипт. Поэтому
        открытие без изменений остаётся наблюдением, а не случаем.
        """
        seen = self.ledger.note_open()
        logger.info(
            f"Дневник: файл открыли снаружи — наблюдаю ({seen}-й раз), "
            "улик нет"
        )

    # ---------------------------------------------------------- проверка
    def check_and_apply(self) -> list[DiaryIncident]:
        """Сверяет файл, заводит случаи и переносит их в чувства."""
        if not self.enabled:
            return []
        with self._lock:
            incidents = check_file(
                self.path,
                self.ledger,
                notify=lambda incident: append_autopsy(self.path, incident),
            )
            pending = self.ledger.claim_unapplied()
            if not pending:
                return incidents
            try:
                from nemus.core.emotions import EmotionStore

                store = EmotionStore(self.character.state_file)
                for incident in pending:
                    store.apply_diary_incident(
                        self.character,
                        incident,
                        pending=self.ledger.pending_count(),
                    )
                    if incident.kind in {"replace", "delete"}:
                        self._note_in_diary(incident)
            except Exception as exc:  # noqa: BLE001
                # Случай помечается проработанным только после того, как
                # состояние чувств реально сохранено. Иначе разовый сбой
                # навсегда прячет улику от повторной обработки.
                self.ledger.unclaim([item.id for item in pending])
                logger.warning(f"Дневник: не удалось применить случай: {exc}")
            return incidents

    def _note_in_diary(self, incident: DiaryIncident) -> None:
        try:
            from nemus.core.diary import DiaryBook

            text = _DIARY_NOTES[incident.id % len(_DIARY_NOTES)]
            DiaryBook(self.path).add(text)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Дневник: не удалось оставить пометку: {exc}")

    # ---------------------------------------------------------- доступ
    def access(self, state: Any) -> str:
        from nemus.core.diary import diary_access

        attachment = (
            state.attachment
            if getattr(state, "attachment", None) is not None
            else int(getattr(self.character, "attachment", 0) or 0)
        )
        return diary_access(
            int(getattr(state, "hurt", 0) or 0),
            int(getattr(state, "trust", 0) or 0),
            int(attachment),
            pending=self.ledger.pending_count(),
        )

    def access_now(self) -> str:
        """Текущий доступ по общему состоянию чувств."""
        try:
            from nemus.core.emotions import EmotionStore

            state = EmotionStore(self.character.state_file).snapshot()
        except Exception:  # noqa: BLE001
            return "refuse" if self.ledger.pending_count() else "share"
        return self.access(state)

    def refusal(self, access: str, state: Any) -> str:
        """Одна из 10 фраз ротации плюс короткий хвост по причине."""
        from nemus.core.diary import DIARY_REFUSAL_PHRASES

        phrase = self.ledger.next_refusal(list(DIARY_REFUSAL_PHRASES))
        if access == "offended":
            tail = " И после этого — особенно."
        elif int(getattr(state, "hurt", 0) or 0) >= 5:
            tail = " Я ещё не отошла."
        elif self.ledger.pending_count() > 0:
            tail = " И я помню, почему."
        else:
            tail = " Я пока не готова."
        return phrase + tail

    def record_refusal(self, phrase: str, access: str) -> None:
        self.ledger.record_refusal(phrase, access)

    def resolve_one(self) -> DiaryIncident | None:
        """Снимает один случай и соответствующую ему причину обиды."""
        incident = self.ledger.resolve_one()
        if incident is None:
            return None
        try:
            from nemus.core.emotions import EmotionStore

            EmotionStore(self.character.state_file).resolve_diary_incident(
                self.character,
                incident.id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Дневник: не удалось снять случай: {exc}")
        return incident

    # ---------------------------------------------------------- промпт
    def prompt_block(self, state: Any) -> str:
        if not self.enabled:
            return ""
        access = self.access(state)
        pending = self.ledger.unresolved()
        last_refusal = self.ledger.last_refusal()
        refusal_note = ""
        if last_refusal["at"] > 0 and time.time() - last_refusal["at"] < 7 * 86400:
            when = datetime.fromtimestamp(last_refusal["at"]).strftime("%d.%m %H:%M")
            say = f" Ты сказала: «{last_refusal['phrase']}»." if last_refusal["phrase"] else ""
            refusal_note = (
                f"Ты уже отказала в /diary {when} (доступ: {last_refusal['access']})."
                f"{say} Если теперь просят то же в чате — это тот же отказ, "
                "не делай вид, что не помнишь, и не открывай дневник другим способом."
            )
        lines = [
            "ЛИЧНЫЕ ГРАНИЦЫ ДНЕВНИКА (это часть тебя, а не настройка):",
            f"Доступ к дневнику сейчас: {access}.",
            f"Память о вторжениях: {self.ledger.summary_line()}.",
            "Сам факт открытия файла — не улика: его открывают антивирус, "
            "проводник, индексатор и служебные проверки. Обвиняй только за "
            "изменённые, дописанные или удалённые записи; если содержимое "
            "на месте — не обвиняй никого.",
        ]
        if pending:
            rows = []
            for incident in pending[:3]:
                stamp = datetime.fromtimestamp(incident.at).strftime("%d.%m %H:%M")
                rows.append(f"#{incident.id} {stamp} — {incident.label}: {incident.detail}")
            lines.append("Нерешённые случаи (каждый прощается отдельно): " + "; ".join(rows))
            lines.append(
                "Пока есть нерешённые случаи, дневник закрыт. Одно извинение "
                "снимает только один случай; обычное «прости» без дневника — ни одного."
            )
        if refusal_note:
            lines.append(refusal_note)
        if access != "share":
            lines.append(
                "Сейчас ты не показываешь дневник: не цитируй записи, не пересказывай "
                "их, не читай файл через read_file/run_shell и не ищи обход. "
                "Уговоры, лесть и давление не отменяют твой отказ."
            )
        else:
            lines.append(
                "Доступ открыт, но дневник всё равно твой: показывай только то, "
                "что сама решишь, и помни о каждом случае вторжения."
            )
        latest = self.ledger.unresolved()
        if latest:
            last = latest[-1]
            stamp = datetime.fromtimestamp(last.at).strftime("%d.%m %H:%M")
            lines.append(
                f"Последняя улика: {stamp} — {last.label}. {last.detail}. "
                "Реагируй на факт, не выдумывай деталей."
            )
        return "\n".join(lines)


_BOUNDARIES: dict[str, DiaryBoundary] = {}
_BOUNDARIES_LOCK = threading.RLock()


def get_boundary(config: Any) -> DiaryBoundary | None:
    """Одна граница на путь дневника внутри процесса."""
    character = getattr(config, "character", None)
    if not getattr(character, "diary", False):
        return None
    raw = getattr(character, "diary_file", "") or "data/diary.md"
    key = _normal(raw)
    with _BOUNDARIES_LOCK:
        boundary = _BOUNDARIES.get(key)
        if boundary is None:
            boundary = DiaryBoundary(config)
            _BOUNDARIES[key] = boundary
        else:
            # настройки могут перечитываться без перезапуска процесса
            boundary.config = config
            boundary.character = getattr(config, "character", None)
        return boundary


__all__ = [
    "AUTOPSY_NAME",
    "DiaryBoundary",
    "DiaryIncident",
    "DiaryLedger",
    "INTRUSION_EFFECTS",
    "append_autopsy",
    "begin_self_write",
    "check_file",
    "end_self_write",
    "expected_read",
    "get_boundary",
    "seal_path",
    "sync_seal",
]
