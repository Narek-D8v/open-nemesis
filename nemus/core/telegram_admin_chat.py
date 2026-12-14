"""Админский веб-чат: вся переписка Немуси с пользователями.

Сервис не зависит от Telegram-клиента: он читает ``data/users/<id>/`` и
зовёт переданные ботом обработчики для действий в настоящем Telegram
(отправить, изменить, удалить сообщение, поставить реакцию). Страницу и
API отдаёт ``telegram_webapp.WebAppServer``, доступ — только главному
администратору из GUI.
"""

from __future__ import annotations

import hashlib
import hmac
import mimetypes
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from nemus.config import Config
from nemus.core.memory import Memory
from nemus.core.telegram_files import human_size
from nemus.core.telegram_users import TelegramUserData, display_name
from nemus.utils.logger import logger

WEBAPP_DIR = Path(__file__).resolve().with_name("webapp")
CHATS_PAGE = WEBAPP_DIR / "chats.html"
CHATS_ASSETS = {
    "chats.css": "text/css; charset=utf-8",
    "chats.js": "text/javascript; charset=utf-8",
}

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
NOTES_LIMIT = 200_000
#: сколько раз повторяем операцию, если SQLite занят чужим писателем
DB_RETRIES = 5
DB_RETRY_DELAY = 0.4


def file_signature(token: str, user_id: int, name: str) -> str:
    """Подпись ссылки на файл/аватар: ссылка работает без admin-ключа.

    Картинки и вложения запрашиваются тегом ``<img>``/ссылкой, а не через
    ``fetch``, поэтому ``initData`` и заголовок с ключом к ним не попадают.
    Подпись привязана к пользователю и имени файла и не даёт доступа к чужим
    папкам.
    """
    key = (token or "").encode("utf-8")
    raw = f"file:{int(user_id)}:{Path(str(name or '')).name}".encode("utf-8")
    return hmac.new(key, raw, hashlib.sha256).hexdigest()[:32]


def _is_image(name: str) -> bool:
    return Path(name).suffix.lower() in IMAGE_SUFFIXES


def _media_kind(name: str) -> str:
    """Тип вложения по имени файла: image/voice/audio/video/video_note/animation/document."""
    path = Path(str(name or ""))
    base = path.name.lower()
    suffix = path.suffix.lower()
    if _is_image(name):
        return "image"
    if base.endswith("_circle.mp4") or base == "circle.mp4":
        return "video_note"
    if base.endswith("_animation.mp4") or base == "animation.mp4":
        return "animation"
    if suffix in {".ogg", ".oga", ".opus"}:
        return "voice"
    if suffix in {".mp4", ".mov", ".mkv", ".webm", ".m4v"}:
        return "video"
    if suffix in {".mp3", ".m4a", ".wav", ".flac", ".aac"}:
        return "audio"
    return "document"


def _clip(text: str, limit: int) -> str:
    body = str(text or "").strip()
    if len(body) <= limit:
        return body
    return body[: limit - 1].rstrip() + "…"


def _send_error(exc: Exception) -> str:
    """Понятный текст вместо traceback из Telegram API."""
    raw = str(exc or "").strip()
    text = raw.lower()
    if "chat not found" in text or "peer_id_invalid" in text:
        return (
            "Не удалось отправить: чат не найден. Пользователь мог не начинать "
            "диалог с ботом или удалить его."
        )
    if "bot was blocked" in text or "bot blocked" in text:
        return "Не удалось отправить: пользователь заблокировал бота."
    if "user is deactivated" in text or "chat_write_forbidden" in text:
        return "Не удалось отправить: аккаунт недоступен или бот не может писать в этот чат."
    if "not enough rights" in text or "have no rights" in text:
        return "Не удалось отправить: у бота нет прав писать в этот чат."
    return f"Не удалось отправить сообщение: {raw}" if raw else "Не удалось отправить сообщение."


