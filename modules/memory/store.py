"""Хранилище модуля памяти: чанки, FTS, факты и выжимки.

Отдельная SQLite-база модуля. Схема намеренно простая: личный архив — это
десятки тысяч фрагментов, brute-force по которым быстрее и надёжнее любого
внешнего индекса.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

try:
    import numpy as np
except Exception:  # noqa: BLE001 — модуль должен работать и без numpy
    np = None  # type: ignore[assignment]

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    ref TEXT NOT NULL,
    hash TEXT NOT NULL DEFAULT '',
    watermark INTEGER NOT NULL DEFAULT 0,
    indexed_at REAL NOT NULL DEFAULT 0,
    UNIQUE(kind, ref)
);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER,
    kind TEXT NOT NULL,
    ts REAL NOT NULL,
    speaker TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    embedding BLOB,
    dim INTEGER NOT NULL DEFAULT 0,
    importance REAL NOT NULL DEFAULT 0.5,
    use_count INTEGER NOT NULL DEFAULT 0,
    last_used REAL NOT NULL DEFAULT 0,
    remembered INTEGER NOT NULL DEFAULT 0,
    dedup_key TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS chunks_ts ON chunks(ts);
CREATE INDEX IF NOT EXISTS chunks_kind ON chunks(kind);
CREATE INDEX IF NOT EXISTS chunks_source ON chunks(source_id);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    chunk_id UNINDEXED,
    text
);
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject TEXT NOT NULL,
    predicate TEXT NOT NULL,
    object TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.6,
    valid_from REAL NOT NULL,
    valid_to REAL,
    source_chunk INTEGER
);
CREATE INDEX IF NOT EXISTS facts_active ON facts(subject, predicate, valid_to);
CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period TEXT NOT NULL,
    start_ts REAL NOT NULL,
    end_ts REAL NOT NULL,
    text TEXT NOT NULL,
    chunk_id INTEGER
);
"""

_WORD_RE = re.compile(r"[\w\-]+", re.UNICODE)
#: слова, которые не помогают искать и только засоряют FTS-запрос
_STOPWORDS = {
    "что", "как", "это", "для", "про", "мне", "меня", "был", "была",
    "было", "были", "есть", "или", "при", "над", "под", "без", "так",
    "все", "всё", "она", "они", "его", "ему", "чем", "когда", "где",
    "the", "and", "for", "with", "that", "this", "what", "how", "you",
    "your", "was", "were", "are", "from", "about",
}


def dedup_key(text: str) -> str:
    """Ключ точного дубля: регистр, пунктуация и пробелы не важны."""
    body = " ".join(str(text or "").lower().split())
    body = re.sub(r"[^\w\s]", "", body, flags=re.UNICODE)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def fts_query(text: str) -> str:
    """Собирает безопасный FTS5-запрос: слова через OR, без спецсинтаксиса."""
    words = [
        word
        for word in _WORD_RE.findall(str(text or "").lower())
        if len(word) >= 3 and word not in _STOPWORDS
    ]
    if not words:
        return ""
    return " OR ".join(f'"{word}"' for word in words[:32])


