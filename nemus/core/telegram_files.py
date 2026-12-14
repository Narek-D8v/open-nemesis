"""Большие файлы между владельцем и Немуси: приём кусками и ссылки.

Файл не идёт через Telegram: браузер льёт его прямо на этот компьютер по
HTTPS-туннелю, поэтому лимит Bot API (20 МБ на скачивание, 50 МБ на
отправку) здесь не действует. Приём идёт кусками, а смещение хранится в
размере недописанного ``*.part`` — поэтому загрузку можно прервать, закрыть
вкладку и даже перезапустить бота, а потом продолжить с того же места.

Две папки на пользователя:

``data/users/<id>/incoming/`` — то, что владелец кинул Немусе;
``data/users/<id>/outbox/``   — то, что Немуся оставила владельцу.

Ссылки ``/f/<token>`` подписываются HMAC-ключом из ``data/webapp_secret``:
скачать файл на телефоне можно без входа в админку, а срок жизни ссылки
ограничен сутками.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import mimetypes
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from nemus.config import DATA_DIR
from nemus.utils.logger import logger

WEBAPP_DIR = Path(__file__).resolve().with_name("webapp")
FILES_PAGE = WEBAPP_DIR / "files.html"
FILES_ASSETS = {
    "files.css": "text/css; charset=utf-8",
    "files.js": "text/javascript; charset=utf-8",
}

#: папки обмена; имена же приходят из запроса, поэтому проверяются по списку
INCOMING = "incoming"
OUTBOX = "outbox"
BOXES = (INCOMING, OUTBOX)
#: недописанный файл лежит рядом с целевым
PART_SUFFIX = ".part"
#: длина имени файла: длиннее просто неудобно ни в списке, ни в ссылке
NAME_LIMIT = 160
#: сколько живёт подписанная ссылка на скачивание
TOKEN_TTL = 24 * 60 * 60
#: файл с HMAC-ключом ссылок; создаётся один раз и переживает перезапуск
SECRET_FILE = Path(DATA_DIR) / "webapp_secret"

#: символы, которые не ломают ни путь, ни имя, ни HTTP-заголовок
_SAFE_EXTRA = "._- ()[]+&,'"


def safe_name(raw: Any) -> str:
    """Имя файла без каталогов и недопустимых символов."""
    name = Path(str(raw or "")).name.strip().replace("\x00", "")
    cleaned = "".join(
        ch if (ch.isalnum() or ch in _SAFE_EXTRA) else "_" for ch in name
    ).strip(" .")
    if not cleaned or cleaned.endswith(PART_SUFFIX):
        return ""
    if len(cleaned) > NAME_LIMIT:
        suffix = Path(cleaned).suffix
        keep = max(1, NAME_LIMIT - len(suffix))
        cleaned = cleaned[:keep] + suffix
    return cleaned


def human_size(size: Any) -> str:
    """Размер в человекочитаемом виде для подсказок и истории чата."""
    value = float(max(0, int(size or 0)))
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if value < 1024 or unit == "ГБ":
            return f"{value:.0f} {unit}" if unit == "Б" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} ГБ"


class TelegramFiles:
    """Папки обмена, кусочная загрузка и подписанные ссылки."""

    def __init__(self, config: Any, root: str | Path | None = None) -> None:
        self.config = config
        self.root = Path(root) if root is not None else Path(DATA_DIR) / "users"
        self._lock = threading.RLock()
        self._secret_cache: bytes | None = None

    # ------------------------------------------------------------- пути
    def user_dir(self, user_id: int) -> Path:
        uid = int(user_id)
        if uid <= 0:
            raise ValueError("ID пользователя должен быть положительным.")
        return self.root / str(uid)

    def box_dir(self, user_id: int, box: str, *, create: bool = False) -> Path:
        if box not in BOXES:
            raise ValueError("Неизвестная папка обмена.")
        folder = self.user_dir(user_id) / box
        if create:
            folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _target(self, user_id: int, box: str, name: str) -> Path:
        """Путь внутри папки обмена; выход за неё невозможен."""
        cleaned = safe_name(name)
        if not cleaned:
            raise ValueError("Некорректное имя файла.")
        folder = self.box_dir(user_id, box, create=True).resolve()
        target = (folder / cleaned).resolve()
        if folder not in target.parents:
            raise ValueError("Некорректное имя файла.")
        return target

    def file_path(self, user_id: int, box: str, name: str) -> Path:
        """Существующий файл из папки обмена (иначе исключение)."""
        target = self._target(user_id, box, name)
        if not target.is_file():
            raise FileNotFoundError("Файл не найден.")
        return target

    # ----------------------------------------------------------- лимиты
    @property
    def max_bytes(self) -> int:
        """Потолок одного файла из настроек (предохранитель, не лимит Bot API)."""
        try:
            value = int(getattr(self.config.telegram, "max_upload_gb", 20) or 20)
        except (TypeError, ValueError):
            value = 20
        return max(1, value) * 1024**3

    def disk(self) -> dict[str, int]:
        try:
            usage = shutil.disk_usage(self.root.parent if self.root.parent else self.root)
        except OSError:
            return {"free": 0, "total": 0}
        return {"free": int(usage.free), "total": int(usage.total)}

    # ---------------------------------------------------------- чтение
    def _entry(self, user_id: int, box: str, path: Path) -> dict[str, Any]:
        try:
            stat = path.stat()
        except OSError:
            stat = None
        return {
            "name": path.name,
            "box": box,
            "size": int(stat.st_size) if stat else 0,
            "mtime": float(stat.st_mtime) if stat else 0.0,
            "kind": _kind(path.name),
            "mime": mimetypes.guess_type(path.name)[0] or "",
            "url": f"/api/admin/file?user={int(user_id)}&box={box}"
            f"&name={path.name}",
        }

    def listing(self, user_id: int) -> dict[str, Any]:
        """Обе папки обмена, свежие файлы сверху."""
        result: dict[str, list[dict[str, Any]]] = {}
        for box in BOXES:
            folder = self.box_dir(user_id, box, create=True)
            items: list[Path] = []
            try:
                items = [
                    item
                    for item in folder.iterdir()
                    if item.is_file() and not item.name.endswith(PART_SUFFIX)
                ]
            except OSError as exc:
                logger.warning(f"Файлы: папка {folder} не прочитана: {exc}")
            entries = [self._entry(user_id, box, item) for item in items]
            entries.sort(key=lambda item: item["mtime"], reverse=True)
            result[box] = entries
        return result

    def _part(self, target: Path) -> Path:
        return target.with_name(target.name + PART_SUFFIX)

    # ----------------------------------------------------------- загрузка
    def status(self, user_id: int, box: str, name: str) -> dict[str, Any]:
        """Сколько уже принято — чтобы страница продолжила с того же места."""
        target = self._target(user_id, box, name)
        if target.is_file():
            size = target.stat().st_size
            return {"done": True, "offset": size, "size": size}
        part = self._part(target)
        offset = part.stat().st_size if part.is_file() else 0
        return {"done": False, "offset": offset, "size": 0}

    def save_chunk(
        self,
        user_id: int,
        box: str,
        name: str,
        offset: int,
        data: bytes,
    ) -> dict[str, Any]:
        """Дописывает кусок; при расхождении смещения возвращает актуальное."""
        target = self._target(user_id, box, name)
        part = self._part(target)
        with self._lock:
            if target.is_file():
                size = target.stat().st_size
                return {"done": True, "offset": size, "size": size}
            current = part.stat().st_size if part.is_file() else 0
            if int(offset) != current:
                return {"mismatch": True, "offset": current}
            if not data:
                return {"offset": current}
            if current + len(data) > self.max_bytes:
                raise ValueError(
                    f"Файл больше лимита {human_size(self.max_bytes)} "
                    "(files.max_upload_gb)."
                )
            disk = self.disk()
            if disk["free"] and disk["free"] < len(data):
                raise ValueError("На диске кончилось место — загрузка остановлена.")
            with part.open("ab") as handle:
                handle.write(data)
            total = current + len(data)
            logger.debug(f"Файлы: {target.name} принято {human_size(total)}")
            return {"offset": total}

    def finish(
        self, user_id: int, box: str, name: str, size: int | None = None
    ) -> dict[str, Any]:
        """Проверяет размер и делает ``*.part`` боевым файлом."""
        target = self._target(user_id, box, name)
        part = self._part(target)
        with self._lock:
            if target.is_file():
                return self._entry(user_id, box, target)
            if not part.is_file():
                raise ValueError("Загрузка не начиналась — принимать нечего.")
            actual = part.stat().st_size
            if size is not None and int(size) != actual:
                raise ValueError(
                    f"Принято {human_size(actual)} из {human_size(size)} — "
                    "загрузка не закончена."
                )
            if actual <= 0:
                raise ValueError("Файл пустой.")
            part.replace(target)
            logger.info(
                f"Файлы: {target.name} загружен владельцем "
                f"({human_size(actual)}) в {box}"
            )
            return self._entry(user_id, box, target)

    def delete(self, user_id: int, box: str, name: str) -> bool:
        """Удаляет файл (или недописанный кусок). Возвращает, было ли что удалять."""
        target = self._target(user_id, box, name)
        part = self._part(target)
        removed = False
        with self._lock:
            for path in (target, part):
                try:
                    if path.is_file():
                        path.unlink()
                        removed = True
                except OSError as exc:
                    logger.warning(f"Файлы: {path} не удалён: {exc}")
        return removed

    # ------------------------------------------------------------ ссылки
    def _secret(self) -> bytes:
        with self._lock:
            if self._secret_cache:
                return self._secret_cache
            data = b""
            try:
                data = SECRET_FILE.read_bytes()
            except OSError:
                data = b""
            if len(data) < 32:
                data = secrets.token_bytes(32)
                try:
                    SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
                    SECRET_FILE.write_bytes(data)
                except OSError as exc:
                    logger.warning(f"Файлы: ключ ссылок не сохранён: {exc}")
            self._secret_cache = data
            return data

    def _sign(self, payload: dict[str, Any]) -> str:
        """Подпись полезной нагрузки: base64 + HMAC, срок внутри."""
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        sig = hmac.new(
            self._secret(), body.encode("ascii"), hashlib.sha256
        ).hexdigest()[:32]
        return f"{body}.{sig}"

    def _read_token(self, token: str) -> dict[str, Any] | None:
        """Проверенная полезная нагрузка или None (подпись/срок не сошлись)."""
        text = str(token or "").strip()
        body, _, sig = text.rpartition(".")
        if not body or not sig:
            return None
        expected = hmac.new(
            self._secret(), body.encode("ascii"), hashlib.sha256
        ).hexdigest()[:32]
        if not hmac.compare_digest(expected, sig):
            return None
        try:
            padded = body + "=" * (-len(body) % 4)
            data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        except (ValueError, TypeError, UnicodeDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        try:
            if int(data.get("e") or 0) < time.time():
                return None
        except (TypeError, ValueError):
            return None
        return data

    def share_token(
        self, path: str | Path, user_id: int = 0, ttl: int = TOKEN_TTL
    ) -> str:
        """Подписанный токен на скачивание конкретного файла."""
        return self._sign(
            {
                "p": str(Path(path).resolve()),
                "u": int(user_id),
                "e": int(time.time()) + max(60, int(ttl)),
            }
        )

    def resolve_token(self, token: str) -> Path | None:
        """Файл по токену или None, если подпись/срок не сошлись."""
        data = self._read_token(token)
        if data is None or data.get("k"):
            return None
        path = Path(str(data.get("p") or ""))
        return path if path.is_file() else None

    def user_token(self, user_id: int, ttl: int = TOKEN_TTL) -> str:
        """Личная ссылка на страницу ``/files``: только своя папка, без админки."""
        uid = int(user_id)
        if uid <= 0:
            raise ValueError("ID пользователя должен быть положительным.")
        return self._sign(
            {"k": "files", "u": uid, "e": int(time.time()) + max(60, int(ttl))}
        )

    def resolve_user_token(self, token: str) -> int | None:
        """ID владельца личной ссылки на файлы или None."""
        data = self._read_token(token)
        if data is None or data.get("k") != "files":
            return None
        try:
            uid = int(data.get("u") or 0)
        except (TypeError, ValueError):
            return None
        return uid if uid > 0 else None


def _kind(name: str) -> str:
    """Грубый тип файла — для иконки в списке."""
    suffix = Path(name).suffix.lower()
    if suffix in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}:
        return "image"
    if suffix in {".mp4", ".mov", ".mkv", ".webm", ".m4v"}:
        return "video"
    if suffix in {".mp3", ".m4a", ".wav", ".flac", ".aac", ".ogg", ".opus"}:
        return "audio"
    if suffix in {".zip", ".7z", ".rar", ".tar", ".gz"}:
        return "archive"
    if suffix in {".pdf", ".doc", ".docx", ".txt", ".md", ".xlsx", ".csv"}:
        return "document"
    return "file"


def files_page_html() -> str:
    """HTML страницы обмена файлами (читается при каждом запросе)."""
    return FILES_PAGE.read_text(encoding="utf-8")


def files_asset(name: str) -> tuple[bytes, str] | None:
    """CSS/JS страницы файлов; читаются на каждый запрос — правки видны сразу."""
    content_type = FILES_ASSETS.get(name)
    if not content_type:
        return None
    return (WEBAPP_DIR / name).read_bytes(), content_type


__all__ = [
    "BOXES",
    "FILES_ASSETS",
    "FILES_PAGE",
    "INCOMING",
    "OUTBOX",
    "TelegramFiles",
    "files_asset",
    "files_page_html",
    "human_size",
    "safe_name",
]
