"""Личные папки пользователей Telegram.

У каждого пользователя — ``data/users/<id>/`` с профилем, историей
переписки, заметками о нём и вложениями. Это не заменяет SQLite-память
агента, а даёт предсказуемое место для данных и позволяет админу открыть
чужой чат в веб-интерфейсе.

Формат ``chat.jsonl`` (одна реплика на строку)::

    {"id": 1, "ts": "...", "role": "user", "text": "...",
     "chat_id": 123, "files": [], "reactions": [],
     "reply_to": null, "tg_id": 456}

Старые записи без ``id``/``files`` читаются совместимо: при первом чтении
id проставляются и файл аккуратно переписывается.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from nemus.config import DATA_DIR
from nemus.utils.logger import logger

NOTES_HEADER = "# Заметки о пользователе\n\n"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_reactions(value: Any) -> list[str]:
    """Одна реакция на сообщение: Telegram хранит только одну от бота."""
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str) and item][:1]


class TelegramUserData:
    """Хранилище ``data/users/<id>/``: profile.json, chat.jsonl, notes.md."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root) if root is not None else Path(DATA_DIR) / "users"
        self._lock = threading.RLock()

    def user_dir(self, user_id: int) -> Path:
        """Папка пользователя; ID всегда положительный."""
        uid = int(user_id)
        if uid <= 0:
            raise ValueError("ID пользователя должен быть положительным.")
        return self.root / str(uid)

    def ensure(
        self,
        user_id: int,
        *,
        username: str = "",
        first_name: str = "",
        last_name: str = "",
        chat_id: int | None = None,
    ) -> Path:
        """Создаёт папку/файлы и обновляет профиль, не затирая старые поля."""
        folder = self.user_dir(user_id)
        profile_path = folder / "profile.json"
        notes_path = folder / "notes.md"
        with self._lock:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "files").mkdir(exist_ok=True)
            # Обмен большими файлами: incoming — от владельца, outbox — ему.
            (folder / "incoming").mkdir(exist_ok=True)
            (folder / "outbox").mkdir(exist_ok=True)
            if not notes_path.exists():
                seed = [NOTES_HEADER.strip(), "", f"- Telegram ID: {int(user_id)}"]
                full = " ".join(
                    part for part in (first_name, last_name) if part
                ).strip()
                if full:
                    seed.append(f"- Имя: {full}")
                if username:
                    seed.append(f"- Username: @{str(username).lstrip('@')}")
                notes_path.write_text("\n".join(seed) + "\n", encoding="utf-8")
            profile: dict[str, Any] = {}
            try:
                if profile_path.exists():
                    loaded = json.loads(profile_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        profile = loaded
            except (OSError, ValueError):
                profile = {}
            profile["id"] = int(user_id)
            profile.setdefault("created_at", _now())
            if username:
                profile["username"] = str(username).lstrip("@")
            if first_name:
                profile["first_name"] = str(first_name)
            if last_name:
                profile["last_name"] = str(last_name)
            if chat_id is not None:
                profile["last_chat_id"] = int(chat_id)
            profile["last_seen"] = _now()
            self._write_json(profile_path, profile)
        return folder

    # ------------------------------------------------------------ история
    def _chat_path(self, user_id: int) -> Path:
        return self.user_dir(user_id) / "chat.jsonl"

    def _load(self, user_id: int) -> list[dict[str, Any]]:
        """Читает историю, проставляя id старым записям (с перезаписью)."""
        path = self._chat_path(user_id)
        rows: list[dict[str, Any]] = []
        changed = False
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        item = json.loads(line)
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(item, dict) or not item.get("text"):
                        continue
                    rows.append(item)
        except OSError:
            return []
        next_id = 1
        for item in rows:
            try:
                value = int(item.get("id") or 0)
            except (TypeError, ValueError):
                value = 0
            if value <= 0:
                value = next_id
                item["id"] = value
                changed = True
            next_id = max(next_id, value + 1)
            files = item.get("files")
            item["files"] = (
                [str(name) for name in files if isinstance(name, str)]
                if isinstance(files, list)
                else []
            )
            item["reactions"] = _clean_reactions(item.get("reactions"))
            if not item.get("role"):
                item["role"] = "user"
        if changed:
            try:
                self._write_records(user_id, rows)
            except OSError as exc:
                logger.warning(f"Telegram: история {path} не переписана: {exc}")
        return rows

    def _write_records(self, user_id: int, rows: list[dict[str, Any]]) -> None:
        path = self._chat_path(user_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        body = "".join(
            json.dumps(row, ensure_ascii=False) + "\n" for row in rows
        )
        tmp.write_text(body, encoding="utf-8")
        tmp.replace(path)

    def append_message(
        self,
        user_id: int,
        chat_id: int | None,
        role: str,
        text: str,
        *,
        files: list[str] | None = None,
        reply_to: int | None = None,
        tg_id: int | None = None,
    ) -> int:
        """Дописывает реплику в ``chat.jsonl`` и возвращает её id."""
        content = str(text or "").strip()
        if not content:
            return 0
        try:
            folder = self.ensure(user_id, chat_id=chat_id)
        except (OSError, ValueError) as exc:
            logger.warning(f"Telegram: не удалось создать папку пользователя: {exc}")
            return 0
        with self._lock:
            rows = self._load(user_id)
            next_id = max((int(row.get("id") or 0) for row in rows), default=0) + 1
            record = {
                "id": next_id,
                "ts": _now(),
                "role": role if role in {"user", "assistant"} else "user",
                "text": content,
                "chat_id": int(chat_id) if chat_id is not None else None,
                "files": [
                    str(name)
                    for name in (files or [])
                    if isinstance(name, str) and name
                ],
                "reactions": [],
                "reply_to": int(reply_to) if reply_to else None,
                "tg_id": int(tg_id) if tg_id else None,
            }
            path = folder / "chat.jsonl"
            try:
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError as exc:
                logger.warning(f"Telegram: не удалось записать историю {path}: {exc}")
                return 0
            return next_id

    def messages(self, user_id: int, limit: int = 0) -> list[dict[str, Any]]:
        """История в хронологии; ``limit`` > 0 — только последние N реплик."""
        with self._lock:
            rows = self._load(user_id)
        if limit and limit > 0:
            return rows[-int(limit) :]
        return rows

    def chat_ids(self, user_id: int) -> list[int]:
        """Все chat_id, которые встречались в профиле и истории пользователя."""
        ids: set[int] = set()
        profile = self.profile(user_id)
        for key in ("last_chat_id", "chat_id"):
            try:
                value = int(profile.get(key) or 0)
            except (TypeError, ValueError):
                value = 0
            if value:
                ids.add(value)
        for row in self.messages(user_id):
            try:
                value = int(row.get("chat_id") or 0)
            except (TypeError, ValueError):
                value = 0
            if value:
                ids.add(value)
        return sorted(ids)

    def recent_messages(self, user_id: int, limit: int = 30) -> list[dict[str, Any]]:
        """Последние реплики в хронологии (без падения на битых строках)."""
        limit = max(1, min(int(limit), 500))
        return self.messages(user_id, limit=limit)

    def find_message(
        self, user_id: int, message_id: int
    ) -> dict[str, Any] | None:
        for row in self.messages(user_id):
            if int(row.get("id") or 0) == int(message_id):
                return row
        return None

    def edit_message(self, user_id: int, message_id: int, text: str) -> bool:
        """Меняет текст реплики; пустой текст не принимается."""
        content = str(text or "").strip()
        if not content:
            return False
        with self._lock:
            rows = self._load(user_id)
            for row in rows:
                if int(row.get("id") or 0) == int(message_id):
                    row["text"] = content
                    row["edited_at"] = _now()
                    self._write_records(user_id, rows)
                    return True
        return False

    def delete_message(self, user_id: int, message_id: int) -> bool:
        with self._lock:
            rows = self._load(user_id)
            kept = [
                row
                for row in rows
                if int(row.get("id") or 0) != int(message_id)
            ]
            if len(kept) == len(rows):
                return False
            self._write_records(user_id, kept)
            return True

    def set_reactions(
        self, user_id: int, message_id: int, reactions: list[str]
    ) -> list[str]:
        """Заменяет набор реакций у реплики и возвращает новый список."""
        cleaned = _clean_reactions(reactions)
        with self._lock:
            rows = self._load(user_id)
            for row in rows:
                if int(row.get("id") or 0) == int(message_id):
                    row["reactions"] = cleaned
                    self._write_records(user_id, rows)
                    return cleaned
        return []

    def toggle_reaction(
        self, user_id: int, message_id: int, emoji: str
    ) -> list[str]:
        """Добавляет реакцию или снимает её, если она уже стоит."""
        emoji = str(emoji or "").strip()
        with self._lock:
            rows = self._load(user_id)
            for row in rows:
                if int(row.get("id") or 0) != int(message_id):
                    continue
                current = _clean_reactions(row.get("reactions"))
                if not emoji or emoji in current:
                    updated: list[str] = []
                else:
                    # Новая реакция заменяет прежнюю, а не добавляется рядом.
                    updated = [emoji]
                row["reactions"] = updated
                self._write_records(user_id, rows)
                return updated
        return []

    def set_telegram_id(
        self, user_id: int, message_id: int, tg_id: int | None
    ) -> bool:
        """Привязывает локальную реплику к сообщению Telegram."""
        if not tg_id:
            return False
        with self._lock:
            rows = self._load(user_id)
            for row in rows:
                if int(row.get("id") or 0) == int(message_id):
                    row["tg_id"] = int(tg_id)
                    self._write_records(user_id, rows)
                    return True
        return False

    def set_feedback_by_telegram(
        self, user_id: int, tg_id: int, emoji: str
    ) -> bool:
        """Запоминает реакцию пользователя на сообщение бота (не реакцию бота)."""
        with self._lock:
            rows = self._load(user_id)
            for row in rows:
                if int(row.get("tg_id") or 0) != int(tg_id):
                    continue
                value = str(emoji or "").strip()
                if value:
                    row["feedback"] = value
                else:
                    row.pop("feedback", None)
                self._write_records(user_id, rows)
                return True
        return False

    def add_reaction_by_telegram(
        self, user_id: int, tg_id: int, emoji: str
    ) -> bool:
        """Ставит реакцию реплике, найденной по id сообщения Telegram."""
        if not tg_id or not emoji:
            return False
        with self._lock:
            rows = self._load(user_id)
            for row in rows:
                if int(row.get("tg_id") or 0) != int(tg_id):
                    continue
                values = _clean_reactions(row.get("reactions"))
                if not values or values[0] != emoji:
                    row["reactions"] = [emoji]
                    self._write_records(user_id, rows)
                return True
        return False

    # ----------------------------------------------------------- профиль
    def profile(self, user_id: int) -> dict[str, Any]:
        """Профиль пользователя или пустой словарь."""
        path = self.user_dir(user_id) / "profile.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def notes_path(self, user_id: int) -> Path:
        return self.user_dir(user_id) / "notes.md"

    def notes(self, user_id: int) -> str:
        """Содержимое notes.md (пустая строка, если файла ещё нет)."""
        try:
            return self.notes_path(user_id).read_text(encoding="utf-8")
        except OSError:
            return ""

    def write_notes(self, user_id: int, text: str) -> bool:
        """Полностью заменяет notes.md; файл создаётся при необходимости."""
        try:
            folder = self.ensure(user_id)
        except (OSError, ValueError):
            return False
        with self._lock:
            try:
                self.notes_path(user_id).write_text(
                    str(text or ""), encoding="utf-8"
                )
            except OSError as exc:
                logger.warning(f"Telegram: заметки {folder} не сохранены: {exc}")
                return False
        return True

    def avatar_path(self, user_id: int) -> Path:
        return self.user_dir(user_id) / "avatar.jpg"

    def avatar_file(self, user_id: int) -> Path | None:
        path = self.avatar_path(user_id)
        try:
            return path if path.is_file() and path.stat().st_size else None
        except OSError:
            return None

    # ------------------------------------------------------------- список
    def list_users(self) -> list[dict[str, Any]]:
        """Все папки пользователей с профилем, числом реплик и свежестью."""
        users: list[dict[str, Any]] = []
        try:
            folders = [item for item in self.root.iterdir() if item.is_dir()]
        except OSError:
            return []
        for folder in folders:
            try:
                user_id = int(folder.name)
            except ValueError:
                continue
            if user_id <= 0:
                continue
            profile = self.profile(user_id)
            rows = self.messages(user_id)
            last_ts = str(rows[-1].get("ts") or "") if rows else ""
            last_text = str(rows[-1].get("text") or "") if rows else ""
            chat_path = folder / "chat.jsonl"
            users.append(
                {
                    "id": user_id,
                    "profile": profile,
                    "messages": len(rows),
                    "last_ts": last_ts,
                    "last_text": last_text,
                    "mtime": self._mtime(chat_path),
                    "avatar": self.avatar_file(user_id) is not None,
                }
            )
        users.sort(
            key=lambda item: (
                float(item.get("mtime") or 0),
                str(item.get("last_ts") or ""),
            ),
            reverse=True,
        )
        return users

    @staticmethod
    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    @staticmethod
    def _write_json(path: Path, data: dict[str, Any]) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)


def display_name(profile: dict[str, Any], user_id: int) -> str:
    """Человеческая подпись: имя, @ник или просто ID."""
    full = " ".join(
        str(profile.get(key) or "").strip()
        for key in ("first_name", "last_name")
    ).strip()
    if not full:
        # На случай профилей, записанных старыми версиями или вручную.
        full = str(profile.get("full_name") or profile.get("name") or "").strip()
    username = str(profile.get("username") or "").strip()
    if full and username:
        return f"{full} (@{username})"
    if full:
        return full
    if username:
        return f"@{username}"
    return f"ID {user_id}"


__all__ = ["TelegramUserData", "display_name"]
