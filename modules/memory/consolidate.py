"""Ночная консолидация: факты, выжимки, дедуп и забывание.

Факты по умолчанию извлекаются правилами — это работает без сети и без
LLM-ключей. Если в конфиге задан ``fact_model`` (и, при необходимости,
``fact_api_key``), тот же проход дополняется моделью.
"""

from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime
from typing import Any, Callable

from nemus.utils.logger import logger

#: сколько чанков за один проход отдаём извлечению фактов
FACT_BATCH = 500
#: сколько дней хранить отметки о выжимках
SUMMARIZED_DAYS_LIMIT = 400

_FACT_PATTERNS: tuple[tuple[str, str, float], ...] = (
    (r"\bя люблю\s+(.{2,120})", "любит", 0.75),
    (r"\bя не люблю\s+(.{2,120})", "не любит", 0.75),
    (r"\bмне нравится\s+(.{2,120})", "нравится", 0.65),
    (r"\bменя зовут\s+([\w\- ]{2,60})", "имя", 0.9),
    (r"\bмоё имя\s+([\w\- ]{2,60})", "имя", 0.9),
    (r"\bмое имя\s+([\w\- ]{2,60})", "имя", 0.9),
    (r"\bу меня аллергия на\s+(.{2,80})", "аллергия на", 0.85),
    (r"\bя живу в\s+(.{2,80})", "живёт в", 0.8),
    (r"\bя работаю\s+(.{2,100})", "работает", 0.7),
    (r"\bмой день рождения\s+(.{2,60})", "день рождения", 0.8),
)
_PUNCT_RE = re.compile(r"[.!?;:,\n]+")
_SUBJECT = "пользователь"

_LLM_PROMPT = """Извлеки из фрагментов устойчивые факты о пользователе.
Верни только JSON-массив объектов: {{"predicate": "...", "object": "...",
"confidence": 0.0-1.0}}. Не включай временные события, эмоции и цитаты.
Предикаты короткие: имя, любит, не любит, аллергия на, живёт в, работает,
день рождения.

Фрагменты:
{texts}
"""


def extract_facts(text: str) -> list[dict[str, Any]]:
    """Правила: устойчивые формулировки о пользователе."""
    body = str(text or "").strip()
    if not body:
        return []
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for pattern, predicate, confidence in _FACT_PATTERNS:
        for match in re.finditer(pattern, body, flags=re.IGNORECASE):
            value = _PUNCT_RE.split(str(match.group(1) or "").strip())[0].strip()
            value = value.strip(" -—")
            if len(value) < 2:
                continue
            key = (predicate, value.lower())
            if key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "predicate": predicate,
                    "object": value[:160],
                    "confidence": confidence,
                }
            )
    return items


def parse_llm_facts(raw: str) -> list[dict[str, Any]]:
    """Разбирает ответ модели, не доверяя его форме."""
    text = str(raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start = text.find("[")
    end = text.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(text[start : end + 1])
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    items: list[dict[str, Any]] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        predicate = str(entry.get("predicate") or "").strip()[:60]
        value = str(entry.get("object") or "").strip()[:160]
        if not predicate or not value:
            continue
        try:
            confidence = float(entry.get("confidence", 0.6))
        except (TypeError, ValueError):
            confidence = 0.6
        items.append(
            {
                "predicate": predicate,
                "object": value,
                "confidence": max(0.0, min(1.0, confidence)),
            }
        )
    return items


def build_llm(config: dict[str, Any]) -> Callable[[str], str] | None:
    """Необязательный LLM для фактов и выжимок (litellm)."""
    model = str(config.get("fact_model") or "").strip()
    if not model:
        return None
    api_key = str(config.get("fact_api_key") or "").strip()
    try:
        import litellm
    except Exception:  # noqa: BLE001
        logger.warning("Память: litellm недоступен, факты — только правилами")
        return None

    def call(prompt: str) -> str:
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1,
        }
        if api_key:
            kwargs["api_key"] = api_key
        response = litellm.completion(**kwargs)
        return str(response.choices[0].message.content or "")

    return call


def consolidate(
    store: Any,
    embedder: Any,
    config: dict[str, Any],
    *,
    llm: Callable[[str], str] | None = None,
    now: float | None = None,
) -> dict[str, int]:
    moment = time.time() if now is None else float(now)
    stats = {"facts": 0, "summaries": 0, "pruned": 0}
    stats["facts"] = _facts(store, embedder, llm)
    stats["summaries"] = _summaries(store, embedder, llm, moment)
    _weekly(store, embedder, llm, moment)
    stats["pruned"] = store.prune(
        max_chunks=int(config.get("max_chunks") or 200_000),
        min_score=float(config.get("min_score") or 0.28),
        tau=float(config.get("forget_after_days") or 365),
    )
    store.set_meta("last_consolidation", moment)
    return stats