class AdminChatService:
    """Чтение личных чатов и действия от имени Немуси."""

    def __init__(
        self,
        config: Config,
        *,
        store: TelegramUserData | None = None,
        send: Callable[[int, int, str, int | None], int | None] | None = None,
        edit: Callable[[int, int, str], bool] | None = None,
        delete: Callable[[int, int], bool] | None = None,
        react: Callable[[int, int, str], bool] | None = None,
        avatar: Callable[[int], None] | None = None,
    ) -> None:
        self.config = config
        self.store = store or TelegramUserData()
        self._send = send
        self._edit = edit
        self._delete = delete
        self._react = react
        #: необязательный планировщик загрузки аватара (не блокирует HTTP)
        self._avatar = avatar
        #: контексты лежат в той же telegram.db, что и диалоги бота
        self._contexts: Memory | None = None

    # ------------------------------------------------------------ чтение
    def _chat_id(self, user_id: int, profile: dict[str, Any]) -> int:
        try:
            value = int(profile.get("last_chat_id") or 0)
        except (TypeError, ValueError):
            value = 0
        return value or int(user_id)

    def _signature(self, user_id: int, name: str) -> str:
        token = getattr(getattr(self.config, "telegram", None), "token", "") or ""
        return file_signature(token, user_id, name)

    def _file_url(self, user_id: int, name: str) -> str:
        sig = self._signature(user_id, name)
        return (
            f"/api/admin/file?user={int(user_id)}&name={quote(name)}"
            f"&sig={sig}"
        )

    def signature_ok(self, user_id: int, name: str, sig: str) -> bool:
        """Проверяет подпись ссылки на файл."""
        expected = self._signature(user_id, name)
        return bool(expected and sig and hmac.compare_digest(expected, str(sig)))

    def _message(self, user_id: int, row: dict[str, Any]) -> dict[str, Any]:
        files = []
        for name in row.get("files") or []:
            if not isinstance(name, str) or not name:
                continue
            kind = _media_kind(name)
            files.append(
                {
                    "name": name,
                    "url": self._file_url(user_id, name),
                    "image": kind == "image",
                    "kind": kind,
                    "mime": mimetypes.guess_type(name)[0] or "",
                }
            )
        return {
            "id": int(row.get("id") or 0),
            "role": str(row.get("role") or "user"),
            "text": str(row.get("text") or ""),
            "ts": str(row.get("ts") or ""),
            "files": files,
            "reactions": list(row.get("reactions") or []),
            "feedback": str(row.get("feedback") or ""),
            "reply_to": int(row.get("reply_to") or 0) or None,
            "tg_id": int(row.get("tg_id") or 0) or None,
            "edited_at": str(row.get("edited_at") or ""),
        }

    def _schedule_avatar(self, user_id: int) -> None:
        if self._avatar is None:
            return
        try:
            self._avatar(int(user_id))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Админ-чат: аватар {user_id} не запланирован: {exc}")

    def _user_payload(self, user_id: int) -> dict[str, Any]:
        profile = self.store.profile(user_id)
        if self.store.avatar_file(user_id) is None:
            self._schedule_avatar(user_id)
        full_name = " ".join(
            str(profile.get(key) or "").strip()
            for key in ("first_name", "last_name")
        ).strip()
        if not full_name:
            full_name = str(
                profile.get("full_name") or profile.get("name") or ""
            ).strip()
        return {
            "id": int(user_id),
            "name": display_name(profile, user_id),
            "full_name": full_name,
            "username": str(profile.get("username") or ""),
            "avatar_url": (
                f"/api/admin/avatar?user={int(user_id)}"
                f"&sig={self._signature(user_id, '__avatar__')}"
                if self.store.avatar_file(user_id)
                else ""
            ),
            "profile": profile,
        }

    def chats(self) -> dict[str, Any]:
        chats = []
        for item in self.store.list_users():
            user_id = int(item["id"])
            profile = item.get("profile") or {}
            if not isinstance(profile, dict):
                profile = {}
            if not item.get("avatar"):
                self._schedule_avatar(user_id)
            chats.append(
                {
                    "id": user_id,
                    "name": display_name(profile, user_id),
                    "username": str(profile.get("username") or ""),
                    "avatar_url": (
                        f"/api/admin/avatar?user={user_id}"
                        f"&sig={self._signature(user_id, '__avatar__')}"
                        if item.get("avatar")
                        else ""
                    ),
                    "last_text": _clip(str(item.get("last_text") or ""), 90),
                    "last_ts": str(item.get("last_ts") or ""),
                    "messages": int(item.get("messages") or 0),
                }
            )
        return {"chats": chats}

    def chat(self, user_id: int) -> dict[str, Any]:
        user_id = int(user_id)
        if user_id <= 0:
            raise ValueError("ID пользователя должен быть положительным.")
        rows = self.store.messages(user_id)
        return {
            "user": self._user_payload(user_id),
            "notes": self.store.notes(user_id),
            "messages": [self._message(user_id, row) for row in rows],
        }

    def _contexts_memory(self) -> Memory:
        """Ленивое подключение к telegram.db (контексты диалогов)."""
        if self._contexts is None:
            database = getattr(getattr(self.config, "memory", None), "database", "")
            path = Path(database or "data/nemus.db").with_name("telegram.db")
            self._contexts = Memory(path)
        return self._contexts

    def contexts(self, user_id: int) -> dict[str, Any]:
        """Контексты всех чатов пользователя — для удаления из веб-чата."""
        user_id = int(user_id)
        if user_id <= 0:
            raise ValueError("ID пользователя должен быть положительным.")
        memory = self._contexts_memory()
        chat_ids = self.store.chat_ids(user_id)
        by_title = {f"Telegram {chat_id}": chat_id for chat_id in chat_ids}
        items: list[dict[str, Any]] = []
        for row in memory.list_sessions(limit=500):
            title = str(row.get("title") or "")
            chat_id = by_title.get(title)
            if chat_id is None:
                continue
            try:
                active = int(
                    memory.get_meta(f"telegram_session:{chat_id}") or 0
                )
            except (TypeError, ValueError):
                active = 0
            items.append(
                {
                    "id": int(row["id"]),
                    "chat_id": int(chat_id),
                    "title": title,
                    "messages": int(row.get("messages") or 0),
                    "created_at": str(row.get("created_at") or ""),
                    "updated_at": str(row.get("updated_at") or ""),
                    "active": int(row["id"]) == active,
                }
            )
        items.sort(
            key=lambda item: (item["active"], item["updated_at"], item["id"]),
            reverse=True,
        )
        return {"contexts": items}

    def _retry_db(self, action: Callable[[], Any]) -> Any:
        """Повторяет операцию с базой, пока её не отпустит другой процесс.

        Бот и веб-чат пишут в одну ``telegram.db``; в момент удаления бот
        может держать блокировку. Вместо мгновенной 502 ждём до 2 секунд.
        """
        last: Exception | None = None
        for attempt in range(DB_RETRIES):
            try:
                return action()
            except sqlite3.OperationalError as exc:
                last = exc
                if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                    raise
                time.sleep(DB_RETRY_DELAY * (attempt + 1))
        raise RuntimeError(f"База диалогов занята: {last}")

    def context_messages(
        self, user_id: int, context_id: int
    ) -> dict[str, Any]:
        """Реплики конкретного контекста — для просмотра в веб-чате."""
        user_id = int(user_id)
        context_id = int(context_id)
        payload = self.contexts(user_id)
        target = next(
            (item for item in payload["contexts"] if item["id"] == context_id),
            None,
        )
        if target is None:
            raise ValueError("Контекст не найден у этого пользователя.")
        memory = self._contexts_memory()
        rows = self._retry_db(
            lambda: memory.session_messages(context_id, limit=0)
        )
        messages = []
        for row in rows:
            text = str(row.get("content") or "").strip()
            if not text:
                continue
            messages.append(
                {
                    "id": int(row.get("id") or 0),
                    "role": str(row.get("role") or "user"),
                    "text": text,
                    "name": str(row.get("name") or ""),
                }
            )
        return {"context": target, "messages": messages}

    def delete_context(self, user_id: int, context_id: int) -> dict[str, Any]:
        """Удаляет контекст пользователя; активный заменяет свежим."""
        user_id = int(user_id)
        context_id = int(context_id)
        payload = self.contexts(user_id)
        target = next(
            (item for item in payload["contexts"] if item["id"] == context_id),
            None,
        )
        if target is None:
            raise ValueError("Контекст не найден у этого пользователя.")
        memory = self._contexts_memory()
        chat_id = int(target["chat_id"])
        key = f"telegram_session:{chat_id}"
        if target["active"]:
            remaining = [
                item for item in payload["contexts"] if item["id"] != context_id
            ]
            if remaining:
                replacement = int(remaining[0]["id"])
                self._retry_db(lambda: memory.switch_session(replacement))
                self._retry_db(lambda: memory.delete_session(context_id))
            else:
                replacement = self._retry_db(
                    lambda: memory.create_session(f"Telegram {chat_id}")
                )
                self._retry_db(lambda: memory.delete_session(context_id))
            self._retry_db(lambda: memory.set_meta(key, str(replacement)))
        else:
            self._retry_db(lambda: memory.delete_session(context_id))
            replacement = int(
                memory.get_meta(key) or 0
            )
        return {"deleted": True, "active_id": replacement}

    def file_path(self, user_id: int, name: str) -> Path:
        """Файл вложения строго из папки ``files`` этого пользователя."""
        folder = (self.store.user_dir(int(user_id)) / "files").resolve()
        target = (folder / Path(str(name or "")).name).resolve()
        if folder not in target.parents and target != folder:
            raise ValueError("Некорректное имя файла.")
        if not target.is_file():
            raise FileNotFoundError("Файл не найден.")
        return target

    def avatar_path(self, user_id: int) -> Path | None:
        return self.store.avatar_file(int(user_id))

    # ----------------------------------------------------------- действия
    def send(self, user_id: int, text: str, reply_to: int | None = None) -> dict[str, Any]:
        user_id = int(user_id)
        content = str(text or "").strip()
        if not content:
            raise ValueError("Сообщение пустое.")
        if len(content) > 4096:
            raise ValueError("Telegram не принимает сообщения длиннее 4096 символов.")
        profile = self.store.profile(user_id)
        chat_id = self._chat_id(user_id, profile)
        reply_tg_id: int | None = None
        if reply_to:
            target = self.store.find_message(user_id, int(reply_to))
            if target is not None:
                reply_tg_id = int(target.get("tg_id") or 0) or None
        if self._send is None:
            raise RuntimeError("Telegram-бот не запущен — отправить сообщение нельзя.")
        try:
            tg_id = self._send(user_id, chat_id, content, reply_tg_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"Админ-чат: отправка пользователю {user_id} не удалась: {exc}"
            )
            raise RuntimeError(_send_error(exc)) from exc
        message_id = self.store.append_message(
            user_id,
            chat_id,
            "assistant",
            content,
            reply_to=int(reply_to) if reply_to else None,
            tg_id=int(tg_id) if tg_id else None,
        )
        if not message_id:
            raise RuntimeError("Сообщение ушло, но не сохранилось в истории.")
        row = self.store.find_message(user_id, message_id) or {}
        return {"message": self._message(user_id, row)}

    def edit(self, user_id: int, message_id: int, text: str) -> dict[str, Any]:
        user_id = int(user_id)
        content = str(text or "").strip()
        if not content:
            raise ValueError("Текст сообщения пустой.")
        row = self.store.find_message(user_id, int(message_id))
        if row is None:
            raise ValueError("Сообщение не найдено.")
        if str(row.get("role")) != "assistant":
            raise ValueError("Редактировать можно только сообщения Немуси.")
        tg_id = int(row.get("tg_id") or 0) or None
        if tg_id and self._edit is not None:
            profile = self.store.profile(user_id)
            if not self._edit(self._chat_id(user_id, profile), tg_id, content):
                raise RuntimeError("Telegram не принял изменение сообщения.")
        if not self.store.edit_message(user_id, int(message_id), content):
            raise RuntimeError("Не удалось сохранить изменение.")
        updated = self.store.find_message(user_id, int(message_id)) or row
        return {"message": self._message(user_id, updated)}

    def delete(self, user_id: int, message_id: int) -> None:
        user_id = int(user_id)
        row = self.store.find_message(user_id, int(message_id))
        if row is None:
            raise ValueError("Сообщение не найдено.")
        tg_id = int(row.get("tg_id") or 0) or None
        if tg_id and self._delete is not None:
            profile = self.store.profile(user_id)
            if not self._delete(self._chat_id(user_id, profile), tg_id):
                raise RuntimeError("Telegram не дал удалить сообщение.")
        if not self.store.delete_message(user_id, int(message_id)):
            raise RuntimeError("Не удалось удалить сообщение из истории.")

    def react(self, user_id: int, message_id: int, emoji: str) -> list[str]:
        user_id = int(user_id)
        row = self.store.find_message(user_id, int(message_id))
        if row is None:
            raise ValueError("Сообщение не найдено.")
        emoji = str(emoji or "").strip()
        current = list(row.get("reactions") or [])
        removing = bool(emoji) and emoji in current
        tg_id = int(row.get("tg_id") or 0) or None
        if tg_id and self._react is not None:
            profile = self.store.profile(user_id)
            # Telegram хранит одну реакцию бота: повторное нажатие снимает её.
            ok = self._react(
                self._chat_id(user_id, profile), tg_id, "" if removing else emoji
            )
            if not ok and not removing:
                raise RuntimeError("Telegram не принял реакцию.")
        return self.store.toggle_reaction(user_id, int(message_id), emoji)

    def note_file(self, user_id: int, name: str, size: int, box: str) -> None:
        """Отмечает в истории, что владелец прислал файл со страницы ``/files``.

        Без этой записи Немуся не узнает о большом файле, пока владелец не
        напишет о нём отдельно: в Telegram файл не приходил.
        """
        user_id = int(user_id)
        folder = self.store.user_dir(user_id) / str(box or "incoming")
        text = (
            f"📎 Файл «{name}» ({human_size(size)}) загружен через страницу "
            f"/files и лежит в {folder.resolve()}"
        )
        profile = self.store.profile(user_id)
        if not self.store.append_message(
            user_id, self._chat_id(user_id, profile), "user", text
        ):
            logger.warning(f"Файлы: запись о {name} в историю не попала")

    def save_notes(self, user_id: int, text: str) -> str:
        body = str(text or "")
        if len(body) > NOTES_LIMIT:
            raise ValueError("Заметки слишком длинные.")
        if not self.store.write_notes(int(user_id), body):
            raise RuntimeError("Не удалось сохранить notes.md.")
        logger.info(f"Telegram: заметки пользователя {int(user_id)} обновлены из веб-чата")
        return body


def chats_page_html() -> str:
    """HTML-страница админского чата (читается при каждом запросе)."""
    return CHATS_PAGE.read_text(encoding="utf-8")


def chats_asset(name: str) -> tuple[bytes, str] | None:
    """CSS/JS веб-чата. Файлы читаются на каждый запрос — правки видны сразу."""
    content_type = CHATS_ASSETS.get(name)
    if not content_type:
        return None
    return (WEBAPP_DIR / name).read_bytes(), content_type


__all__ = ["AdminChatService", "chats_asset", "chats_page_html"]
