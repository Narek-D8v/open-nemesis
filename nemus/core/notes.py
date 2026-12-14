"""Заметки о пользователе: markdown-файл, который ведёт сама Немуся.

Отличие от фактов (``remember_fact`` в SQLite): заметки — это человеческий
журнал в открытом файле ``data/notes.md``. Пользователь может прочитать и
отредактировать его руками; Немуся дописывает заметки по своему усмотрению
и подсовывает свежие в системный промпт, чтобы помнить между сессиями.
"""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path

_HEADER = (
    "# Заметки о пользователе\n\n"
    "# Формат: - ГГГГ-ММ-ДД ЧЧ:ММ — заметка\n"
    "# Файл ведёт Немуся; правки руками приветствуются.\n\n"
)


class NoteBook:
    """Потокобезопасное хранение заметок о пользователе в markdown-файле."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def add(self, text: str) -> str:
        """Добавляет заметку с текущим временем. Возвращает записанную строку."""
        text = " ".join(str(text).split())
        if not text:
            raise ValueError("Пустая заметка.")
        line = f"- {datetime.now().strftime('%Y-%m-%d %H:%M')} — {text}"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not self.path.exists():
                self.path.write_text(_HEADER + line + "\n", encoding="utf-8")
            else:
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
        return line

    def notes(self) -> list[str]:
        """Все заметки (строки-записи) в порядке добавления."""
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        return [ln.strip() for ln in lines if ln.strip().startswith("- ")]

    def recent(self, limit: int = 20) -> list[str]:
        """Последние ``limit`` заметок (0 и меньше — все)."""
        items = self.notes()
        return items if limit <= 0 else items[-limit:]

    def delete(self, index: int) -> str | None:
        """Удаляет заметку по номеру в списке :meth:`notes` (с единицы).

        Возвращает удалённую строку или ``None``, если такого номера нет.
        Прочие строки файла (комментарии, ручные пометки) остаются на месте:
        удаление не должно стирать ничего, кроме выбранной записи.
        """
        if index <= 0:
            return None
        with self._lock:
            if not self.path.exists():
                return None
            lines = self.path.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines()
            seen = 0
            removed: str | None = None
            for position, line in enumerate(lines):
                if not line.strip().startswith("- "):
                    continue
                seen += 1
                if seen == index:
                    removed = line.strip()
                    del lines[position]
                    break
            if removed is None:
                return None
            body = "\n".join(lines).rstrip("\n")
            self.path.write_text(
                body + ("\n" if body else ""), encoding="utf-8"
            )
        return removed

    def search(self, query: str) -> list[str]:
        """Заметки, содержащие подстроку (без учёта регистра)."""
        q = str(query).strip().lower()
        if not q:
            return self.notes()
        return [n for n in self.notes() if q in n.lower()]

    def format_for_prompt(self, limit: int = 20) -> str:
        """Последние заметки текстом для системного промпта (или пусто)."""
        return "\n".join(self.recent(limit))

    def compact(self, keep: int = 120) -> dict[str, int]:
        """Чистит журнал: дубли долой, посторонние строки — в архив.

        В ``notes.md`` должны остаться только записи вида ``- дата — текст``:
        всё остальное (старые технические заметки, заголовки) уезжает в
        ``notes-technical.md`` рядом, чтобы не потеряться, но и не мешать
        промпту и чтению. Возвращает счётчики: сколько убрано и сколько
        осталось.
        """
        if not self.path.exists():
            return {"removed": 0, "kept": 0, "archived": 0}
        with self._lock:
            raw = self.path.read_text(encoding="utf-8", errors="replace")
            journal: list[str] = []
            archived: list[str] = []
            seen: set[str] = set()
            removed = 0
            for line in raw.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                if not stripped.startswith("- "):
                    archived.append(stripped)
                    continue
                key = stripped.lower()
                if key in seen:
                    removed += 1  # точный дубль
                    continue
                seen.add(key)
                journal.append(stripped)
            if keep > 0 and len(journal) > keep:
                removed += len(journal) - keep
                journal = journal[-keep:]
            if archived:
                archive = self.path.with_name(f"{self.path.stem}-technical.md")
                existing = (
                    archive.read_text(encoding="utf-8", errors="replace")
                    if archive.exists()
                    else ""
                )
                body = "\n".join(archived)
                if body not in existing:
                    with archive.open("a", encoding="utf-8") as fh:
                        if existing and not existing.endswith("\n"):
                            fh.write("\n")
                        fh.write("\n## Перенесено из заметок\n" + body + "\n")
            self.path.write_text(
                _HEADER + "\n".join(journal) + ("\n" if journal else ""),
                encoding="utf-8",
            )
        return {
            "removed": removed,
            "kept": len(journal),
            "archived": len(archived),
        }


__all__ = ["NoteBook"]