class Store:
    """Потокобезопасная БД модуля."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.path), timeout=30.0, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA)

    # ------------------------------------------------------------- sources
    def source(self, kind: str, ref: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM sources WHERE kind = ? AND ref = ?", (kind, ref)
            ).fetchone()

    def upsert_source(
        self,
        kind: str,
        ref: str,
        *,
        hash_value: str | None = None,
        watermark: int | None = None,
        indexed_at: float | None = None,
    ) -> int:
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT id FROM sources WHERE kind = ? AND ref = ?", (kind, ref)
            ).fetchone()
            if row is None:
                cur = self._conn.execute(
                    "INSERT INTO sources (kind, ref, hash, watermark, indexed_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        kind,
                        ref,
                        hash_value or "",
                        int(watermark or 0),
                        float(indexed_at or 0.0),
                    ),
                )
                return int(cur.lastrowid)
            sid = int(row["id"])
            fields: list[str] = []
            params: list[Any] = []
            if hash_value is not None:
                fields.append("hash = ?")
                params.append(hash_value)
            if watermark is not None:
                fields.append("watermark = ?")
                params.append(int(watermark))
            if indexed_at is not None:
                fields.append("indexed_at = ?")
                params.append(float(indexed_at))
            if fields:
                params.append(sid)
                self._conn.execute(
                    f"UPDATE sources SET {', '.join(fields)} WHERE id = ?", params
                )
            return sid

    # -------------------------------------------------------------- chunks
    def add_chunk(
        self,
        *,
        kind: str,
        ts: float,
        text: str,
        speaker: str = "",
        embedding: list[float] | None = None,
        importance: float = 0.5,
        source_id: int | None = None,
        remembered: bool = False,
        key: str | None = None,
    ) -> tuple[int, bool]:
        """Добавляет фрагмент; точный дубль сливает с существующим.

        Возвращает ``(id, created)``. Дубли из одного источника обычно имеют
        собственный ``key`` (id строки), поэтому разные дни не схлопываются.
        """
        body = " ".join(str(text or "").split())
        if not body:
            return 0, False
        dkey = key or f"auto:{dedup_key(body)}:{kind}"
        blob, dim = _pack(embedding)
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT id FROM chunks WHERE dedup_key = ?", (dkey,)
            ).fetchone()
            if row is not None:
                cid = int(row["id"])
                self._conn.execute(
                    "UPDATE chunks SET use_count = use_count + 1, "
                    "importance = MAX(importance, ?), "
                    "remembered = MAX(remembered, ?) WHERE id = ?",
                    (float(importance), 1 if remembered else 0, cid),
                )
                return cid, False
            cur = self._conn.execute(
                "INSERT INTO chunks "
                "(source_id, kind, ts, speaker, text, embedding, dim, "
                "importance, remembered, dedup_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    source_id,
                    kind,
                    float(ts),
                    str(speaker or ""),
                    body,
                    blob,
                    dim,
                    float(importance),
                    1 if remembered else 0,
                    dkey,
                ),
            )
            cid = int(cur.lastrowid)
            self._conn.execute(
                "INSERT INTO chunks_fts (chunk_id, text) VALUES (?, ?)",
                (cid, body),
            )
            return cid, True

    def delete_chunks(self, ids: Iterable[int]) -> int:
        items = [int(item) for item in ids]
        if not items:
            return 0
        placeholders = ",".join("?" for _ in items)
        with self._lock, self._conn:
            self._conn.execute(
                f"DELETE FROM chunks_fts WHERE chunk_id IN ({placeholders})", items
            )
            cur = self._conn.execute(
                f"DELETE FROM chunks WHERE id IN ({placeholders})", items
            )
            return int(cur.rowcount or 0)

    def delete_source(self, source_id: int) -> int:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM chunks WHERE source_id = ?", (int(source_id),)
            ).fetchall()
        return self.delete_chunks([int(row["id"]) for row in rows])

    def chunk(self, chunk_id: int) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM chunks WHERE id = ?", (int(chunk_id),)
            ).fetchone()

    def counts(self) -> dict[str, int]:
        with self._lock:
            chunks = int(
                self._conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            )
            facts = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM facts WHERE valid_to IS NULL"
                ).fetchone()[0]
            )
            summaries = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM chunks WHERE kind = 'summary'"
                ).fetchone()[0]
            )
        return {"chunks": chunks, "facts": facts, "summaries": summaries}

    def size_bytes(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    # ---------------------------------------------------------------- search
    def search_fts(
        self,
        query: str,
        *,
        limit: int = 40,
        kinds: list[str] | None = None,
        since: float | None = None,
    ) -> list[dict[str, Any]]:
        match = fts_query(query)
        if not match:
            return []
        sql = (
            "SELECT c.*, bm25(chunks_fts) AS bm25 "
            "FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.chunk_id "
            "WHERE chunks_fts MATCH ?"
        )
        params: list[Any] = [match]
        sql, params = _filters(sql, params, kinds, since)
        sql += " ORDER BY bm25 LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def vector_candidates(
        self,
        *,
        kinds: list[str] | None = None,
        since: float | None = None,
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT id, kind, ts, text, importance, embedding, dim "
            "FROM chunks WHERE embedding IS NOT NULL"
        )
        params: list[Any] = []
        sql, params = _filters(sql, params, kinds, since)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def chunks_since(
        self,
        chunk_id: int,
        *,
        kinds: list[str] | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        sql = "SELECT id, kind, ts, text, importance FROM chunks WHERE id > ?"
        params: list[Any] = [int(chunk_id)]
        sql, params = _filters(sql, params, kinds, None)
        sql += " ORDER BY id LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def chunks_between(
        self,
        start_ts: float,
        *,
        kinds: list[str] | None = None,
        end_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT id, kind, ts, text, importance FROM chunks WHERE ts >= ?"
        params: list[Any] = [float(start_ts)]
        if end_ts is not None:
            sql += " AND ts <= ?"
            params.append(float(end_ts))
        sql, params = _filters(sql, params, kinds, None)
        sql += " ORDER BY ts"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def recent(
        self,
        *,
        limit: int = 20,
        kinds: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM chunks"
        params: list[Any] = []
        sql, params = _filters(sql, params, kinds, None)
        sql += " ORDER BY importance DESC, ts DESC LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def mark_used(self, ids: Iterable[int]) -> None:
        items = [int(item) for item in ids]
        if not items:
            return
        now = time.time()
        placeholders = ",".join("?" for _ in items)
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE chunks SET use_count = use_count + 1, last_used = ? "
                f"WHERE id IN ({placeholders})",
                [now, *items],
            )

    # ----------------------------------------------------------------- facts
    def active_fact(self, subject: str, predicate: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM facts WHERE subject = ? AND predicate = ? "
                "AND valid_to IS NULL ORDER BY id DESC LIMIT 1",
                (subject, predicate),
            ).fetchone()

    def add_fact(
        self,
        *,
        subject: str,
        predicate: str,
        value: str,
        confidence: float,
        source_chunk: int | None,
        now: float | None = None,
    ) -> tuple[int, bool]:
        moment = time.time() if now is None else float(now)
        with self._lock, self._conn:
            current = self._conn.execute(
                "SELECT * FROM facts WHERE subject = ? AND predicate = ? "
                "AND valid_to IS NULL ORDER BY id DESC LIMIT 1",
                (subject, predicate),
            ).fetchone()
            if current is not None:
                if str(current["object"]).strip().lower() == value.strip().lower():
                    self._conn.execute(
                        "UPDATE facts SET confidence = MAX(confidence, ?) WHERE id = ?",
                        (float(confidence), int(current["id"])),
                    )
                    return int(current["id"]), False
                self._conn.execute(
                    "UPDATE facts SET valid_to = ? WHERE id = ?",
                    (moment, int(current["id"])),
                )
            cur = self._conn.execute(
                "INSERT INTO facts "
                "(subject, predicate, object, confidence, valid_from, source_chunk) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    subject,
                    predicate,
                    value,
                    float(confidence),
                    moment,
                    source_chunk,
                ),
            )
            return int(cur.lastrowid), True

    def facts(self, *, active_only: bool = True, limit: int = 200) -> list[dict]:
        sql = "SELECT * FROM facts"
        if active_only:
            sql += " WHERE valid_to IS NULL"
        sql += " ORDER BY id DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(sql, (int(limit),)).fetchall()
        return [dict(row) for row in rows]

    def forget_facts(self, query: str) -> int:
        needle = str(query or "").strip().lower()
        if not needle:
            return 0
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE facts SET valid_to = ? WHERE valid_to IS NULL "
                "AND (lower(object) LIKE ? OR lower(predicate) LIKE ?)",
                (time.time(), f"%{needle}%", f"%{needle}%"),
            )
            return int(cur.rowcount or 0)

    # ------------------------------------------------------------- summaries
    def add_summary(
        self,
        *,
        period: str,
        start_ts: float,
        end_ts: float,
        text: str,
        embedding: list[float] | None,
        chunk_id: int | None,
    ) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO summaries "
                "(period, start_ts, end_ts, text, chunk_id) VALUES (?, ?, ?, ?, ?)",
                (period, float(start_ts), float(end_ts), text, chunk_id),
            )
            return int(cur.lastrowid)

    def last_summary(self, period: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM summaries WHERE period = ? "
                "ORDER BY end_ts DESC LIMIT 1",
                (period,),
            ).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------ meta
    def meta(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
        return str(row["value"]) if row else default

    def set_meta(self, key: str, value: Any) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def set_json(self, key: str, value: Any) -> None:
        self.set_meta(key, json.dumps(value, ensure_ascii=False))

    def get_json(self, key: str, default: Any = None) -> Any:
        raw = self.meta(key, "")
        if not raw:
            return default
        try:
            return json.loads(raw)
        except ValueError:
            return default

    # ---------------------------------------------------------------- pruning
    def prune(
        self, *, max_chunks: int, min_score: float, tau: float = 365.0
    ) -> int:
        """Удаляет низкозначимые чанки; факты и выжимки не трогает."""
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, kind, ts, importance, use_count, remembered "
                "FROM chunks"
            ).fetchall()
        scored: list[tuple[float, int]] = []
        for row in rows:
            if row["kind"] in ("fact", "summary") or int(row["remembered"]):
                continue
            age_days = max(0.0, (now - float(row["ts"])) / 86400.0)
            score = float(row["importance"]) * _decay(age_days, tau) + 0.15 * (
                max(1.0, float(row["use_count"])) ** 0.5
            )
            scored.append((score, int(row["id"])))
        scored.sort()
        remove: list[int] = [cid for score, cid in scored if score < min_score]
        if max_chunks > 0:
            protected = len(rows) - len(scored)
            allowed = max(0, max_chunks - protected)
            if len(scored) > allowed:
                remove.extend(cid for _score, cid in scored[: len(scored) - allowed])
        return self.delete_chunks(sorted(set(remove)))

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _decay(age_days: float, tau: float = 365.0) -> float:
    import math

    return math.exp(-max(0.0, age_days) / max(1.0, tau))


def _filters(
    sql: str,
    params: list[Any],
    kinds: list[str] | None,
    since: float | None,
) -> tuple[str, list[Any]]:
    if kinds:
        placeholders = ",".join("?" for _ in kinds)
        sql += f" AND kind IN ({placeholders})"
        params.extend(kinds)
    if since is not None:
        sql += " AND ts >= ?"
        params.append(float(since))
    return sql, params


def _pack(embedding: list[float] | None) -> tuple[bytes | None, int]:
    if not embedding:
        return None, 0
    if np is not None:
        array = np.asarray(embedding, dtype=np.float32)
        return array.tobytes(), int(array.shape[0])
    import array as _array

    values = _array.array("f", [float(item) for item in embedding])
    return values.tobytes(), len(values)


def unpack(blob: bytes | None, dim: int) -> Any:
    if not blob or not dim:
        return None
    if np is not None:
        return np.frombuffer(blob, dtype=np.float32)
    import array as _array

    values = _array.array("f")
    values.frombytes(blob)
    return values
