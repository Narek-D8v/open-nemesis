"""Инкрементальное чтение источников модуля памяти.

Ядро не отдаёт свои БД модулю: модуль сам открывает их строго read-only
(`mode=ro`, `query_only`) и ведёт watermark. Ни одной записи в базу Немуси
здесь нет и быть не должно.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from nemus.utils.logger import logger

try:
    from nemus.utils.redact import redact_secrets
except Exception:  # noqa: BLE001
    def redact_secrets(text: str) -> str:  # type: ignore[misc]
        return str(text or "")

MAX_CHUNK = 800
CHUNK_OVERLAP = 80
MAX_MESSAGE = 4000
#: служебные директивы, которые не являются репликами человека
_INTERNAL_PREFIXES = (
    "[СЛУЖЕБНАЯ ДИРЕКТИВА ОРКЕСТРАТОРА",
    "QUALITY GATE:",
    "Ты снова ответил пустым сообщением",
    "Ты израсходовала",
)

_NOTE_RE = re.compile(
    r"^-\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s+[—-]\s+(.*)$"
)
_DIARY_RE = re.compile(r"(?m)^##\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s*$")


def chunk_text(text: str, limit: int = MAX_CHUNK) -> list[str]:
    """Режет длинный текст по границам слов с небольшим перекрытием."""
    body = " ".join(str(text or "").split())
    if not body:
        return []
    if len(body) <= limit:
        return [body]
    chunks: list[str] = []
    start = 0
    while start < len(body):
        end = min(len(body), start + limit)
        if end < len(body):
            cut = body.rfind(" ", start + limit // 2, end)
            if cut > start:
                end = cut
        chunks.append(body[start:end].strip())
        if end >= len(body):
            break
        start = max(end - CHUNK_OVERLAP, start + 1)
    return [item for item in chunks if item]


def should_skip(text: str, patterns: Iterable[str]) -> bool:
    body = str(text or "").strip()
    if not body:
        return True
    if body.startswith("/"):
        return True
    if body.startswith(_INTERNAL_PREFIXES):
        return True
    low = body.lower()
    return any(str(pattern).lower() in low for pattern in patterns if pattern)


def _clean(text: str) -> str:
    body = " ".join(str(text or "").split())
    return body[:MAX_MESSAGE]


def _parse_ts(raw: str, fallback: float | None = None) -> float:
    value = str(raw or "").strip()
    if value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.timestamp()
        except ValueError:
            pass
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(value, fmt).timestamp()
            except ValueError:
                continue
    return float(fallback if fallback is not None else time.time())


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Indexer:
    """Читает источники и складывает чанки в Store."""

    def __init__(
        self,
        store: Any,
        embedder: Any,
        config: dict[str, Any],
        *,
        project_root: Path,
    ) -> None:
        self.store = store
        self.embedder = embedder
        self.config = config
        self.project_root = Path(project_root)
        self.sources = config.get("sources") or {}
        self.skip_patterns = [
            str(item)
            for item in (config.get("privacy") or {}).get("skip_patterns") or []
        ]

    def paths(self) -> dict[str, Path]:
        root = self.project_root

        def resolve(value: str, default: Path) -> Path:
            if not value:
                return default
            candidate = Path(value).expanduser()
            return candidate if candidate.is_absolute() else root / candidate

        chat = resolve(
            str(self.sources.get("chat_db") or ""), root / "data" / "nemus.db"
        )
        telegram = resolve(
            str(self.sources.get("telegram_db") or ""),
            chat.with_name("telegram.db"),
        )
        notes = resolve(
            str(self.sources.get("notes_file") or ""), root / "data" / "notes.md"
        )
        diary = resolve(
            str(self.sources.get("diary_file") or ""), root / "data" / "diary.md"
        )
        return {"chat": chat, "telegram": telegram, "notes": notes, "diary": diary}

    # ------------------------------------------------------------------
    def index_all(self) -> dict[str, int]:
        paths = self.paths()
        stats = {"added": 0, "updated": 0, "sources": 0, "skipped": 0}
        if self.sources.get("chat", True):
            self._index_chat("chat", paths["chat"], stats)
        if self.sources.get("telegram", True):
            self._index_chat("telegram", paths["telegram"], stats)
        if self.sources.get("notes", True):
            self._index_file("note", paths["notes"], stats)
        if self.sources.get("diary", True):
            self._index_file("diary", paths["diary"], stats)
        return stats

    # --------------------------------------------------------------- chat
    def _index_chat(self, kind: str, path: Path, stats: dict[str, int]) -> None:
        if not path.is_file():
            return
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = 1")
            conn.execute("PRAGMA busy_timeout = 5000")
        except sqlite3.Error as exc:
            logger.warning(f"Память: не открыла {path.name}: {exc}")
            stats["skipped"] += 1
            return
        try:
            if "messages" not in {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }:
                stats["skipped"] += 1
                return
            source = self.store.source(kind, str(path))
            watermark = int(source["watermark"]) if source else 0
            rows = conn.execute(
                "SELECT id, role, content, ts FROM messages "
                "WHERE id > ? AND role IN ('user', 'assistant') "
                "AND content IS NOT NULL AND content != '' "
                "ORDER BY id LIMIT 5000",
                (watermark,),
            ).fetchall()
            if not rows:
                return
            source_id = self.store.upsert_source(kind, str(path))
            batch: list[dict[str, Any]] = []
            last_id = watermark
            for row in rows:
                last_id = max(last_id, int(row["id"]))
                text = _clean(str(row["content"] or ""))
                if should_skip(text, self.skip_patterns):
                    stats["skipped"] += 1
                    continue
                batch.append(
                    {
                        "ts": _parse_ts(str(row["ts"] or "")),
                        "text": text,
                        "speaker": (
                            "пользователь"
                            if str(row["role"]) == "user"
                            else "Немуся"
                        ),
                        "key": f"{kind}:{path}:{int(row['id'])}",
                        "importance": 0.6 if str(row["role"]) == "user" else 0.5,
                    }
                )
                if len(batch) >= 32:
                    self._flush(kind, source_id, batch, stats)
                    batch = []
            if batch:
                self._flush(kind, source_id, batch, stats)
            self.store.upsert_source(
                kind,
                str(path),
                watermark=last_id,
                indexed_at=time.time(),
            )
            stats["sources"] += 1
        except sqlite3.Error as exc:
            logger.warning(f"Память: ошибка чтения {path.name}: {exc}")
            stats["skipped"] += 1
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def _flush(
        self,
        kind: str,
        source_id: int,
        batch: list[dict[str, Any]],
        stats: dict[str, int],
    ) -> None:
        texts: list[str] = []
        for item in batch:
            texts.extend(chunk_text(item["text"]))
        vectors = self.embedder.embed(texts) if texts else []
        index = 0
        for item in batch:
            parts = chunk_text(item["text"])
            for position, part in enumerate(parts):
                vector = vectors[index] if index < len(vectors) else None
                index += 1
                _cid, created = self.store.add_chunk(
                    kind=kind,
                    ts=item["ts"] + position * 0.001,
                    text=part,
                    speaker=item["speaker"],
                    embedding=vector,
                    importance=item["importance"],
                    source_id=source_id,
                    key=(
                        item["key"]
                        if len(parts) == 1
                        else f"{item['key']}#{position}"
                    ),
                )
                stats["added" if created else "updated"] += 1

    # ------------------------------------------------------------- files
    def _index_file(self, kind: str, path: Path, stats: dict[str, int]) -> None:
        if not path.is_file():
            return
        try:
            body = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            logger.warning(f"Память: не прочитала {path.name}: {exc}")
            stats["skipped"] += 1
            return
        digest = _digest(body)
        source = self.store.source(kind, str(path))
        if source is not None and source["hash"] == digest:
            return
        source_id = self.store.upsert_source(
            kind, str(path), hash_value=digest, indexed_at=time.time()
        )
        # файл перечитан целиком: старые чанки этого источника заменяем
        self.store.delete_source(source_id)
        entries = (
            self._notes_entries(body)
            if kind == "note"
            else self._diary_entries(body)
        )
        batch: list[dict[str, Any]] = []
        for position, (moment, text) in enumerate(entries):
            if should_skip(text, self.skip_patterns):
                stats["skipped"] += 1
                continue
            batch.append(
                {
                    "ts": moment,
                    "text": _clean(text),
                    "speaker": "заметка" if kind == "note" else "дневник",
                    "key": f"{kind}:{path}:{position}",
                    "importance": 0.55,
                }
            )
            if len(batch) >= 32:
                self._flush(kind, source_id, batch, stats)
                batch = []
        if batch:
            self._flush(kind, source_id, batch, stats)
        stats["sources"] += 1

    @staticmethod
    def _notes_entries(body: str) -> list[tuple[float, str]]:
        items: list[tuple[float, str]] = []
        for line in body.splitlines():
            match = _NOTE_RE.match(line.strip())
            if not match:
                continue
            text = str(match.group(2) or "").strip()
            if text:
                items.append((_parse_ts(match.group(1)), text))
        return items

    @staticmethod
    def _diary_entries(body: str) -> list[tuple[float, str]]:
        matches = list(_DIARY_RE.finditer(body))
        items: list[tuple[float, str]] = []
        for index, match in enumerate(matches):
            end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
            text = body[match.end() : end].strip()
            if text:
                items.append((_parse_ts(match.group(1)), text))
        return items


__all__ = [
    "CHUNK_OVERLAP",
    "Indexer",
    "MAX_CHUNK",
    "chunk_text",
    "should_skip",
]
