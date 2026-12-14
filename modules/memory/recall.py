"""Гибридный поиск по памяти: вектор + FTS5 + свежесть и важность."""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any, Callable

try:
    import numpy as np
except Exception:  # noqa: BLE001
    np = None  # type: ignore[assignment]

from store import unpack

VECTOR_TOP = 40
FTS_TOP = 40
SNIPPET_CHARS = 320
#: ниже этого косинуса векторный результат считается случайным шумом
MIN_COSINE = 0.22


def parse_since(value: Any, now: float | None = None) -> float | None:
    """``7d``, ``today``, ``2026-11-01`` или ISO — в epoch."""
    moment = time.time() if now is None else float(now)
    raw = str(value or "").strip().lower()
    if not raw:
        return None
    match = re.fullmatch(r"(\d+)\s*(d|д|day|days|дн[а-я]*)", raw)
    if match:
        return moment - int(match.group(1)) * 86400
    if raw in ("today", "сегодня"):
        return datetime.fromtimestamp(moment).replace(
            hour=0, minute=0, second=0, microsecond=0
        ).timestamp()
    if raw in ("week", "неделя", "за неделю"):
        return moment - 7 * 86400
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw, fmt).timestamp()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def recall(
    store: Any,
    embedder: Any,
    query: str,
    *,
    limit: int = 6,
    kinds: list[str] | None = None,
    since: float | None = None,
    deep: bool = False,
    llm: Callable[[str], str] | None = None,
    budget_chars: int = 1200,
) -> dict[str, Any]:
    text = str(query or "").strip()
    limit = max(1, min(20, int(limit or 6)))
    if not text:
        rows = store.recent(limit=limit, kinds=kinds)
        return _format(store, rows, budget_chars)

    tokens = _query_tokens(text)
    scores: dict[int, dict[str, Any]] = {}
    for row in store.search_fts(text, limit=FTS_TOP, kinds=kinds, since=since):
        entry = scores.setdefault(
            int(row["id"]), {"row": row, "cos": 0.0, "fts": 0.0}
        )
        entry["fts"] = 1.0 / (1.0 + abs(float(row.get("bm25") or 0.0)))

    vector = embedder.embed([text])[0]
    if vector:
        candidates = store.vector_candidates(kinds=kinds, since=since)
        cosines = _cosines(vector, candidates)
        weak = str(getattr(embedder, "name", "")) == "hash"
        for row, cosine in cosines[:VECTOR_TOP]:
            if cosine < MIN_COSINE:
                continue
            # hash-вектор — только подсказка: без общего слова это шум.
            if weak and not _lexical(row, tokens):
                continue
            entry = scores.setdefault(
                int(row["id"]), {"row": row, "cos": 0.0, "fts": 0.0}
            )
            entry["cos"] = cosine

    if not scores:
        return {"text": "", "count": 0, "ids": []}

    now = time.time()
    ranked: list[tuple[float, dict[str, Any]]] = []
    for entry in scores.values():
        row = entry["row"]
        age_days = max(0.0, (now - float(row["ts"])) / 86400.0)
        recency = 1.0 / (1.0 + age_days / 30.0)
        lexical = _lexical(row, tokens)
        # Точное совпадение по слову важнее слабого hash-вектора.
        score = (
            0.50 * (1.0 if entry["fts"] else 0.0)
            + 0.20 * lexical
            + 0.15 * float(entry["cos"])
            + 0.10 * recency
            + 0.05 * float(row.get("importance") or 0.5)
        )
        ranked.append((score, entry))
    ranked.sort(key=lambda item: item[0], reverse=True)
    top = [entry for _score, entry in ranked[: max(limit, 12)]]

    if deep and llm is not None:
        top = _rerank(llm, text, top, limit) or top

    selected = [entry["row"] for entry in top[:limit]]
    result = _format(store, selected, budget_chars)
    store.mark_used([int(row["id"]) for row in selected])
    return result


def _query_tokens(text: str) -> list[str]:
    words = [word.lower() for word in re.findall(r"[\w\-]+", text)]
    return [word for word in words if len(word) >= 3]


def _lexical(row: dict, tokens: list[str]) -> float:
    """Доля слов запроса, которые буквально есть во фрагменте."""
    if not tokens:
        return 0.0
    body = str(row["text"] or "").lower()
    return sum(1 for token in tokens if token in body) / len(tokens)


def _cosines(vector: list[float], candidates: list[dict]) -> list[tuple[dict, float]]:
    if not candidates:
        return []
    if np is None:
        query = vector
        result: list[tuple[dict, float]] = []
        for row in candidates:
            other = unpack(row["embedding"], int(row["dim"] or 0))
            if not other:
                continue
            dot = sum(a * b for a, b in zip(query, other, strict=False))
            result.append((row, dot))
        result.sort(key=lambda item: item[1], reverse=True)
        return result
    matrix = []
    rows = []
    for row in candidates:
        other = unpack(row["embedding"], int(row["dim"] or 0))
        if other is None or len(other) != len(vector):
            continue
        matrix.append(other)
        rows.append(row)
    if not matrix:
        return []
    scores = np.asarray(matrix, dtype=np.float32) @ np.asarray(
        vector, dtype=np.float32
    )
    order = np.argsort(scores)[::-1]
    return [(rows[int(index)], float(scores[int(index)])) for index in order]


def _rerank(
    llm: Callable[[str], str],
    query: str,
    entries: list[dict[str, Any]],
    limit: int,
) -> list[dict[str, Any]] | None:
    numbered = "\n".join(
        f"{index + 1}. {str(entry['row']['text'])[:400]}"
        for index, entry in enumerate(entries)
    )
    prompt = (
        "Отбери фрагменты, которые действительно отвечают на запрос. "
        "Верни только JSON-массив номеров, самые полезные первыми, не больше "
        f"{limit}.\n\nЗапрос: {query}\n\nФрагменты:\n{numbered}"
    )
    try:
        raw = llm(prompt)
    except Exception:  # noqa: BLE001
        return None
    start = str(raw).find("[")
    end = str(raw).rfind("]")
    if start < 0 or end <= start:
        return None
    import json

    try:
        numbers = json.loads(str(raw)[start : end + 1])
    except ValueError:
        return None
    picked: list[dict[str, Any]] = []
    for number in numbers:
        try:
            index = int(number) - 1
        except (TypeError, ValueError):
            continue
        if 0 <= index < len(entries):
            picked.append(entries[index])
    return picked or None


def _format(store: Any, rows: list[dict], budget_chars: int) -> dict[str, Any]:
    lines: list[str] = []
    used = 0
    ids: list[int] = []
    for row in rows:
        stamp = datetime.fromtimestamp(float(row["ts"])).strftime("%d.%m.%Y")
        kind = str(row["kind"])
        body = str(row["text"] or "").strip()
        if len(body) > SNIPPET_CHARS:
            body = body[:SNIPPET_CHARS].rstrip() + "…"
        line = f"{len(lines) + 1}. [{stamp}, {kind}] {body}"
        if used + len(line) > budget_chars and lines:
            break
        lines.append(line)
        used += len(line)
        ids.append(int(row["id"]))
    if not lines:
        return {"text": "", "count": 0, "ids": []}
    return {"text": "\n".join(lines), "count": len(lines), "ids": ids}


__all__ = ["parse_since", "recall"]
