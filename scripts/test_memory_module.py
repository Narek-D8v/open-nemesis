"""Тесты модуля «Гиперпамять».

Запуск: python scripts/test_memory_module.py

Проверяются: манифест, чанкинг, hash-эмбеддер, инкрементальный ingest,
read-only источники, recall, факты, забывание и живой процесс воркера.
"""

from __future__ import annotations

import hashlib
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "modules" / "memory"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(MODULE))

from consolidate import consolidate, extract_facts  # noqa: E402
from embedder import HashEmbedder  # noqa: E402
from ingest import Indexer, chunk_text  # noqa: E402
from recall import parse_since, recall  # noqa: E402
from store import Store  # noqa: E402

from nemus.core.memory import Memory  # noqa: E402
from nemus.core.modules.manifest import load_manifest  # noqa: E402
from nemus.core.modules.transport import StdioJsonRpcTransport  # noqa: E402


def _config(tmp: Path, *, skip: list[str] | None = None) -> dict:
    return {
        "embedder": "hash",
        "db": str(tmp / "memory.db"),
        "sources": {
            "chat_db": str(tmp / "nemus.db"),
            "telegram_db": str(tmp / "absent.db"),
            "notes_file": str(tmp / "notes.md"),
            "diary_file": str(tmp / "diary.md"),
        },
        "privacy": {"skip_patterns": skip or ["password", "token"]},
        "index_interval_seconds": 300,
        "max_chunks": 100_000,
        "forget_after_days": 365,
        "recall_budget_chars": 1600,
    }


def _seed_chat(path: Path) -> None:
    memory = Memory(path)
    memory.add_message("user", "Я люблю кофе и тишину по утрам.")
    memory.add_message("assistant", "Запомнила: кофе и тишина.")
    memory.add_message("user", "У меня аллергия на пыль.")
    memory.add_message("user", "password: hunter2 — не индексировать")
    memory.add_message("user", "Меня зовут Нарек.")
    memory.close()


def test_manifest() -> None:
    manifest = load_manifest(MODULE)
    assert manifest.id == "memory"
    assert not manifest.agent.enabled, "у памяти нет чат-контура"
    assert {
        "memory_recall",
        "memory_remember",
        "memory_forget",
        "memory_status",
        "memory_consolidate",
    } <= manifest.tool_names()
    assert [event.name for event in manifest.events] == ["memory_indexed"]
    keys = {setting.key for setting in manifest.settings}
    assert {
        "embedder",
        "sources.chat",
        "sources.telegram",
        "privacy.skip_patterns",
    } <= keys
    effective = manifest.effective_config({"sources": {"chat": False}})
    assert effective["sources"]["chat"] is False
    assert effective["sources"]["telegram"] is True
    assert effective["embedder"] == "local"
    print(
        "ok  манифест: пять инструментов, событие, 16 настроек, без агентского контура"
    )


def test_chunking() -> None:
    body = " ".join(["слово"] * 600)
    chunks = chunk_text(body, limit=800)
    assert chunks and all(len(item) <= 800 for item in chunks)
    assert " ".join(chunks).count("слово") >= 600
    assert chunk_text("  ") == []
    print("ok  чанкинг: длинный текст режется, пустой пропускается")


def test_hash_embedder() -> None:
    embedder = HashEmbedder()
    first = embedder.embed(["Я люблю кофе"])[0]
    second = embedder.embed(["Я люблю кофе"])[0]
    other = embedder.embed(["Камера и датчики"])[0]
    assert first == second, "эмбеддинг должен быть детерминированным"
    assert len(first) == embedder.dim
    assert abs(sum(item * item for item in first) - 1.0) < 1e-6
    dot = sum(a * b for a, b in zip(first, other, strict=False))
    assert dot < 0.9, "разные тексты не должны схлопываться"
    print("ok  hash-эмбеддер: детерминированный и нормализованный")


def test_ingest_recall_and_readonly() -> None:
    with tempfile.TemporaryDirectory(prefix="nemus_memory_") as raw:
        tmp = Path(raw)
        _seed_chat(tmp / "nemus.db")
        (tmp / "notes.md").write_text(
            "# Заметки\n\n- 2026-11-01 10:00 — Любит тишину.\n",
            encoding="utf-8",
        )
        (tmp / "diary.md").write_text(
            "## 2026-11-02 21:00\n\nСегодня было тихо. Кофе остыл.\n",
            encoding="utf-8",
        )
        source = tmp / "nemus.db"
        before = hashlib.sha256(source.read_bytes()).hexdigest()

        store = Store(tmp / "index.db")
        embedder = HashEmbedder()
        indexer = Indexer(
            store, embedder, _config(tmp), project_root=tmp
        )
        stats = indexer.index_all()
        assert stats["added"] >= 5, stats
        assert hashlib.sha256(source.read_bytes()).hexdigest() == before, (
            "источник должен остаться read-only"
        )

        again = indexer.index_all()
        assert again["added"] == 0, f"watermark не работает: {again}"

        found = recall(store, embedder, "кофе")
        assert "кофе" in found["text"].lower(), found["text"]
        notes = recall(store, embedder, "тишину")
        assert "тишину" in notes["text"].lower()
        diary = recall(store, embedder, "остыл")
        assert "остыл" in diary["text"].lower()

        secret = recall(store, embedder, "hunter2")
        assert not secret["text"], "секрет не должен индексироваться"

        store.close()
    print("ok  ingest: инкрементально, read-only, recall по чату/заметкам/дневнику")


