"""Воркер модуля «Гиперпамять».

Протокол — stdio JSON-RPC, как у остальных процессных модулей:
``initialize``, ``invoke``, ``ping``, ``shutdown``; обратно — ``event``.

Ядро не отдаёт модулю свои объекты. Модуль сам открывает источники read-only
по путям из конфига и ведёт свой индекс в отдельной SQLite.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

MODULE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = MODULE_DIR.parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(MODULE_DIR) not in sys.path:
    sys.path.insert(0, str(MODULE_DIR))

from consolidate import build_llm, consolidate  # noqa: E402
from embedder import Embedder  # noqa: E402
from ingest import Indexer  # noqa: E402
from recall import parse_since, recall  # noqa: E402
from store import Store, dedup_key  # noqa: E402

from nemus.utils.logger import logger  # noqa: E402

DEFAULTS: dict[str, Any] = {
    "embedder": "local",
    "model": "intfloat/multilingual-e5-small",
    "db": "data/memory.db",
    "sources": {
        "chat": True,
        "telegram": True,
        "notes": True,
        "diary": True,
    },
    "index_interval_seconds": 300,
    "consolidation_hour": 4,
    "max_chunks": 200_000,
    "min_score": 0.28,
    "forget_after_days": 365,
    "recall_budget_chars": 1200,
    "privacy": {
        "skip_patterns": ["password", "пароль", "api_key", "token", "card"]
    },
    "fact_model": "",
    "fact_api_key": "",
}

#: сколько ждать между повторами после сбоя индексации
RETRY_PAUSE = 60.0


class Channel:
    """Потокобезопасный stdout для JSON-RPC."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def respond(self, request_id: Any, result: Any) -> None:
        self._write({"jsonrpc": "2.0", "id": request_id, "result": result})

    def error(self, request_id: Any, message: str) -> None:
        self._write(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32603, "message": str(message)[:500]},
            }
        )

    def notify(self, name: str, data: dict[str, Any]) -> None:
        self._write(
            {
                "jsonrpc": "2.0",
                "method": "event",
                "params": {"name": name, "data": data},
            }
        )

    def _write(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()


class MemoryWorker:
    def __init__(self, channel: Channel) -> None:
        self.channel = channel
        self.config = dict(DEFAULTS)
        self.store: Store | None = None
        self.embedder: Embedder | None = None
        self.indexer: Indexer | None = None
        self.llm = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._index_lock = threading.Lock()
        self._consolidate_lock = threading.Lock()
        self._last_stats: dict[str, int] = {}

    # ------------------------------------------------------------ lifecycle
    def initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        raw = params.get("config")
        if isinstance(raw, dict):
            self.config = _merge(DEFAULTS, raw)
        module = params.get("module_id") or "memory"
        db_path = Path(str(self.config.get("db") or "data/memory.db"))
        if not db_path.is_absolute():
            db_path = MODULE_DIR / db_path
        cache = MODULE_DIR / "data" / "models"
        self.store = Store(db_path)
        self.embedder = Embedder(self.config, cache)
        self.indexer = Indexer(
            self.store,
            self.embedder,
            self.config,
            project_root=PROJECT_ROOT,
        )
        self.llm = build_llm(self.config)
        self.store.set_meta("module", str(module))
        self._thread = threading.Thread(
            target=self._loop, name="memory-indexer", daemon=True
        )
        self._thread.start()
        logger.info(
            f"Память: запущена, БД {db_path}, эмбеддер {self.embedder.name}"
        )
        return {
            "ok": True,
            "module": str(module),
            "db": str(db_path),
            "embedder": self.embedder.name,
        }

    def close(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        if self.store is not None:
            try:
                self.store.close()
            except Exception:  # noqa: BLE001
                pass

    # -------------------------------------------------------------- indexing
    def _loop(self) -> None:
        interval = max(
            30.0, float(self.config.get("index_interval_seconds") or 300)
        )
        first = True
        while not self._stop.is_set():
            try:
                self.index_once()
                self._maybe_consolidate()
            except Exception:  # noqa: BLE001
                logger.exception("Память: проход индексации упал")
            if first:
                first = False
            # первый проход может быть долгим: ждём обычный интервал
            self._stop.wait(interval)

    def index_once(self) -> dict[str, int]:
        if self.store is None or self.indexer is None:
            return {}
        if not self._index_lock.acquire(blocking=False):
            return {}
        try:
            stats = self.indexer.index_all()
            self._last_stats = stats
            self.store.set_meta("last_index", time.time())
            self.store.set_json("last_index_stats", stats)
            if stats.get("added") or stats.get("updated"):
                self.channel.notify("memory_indexed", stats)
            return stats
        finally:
            self._index_lock.release()

    def _maybe_consolidate(self) -> None:
        if self.store is None:
            return
        hour = int(self.config.get("consolidation_hour") or 4)
        now = datetime.now()
        if now.hour < hour:
            return
        today = now.strftime("%Y-%m-%d")
        if self.store.meta("consolidated_day", "") == today:
            return
        self.consolidate_now()

    def consolidate_now(self) -> dict[str, int]:
        if self.store is None or self.embedder is None:
            return {}
        if not self._consolidate_lock.acquire(blocking=False):
            return {}
        try:
            stats = consolidate(
                self.store,
                self.embedder,
                self.config,
                llm=self.llm,
            )
            self.store.set_meta(
                "consolidated_day", datetime.now().strftime("%Y-%m-%d")
            )
            self.channel.notify("memory_indexed", {"consolidated": 1, **stats})
            return stats
        finally:
            self._consolidate_lock.release()

    # ---------------------------------------------------------------- tools
    def invoke(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if self.store is None or self.embedder is None:
            return _fail("память ещё не инициализирована")
        if tool == "memory_recall":
            return self._recall(args)
        if tool == "memory_remember":
            return self._remember(args)
        if tool == "memory_forget":
            return self._forget(args)
        if tool == "memory_status":
            return self._status()
        if tool == "memory_consolidate":
            stats = self.consolidate_now()
            return {
                "ok": True,
                "content": (
                    f"Консолидация: фактов +{stats.get('facts', 0)}, "
                    f"выжимок +{stats.get('summaries', 0)}, "
                    f"удалено {stats.get('pruned', 0)}."
                ),
            }
        return _fail(f"неизвестный инструмент {tool!r}")

    def _recall(self, args: dict[str, Any]) -> dict[str, Any]:
        assert self.store is not None and self.embedder is not None
        query = str(args.get("query") or "").strip()
        kinds = args.get("kinds")
        if isinstance(kinds, str):
            kinds = [kinds]
        if not isinstance(kinds, list):
            kinds = None
        since = parse_since(args.get("since"))
        result = recall(
            self.store,
            self.embedder,
            query,
            limit=int(args.get("limit") or 6),
            kinds=[str(item) for item in kinds] if kinds else None,
            since=since,
            deep=bool(args.get("deep")),
            llm=self.llm,
            budget_chars=int(self.config.get("recall_budget_chars") or 1200),
        )
        if not result["text"]:
            return {"ok": True, "content": "Ничего не нашла по этому запросу."}
        return {"ok": True, "content": result["text"]}

    def _remember(self, args: dict[str, Any]) -> dict[str, Any]:
        assert self.store is not None and self.embedder is not None
        text = " ".join(str(args.get("text") or "").split())
        if not text:
            return _fail("пустой текст")
        importance = _float(args.get("importance"), 0.9)
        vector = self.embedder.embed([text])[0]
        chunk_id, created = self.store.add_chunk(
            kind="remember",
            ts=time.time(),
            text=text[:4000],
            speaker="запомнено",
            embedding=vector,
            importance=max(0.8, min(1.0, importance)),
            remembered=True,
            key=f"remember:{dedup_key(text)}",
        )
        if not created and chunk_id:
            return {"ok": True, "content": "Это уже есть в памяти."}
        return {"ok": True, "content": f"Запомнила (фрагмент {chunk_id})."}

    def _forget(self, args: dict[str, Any]) -> dict[str, Any]:
        assert self.store is not None
        chunk_id = args.get("id")
        if chunk_id not in (None, ""):
            try:
                removed = self.store.delete_chunks([int(chunk_id)])
            except (TypeError, ValueError):
                return _fail("некорректный id")
            return {
                "ok": bool(removed),
                "content": (
                    f"Удалено фрагментов: {removed}."
                    if removed
                    else "Такого фрагмента нет."
                ),
            }
        query = str(args.get("query") or "").strip()
        if not query:
            return _fail("нужен query или id")
        rows = self.store.search_fts(query, limit=50)
        ids = [int(row["id"]) for row in rows]
        removed = self.store.delete_chunks(ids)
        facts = self.store.forget_facts(query)
        return {
            "ok": True,
            "content": f"Удалено фрагментов: {removed}, фактов закрыто: {facts}.",
        }

    def _status(self) -> dict[str, Any]:
        assert self.store is not None and self.embedder is not None
        counts = self.store.counts()
        last_index = _float(self.store.meta("last_index", "0"), 0.0)
        last_cons = _float(self.store.meta("last_consolidation", "0"), 0.0)
        stats = self.store.get_json("last_index_stats", {}) or {}
        lines = [
            f"Фрагментов: {counts['chunks']} "
            f"(фактов: {counts['facts']}, выжимок: {counts['summaries']})",
            f"Эмбеддер: {self.embedder.name}"
            + (f" ({self.embedder.dim}D)" if self.embedder.dim else ""),
            f"БД: {_human_size(self.store.size_bytes())}",
            "Источники: " + ", ".join(self._source_states()),
            "Последний индекс: "
            + (_stamp(last_index) if last_index else "ещё не было")
            + (
                f" (+{stats.get('added', 0)} новых)"
                if stats.get("added")
                else ""
            ),
            "Консолидация: "
            + (_stamp(last_cons) if last_cons else "ещё не было"),
        ]
        return {"ok": True, "content": "\n".join(lines)}

    def _source_states(self) -> list[str]:
        if self.indexer is None:
            return []
        paths = self.indexer.paths()
        result: list[str] = []
        for kind in ("chat", "telegram", "notes", "diary"):
            if not (self.config.get("sources") or {}).get(kind, True):
                result.append(f"{kind}=off")
                continue
            path = paths.get(kind)
            result.append(f"{kind}={'ok' if path and path.is_file() else 'нет'}")
        return result


def _merge(defaults: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = dict(defaults)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            merged = dict(result[key])
            merged.update(value)
            result[key] = merged
        else:
            result[key] = value
    return result


def _fail(message: str) -> dict[str, Any]:
    return {"ok": False, "content": message}


def _float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _stamp(moment: float) -> str:
    return datetime.fromtimestamp(float(moment)).strftime("%d.%m %H:%M")


def _human_size(value: int) -> str:
    size = float(value)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if size < 1024 or unit == "ГБ":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} ГБ"


def main() -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    channel = Channel()
    worker = MemoryWorker(channel)

    def serve(request_id: Any, method: str, params: dict[str, Any]) -> None:
        if method == "initialize":
            try:
                channel.respond(request_id, worker.initialize(params))
            except Exception as exc:  # noqa: BLE001
                logger.exception("Память: initialize упал")
                channel.error(request_id, f"{type(exc).__name__}: {exc}")
        elif method == "ping":
            channel.respond(request_id, {"pong": True})
        elif method == "invoke":
            tool = str(params.get("tool") or "")
            args = params.get("args")
            try:
                result = worker.invoke(
                    tool, args if isinstance(args, dict) else {}
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception(f"Память: {tool} упал")
                result = _fail(f"{type(exc).__name__}: {exc}")
            channel.respond(request_id, result)
        elif method == "shutdown":
            channel.respond(request_id, {"ok": True})
            worker.close()
            time.sleep(0.05)
            os._exit(0)
        else:
            channel.error(request_id, f"метод {method!r} не поддерживается")

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            logger.warning("Память: не JSON на входе")
            continue
        if not isinstance(message, dict):
            continue
        if "method" in message and "id" in message:
            params = message.get("params")
            threading.Thread(
                target=serve,
                args=(
                    message.get("id"),
                    str(message.get("method")),
                    params if isinstance(params, dict) else {},
                ),
                name="memory-request",
                daemon=True,
            ).start()
    worker.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