def _facts(
    store: Any, embedder: Any, llm: Callable[[str], str] | None
) -> int:
    last_id = int(store.meta("last_fact_chunk", "0") or 0)
    rows = store.chunks_since(
        last_id, kinds=["chat", "telegram", "note"], limit=FACT_BATCH
    )
    if not rows:
        return 0
    added = 0
    max_id = last_id
    for row in rows:
        max_id = max(max_id, int(row["id"]))
        text = str(row["text"] or "")
        candidates = extract_facts(text)
        if llm is not None and re.search(
            r"\bя\b|\bмне\b|\bменя\b", text, flags=re.IGNORECASE
        ):
            candidates.extend(_llm_facts(llm, text))
        seen: set[tuple[str, str]] = set()
        for fact in candidates:
            key = (fact["predicate"].lower(), fact["object"].lower())
            if key in seen:
                continue
            seen.add(key)
            fact_id, created = store.add_fact(
                subject=_SUBJECT,
                predicate=fact["predicate"],
                value=fact["object"],
                confidence=fact["confidence"],
                source_chunk=int(row["id"]),
            )
            if created:
                added += 1
            body = f"{_SUBJECT}: {fact['predicate']} — {fact['object']}"
            vector = embedder.embed([body])[0]
            store.add_chunk(
                kind="fact",
                ts=time.time(),
                text=body,
                speaker="факт",
                embedding=vector,
                importance=0.9,
                key=f"fact:{fact_id}",
            )
    store.set_meta("last_fact_chunk", max_id)
    return added


def _llm_facts(llm: Callable[[str], str], text: str) -> list[dict[str, Any]]:
    try:
        raw = llm(_LLM_PROMPT.format(texts=text[:3000]))
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"Память: LLM-факты не удались: {exc}")
        return []
    return parse_llm_facts(raw)


def _summaries(
    store: Any,
    embedder: Any,
    llm: Callable[[str], str] | None,
    now: float,
) -> int:
    since = now - 45 * 86400
    rows = store.chunks_between(since, kinds=["chat", "telegram", "note"])
    days: dict[str, list[Any]] = {}
    for row in rows:
        day = datetime.fromtimestamp(float(row["ts"])).strftime("%Y-%m-%d")
        days.setdefault(day, []).append(row)
    done = set(store.get_json("summarized_days", []) or [])
    added = 0
    for day in sorted(days):
        if day in done:
            continue
        items = sorted(
            days[day],
            key=lambda row: (float(row["importance"]), float(row["ts"])),
            reverse=True,
        )[:8]
        texts = [
            f"[{datetime.fromtimestamp(float(row['ts'])).strftime('%H:%M')}] "
            f"{row['text']}"
            for row in items
        ]
        body = _summarize(llm, texts)
        if not body:
            done.add(day)
            continue
        start = datetime.strptime(day, "%Y-%m-%d").timestamp()
        vector = embedder.embed([body])[0]
        chunk_id, _created = store.add_chunk(
            kind="summary",
            ts=start + 86399,
            text=body,
            speaker="выжимка",
            embedding=vector,
            importance=0.85,
            key=f"summary:{day}",
        )
        store.add_summary(
            period="day",
            start_ts=start,
            end_ts=start + 86399,
            text=body,
            embedding=vector,
            chunk_id=chunk_id,
        )
        done.add(day)
        added += 1
    store.set_json("summarized_days", sorted(done)[-SUMMARIZED_DAYS_LIMIT:])
    return added


def _summarize(llm: Callable[[str], str] | None, texts: list[str]) -> str:
    if llm is not None:
        try:
            raw = llm(
                "Сожми день в 2–4 предложения от третьего лица. Только факты "
                "и события, без оценок и советов.\n\n" + "\n".join(texts)[:6000]
            )
            body = " ".join(str(raw or "").split()).strip()
            if body:
                return body[:1200]
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Память: LLM-выжимка не удалась: {exc}")
    body = " ".join(" ".join(texts).split())
    return body[:900]


def _weekly(
    store: Any,
    embedder: Any,
    llm: Callable[[str], str] | None,
    now: float,
) -> None:
    last = store.last_summary("week")
    if last and now - float(last["end_ts"]) < 7 * 86400:
        return
    start = now - 7 * 86400
    rows = store.chunks_between(start, kinds=["summary"])
    if len(rows) < 2:
        return
    texts = [str(row["text"]) for row in rows]
    body = _summarize(llm, texts)
    if not body:
        return
    vector = embedder.embed([body])[0]
    chunk_id, _created = store.add_chunk(
        kind="summary",
        ts=now,
        text=body,
        speaker="выжимка",
        embedding=vector,
        importance=0.9,
        key=f"week:{int(now // 604800)}",
    )
    store.add_summary(
        period="week",
        start_ts=start,
        end_ts=now,
        text=body,
        embedding=vector,
        chunk_id=chunk_id,
    )


def decay_score(
    importance: float, age_days: float, use_count: int, tau: float
) -> float:
    return float(importance) * math.exp(-max(0.0, age_days) / max(1.0, tau)) + (
        0.15 * max(1.0, float(use_count)) ** 0.5
    )


__all__ = [
    "FACT_BATCH",
    "build_llm",
    "consolidate",
    "decay_score",
    "extract_facts",
    "parse_llm_facts",
]