def test_facts_and_forgetting() -> None:
    with tempfile.TemporaryDirectory(prefix="nemus_memory_facts_") as raw:
        tmp = Path(raw)
        _seed_chat(tmp / "nemus.db")
        (tmp / "notes.md").write_text("", encoding="utf-8")
        (tmp / "diary.md").write_text("", encoding="utf-8")

        store = Store(tmp / "index.db")
        embedder = HashEmbedder()
        config = _config(tmp)
        Indexer(store, embedder, config, project_root=tmp).index_all()

        facts = extract_facts("Я люблю кофе. У меня аллергия на пыль.")
        assert {item["object"] for item in facts} == {"кофе", "пыль"}

        now = time.time()
        stats = consolidate(store, embedder, config, llm=None, now=now)
        assert stats["facts"] >= 2, stats
        lines = recall(store, embedder, "аллергия")
        assert "аллергия" in lines["text"].lower(), lines["text"]

        # противоречие закрывает старый факт, а не плодит второй активный
        store.add_fact(
            subject="пользователь",
            predicate="любит",
            value="чай",
            confidence=0.8,
            source_chunk=None,
        )
        active = [
            row
            for row in store.facts(active_only=True)
            if row["predicate"] == "любит"
        ]
        assert len(active) == 1 and active[0]["object"] == "чай"

        # низкозначимый старый чанк забывается, факты и выжимки — нет
        old_id, _ = store.add_chunk(
            kind="chat",
            ts=now - 5 * 365 * 86400,
            text="случайный старый мусор",
            importance=0.05,
            key="old:1",
        )
        fact_chunks = store.counts()["facts"]
        store.prune(max_chunks=100_000, min_score=0.28, tau=365)
        assert store.chunk(old_id) is None, "старый мусор должен забыться"
        assert store.counts()["facts"] == fact_chunks

        # явное забывание по запросу удаляет и чанки, и активные факты
        removed = store.search_fts("аллергия", limit=10)
        assert removed
        store.delete_chunks([int(row["id"]) for row in removed])
        closed = store.forget_facts("аллергия")
        assert closed >= 1
        assert "аллергия" not in recall(store, embedder, "аллергия")["text"].lower()
        store.close()
    print("ok  факты: извлекаются, противоречия закрываются, забывание работает")


def test_worker_process() -> None:
    with tempfile.TemporaryDirectory(prefix="nemus_memory_worker_") as raw:
        tmp = Path(raw)
        _seed_chat(tmp / "nemus.db")
        (tmp / "notes.md").write_text(
            "- 2026-11-01 10:00 — Любит тишину.\n", encoding="utf-8"
        )
        (tmp / "diary.md").write_text(
            "## 2026-11-02 21:00\n\nКофе остыл.\n", encoding="utf-8"
        )
        transport = StdioJsonRpcTransport(
            module_id="memory",
            command=[sys.executable, "worker.py"],
            cwd=MODULE,
            request_timeout=60,
            startup_timeout=60,
            shutdown_timeout=20,
            initialize={
                "module_id": "memory",
                "config": _config(tmp),
                "manifest": load_manifest(MODULE).model_dump(mode="json"),
            },
        )
        transport.start()
        try:
            deadline = time.time() + 15
            status = transport.invoke("memory_status", {}, 10)
            while time.time() < deadline:
                status = transport.invoke("memory_status", {}, 10)
                if status.ok and "Фрагментов: 0 " not in status.content:
                    break
                time.sleep(0.2)
            assert status.ok and "Фрагментов:" in status.content, status.content
            assert "Фрагментов: 0 " not in status.content, status.content

            found = transport.invoke(
                "memory_recall", {"query": "кофе"}, 30
            )
            assert found.ok and "кофе" in found.content.lower(), found.content

            remembered = transport.invoke(
                "memory_remember",
                {"text": "Проверочная память про маяк"},
                20,
            )
            assert remembered.ok, remembered.content
            assert "маяк" in transport.invoke(
                "memory_recall", {"query": "маяк"}, 30
            ).content.lower()

            consolidated = transport.invoke("memory_consolidate", {}, 120)
            assert consolidated.ok, consolidated.content

            forgotten = transport.invoke(
                "memory_forget", {"query": "маяк"}, 30
            )
            assert forgotten.ok, forgotten.content
            assert "ничего" in transport.invoke(
                "memory_recall", {"query": "маяк"}, 30
            ).content.lower()
        finally:
            transport.stop()
    print("ok  воркер: initialize, recall, remember, consolidate и forget")


def test_since_parser() -> None:
    now = time.time()
    assert abs((now - parse_since("7d", now)) - 7 * 86400) < 1
    assert parse_since("2026-11-01") is not None
    assert parse_since("чепуха") is None
    print("ok  since: 7d, дата и мусор разбираются")


if __name__ == "__main__":
    test_manifest()
    test_chunking()
    test_hash_embedder()
    test_ingest_recall_and_readonly()
    test_facts_and_forgetting()
    test_worker_process()
    test_since_parser()
    print("\nMEMORY MODULE TESTS PASSED")
