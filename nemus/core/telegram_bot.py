"""Telegram-бот Немуси: управление ноутбуком из чата.


Бот работает в отдельном потоке (свой asyncio-loop), поднимает long polling
через python-telegram-bot и отдаёт задачи тому же агенту, что и GUI, но со
своей историей диалога и своим подтверждением опасных инструментов.


Что умеет:
- принимать текст, файлы, фото, видео, голосовые (локальный STT);
- складывать вложения в личную папку ``data/users/<id>/files`` и говорить
  агенту, где они лежат;
- показывать прогресс в «живом» сообщении и присылать итог;
- спрашивать разрешение на опасные действия inline-кнопками;
- отправлять файлы обратно в чат (инструмент ``send_telegram``), включая
  видео-кружки: ffmpeg сам обрезает ролик до квадрата 512×512 и минуты.


Безопасность: бот слушает только ID из ``telegram.allowed_users``; пустой
список — бот не запускается. Группы по умолчанию отключены.
"""


from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any, AsyncIterator

from nemus.config import DATA_DIR, Config
from nemus.core import telegram_settings as settings_ui
from nemus.core.agent import Agent, AgentEvent
from nemus.core.autopilot import Autopilot, AutopilotEvent
from nemus.core.brainstorm import (
    ChoiceGroup,
    ChoiceOption,
    build_answers,
    choice_lines,
    parse_choices,
    parse_grilling_choices,
)
from nemus.core.cleanup import (
    DEFAULT_CLEANUP_DAYS,
    cleanup_storage,
    human_bytes,
)
from nemus.core.config_watch import WATCH_SECONDS, config_stamp, reload_if_changed
from nemus.core.diary import diary_access
from nemus.core.document_text import SUPPORTED_SUFFIXES, document_context
from nemus.core.download_events import (
    DownloadEvent,
    render_progress_bar,
    subscribe_download,
    unsubscribe_download,
)
from nemus.core.emotions import EmotionManager, EmotionState, summary_html
from nemus.core.language import looks_like_skills_question
from nemus.core.proactive import compose_proactive_message
from nemus.core.process_jobs import ProcessJob, ProcessJobs
from nemus.core.providers import Message
from nemus.core.telegram_api import TelegramAdvancedAPI
from nemus.core.telegram_commands import (
    command_category_rows,
    command_category_text,
    command_detail_text,
    command_home_rows,
    command_home_text,
    search_commands,
)
from nemus.core.telegram_format import (
    TEXT_LIMIT,
    clip_utf16,
    html_chunks,
    quote_excerpt,
    split_message,
    strip_html,
    to_html,
)
from nemus.core.telegram_health import doctor_report, pc_report
from nemus.core.telegram_rich import RichTextTooLong, build_rich_markdown
from nemus.core.telegram_users import TelegramUserData, display_name
from nemus.core.telegram_ux import (
    HINT_MUTED_PREFIX,
    HINT_SHOWN_PREFIX,
    attachment_action_rows,
    attachment_prompt,
    error_rows,
    error_text,
    examples_text,
    first_hint_rows,
    first_hint_text,
    help_text,
    main_menu_rows,
    skill_details_text,
    skill_not_found_text,
    skills_list_text,
    start_text,
)
from nemus.core.telegram_voice import (
    VOICE_MIN_CHARS,
    asks_for_voice,
    clip_for_speech,
    speech_style,
    strip_for_speech,
)
from nemus.core.todo import TodoList
from nemus.core.tools.telegram import (
    _ALLOWED_REACTIONS,
    REACTION_EMOJIS,
    normalize_reaction,
)
from nemus.utils.logger import logger
from nemus.utils.redact import redact_secrets

#: не показывать консольное окно ffmpeg/ffprobe поверх рабочего стола
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


#: предел подписи к файлу
CAPTION_LIMIT = 1024
#: сколько ждём нажатия кнопки подтверждения, сек
CONFIRM_TIMEOUT = 300.0
#: сколько ждём ответа на вопрос посреди задачи, сек; вместе с +30 с в
#: _wait_answer_future укладывается в STALL_WARN_SECONDS, иначе чат молчит
ASK_TIMEOUT = 75.0
#: больше этого Bot API не примет файл без локального сервера
SEND_LIMIT_MB = 50
#: больше этого облачный Bot API не отдаёт файл через get_file
MAX_DOWNLOAD_MB = 20
#: сколько секунд держим «живое» сообщение с прогрессом
PROGRESS_INTERVAL = 1.5
#: как часто проверяем, не замолчала ли задача, сек
STALL_POLL_SECONDS = 30.0
#: после стольких секунд молчания предупреждаем, что работа идёт дольше обычного
STALL_WARN_SECONDS = 120.0
#: после стольких секунд без событий задачу считаем зависшей и останавливаем
STALL_LIMIT_SECONDS = 600.0
#: сколько ждём освобождения агента, прежде чем сказать, что он занят, сек
AGENT_LOCK_WAIT = 20.0
#: сколько раз пробуем удалить статус: сеть Telegram иногда отвечает ошибкой
PROGRESS_DELETE_ATTEMPTS = 3
#: пауза между попытками удаления статуса, сек
PROGRESS_DELETE_BACKOFF = 0.2


#: Сколько ждать готовности Telegram при старте. Сеть/DNS иногда отвечают
#: дольше 20 секунд; слишком короткий лимит убивал уже почти поднявшийся бот.
START_TIMEOUT = 60.0
#: как часто проверять config.yaml на изменения (GUI живёт в другом процессе)
CONFIG_WATCH_SECONDS = WATCH_SECONDS
#: как часто повторяем нативный draft, чтобы он не истёк (30 с у Telegram)
DRAFT_KEEPALIVE = 10.0
#: сколько подряд сбоев keepalive терпим до отката на обычный прогресс
DRAFT_KEEPALIVE_FAILS = 2
#: сколько дней храним скачанные вложения
DOWNLOAD_RETENTION_DAYS = 7
#: максимум файлов в папке одного чата (старые удаляются первыми)
DOWNLOAD_MAX_FILES = 500


@dataclass
class ChatSession:
    """Всё состояние одного Telegram-чата: свой агент, память и блокировки."""


    chat_id: int
    memory: Any = None
    agent: Any = None
    session_id: int = 0
    task_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    inbox_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    agent_lock: threading.Lock = field(default_factory=threading.Lock)
    waiting: int = 0
    pending: dict[str, tuple[asyncio.Future, str]] = field(default_factory=dict)
    pending_asks: dict[str, tuple[asyncio.Future, str, list[str]]] = field(
        default_factory=dict
    )
    pending_attachments: dict[
        tuple[int, int], tuple[str, list[str], float, int | None, int | None]
    ] = field(default_factory=dict)
    brainstorm: dict[str, Any] = field(default_factory=dict)
    settings_message: int | None = None
    settings_pending: tuple[str, str, int | None, int] | None = None
    last_task: tuple[str, list[str] | None, int | None, int | None] | None = None
    last_task_id: int = 0
    task_seq: int = 0
    task_sources: tuple[int | None, str] | None = None
    stop_event: threading.Event | None = None
    current_task_id: int | None = None
    current_task_chat: int | None = None
    current_user_id: int | None = None
    current_message_id: int | None = None
    reaction_set: bool = False
    draft_id: int | None = None
    draft_chat_id: int | None = None
    active_progress: Any = None
    active_context: dict[str, Any] | None = None
    stop_note_task: asyncio.Task | None = None
    agent_thread: threading.Thread | None = None
    hints_shown: bool = False
    hints_muted: bool = False
    download_rows: dict[tuple[int, str], str] = field(default_factory=dict)
    base_system_suffix: str = ""
    base_notes_file: str = ""





#: сессия текущей задачи: инструменты из потока агента видят свой чат
_current_session: ContextVar[ChatSession | None] = ContextVar(
    "nemus_telegram_session", default=None
)


#: активный экземпляр бота: инструмент send_telegram находит его отсюда
_active_bot: TelegramBot | None = None


#: имя команды списка скиллов (псевдоним /skill не нужен)
SKILL_COMMANDS = ("skills",)


#: выбор реакции: отдельный короткий запрос, потому что в общем наборе из
#: десятков инструментов модель почти не вызывает react_telegram
_REACTION_SYSTEM = (
    "Ты ставишь одну реакцию на сообщение пользователя в Telegram. Это твоё "
    "отношение к сообщению, а не статус работы: никогда не выбирай 👀, ✅ или "
    "❌ как «прочитала/работаю/готово».\n"
    "Выбирай эмодзи только по смыслу: шутка или анекдот — 🤣 или 😁, грустное — "
    "😢 или 💔, хорошая новость — 🎉 или 🔥, поддержка — ❤️, согласие — 👍, "
    "недоумение — 🤔 или 🤨. Если сообщение нейтральное, служебное или "
    "реакция неуместна — верни null. Не ставь реакцию только ради галочки.\n"
    "Верни строго JSON без пояснений: {\"emoji\": \"🤣\"} или "
    "{\"emoji\": null}.\n"
    f"Доступные эмодзи: {' '.join(REACTION_EMOJIS)}."
)





def _reaction_from_reply(reply: str) -> str:
    """Достаёт эмодзи из JSON-ответа модели и проверяет, что оно допустимо."""
    text = (reply or "").strip()
    if not text:
        return ""
    match = re.search(r"\{.*\}", text, re.S)
    raw = ""
    if match:
        try:
            data = json.loads(match.group(0))
        except (TypeError, ValueError):
            data = None
        if isinstance(data, dict):
            value = data.get("emoji")
            if isinstance(value, str):
                raw = value.strip()
    if not raw and len(text) <= 8:
        raw = text
    emoji = normalize_reaction(raw)
    if emoji and emoji in _ALLOWED_REACTIONS:
        return emoji
    if raw and raw.lower() not in {"null", "none"}:
        logger.warning(f"Telegram: модель выбрала недопустимую реакцию «{raw}»")
    return ""


#: сколько секунд помним вложение, к которому ещё не написали задачу
ATTACHMENT_CONTEXT_TTL = 1800.0
#: расширения, которые можно отдать модели как изображение
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
#: максимальная сторона изображения для vision-модели
IMAGE_MAX_SIDE = 1600





def active_bot() -> TelegramBot | None:
    """Запущенный бот (или None) — точка входа для инструмента отправки."""
    return _active_bot





# ---------------------------------------------------------------- утилиты
def safe_filename(name: str, fallback: str = "file") -> str:
    """Имя файла без путей и недопустимых символов."""
    raw = Path(str(name or "")).name.strip()
    cleaned = "".join(
        ch if (ch.isalnum() or ch in "._-") else "_" for ch in raw
    ).strip("._")
    return cleaned or fallback





def human_size(size: int) -> str:
    """Размер в человекочитаемом виде."""
    value = float(size)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if value < 1024 or unit == "ГБ":
            return f"{value:.0f} {unit}" if unit == "Б" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} ГБ"





def guess_kind(path: Path) -> str:
    """Тип отправки по расширению файла."""
    suffix = path.suffix.lower()
    if suffix in {".jpg", ".jpeg", ".png", ".webp"}:
        return "photo"
    if suffix in {".mp4", ".mov", ".mkv", ".webm"}:
        return "video"
    if suffix in {".mp3", ".ogg", ".m4a", ".wav", ".flac"}:
        return "audio"
    return "document"





def _image_data_url(path: Path) -> str | None:
    """Готовит изображение для vision-модели: уменьшает и кодирует в data URL."""
    if path.suffix.lower() not in IMAGE_SUFFIXES:
        return None
    try:
        from io import BytesIO

        from PIL import Image, ImageOps


        with Image.open(path) as source:
            image = ImageOps.exif_transpose(source)
            image.thumbnail((IMAGE_MAX_SIDE, IMAGE_MAX_SIDE))
            if image.mode in ("RGBA", "LA", "P"):
                rgba = image.convert("RGBA")
                image = Image.new("RGB", rgba.size, "white")
                image.paste(rgba, mask=rgba.split()[-1])
            elif image.mode != "RGB":
                image = image.convert("RGB")
            buffer = BytesIO()
            if path.suffix.lower() == ".png":
                image.save(buffer, "PNG", optimize=True)
                mime = "image/png"
            else:
                image.save(buffer, "JPEG", quality=88, optimize=True)
                mime = "image/jpeg"
            data = buffer.getvalue()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Telegram: изображение не подготовлено ({path.name}): {exc}")
        try:
            data = path.read_bytes()
        except OSError:
            return None
        if not data:
            return None
        mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    encoded = base64.b64encode(data).decode("ascii")
    logger.info(
        f"Telegram: изображение {path.name} передано модели "
        f"({human_size(len(data))})"
    )
    return f"data:{mime};base64,{encoded}"





def _attachment_context(paths: list[Path]) -> str:
    """Строка с путями вложений — чтобы следующая задача знала, о чём речь."""
    lines = []
    for path in paths:
        size = human_size(path.stat().st_size) if path.exists() else "?"
        lines.append(f"- {path} ({size})")
    return "Пользователь прислал файл(ы):\n" + "\n".join(lines)





def _media_placeholder(paths: list[Path]) -> str:
    """Текст для истории, когда пользователь прислал только вложение."""
    labels: list[str] = []
    for path in paths:
        base = path.name.lower()
        suffix = path.suffix.lower()
        if suffix in IMAGE_SUFFIXES:
            label = "📷 Фото"
        elif "circle" in base and suffix in {".mp4", ".mov", ".webm"}:
            label = "⭕ Видео-кружок"
        elif suffix in {".ogg", ".oga", ".opus"}:
            label = "🎤 Голосовое"
        elif suffix in {".mp4", ".mov", ".mkv", ".webm"}:
            label = "🎬 Видео"
        elif suffix in {".mp3", ".m4a", ".wav", ".flac", ".aac"}:
            label = "🎵 Аудио"
        else:
            label = f"📎 {path.name}"
        if label not in labels:
            labels.append(label)
    return " · ".join(labels) or "📎 Вложение"





def _attachment_question(paths: list[Path], short: bool = False) -> str:
    """Вопрос для вложения без подписи: не угадывать задачу."""
    if len(paths) == 1:
        path = paths[0]
        kind = guess_kind(path)
        if short:
            names = {
                "photo": "изображение",
                "video": "видео",
                "audio": "аудио",
            }
            if kind in names:
                return f"Я получила {names[kind]}. Что с ним сделать?"
            return f"Я получила файл «{path.name}». Что с ним сделать?"
        if kind == "photo":
            return (
                "Я получила изображение, но не поняла задачу. Что с ним "
                "сделать — описать, обработать, распознать текст или "
                "что-то другое?"
            )
        if kind == "video":
            return (
                "Я получила видео, но не поняла задачу. Сделать кружок, "
                "обрезать, извлечь звук или что-то другое?"
            )
        if kind == "audio":
            return (
                "Я получила аудио, но не поняла задачу. Распознать, "
                "обработать или что-то другое?"
            )
        return (
            f"Я получила файл «{path.name}», но не поняла задачу. "
            "Прочитать, обработать, отправить обратно или что-то другое?"
        )
    names = ", ".join(path.name for path in paths[:5])
    return (
        f"Я получила файлы: {names}. Что с ними сделать? "
        "Опиши задачу одной фразой."
    )





def _ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError("ffmpeg не найден в PATH")
    return exe





def media_duration(path: Path) -> float:
    """Длительность медиафайла, сек (0 — если не удалось определить)."""
    exe = shutil.which("ffprobe")
    if not exe:
        return 0.0
    try:
        proc = subprocess.run(
            [
                exe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            creationflags=CREATE_NO_WINDOW,
        )
        return float(proc.stdout.strip() or 0)
    except Exception:  # noqa: BLE001
        return 0.0





def convert_to_video_note(src: Path, dst: Path) -> None:
    """Готовит видео-кружок: квадрат 512×512, не длиннее минуты.


    Telegram принимает video_note только с соотношением 1:1 и длительностью
    до 60 с, поэтому вертикальные и широкие ролики обрезаются по центру.
    """
    cmd = [
        _ffmpeg(),
        "-y",
        "-i",
        str(src),
        "-t",
        "59",
        "-vf",
        "scale=512:512:force_original_aspect_ratio=increase,crop=512:512",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "26",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-movflags",
        "+faststart",
        str(dst),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=300,
        creationflags=CREATE_NO_WINDOW,
    )
    if proc.returncode != 0 or not dst.exists():
        tail = (proc.stderr or "").strip().splitlines()[-3:]
        raise RuntimeError("; ".join(tail) or "ffmpeg вернул ошибку")





def _pcm_16k(path: Path) -> bytes:
    """Декодирует аудио в PCM int16 16 кГц моно для локального STT."""
    proc = subprocess.run(
        [
            _ffmpeg(),
            "-v",
            "error",
            "-i",
            str(path),
            "-ar",
            "16000",
            "-ac",
            "1",
            "-f",
            "s16le",
            "-",
        ],
        capture_output=True,
        timeout=300,
        creationflags=CREATE_NO_WINDOW,
    )
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-2:]
        raise RuntimeError("; ".join(tail) or "ffmpeg не смог прочитать аудио")
    return proc.stdout





def _looks_like_speech_audio(audio: Any) -> bool:
    """Похоже ли аудиофайл на запись речи, а не на трек с тегами."""
    if getattr(audio, "title", "") or getattr(audio, "performer", ""):
        return False
    try:
        duration = int(getattr(audio, "duration", 0) or 0)
    except (TypeError, ValueError):
        duration = 0
    # без длительности или длиннее 30 минут — скорее музыка/лекция, не заметка
    if duration <= 0 or duration > 1800:
        return False
    mime = str(getattr(audio, "mime_type", "") or "").lower()
    return not mime or mime.startswith("audio/")





def _transcript_preview(text: str, limit: int = 600) -> str:
    """Короткая расшифровка для сообщения: полный текст всё равно уйдёт задачей."""
    body = " ".join((text or "").split())
    if len(body) <= limit:
        return body
    cut = body[:limit]
    for mark in (". ", "! ", "? ", "… ", "; ", ", "):
        index = cut.rfind(mark)
        if index >= limit // 2:
            cut = cut[: index + 1]
            break
    else:
        cut = cut.rsplit(" ", 1)[0]
    rest = len(body) - len(cut)
    return f"{cut.rstrip()}… и ещё {rest} символов — полный текст в задаче"





def telegram_status() -> dict[str, Any]:
    """Состояние бота для GUI: работает ли и под каким именем."""
    bot = _active_bot
    if bot is None or not bot.running:
        return {"running": False, "username": "", "error": _last_error}
    if not bot.healthy:
        return {
            "running": False,
            "username": bot.username,
            "error": _last_error or "Polling остановился: бот перезапускается",
        }
    return {"running": True, "username": bot.username, "error": ""}





_last_error = ""





# ------------------------------------------------------------ прогресс
#: срочные просьбы выполняются и ночью: сон не должен мешать выключить ноут
NIGHT_URGENT_RE = re.compile(
    r"(?i)\b(shutdown|reboot|выключ\w*|перезагруз\w*|отмени\s+выключение)\b"
)
#: прощание на ночь: на него она отвечает и уходит спать
GOODNIGHT_RE = re.compile(r"(?i)\b(спокойной ночи|доброй ночи|сладких снов)\b")
#: явная просьба проснуться: сон не должен запирать на весь вечер
WAKE_RE = re.compile(
    r"(?i)\b(проснись|просыпайся|вставай|проснуться|wake\s*up)\b"
)
#: «стой» должно срабатывать сразу, даже пока в чате идёт задача:
#: без этого сообщение ждало освобождения замка и теряло смысл.
STOP_COMMAND_RE = re.compile(
    r"^\s*(?:вс[её]\s+)?(?:стой(?:те)?|стоять|стоп|stop|остановись|останови(?:те)?|"
    r"хватит|замри|отставить|cancel)(?:\s*,?\s*пожалуйста)?\s*[!.,…]*\s*$",
    re.IGNORECASE,
)
#: «запомни, что …» — прямой приказ записать факт о пользователе
REMEMBER_RE = re.compile(
    r"(?i)^\s*(?:запомни(?!\w)(?:\s*,?\s*что)?|запиши\s+в\s+заметки)\s*[:,—–-]?\s*(.+)$",
    re.S,
)
#: строки лога для /stats
_TOKEN_LINE_RE = re.compile(r"вход (\d+), выход (\d+)")





def _note_numbers(values: list[str], total: int) -> list[int]:
    """Номера заметок из аргументов ``/notes del``: ``2``, ``2,5``, ``2-4``."""
    numbers: set[int] = set()
    for chunk in values:
        for part in re.split(r"[,\s]+", str(chunk)):
            match = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
            if not match:
                continue
            start = int(match.group(1))
            end = int(match.group(2) or start)
            if end < start:
                start, end = end, start
            numbers.update(n for n in range(start, end + 1) if 1 <= n <= total)
    return sorted(numbers)





def _note_line_text(line: str) -> str:
    """Строка заметки без служебной даты: ``- 2026-11-10 00:00 — текст``."""
    text = line[2:] if line.startswith("- ") else line
    match = re.match(
        r"(\d{4})-(\d{2})-(\d{2})(?:\s+\d{2}:\d{2})?\s*[—-]\s*(.*)$", text
    )
    if not match:
        return text.strip()
    _, month, day, body = match.groups()
    return f"{day}.{month} — {body.strip()}"
_TOOL_LINE_RE = re.compile(r"Агент: вызов инструмента (\S+)")
_FAST_LINE_RE = re.compile(r"Быстрый ответ за ([\d.]+) с")





class _Progress:
    """Одно редактируемое сообщение: «Думаю…», инструменты, хвост ответа."""


    def __init__(self, bot: Any, chat_id: int) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.message_id: int | None = None
        self._base = ""
        self._notes: list[str] = []
        self._download = ""
        self._tail = ""
        self._last = 0.0
        self._closed = False


    def _render(self) -> str:
        parts = [self._base, *self._notes, self._download]
        if self._tail:
            parts.append("…" + self._tail[-700:])
        text = "\n".join(p for p in parts if p)
        return clip_utf16(text[-3900:], 3900)


    async def start(self, text: str) -> None:
        self._base = text
        try:
            message = await self.bot.send_message(self.chat_id, text)
            self.message_id = message.message_id
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: не удалось отправить статус: {exc}")


    async def note(self, text: str) -> None:
        self._notes.append(text)
        self._notes = self._notes[-6:]
        await self._flush()


    async def download(self, text: str, *, force: bool = False) -> None:
        """Строка прогресса загрузки (не дублируется в notes)."""
        self._download = text
        await self._flush(force=force)


    async def tail(self, text: str, *, force: bool = False) -> None:
        self._tail = (text or "").strip()
        await self._flush(force=force)


    async def _flush(self, force: bool = False) -> None:
        if self.message_id is None:
            return
        now = time.monotonic()
        if not force and now - self._last < PROGRESS_INTERVAL:
            return
        self._last = now
        try:
            await self.bot.edit_message_text(
                self._render(), chat_id=self.chat_id, message_id=self.message_id
            )
        except Exception:  # noqa: BLE001
            pass  # «message is not modified» и гонки правок — не повод падать


    async def close(self) -> None:
        """Удаляет статус; повторные вызовы безопасны, сетевые сбои повторяются."""
        if self._closed:
            return
        self._closed = True
        if self.message_id is None:
            return
        message_id = self.message_id
        self.message_id = None
        last_error: Exception | None = None
        for attempt in range(PROGRESS_DELETE_ATTEMPTS):
            try:
                await self.bot.delete_message(self.chat_id, message_id)
                return
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt + 1 < PROGRESS_DELETE_ATTEMPTS:
                    await asyncio.sleep(PROGRESS_DELETE_BACKOFF * (attempt + 1))
        logger.warning(f"Telegram: не удалось удалить статус: {last_error}")
        # Если удалить так и не вышло, хотя бы убираем «Думаю…» и список
        # инструментов: иначе ответ висит рядом со старым прогрессом.
        try:
            await self.bot.edit_message_text(
                "✅ Готово", chat_id=self.chat_id, message_id=message_id
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: не удалось очистить статус: {exc}")


    async def fail(self, text: str, reply_markup: Any | None = None) -> None:
        self._closed = True
        if self.message_id is None:
            await start_message(
                self.bot, self.chat_id, text, reply_markup=reply_markup
            )
            return
        message_id = self.message_id
        self.message_id = None
        try:
            await self.bot.edit_message_text(
                f"❌ {text}"[:3900],
                chat_id=self.chat_id,
                message_id=message_id,
                reply_markup=reply_markup,
            )
        except Exception:  # noqa: BLE001
            await start_message(
                self.bot,
                self.chat_id,
                f"❌ {text}",
                reply_markup=reply_markup,
            )
            # редактирование не прошло — статус всё ещё висит в чате
            try:
                await self.bot.delete_message(self.chat_id, message_id)
            except Exception:  # noqa: BLE001
                pass


    async def plain(self, text: str) -> None:
        """Показывает ответ простым текстом, если отправка с разметкой упала."""
        plain_text = clip_utf16(
            (text or "Ответ не отправлен").strip()[:3900], 3900
        )
        self._closed = True
        if self.message_id is not None:
            message_id = self.message_id
            try:
                await self.bot.edit_message_text(
                    plain_text, chat_id=self.chat_id, message_id=message_id
                )
                self.message_id = None
                return
            except Exception:  # noqa: BLE001
                pass
        try:
            await self.bot.send_message(self.chat_id, plain_text)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: простой ответ не отправлен: {exc}")
        if self.message_id is not None:
            message_id = self.message_id
            self.message_id = None
            try:
                await self.bot.delete_message(self.chat_id, message_id)
            except Exception:  # noqa: BLE001
                pass





class _DraftProgress:
    """Нативный draft-прогресс с кнопкой «Стоп»; умеет откатиться.


    Черновик живёт около 30 секунд, поэтому раз в ``DRAFT_KEEPALIVE``
    повторяем текущий рендер, даже если событий нет. Первый сбой обычного
    обновления сразу переводит на ``_Progress``; keepalive терпит два сбоя
    подряд, чтобы случайная гонка не ломала нативный стрим.
    """


    def __init__(self, api: Any, bot: Any, chat_id: int) -> None:
        self.api = api
        self.bot = bot
        self.chat_id = chat_id
        self.draft_id = time.time_ns() & 0x7FFFFFFF or 1
        self._base = ""
        self._notes: list[str] = []
        self._download = ""
        self._tail = ""
        self._last = 0.0
        self._fails = 0
        self._fallback: _Progress | None = None
        self._keepalive: asyncio.Task | None = None
        self._closed = False


    def _render(self) -> str:
        parts = [self._base, *self._notes, self._download]
        if self._tail:
            parts.append("…" + self._tail[-700:])
        text = "\n".join(p for p in parts if p)
        return clip_utf16(text[-3900:], 3900)


    async def _send(self, text: str) -> bool:
        try:
            return await self.api.send_message_draft(
                chat_id=self.chat_id, draft_id=self.draft_id, text=text
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Telegram: draft не обновился: {exc}")
            return False


    async def start(self, text: str) -> None:
        self._base = text
        # Пустой текст Telegram показывает как "Thinking..."; свой статус
        # полезнее и сразу объясняет, что бот уже работает.
        if not await self._send(self._base or "⏳ Думаю…"):
            await self._to_progress()
            return
        self._keepalive = asyncio.create_task(self._keepalive_loop())


    async def note(self, text: str) -> None:
        if self._fallback is not None:
            await self._fallback.note(text)
            return
        self._notes.append(text)
        self._notes = self._notes[-6:]
        await self._flush()


    async def download(self, text: str, *, force: bool = False) -> None:
        if self._fallback is not None:
            await self._fallback.download(text, force=force)
            return
        self._download = text
        await self._flush(force=force)


    async def tail(self, text: str, *, force: bool = False) -> None:
        if self._fallback is not None:
            await self._fallback.tail(text, force=force)
            return
        self._tail = (text or "").strip()
        await self._flush(force=force)


    async def _flush(self, *, force: bool = False) -> None:
        if self._closed or self._fallback is not None:
            return
        now = time.monotonic()
        if not force and now - self._last < PROGRESS_INTERVAL:
            return
        if await self._send(self._render()):
            self._last = now
            self._fails = 0
        else:
            await self._to_progress()


    async def _keepalive_loop(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(DRAFT_KEEPALIVE)
                await self._keepalive_tick()
        except asyncio.CancelledError:
            pass


    async def _keepalive_tick(self) -> None:
        """Один тик удержания черновика (тесты зовут напрямую)."""
        if self._closed or self._fallback is not None:
            return
        if await self._send(self._render()):
            self._fails = 0
            return
        self._fails += 1
        if self._fails >= DRAFT_KEEPALIVE_FAILS:
            await self._to_progress()


    def _cancel_keepalive(self) -> None:
        if self._keepalive is not None and not self._keepalive.done():
            self._keepalive.cancel()
        self._keepalive = None


    async def _to_progress(self) -> None:
        """Переводит объект на обычное сообщение, переиграв состояние."""
        if self._fallback is not None:
            return
        self._cancel_keepalive()
        progress = _Progress(self.bot, self.chat_id)
        await progress.start(self._base or "⏳ Думаю…")
        for note in self._notes:
            await progress.note(note)
        if self._download:
            await progress.download(self._download)
        if self._tail:
            await progress.tail(self._tail, force=True)
        self._fallback = progress


    def _clear_text(self) -> None:
        """Очищает состояние черновика (пустой draft = «Thinking…» в Telegram)."""
        self._base = ""
        self._notes = []
        self._download = ""
        self._tail = ""


    async def close(self) -> None:
        """Снимает черновик «Думаю…»; повторный вызов ничего не делает."""
        if self._closed:
            return
        self._closed = True
        self._cancel_keepalive()
        self._clear_text()
        if self._fallback is not None:
            await self._fallback.close()
        else:
            # Черновик остаётся на экране, если его не снять: пустой текст
            # убирает «Думаю…» и статус «печатает…» после ответа или сбоя.
            try:
                await self._send("")
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"Telegram: черновик не снят: {exc}")


    async def fail(self, text: str, reply_markup: Any | None = None) -> None:
        self._closed = True
        self._cancel_keepalive()
        self._clear_text()
        if self._fallback is not None:
            await self._fallback.fail(text, reply_markup=reply_markup)
            return
        await start_message(
            self.bot,
            self.chat_id,
            f"❌ {text}",
            reply_markup=reply_markup,
        )


    async def plain(self, text: str) -> None:
        """Черновик нельзя редактировать — шлём ответ обычным сообщением."""
        self._closed = True
        self._cancel_keepalive()
        self._clear_text()
        if self._fallback is not None:
            await self._fallback.plain(text)
            return
        plain_text = clip_utf16(
            (text or "Ответ не отправлен").strip()[:3900], 3900
        )
        try:
            await self.bot.send_message(self.chat_id, plain_text)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: простой ответ не отправлен: {exc}")





async def start_message(
    bot: Any,
    chat_id: int,
    text: str,
    reply_to: int | None = None,
    reply_markup: Any | None = None,
    return_message_id: bool = False,
    raw_html: bool = False,
    reply_quote: str = "",
) -> int | None:
    """Отправляет ответ с форматированием Telegram и разбивкой по лимиту.


    Если Telegram не принял разметку (например, модель выдала странный тег),
    тот же текст уходит обычным сообщением — без падения задачи.
    Клавиатура ставится на последний чанк, чтобы не дублироваться.
    При ``return_message_id`` возвращает id последнего отправленного чанка.
    При ``raw_html`` текст уже размечен как HTML и не конвертируется повторно.
    """
    chunks = (split_message(text) if raw_html else html_chunks(text)) or ["…"]
    last_id: int | None = None
    for index, chunk in enumerate(chunks):
        kwargs: dict[str, Any] = {
            "allow_sending_without_reply": True,
            "reply_markup": reply_markup if index == len(chunks) - 1 else None,
        }
        if index == 0 and reply_to:
            if reply_quote:
                from telegram import ReplyParameters


                kwargs["reply_parameters"] = ReplyParameters(
                    message_id=reply_to,
                    quote=reply_quote,
                    allow_sending_without_reply=True,
                )
            else:
                kwargs["reply_to_message_id"] = reply_to
        try:
            sent = await bot.send_message(
                chat_id, chunk, parse_mode="HTML", **kwargs
            )
            last_id = getattr(sent, "message_id", last_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Telegram: HTML не принят ({exc}) — отправляю текстом")
            try:
                sent = await bot.send_message(
                    chat_id, strip_html(chunk), **kwargs
                )
                last_id = getattr(sent, "message_id", last_id)
            except Exception as exc2:  # noqa: BLE001
                logger.warning(
                    f"Telegram: не удалось отправить сообщение: {exc2}"
                )
                return last_id if return_message_id else None
    return last_id if return_message_id else None





# ------------------------------------------------------------------- бот
class TelegramBot:
    """Long polling бот Немуси и мост «Telegram ↔ агент»."""


    def __init__(self, config: Config, core: Any) -> None:
        self.config = config
        self.core = core
        self.cfg = config.telegram
        if self.cfg.max_download_mb > MAX_DOWNLOAD_MB:
            logger.warning(
                f"Telegram: max_download_mb={self.cfg.max_download_mb} больше "
                f"лимита Bot API ({MAX_DOWNLOAD_MB} МБ) — использую "
                f"{MAX_DOWNLOAD_MB} МБ."
            )
        self._loop: asyncio.AbstractEventLoop | None = None
        self._download_listener = self._on_model_download_event
        #: единая шина прогресса: строки загрузок по (чат, task_id)
        self._download_rows: dict[tuple[int, str], str] = {}
        #: task_id загрузки -> чат, чтобы обновлять progress нужной сессии
        self._download_chat_by_task: dict[str, int] = {}
        #: сессии чатов создаются лениво, чтобы не открывать лишние БД
        self._sessions: dict[int, ChatSession] = {}
        # подписка создаётся в потоке бота: незапущенный экземпляр не должен
        # оставлять слушателя в глобальной шине
        self._download_token = ""
        self._app: Any = None
        #: raw-адаптер Bot API 10.3/10.4 (создаётся в потоке бота)
        self._api: TelegramAdvancedAPI | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stopping = threading.Event()
        self._start_error = ""
        self._pending: dict[str, tuple[asyncio.Future, str]] = {}
        #: вопросы посреди работы: key -> (future, текст, варианты)
        self._pending_asks: dict[str, tuple[asyncio.Future, str, list[str]]] = {}
        self._task_lock: asyncio.Lock | None = None
        #: горячая перезагрузка config.yaml: GUI и бот — разные процессы,
        #: без неё переключатели из окна применялись только после рестарта
        self._config_watch_stop = threading.Event()
        self._config_watch_thread: threading.Thread | None = None
        self._config_reload_lock = threading.Lock()
        self._config_stamp = self._config_file_stamp()
        #: перезапуск всего процесса: ``restart_hook`` задаёт GUI, чтобы
        #: Mini App перезапускала окно, а не отдельный демон
        self.restart_hook: Any = None
        self._restarting = False
        #: задачи, которые уже ждут своей очереди (общий счётчик и на чат)
        self._waiting_total = 0
        self._waiting_by_chat: dict[int, int] = {}
        #: сериализует приём текста/медиа, чтобы вложение и подпись не разъехались
        self._inbox_lock: asyncio.Lock | None = None
        self._chat_id: int | None = None
        #: автор текущей задачи — подтверждение привязано к чату и человеку
        self._user_id: int | None = None
        #: сообщение текущей задачи — на него ставится реакция
        self._message_id: int | None = None
        #: агент уже поставил реакцию — второй раз не ставим
        self._reaction_set = False
        #: вложение без подписи по паре «чат + автор»:
        #: текст, изображения, время, id вопроса и id отправителя
        self._pending_attachments: dict[
            tuple[int, int], tuple[str, list[str], float, int | None, int | None]
        ] = {}
        #: первая подсказка и персональный мьют (в памяти, если нет telegram.db)
        self._hints_shown: set[int] = set()
        self._hints_muted: set[int] = set()
        #: одно объяснение «я сплю» на чат за ночь (чтобы не молчать загадочно)
        self._sleep_notices: dict[int, str] = {}
        #: последняя задача чата для кнопки «Повторить»
        self._last_tasks: dict[
            int, tuple[str, list[str] | None, int | None, int | None]
        ] = {}
        #: (message_id, исходный текст) — для короткой цитаты в ответе
        self._task_sources: dict[int, tuple[int | None, str]] = {}
        #: задача, которую можно повторить, и счётчик задач на чат
        self._last_task_ids: dict[int, int] = {}
        self._task_seq: dict[int, int] = {}
        #: активный брейншторм чата: группы вариантов и выбранные кнопки
        self._brainstorm: dict[int, dict[str, Any]] = {}
        #: отмена текущей задачи и её номера в чате
        self._stop_event: threading.Event | None = None
        self._current_task_id: int | None = None
        self._current_task_chat: int | None = None
        self._draft_id: int | None = None
        self._draft_chat_id: int | None = None
        self._active_progress: Any | None = None
        #: отложенная заметка «Останавливаю…» от кнопки Stop
        self._stop_note_task: asyncio.Task | None = None
        #: снимок контекста работающей задачи для /btw
        self._active_context: dict[str, Any] | None = None
        #: поток текущей задачи, чтобы stop() дождался его, а не бросал в фоне
        self._agent_thread: threading.Thread | None = None
        #: один агент — один разговор: звонок и чат не должны идти одновременно
        self._agent_lock = threading.Lock()
        #: создатель стикеров (лениво, чтобы не трогать генерацию без просьбы)
        self._sticker_maker: Any = None
        #: сообщение панели настроек на чат и незавершённый ввод значения
        self._settings_message: dict[int, int] = {}
        self._settings_pending: dict[int, tuple[str, str, int | None, int]] = {}
        #: автозапуск проверяется через schtasks — кэшируем, чтобы кнопки не ждали
        self._autostart_cached_at = 0.0
        self._autostart_cached: bool | None = None
        #: локальный сервер Telegram Mini App (настройки в Web App)
        self._webapp: Any | None = None
        #: автоматический HTTPS-туннель к Web App (Cloudflare Quick Tunnel)
        self._tunnel: Any | None = None
        self._tunnel_thread: threading.Thread | None = None
        #: URL, уже установленный в кнопку меню Telegram
        self._menu_url_synced = ""
        #: фоновые команды, запущенные из Telegram
        self._jobs = ProcessJobs(
            config.tools.workspace,
            on_done=self._on_job_done,
        )
        #: проактивные события и self-healing запускаются в фоне после polling
        self._autopilot: Any = None
        self._healing: Any = None
        #: характер, текущие эмоции и проактивные сообщения «соскучилась»
        self._emotions: EmotionManager | None = None
        #: утренние/вечерние ритуалы и ночные сны
        self._rituals: Any = None
        #: фоновые задачи по расписанию (интервалы, ежедневные сводки)
        self._scheduler: Any = None
        #: чат для фоновых уведомлений (напоминания): не сбрасывается после
        #: ответа, в отличие от _chat_id текущей задачи. Админ из GUI важнее
        #: первого allowed_users; если он не задан — прежнее поведение.
        self._notify_chat_id: int | None = (
            int(getattr(self.cfg, "admin_user_id", 0) or 0)
            or (self.cfg.allowed_users[0] if self.cfg.allowed_users else None)
        )
        #: личные папки data/users/<id> (история, файлы, профиль)
        self._user_data = TelegramUserData()
        #: админский веб-чат и попытки скачать аватар (не чаще раза в час)
        self._admin_chat: Any = None
        self._avatar_attempts: dict[int, float] = {}
        self._stt: Any = None
        self._stt_lock = threading.Lock()
        #: имена скиллов для маршрутизации /имя (лениво, один раз)
        self._skill_names: set[str] | None = None
        #: файл-замок, чтобы GUI и служба не запускали двух ботов с одним токеном
        self._lock_handle: Any = None
        self.username = ""
        self.started_at = 0.0
        memory = getattr(core, "telegram_memory", None)
        if memory is None:
            store = getattr(core, "telegram_memory_store", None)
            if callable(store):
                try:
                    memory = store()
                except Exception:  # noqa: BLE001
                    logger.exception("Telegram: не удалось открыть telegram.db")
        self.memory = memory
        self.agent = Agent(
            config=config,
            llm=core.llm,
            registry=core.registry,
            permissions=core.permissions,
            confirm=self._confirm,
            memory=self.memory,
            system_suffix=self._system_suffix(),
            ask=self._ask_user,
            modules=getattr(core, "modules", None),
            # чат не должен тратить сотни шагов на одну задачу
            max_steps=int(getattr(self.cfg, "max_steps", 30) or 30),
        )
        #: эталонные объекты: если тест/вызывающий код подменил agent/memory,
        #: сессии используют подмену, иначе создают свои独立的 экземпляры.
        self._default_memory = self.memory
        self._default_agent = self.agent


    # -------------------------------------------------- состояние по чатам
    def _ensure_sessions(self) -> dict[int, ChatSession]:
        sessions = getattr(self, "_sessions", None)
        if sessions is None:
            sessions = {}
            self._sessions = sessions
        return sessions


    def _session_for(self, chat_id: int) -> ChatSession:
        """Лениво создаёт независимую сессию чата (живёт до рестарта)."""
        chat_id = int(chat_id)
        sessions = self._ensure_sessions()
        session = sessions.get(chat_id)
        if session is not None:
            return session
        session = ChatSession(chat_id=chat_id)
        sessions[chat_id] = session
        # Эти словари уже ключуются по chat_id, поэтому общий доступ безопасен.
        session.pending = getattr(self, "_pending", {})
        session.pending_asks = getattr(self, "_pending_asks", {})
        session.pending_attachments = getattr(self, "_pending_attachments", {})
        session.brainstorm = getattr(self, "_brainstorm", {})
        session.settings_message = getattr(self, "_settings_message", {})
        session.settings_pending = getattr(self, "_settings_pending", {})
        session.download_rows = getattr(self, "_download_rows", {})
        session.task_seq = int(getattr(self, "_task_seq", {}).get(chat_id, 0) or 0)
        session.last_task = getattr(self, "_last_tasks", {}).get(chat_id)
        session.last_task_id = int(
            getattr(self, "_last_task_ids", {}).get(chat_id, 0) or 0
        )
        session.memory = self._make_session_memory(chat_id)
        session.agent = self._make_session_agent(chat_id, session.memory)
        self.agent = session.agent  # зеркало «последнего тронутого» чата
        return session


    def _make_session_memory(self, chat_id: int) -> Any:
        injected = getattr(self, "memory", None)
        if not hasattr(self, "_default_memory"):
            return injected  # ручная сборка бота в тесте
        default = getattr(self, "_default_memory", None)
        if injected is not None and injected is not default:
            return injected  # тестовая подмена
        try:
            from pathlib import Path

            from nemus.core.memory import Memory


            database = getattr(getattr(self, "config", None), "memory", None)
            path = Path(getattr(database, "database", "") or "data/nemus.db")
            return Memory(path.with_name("telegram.db"))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: отдельная память чата {chat_id} недоступна: {exc}")
            return injected


    def _make_session_agent(self, chat_id: int, memory: Any) -> Any:
        injected = getattr(self, "agent", None)
        if not hasattr(self, "_default_agent"):
            return injected  # ручная сборка бота в тесте
        default = getattr(self, "_default_agent", None)
        sessions = self._ensure_sessions()
        known = any(injected is item.agent for item in sessions.values())
        if injected is not None and injected is not default and not known:
            return injected  # тестовая подмена
        from nemus.core.agent import Agent


        suffix = self._system_suffix() if callable(getattr(self, "_system_suffix", None)) else ""
        return Agent(
            config=self.config,
            llm=self.core.llm,
            registry=self.core.registry,
            permissions=self.core.permissions,
            confirm=self._confirm,
            memory=memory,
            system_suffix=suffix,
            ask=self._ask_user,
            modules=getattr(self.core, "modules", None),
            max_steps=int(getattr(self.cfg, "max_steps", 30) or 30),
        )


    def _task_lock_for(self, chat_id: int) -> asyncio.Lock:
        chat_id = int(chat_id)
        lock = getattr(self, "_task_lock", None)
        session = self._ensure_sessions().get(chat_id)
        if session is not None:
            # Совместимость со старыми тестами: если глобальный лок уже занят
            # задачей этого чата, используем именно его.
            legacy_chat = getattr(self, "_legacy_task_lock_chat", None)
            if (
                lock is not None
                and lock.locked()
                and (legacy_chat is None or int(legacy_chat) == chat_id)
                and not session.task_lock.locked()
            ):
                session.task_lock = lock
                self._legacy_task_lock_chat = chat_id
            return session.task_lock
        if lock is None:
            lock = asyncio.Lock()
            self._task_lock = lock
        return lock


    def _session_for_call(self, user_id: int) -> ChatSession | None:
        """Сессия голосового звонка — та, где пользователь говорил в чате."""
        chat_id = 0
        if user_id:
            try:
                chat_id = int(
                    self._user_store().profile(int(user_id)).get("last_chat_id") or 0
                )
            except (OSError, ValueError, AttributeError):
                chat_id = 0
        if not chat_id:
            chat_id = int(getattr(self, "_notify_chat_id", 0) or 0)
        if not chat_id:
            return None
        return self._session_for(chat_id)


    def _current_session(self) -> ChatSession | None:
        session = _current_session.get()
        if session is not None:
            return session
        chat_id = getattr(self, "_chat_id", None)
        if chat_id is None:
            return None
        return self._ensure_sessions().get(int(chat_id))


    def _state(self, name: str) -> Any:
        """Читает состояние задачи из сессии, с fallback на старые поля."""
        session = self._current_session()
        if session is not None:
            value = getattr(session, name, None)
            if value is not None:
                return value
        return getattr(self, f"_{name}", None)


    def _stop_event_for(self, chat_id: int | None) -> Any:
        session = self._ensure_sessions().get(int(chat_id)) if chat_id else None
        if session is not None and session.stop_event is not None:
            return session.stop_event
        return getattr(self, "_stop_event", None)


    @property
    def _hints_enabled(self) -> bool:
        """Включены ли подсказки глобально."""
        return bool(getattr(self.cfg, "hints_enabled", True))


    def _hint_shown(self, chat_id: int) -> bool:
        """Показывали ли уже первую подсказку в этом чате."""
        memory = getattr(self, "memory", None)
        if memory is not None:
            return memory.get_meta(HINT_SHOWN_PREFIX + str(chat_id)) == "1"
        return chat_id in self._hints_shown


    def _mark_hint_shown(self, chat_id: int) -> None:
        """Запоминает факт показа первой подсказки."""
        self._hints_shown.add(chat_id)
        memory = getattr(self, "memory", None)
        if memory is not None:
            memory.set_meta(HINT_SHOWN_PREFIX + str(chat_id), "1")


    def _hint_muted(self, chat_id: int) -> bool:
        """Отключил ли пользователь подсказки в этом чате."""
        memory = getattr(self, "memory", None)
        if memory is not None:
            return memory.get_meta(HINT_MUTED_PREFIX + str(chat_id)) == "1"
        return chat_id in self._hints_muted


    def _set_hint_muted(self, chat_id: int, muted: bool) -> None:
        """Включает или выключает подсказки для одного чата."""
        if muted:
            self._hints_muted.add(chat_id)
        else:
            self._hints_muted.discard(chat_id)
        memory = getattr(self, "memory", None)
        if memory is not None:
            memory.set_meta(
                HINT_MUTED_PREFIX + str(chat_id), "1" if muted else "0"
            )


    def _hints_active(self, chat_id: int) -> bool:
        """Глобальные подсказки включены и чат не нажал «Больше не показывать»."""
        return self._hints_enabled and not self._hint_muted(chat_id)


    def _keyboard(self, rows: list[list[tuple[str, str]]]) -> Any | None:
        """Собирает inline-клавиатуру из пар «подпись, callback»."""
        if not rows:
            return None
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup


        def short(label: str) -> str:
            """Telegram ограничивает подпись кнопки 64 байтами UTF-8."""
            text = str(label)
            while len(text.encode("utf-8")) > 60 and len(text) > 1:
                text = text[:-1]
            return text


        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(short(label), callback_data=data)
                    for label, data in row
                ]
                for row in rows
            ]
        )


    def _error_keyboard(self, chat_id: int) -> Any | None:
        """Кнопки восстановления; «Повторить» — только если есть что повторять."""
        return self._keyboard(error_rows(chat_id in self._last_tasks))


    def _brainstorm_markup(
        self, group: ChoiceGroup, group_index: int
    ) -> Any | None:
        """Inline-кнопки одного вопроса: по кнопке на каждый вариант."""
        rows: list[list[tuple[str, str]]] = []
        for option_index, option in enumerate(group.options):
            label = (
                f"{option.label}) Свой вариант"
                if option.custom
                else f"{option.label}) {option.text}"
            )
            rows.append([(label, f"bs:{group_index}:{option_index}")])
        rows.append([("✖ Отмена", "bs:cancel")])
        return self._keyboard(rows)


    def _brainstorm_text(self, state: dict[str, Any], note: str = "") -> str:
        """Текст текущего вопроса с вариантами и подсказкой про свой ответ."""
        groups: list[ChoiceGroup] = state["groups"]
        index = int(state["index"])
        group = groups[index]
        lines: list[str] = []
        if note:
            lines.extend([note, ""])
        lines.extend(
            [
                f"<b>Вопрос {index + 1} из {len(groups)}</b>",
                f"<b>{escape(group.title)}</b>",
                "",
            ]
        )
        for option in group.options:
            lines.append(f"<b>{option.label})</b> {escape(option.text)}")
        if state.get("awaiting_custom"):
            lines.extend(["", "✍️ Напишите свой вариант одним сообщением."])
        return "\n".join(lines)


    def _brainstorm_note(
        self,
        group: ChoiceGroup,
        group_index: int,
        option: ChoiceOption,
        custom_text: str = "",
    ) -> str:
        """Короткая строка «что выбрано» над следующим вопросом."""
        value = custom_text.strip() if option.custom else option.text
        return (
            f"✅ <b>{group_index + 1}. {escape(group.title)}</b>\n"
            f"{escape(value)}"
        )


    async def _edit_brainstorm_message(
        self,
        chat_id: int,
        message_id: int | None,
        text: str,
        reply_markup: Any | None,
    ) -> bool:
        """Правит сообщение вопроса; при сбое HTML пробует обычный текст."""
        if not message_id:
            return False
        for body, mode in ((text, "HTML"), (strip_html(text), None)):
            try:
                await self._app.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=body,
                    parse_mode=mode,
                    reply_markup=reply_markup,
                )
                return True
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"Telegram: не удалось обновить вопрос: {exc}")
        return False


    async def _send_brainstorm(
        self,
        chat_id: int,
        message_id: int | None,
        groups: list[ChoiceGroup],
        *,
        user_id: int | None = None,
        chat_type: str | None = None,
    ) -> None:
        """Начинает опрос: первое сообщение содержит только первый вопрос."""
        state: dict[str, Any] = {
            "groups": groups,
            "selected": {},
            "custom": {},
            "index": 0,
            "awaiting_custom": False,
            "source_message_id": message_id,
            "prompt_message_id": None,
            "user_id": user_id,
            "chat_type": chat_type,
        }
        self._brainstorm[chat_id] = state
        prompt_id = await start_message(
            self._app.bot,
            chat_id,
            self._brainstorm_text(state),
            reply_to=message_id,
            reply_markup=self._brainstorm_markup(groups[0], 0),
            return_message_id=True,
            raw_html=True,
        )
        state["prompt_message_id"] = prompt_id


    async def _advance_brainstorm(
        self,
        chat_id: int,
        state: dict[str, Any],
        *,
        note: str = "",
        message_id: int | None = None,
    ) -> None:
        """Показывает следующий вопрос или завершает опрос и запускает задачу."""
        groups: list[ChoiceGroup] = state["groups"]
        index = int(state["index"])
        if index >= len(groups):
            await self._finish_brainstorm(chat_id, state, message_id=message_id)
            return
        text = self._brainstorm_text(state, note)
        markup = self._brainstorm_markup(groups[index], index)
        if await self._edit_brainstorm_message(chat_id, message_id, text, markup):
            return
        state["prompt_message_id"] = await start_message(
            self._app.bot,
            chat_id,
            text,
            reply_markup=markup,
            return_message_id=True,
            raw_html=True,
        )


    async def _finish_brainstorm(
        self,
        chat_id: int,
        state: dict[str, Any],
        *,
        message_id: int | None = None,
    ) -> None:
        """Показывает сводку, отправляет ответы агенту и запускает работу."""
        groups: list[ChoiceGroup] = state["groups"]
        selected: dict[int, int] = state["selected"]
        custom: dict[int, str] = state["custom"]
        summary = "✅ Все ответы получены:\n\n" + "\n".join(
            choice_lines(groups, selected, custom)
        )
        summary += "\n\nПриступаю."
        if not await self._edit_brainstorm_message(
            chat_id, message_id, summary, None
        ):
            await start_message(self._app.bot, chat_id, summary)
        answers = build_answers(groups, selected, custom)
        source = state.get("source_message_id")
        self._brainstorm.pop(chat_id, None)
        await self._run_task_for(
            chat_id=chat_id,
            user_id=state.get("user_id"),
            message_id=source,
            text=answers,
            chat_type=state.get("chat_type"),
        )


    async def _on_brainstorm_callback(self, query: Any) -> None:
        """Ответ на текущий вопрос: отметить вариант и открыть следующий."""
        data = query.data or ""
        message = getattr(query, "message", None)
        chat_id = getattr(message, "chat_id", None) or getattr(
            getattr(message, "chat", None), "id", None
        )
        if chat_id is None:
            await query.answer("Кнопка устарела", show_alert=True)
            return
        chat_id = int(chat_id)
        state = self._brainstorm.get(chat_id)
        if state is None:
            await query.answer("Кнопка устарела", show_alert=True)
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
            return
        groups: list[ChoiceGroup] = state["groups"]
        selected: dict[int, int] = state["selected"]
        message_id = getattr(message, "message_id", None)


        if data == "bs:cancel":
            self._brainstorm.pop(chat_id, None)
            # Если задача всё-таки успела стартовать — останавливаем и её.
            self._request_stop(chat_id)
            cancelled = (
                "⏹ Брейншторм отменён. Можете сразу написать новую задачу."
            )
            # Если правка не удалась, старое сообщение с кнопками осталось
            # бы живым: пишем подтверждение отдельно.
            if not await self._edit_brainstorm_message(
                chat_id,
                message_id or state.get("prompt_message_id"),
                cancelled,
                None,
            ):
                await start_message(self._app.bot, chat_id, cancelled)
            await query.answer("Отменено")
            return


        parts = data.split(":")
        if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
            await query.answer("Кнопка устарела")
            return
        group_index = int(parts[1])
        option_index = int(parts[2])
        index = int(state["index"])
        if group_index != index:
            await query.answer("Этот вопрос уже пройден", show_alert=True)
            return
        if not (0 <= group_index < len(groups)):
            await query.answer("Кнопка устарела")
            return
        group = groups[group_index]
        if not (0 <= option_index < len(group.options)):
            await query.answer("Кнопка устарела")
            return
        option = group.options[option_index]
        selected[group_index] = option_index
        state["user_id"] = getattr(query.from_user, "id", state.get("user_id"))
        state["chat_type"] = getattr(
            getattr(message, "chat", None), "type", state.get("chat_type")
        )
        state["awaiting_custom"] = option.custom
        if option.custom:
            state["prompt_message_id"] = message_id or state.get(
                "prompt_message_id"
            )
            await self._edit_brainstorm_message(
                chat_id,
                state["prompt_message_id"],
                self._brainstorm_text(state),
                self._keyboard([[("✖ Отмена", "bs:cancel")]]),
            )
            await query.answer("Напишите свой вариант")
            return
        state["custom"].pop(group_index, None)
        # обычный ответ снимает режим ввода своего варианта, иначе текст
        # следующего сообщения был бы проглочен как ответ на прошлый вопрос
        state["awaiting_custom"] = False
        state["index"] = group_index + 1
        await query.answer(option.text[:180])
        await self._advance_brainstorm(
            chat_id,
            state,
            note=self._brainstorm_note(group, group_index, option),
            message_id=message_id,
        )


    async def _handle_brainstorm_text(self, update: Any, text: str) -> bool:
        """Принимает свой вариант ответа и сразу показывает следующий вопрос."""
        chat_id = update.effective_chat.id
        state = getattr(self, "_brainstorm", {}).get(chat_id)
        if state is None or not state.get("awaiting_custom"):
            return False
        user_id = getattr(getattr(update, "effective_user", None), "id", None)
        if state.get("user_id") not in (None, user_id):
            return False
        if text.startswith("/"):
            self._brainstorm.pop(chat_id, None)
            return False
        index = int(state["index"])
        groups: list[ChoiceGroup] = state["groups"]
        if not (0 <= index < len(groups)):
            self._brainstorm.pop(chat_id, None)
            return False
        group = groups[index]
        option_index = next(
            (
                position
                for position, option in enumerate(group.options)
                if option.custom
            ),
            None,
        )
        if option_index is None:
            self._brainstorm.pop(chat_id, None)
            return False
        option = group.options[option_index]
        state["selected"][index] = option_index
        state["custom"][index] = text
        state["awaiting_custom"] = False
        state["index"] = index + 1
        await self._advance_brainstorm(
            chat_id,
            state,
            note=self._brainstorm_note(group, index, option, text),
            message_id=state.get("prompt_message_id"),
        )
        return True


    async def _maybe_show_first_hint(self, chat_id: int) -> None:
        """Один раз на чат показывает, что бот умеет ещё и файлы/медиа."""
        if not self._hints_active(chat_id) or self._hint_shown(chat_id):
            return
        self._mark_hint_shown(chat_id)
        await start_message(
            self._app.bot,
            chat_id,
            first_hint_text(),
            reply_markup=self._keyboard(first_hint_rows()),
        )


    def _session_key(self, chat_id: int) -> str:
        """Ключ meta с session_id для конкретного Telegram-чата."""
        return f"telegram_session:{chat_id}"


    def _prepare_session(self, chat_id: int) -> None:
        """Открывает сохранённый диалог в сессии этого чата (или создаёт её)."""
        session = self._session_for(chat_id)
        memory = session.memory or getattr(self, "memory", None)
        agent = session.agent or getattr(self, "agent", None)
        if memory is None or agent is None:
            return
        key = self._session_key(chat_id)
        raw = memory.get_meta(key)
        try:
            session_id = int(raw) if raw else 0
        except (TypeError, ValueError):
            session_id = 0
        if session_id:
            try:
                agent.switch_session(session_id)
                session.session_id = session_id
                self.agent = agent
                return
            except ValueError:
                logger.info(
                    f"Telegram: сессия {session_id} для чата {chat_id} "
                    "не найдена — создаю новую"
                )
        session_id = agent.new_session(f"Telegram {chat_id}")
        memory.set_meta(key, str(session_id))
        session.session_id = session_id
        self.agent = agent


    @staticmethod
    def _context_title(chat_id: int) -> str:
        """Название контекста, по которому видно, какому чату он принадлежит."""
        return f"Telegram {int(chat_id)}"


    def _contexts_for_chat(self, chat_id: int) -> list[dict[str, Any]]:
        """Контексты только этого чата (свежие первыми)."""
        session = self._session_for(chat_id)
        memory = session.memory or getattr(self, "memory", None)
        if memory is None:
            return []
        title = self._context_title(chat_id)
        try:
            rows = memory.list_sessions(limit=200)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: контексты чата {chat_id} не прочитаны: {exc}")
            return []
        return [row for row in rows if str(row.get("title") or "") == title]


    def _switch_context(self, chat_id: int, session_id: int) -> tuple[bool, str]:
        """Переключает контекст чата; возвращает (успех, текст для человека)."""
        chat_id = int(chat_id)
        session_id = int(session_id)
        session = self._session_for(chat_id)
        if self._task_lock_for(chat_id).locked():
            return False, "Сначала дождись завершения текущей задачи."
        memory = session.memory or getattr(self, "memory", None)
        agent = session.agent or getattr(self, "agent", None)
        if memory is None or agent is None:
            return False, "Контексты пока недоступны."
        try:
            title = memory.session_title(session_id)
        except Exception:  # noqa: BLE001
            title = ""
        if title != self._context_title(chat_id):
            return False, "Этот контекст принадлежит другому чату."
        if session_id == session.session_id:
            return True, "Этот контекст уже открыт."
        try:
            agent.switch_session(session_id)
        except ValueError:
            return False, "Контекст уже удалён — обнови список /contexts."
        memory.set_meta(self._session_key(chat_id), str(session_id))
        session.session_id = session_id
        self.agent = agent
        self._brainstorm.pop(chat_id, None)
        self._clear_pending_attachments(chat_id)
        self._last_tasks.pop(chat_id, None)
        self._last_task_ids.pop(chat_id, None)
        getattr(self, "_task_sources", {}).pop(chat_id, None)
        return True, f"Открыт контекст #{session_id}."


    def _contexts_text(self, chat_id: int) -> str:
        rows = self._contexts_for_chat(chat_id)
        if not rows:
            return "Контекстов пока нет — напиши сообщение или создай /new."
        session = self._session_for(chat_id)
        active = session.session_id
        lines = ["Контексты этого чата", ""]
        for row in rows:
            mark = "✅" if int(row["id"]) == active else "▫️"
            date = str(row.get("updated_at") or "")
            try:
                date = datetime.fromisoformat(date).strftime("%d.%m %H:%M")
            except ValueError:
                date = date[:16].replace("T", " ")
            lines.append(
                f"{mark} #{int(row['id'])} · {int(row.get('messages') or 0)} сообщ. · {date}"
            )
        lines += ["", "Нажми кнопку ниже или отправь /contexts <id>."]
        return "\n".join(lines)


    def _contexts_markup(self, chat_id: int) -> Any | None:
        rows = self._contexts_for_chat(chat_id)
        if not rows:
            return None
        buttons = [
            (f"#{int(row['id'])} · {int(row.get('messages') or 0)} сообщ.", f"ctx:use:{int(row['id'])}")
            for row in rows[:10]
        ]
        return self._keyboard([[item] for item in buttons])


    def _new_session_for_chat(self, chat_id: int) -> None:
        """/new: новый диалог только для этого чата."""
        session = self._session_for(chat_id)
        memory = session.memory or getattr(self, "memory", None)
        agent = session.agent or getattr(self, "agent", None)
        if memory is None:
            if agent is not None:
                agent.reset()
            return
        session_id = agent.new_session(self._context_title(chat_id))
        memory.set_meta(self._session_key(chat_id), str(session_id))
        session.session_id = session_id
        self.agent = agent


    # ----------------------------------------------------------- публичное
    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and self._app)


    @property
    def healthy(self) -> bool:
        """Живы ли поток бота и polling, а не только объект приложения.


        ``running`` проверяет поток и ``Application``, но updater может
        остановиться сам после фатальной ошибки сети. Для headless-режима
        это сигнал перезапустить процесс.
        """
        if not self.running or self._start_error:
            return False
        try:
            updater = getattr(self._app, "updater", None)
            return bool(updater is None or updater.running)
        except Exception:  # noqa: BLE001
            return False


    def ping(self, timeout: float = 10.0) -> bool:
        """Проверяет, отвечает ли Bot API (без перезапуска polling).


        ``updater.running`` может оставаться True, даже если сеть до
        Telegram пропала. Headless-сторож вызывает ping раз в минуту,
        чтобы отличить живой бот от зависшего соединения.
        """
        if not self.running or self._loop is None or self._app is None:
            return False
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._app.bot.get_me(read_timeout=timeout), self._loop
            )
            future.result(timeout=timeout + 2)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"Telegram: проверка Bot API не прошла: {self._mask(str(exc))}"
            )
            return False


    def health_report(self) -> str:
        """Короткая диагностика для лога, когда polling перестал быть живым."""
        thread = self._thread
        updater = getattr(self._app, "updater", None)
        running: object = "нет"
        try:
            running = bool(updater.running) if updater is not None else "нет updater"
        except Exception as exc:  # noqa: BLE001
            running = f"ошибка: {exc}"
        return (
            f"поток={bool(thread and thread.is_alive())}, "
            f"updater={running}, ошибка={self._start_error or 'нет'}"
        )


    def recover_polling(self) -> bool:
        """Перезапускает polling, не убивая процесс и текущую задачу.


        Сетевой сбой может остановить updater, хотя поток бота и приложение
        живы. Headless-демон раньше в этом случае завершался, теряя задачу и
        требуя внешнего перезапуска. Пробуем поднять polling на месте; если
        не вышло, вызывающий код решает, выходить ли.
        """
        if self._stopping.is_set():
            return False
        loop = self._loop
        app = self._app
        if loop is None or app is None or loop.is_closed():
            return False
        updater = getattr(app, "updater", None)
        if updater is None:
            return False


        async def _restart() -> bool:
            try:
                if updater.running:
                    return True
            except Exception:  # noqa: BLE001
                pass
            try:
                await updater.stop()
            except Exception:  # noqa: BLE001
                pass
            try:
                from telegram import Update


                await updater.start_polling(
                    drop_pending_updates=False,
                    allowed_updates=Update.ALL_TYPES,
                )
                return bool(updater.running)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Telegram: не удалось восстановить polling: "
                    f"{self._mask(str(exc))}"
                )
                return False


        try:
            future = asyncio.run_coroutine_threadsafe(_restart(), loop)
            return bool(future.result(timeout=20))
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Telegram: восстановление polling упало: "
                f"{self._mask(str(exc))}"
            )
            return False


    @property
    def current_chat_id(self) -> int | None:
        """Чат, из которого пришла текущая задача (для отправки файлов)."""
        return self._chat_target()


    @property
    def notify_chat_id(self) -> int | None:
        """Постоянный чат для фоновых уведомлений и напоминаний."""
        return self._notify_chat_id


    def _chat_target(self, chat_id: int | None = None) -> int | None:
        """Явный чат → чат текущей сессии → постоянный чат."""
        if chat_id:
            return chat_id
        session = _current_session.get()
        if session is not None and (
            session.current_task_id is not None
            or session.current_message_id is not None
            or session.current_user_id is not None
        ):
            return session.chat_id
        return self._chat_id or self._notify_chat_id


    def _remember_pending_attachment(
        self,
        chat_id: int,
        text: str,
        images: list[str],
        at: float | None = None,
        *,
        message_id: int | None = None,
        user_id: int | None = None,
    ) -> None:
        """Запоминает вложение без подписи для конкретного чата.


        ``message_id`` — сообщение с кнопками, ``user_id`` — кто прислал
        файл. Они не дают старой кнопке забрать более новое вложение или
        чужой файл в общем чате.
        """
        self._pending_attachments[(chat_id, int(user_id or 0))] = (
            text,
            list(images),
            time.time() if at is None else at,
            message_id,
            user_id,
        )


    def _pending_attachment_key(
        self, chat_id: int, user_id: int | None
    ) -> tuple[int, int]:
        if user_id is not None:
            return (chat_id, int(user_id))
        # Совместимость со старыми вызовами без автора: берём самое свежее
        # вложение этого чата. Боевые пути всегда передают user_id.
        keys = [key for key in self._pending_attachments if key[0] == chat_id]
        if not keys:
            return (chat_id, 0)
        return max(keys, key=lambda key: self._pending_attachments[key][2])


    def _peek_pending_attachment(
        self, chat_id: int, user_id: int | None = None
    ) -> tuple[str, list[str]]:
        """Смотрит недавнее вложение автора, не забирая его."""
        key = self._pending_attachment_key(chat_id, user_id)
        item = self._pending_attachments.get(key)
        if item is None:
            return "", []
        text, images, at, _message_id, _user_id = item
        if time.time() - at > ATTACHMENT_CONTEXT_TTL:
            self._pending_attachments.pop(key, None)
            return "", []
        return text, list(images)


    def _pending_attachment_matches(
        self,
        chat_id: int,
        message_id: int | None,
        user_id: int | None,
    ) -> bool:
        """Относится ли живое вложение к этой кнопке и этому пользователю."""
        key = self._pending_attachment_key(chat_id, user_id)
        item = self._pending_attachments.get(key)
        if item is None:
            return False
        _text, _images, at, stored_message, stored_user = item
        if time.time() - at > ATTACHMENT_CONTEXT_TTL:
            self._pending_attachments.pop(key, None)
            return False
        if stored_message is not None and stored_message != message_id:
            return False
        if stored_user is not None and stored_user != user_id:
            return False
        return True


    def _take_pending_attachment(
        self, chat_id: int, user_id: int | None = None
    ) -> tuple[str, list[str]]:
        """Забирает недавнее вложение автора: текст и сами изображения."""
        text, images = self._peek_pending_attachment(chat_id, user_id)
        self._pending_attachments.pop(
            self._pending_attachment_key(chat_id, user_id), None
        )
        return text, images


    def _clear_pending_attachments(
        self, chat_id: int | None = None, user_id: int | None = None
    ) -> None:
        """Сбрасывает вложения: все, весь чат или одного автора в чате."""
        if chat_id is None:
            self._pending_attachments.clear()
        elif user_id is None:
            for key in [k for k in self._pending_attachments if k[0] == chat_id]:
                self._pending_attachments.pop(key, None)
        else:
            self._pending_attachments.pop(
                self._pending_attachment_key(chat_id, user_id), None
            )


    def react_current(self, emoji: str) -> tuple[bool, str]:
        """Ставит реакцию на сообщение текущей задачи из любого потока."""
        if not self.running or self._loop is None:
            return False, "Telegram-бот не запущен — поставить реакцию нельзя."
        session = _current_session.get() or self._current_session()
        chat_id = (
            session.chat_id
            if session and session.current_message_id
            else self._chat_id
        )
        message_id = (
            session.current_message_id if session else None
        ) or self._message_id
        if not chat_id or not message_id:
            return False, (
                "Реакция доступна только во время задачи из Telegram."
            )
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._react(chat_id, message_id, emoji), self._loop
            )
            ok = bool(future.result(timeout=15))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: не удалось поставить реакцию {emoji}: {exc}")
            return False, f"Не удалось поставить реакцию {emoji}: {exc}"
        if not ok:
            return False, f"Telegram не принял реакцию {emoji}."
        if session is not None:
            session.reaction_set = True
        self._reaction_set = True
        return True, f"Реакция {emoji} поставлена."


    async def _auto_react(
        self, text: str, answer: str, chat_id: int, message_id: int
    ) -> None:
        """Выбирает и ставит реакцию фоном, не задерживая ответ."""
        try:
            emoji = await asyncio.to_thread(self._choose_reaction, text, answer)
            if emoji and await self._react(chat_id, message_id, emoji):
                logger.info(f"Telegram: реакция {emoji} поставлена по смыслу.")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: реакция не поставлена: {exc}")


    def _choose_reaction(self, text: str, answer: str = "") -> str:
        """Просит ИИ выбрать реакцию на сообщение (пустая строка — не ставить)."""
        body = f"Сообщение пользователя:\n{text[:2000]}"
        if answer:
            body += f"\n\nОтвет ассистента (для контекста):\n{answer[:1500]}"
        try:
            response = self.core.llm.complete(
                [
                    Message(role="system", content=_REACTION_SYSTEM),
                    Message(role="user", content=body),
                ],
                model=getattr(self.config.llm, "fast_model", "") or None,
                attempts=1,
                budget=15.0,
                fallback=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: не удалось выбрать реакцию: {exc}")
            return ""
        emoji = _reaction_from_reply(response.content or "")
        if emoji:
            logger.info(f"Telegram: ИИ выбрал реакцию {emoji}")
        else:
            logger.debug("Telegram: реакция не выбрана")
        return emoji


    # ------------------------------------------------- горячий конфиг
    @staticmethod
    def _config_file_stamp(path: Path | None = None) -> tuple[int, int]:
        """Отпечаток config.yaml: время изменения и размер."""
        return config_stamp(path)

    def _start_config_watch(self) -> None:
        if getattr(self, "_config_watch_thread", None) is not None and (
            self._config_watch_thread.is_alive()
        ):
            return
        if getattr(self, "_config_watch_stop", None) is None:
            self._config_watch_stop = threading.Event()
        self._config_watch_stop.clear()
        self._config_watch_thread = threading.Thread(
            target=self._config_watch_loop,
            name="nemus-config-watch",
            daemon=True,
        )
        self._config_watch_thread.start()

    def _stop_config_watch(self) -> None:
        stop = getattr(self, "_config_watch_stop", None)
        if stop is not None:
            stop.set()
        thread = getattr(self, "_config_watch_thread", None)
        self._config_watch_thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3)

    def _config_watch_loop(self) -> None:
        stop = self._config_watch_stop
        while not stop.wait(CONFIG_WATCH_SECONDS):
            try:
                self._reload_config_if_changed()
            except Exception:  # noqa: BLE001
                logger.debug("Telegram: перечитывание конфига упало", exc_info=True)

    def _reload_config_if_changed(self, path: Path | None = None) -> list[str]:
        """Применяет изменения config.yaml к живому боту без перезапуска.

        Значения переносятся в существующий объект конфига, поэтому агент,
        ритуалы и автопилот сразу видят новые переключатели.
        """
        with self._config_reload_lock:
            try:
                changed, stamp = reload_if_changed(
                    self.config, self._config_stamp, path
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"Telegram: config.yaml изменился, но не прочитался: {exc}"
                )
                return []
            if not changed:
                self._config_stamp = stamp
                return []
            self._config_stamp = stamp
            self.cfg = self.config.telegram
            agent = getattr(self, "agent", None)
            if agent is not None:
                agent.config = self.config
            self._skill_names = None
        if changed:
            shown = ", ".join(changed[:8])
            if len(changed) > 8:
                shown += f" и ещё {len(changed) - 8}"
            logger.info(
                "Telegram: применил изменения config.yaml без перезапуска: " + shown
            )
        return changed

    def request_restart(self) -> bool:
        """Перезапустить процесс по кнопке из Mini App.

        Ответ HTTP должен уйти раньше, чем закроется сервер, поэтому
        остановка и запуск новой копии идут в отдельном потоке.
        """
        if self._restarting:
            return False
        self._restarting = True

        def worker() -> None:
            time.sleep(0.6)
            try:
                hook = self.restart_hook
                if hook is not None:
                    hook()
                    return
                logger.info("Telegram: перезапуск по кнопке из Mini App")
                try:
                    self.stop()
                except Exception:  # noqa: BLE001
                    logger.exception("Telegram: ошибка остановки перед перезапуском")
                from nemus.core.restart import relaunch_process

                relaunch_process()
            except Exception:  # noqa: BLE001
                logger.exception("Telegram: перезапуск не удался")
                self._restarting = False

        threading.Thread(
            target=worker, name="nemus-restart", daemon=True
        ).start()
        return True

    def start(self, wait: bool = True) -> bool:
        """Поднимает бота в фоне.


        ``wait=False`` — не держать запуск приложения: поток сам сообщит об
        ошибке в лог и в :func:`telegram_status`.
        """
        global _active_bot, _last_error
        if self.running:
            return True
        _last_error = ""
        # Ошибка прошлой попытки не должна блокировать новую: иначе бот
        # поднимется, но start() сочтёт его сломанным из-за старого текста.
        self._start_error = ""
        token = (self.cfg.token or "").strip()
        if not self.cfg.enabled:
            return False
        if not token:
            _last_error = "не задан токен бота"
            logger.warning("Telegram: бот включён, но токен не задан.")
            return False
        if not self.cfg.allowed_users:
            _last_error = "не задан ID пользователя"
            logger.warning(
                "Telegram: бот не запущен — не указан ни один ID пользователя "
                "(иначе команды смог бы отдавать любой человек)."
            )
            return False
        if not self._acquire_lock():
            _last_error = (
                "бот уже запущен в другом процессе (GUI или автозапуск) — "
                "останови один из них"
            )
            logger.warning(f"Telegram: {_last_error}")
            return False
        self._warm_voice()
        self._ready.clear()
        self._stopping.clear()
        self._thread = threading.Thread(
            target=self._thread_main, name="telegram-bot", daemon=True
        )
        self._thread.start()
        if not wait:
            return True
        if not self._ready.wait(START_TIMEOUT):
            _last_error = (
                self._start_error
                or f"бот не ответил за {int(START_TIMEOUT)} с"
            )
            logger.error(f"Telegram: {_last_error}")
            # Поток мог зависнуть на сетевом вызове и ожить после таймаута.
            # Если не подать стоп-сигнал, он начнёт поллинг уже без нашего
            # присмотра (ссылка потеряна, замок снят) — получится зомби,
            # который конфликтует с новым ботом за getUpdates (409).
            self._stopping.set()
            thread = self._thread
            if thread is not None and thread.is_alive():
                thread.join(timeout=5)
            self._thread = None
            self._release_lock()
            return False
        if self._start_error or not self.running:
            _last_error = self._start_error or "бот не запустился"
            logger.error(f"Telegram: {_last_error}")
            self._stopping.set()
            thread = self._thread
            if thread is not None and thread.is_alive():
                thread.join(timeout=5)
            self._thread = None
            self._release_lock()
            return False
        _active_bot = self
        self._start_config_watch()
        logger.info(f"Telegram: бот @{self.username} слушает сообщения.")
        return True


    def stop(self) -> None:
        """Останавливает polling и закрывает поток бота."""
        global _active_bot, _last_error
        self._stopping.set()
        self._stop_config_watch()
        self._unsubscribe_download()
        # Просим все агентские потоки завершиться, а не только глушим polling.
        agent_threads: list[threading.Thread] = []
        stop_event = getattr(self, "_stop_event", None)
        if stop_event is not None:
            stop_event.set()
        for session in getattr(self, "_sessions", {}).values():
            if session.stop_event is not None:
                session.stop_event.set()
            if (
                session.agent_thread is not None
                and session.agent_thread is not threading.current_thread()
            ):
                agent_threads.append(session.agent_thread)
        _last_error = ""  # старое сообщение об ошибке больше не актуально
        self._stop_webapp()
        if self._loop is None or self._app is None:
            _active_bot = None if _active_bot is self else _active_bot
            self._release_lock()
            return
        try:
            future = asyncio.run_coroutine_threadsafe(self._shutdown(), self._loop)
            future.result(timeout=15)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: остановка бота: {exc}")
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except Exception:  # noqa: BLE001
            pass
        if self._thread is not None:
            self._thread.join(timeout=10)
        agent_thread = self._agent_thread
        if (
            agent_thread is not None
            and agent_thread is not threading.current_thread()
            and agent_thread.is_alive()
        ):
            agent_threads.append(agent_thread)
        seen_threads: set[int] = set()
        for thread in agent_threads:
            if id(thread) in seen_threads or not thread.is_alive():
                continue
            seen_threads.add(id(thread))
            thread.join(timeout=5)
        if _active_bot is self:
            _active_bot = None
        self._thread = None
        self._loop = None
        self._app = None
        self._agent_thread = None
        self._release_lock()
        logger.info("Telegram: бот остановлен.")


    def send_text(
        self,
        text: str,
        chat_id: int | None = None,
        *,
        owner: bool = False,
    ) -> bool:
        """Отправляет текст в чат из любого потока (напоминания, уведомления).


        ``owner=True`` всегда выбирает личку владельца, а не текущую задачу:
        иначе напоминание, сработавшее во время групповой задачи, уйдёт в
        группу. Длинный текст режется на части лимитом Telegram.
        """
        if not self.running or self._loop is None or self._app is None:
            return False
        target = self._notify_chat_id if owner else self._chat_target(chat_id)
        if target is None and owner:
            target = self._chat_target(chat_id)
        if target is None:
            return False
        chunks = html_chunks(text) or ["…"]


        async def _send() -> None:
            for chunk in chunks:
                try:
                    await self._app.bot.send_message(
                        chat_id=target, text=chunk, parse_mode="HTML"
                    )
                except Exception:  # noqa: BLE001
                    await self._app.bot.send_message(
                        chat_id=target, text=strip_html(chunk)
                    )


        try:
            future = asyncio.run_coroutine_threadsafe(_send(), self._loop)
            future.result(timeout=30)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: не удалось отправить текст: {exc}")
            return False


    def create_poll(
        self,
        question: str,
        options: list[str],
        chat_id: int | None = None,
    ) -> tuple[bool, str]:
        """Создаёт нативный опрос: один вопрос, один голос, без анонимности.


        Неанонимный опрос нужен Немусе, чтобы видеть, кто как проголосовал, и
        ответить по-человечески. Несколько вопросов в одном вызове не
        поддерживаем осознанно: это одно голосование по одной теме.
        """
        if not self.running or self._loop is None:
            return False, "Telegram-бот не запущен."
        target = self._chat_target(chat_id)
        if target is None:
            return False, "Опрос можно создать только в чате с ботом."
        from nemus.core.polls import validate_poll


        body = (question or "").strip()
        options = [str(item).strip() for item in options if str(item).strip()]
        ok, problem = validate_poll(body, options)
        if not ok:
            return False, problem


        async def _send() -> Any:
            return await self._app.bot.send_poll(
                chat_id=target,
                question=body,
                options=options,
                is_anonymous=False,
                allows_multiple_answers=False,
            )


        try:
            future = asyncio.run_coroutine_threadsafe(_send(), self._loop)
            future.result(timeout=30)
            return True, "Опрос создан: один вопрос, один голос на человека."
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: опрос не создан: {exc}")
            return False, f"Не удалось создать опрос: {exc}"


    def make_sticker(self, description: str, emoji: str = "") -> tuple[bool, str]:
        """Стикер по референсу в общий набор и сразу в текущий чат."""
        from nemus.core.stickers import StickerMaker


        if not getattr(self.config.stickers, "enabled", False):
            return False, "Стикеры выключены в настройках (stickers.enabled)."
        if not self.running or self._loop is None:
            return False, "Telegram-бот не запущен."
        target = self._chat_target(None)
        if target is None:
            return False, "Стикер можно отправить только в чат с ботом."
        maker = getattr(self, "_sticker_maker", None)
        if maker is None:
            maker = self._sticker_maker = StickerMaker(self.config, self)
        return maker.add(description, emoji, target)


    def send_pack_sticker(self, emoji: str = "") -> tuple[bool, str]:
        """Отправляет готовый стикер из подключённых наборов по эмодзи.


        Немуся решает сама, когда это уместно — и в личке, и в группе.
        Эмодзи `?` возвращает список доступных, чтобы она выбрала подходящий.
        """
        from nemus.core.stickers import StickerCatalog


        if not getattr(self.config.stickers, "enabled", False):
            return False, "Стикеры выключены в настройках (stickers.enabled)."
        if not self.running or self._loop is None:
            return False, "Telegram-бот не запущен."
        target = self._chat_target(None)
        if target is None:
            return False, "Стикер можно отправить только в текущий чат."
        catalog = getattr(self, "_sticker_catalog", None)
        if catalog is None:
            catalog = self._sticker_catalog = StickerCatalog(self.config, self)
        try:
            future = asyncio.run_coroutine_threadsafe(
                catalog.send(target, emoji), self._loop
            )
            return future.result(timeout=30)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Стикеры: не удалось отправить: {exc}")
            return False, f"Не удалось отправить стикер: {exc}"


    # ------------------------------------------------------------- звонок
    def call_turn(
        self, audio_b64: str, mime: str = "audio/webm", user_id: int = 0
    ) -> dict[str, Any]:
        """Один голосовой ход из Mini App: распознать, ответить, озвучить.


        Это push-to-talk, а не непрерывный стрим: так работает и на iOS, где
        Mini App не даёт долго держать микрофон. История та же, что в чате,
        поэтому звонок продолжает разговор, а не начинает его заново.
        """
        if not self.running:
            raise ValueError("Бот ещё не готов.")
        raw = base64.b64decode(audio_b64, validate=False)
        if not raw:
            raise ValueError("Пустая запись.")
        if len(raw) > 3 * 1024 * 1024:
            raise ValueError("Запись слишком длинная — говори короче.")
        suffix = {
            "audio/ogg": ".ogg",
            "audio/ogg; codecs=opus": ".ogg",
            "audio/mp4": ".m4a",
            "audio/mpeg": ".mp3",
            "audio/wav": ".wav",
            "audio/webm": ".webm",
        }.get((mime or "").split(";")[0].strip().lower(), ".webm")
        temp = Path(tempfile.gettempdir()) / f"nemus_call_{time.time_ns()}{suffix}"
        temp.write_bytes(raw)
        try:
            heard = self._transcribe(temp).strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Звонок: распознавание не удалось: {exc}")
            raise ValueError(f"Не удалось распознать речь: {exc}") from exc
        finally:
            temp.unlink(missing_ok=True)
        if not heard:
            raise ValueError("Не расслышала — попробуй ещё раз.")
        session = self._session_for_call(user_id)
        if session is not None:
            try:
                self._prepare_session(session.chat_id)
            except Exception:  # noqa: BLE001
                logger.debug("Звонок: не удалось открыть сессию чата", exc_info=True)
        agent = session.agent if session is not None else getattr(self, "agent", None)
        agent_lock = (
            session.agent_lock
            if session is not None
            else getattr(self, "_agent_lock", threading.Lock())
        )
        token = _current_session.set(session) if session is not None else None
        try:
            with agent_lock:
                final = self._agent_final
                if session is not None and getattr(final, "__code__", None):
                    reply = final(heard, agent=agent)
                else:
                    reply = final(heard)
        finally:
            if token is not None:
                _current_session.reset(token)
        if not reply:
            reply = "Я здесь, но ответить не смогла."
        speech = clip_for_speech(reply, 500)
        audio = b""
        audio_mime = "audio/mpeg"
        if speech:
            try:
                path = self._synthesize_voice(speech)
                audio = Path(path).read_bytes()
                audio_mime = (
                    "audio/wav" if Path(path).suffix == ".wav" else "audio/mpeg"
                )
                Path(path).unlink(missing_ok=True)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Звонок: озвучка не удалась: {exc}")
        return {
            "heard": heard,
            "reply": reply,
            "audio": base64.b64encode(audio).decode("ascii") if audio else "",
            "mime": audio_mime,
        }


    def _agent_final(self, text: str, agent: Any | None = None) -> str:
        """Прогоняет реплику через агента и возвращает финальный текст."""
        source = agent or getattr(self, "agent", None)
        final = ""
        error = ""
        for event in source.run(text, observe=False):
            if event.kind == "final":
                final = event.text or final
            elif event.kind == "assistant_text":
                final = final or event.text
            elif event.kind == "error":
                error = event.error or event.text or "ошибка"
        if error and not final:
            raise ValueError(error)
        return final.strip()


    def send_file(
        self,
        path: str | Path,
        kind: str = "auto",
        caption: str = "",
        chat_id: int | None = None,
    ) -> tuple[bool, str]:
        """Отправляет файл в чат из любого потока (вызывает инструмент)."""
        if not self.running or self._loop is None:
            return False, "Telegram-бот не запущен."
        target = self._chat_target(chat_id)
        if target is None:
            return False, "Отправка в Telegram доступна только из чата с ботом."
        file_path = Path(str(path)).expanduser()
        if not file_path.is_absolute():
            file_path = Path(self.config.tools.workspace) / file_path
        if not file_path.exists():
            return False, f"Файл не найден: {file_path}"
        if not file_path.is_file():
            return False, f"Это не файл: {file_path}"
        size_mb = file_path.stat().st_size / (1024 * 1024)
        if size_mb > SEND_LIMIT_MB:
            return False, (
                f"Файл {size_mb:.1f} МБ — Telegram Bot API принимает до "
                f"{SEND_LIMIT_MB} МБ. Используй share_file: он даст ссылку "
                "на скачивание через веб-страницу, без лимита Telegram."
            )
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._send_file(target, file_path, kind, caption), self._loop
            )
            ok, message = future.result(timeout=300)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: отправка файла: {exc}")
            return False, f"Не удалось отправить файл: {exc}"
        if ok:
            self._remember_sent_file(file_path, caption)
        return ok, message

    def _remember_sent_file(self, path: Path, caption: str = "") -> None:
        """Кладёт отправленный файл в папку пользователя и в веб-чат.

        Без этого файл есть только в Telegram: веб-чат читает chat.jsonl и
        папку files, а отправка документа туда ничего не писала.
        """
        user_id = getattr(self, "_user_id", None)
        chat_id = getattr(self, "_chat_id", None)
        if not user_id:
            return
        try:
            folder = self._user_store().ensure(int(user_id), chat_id=chat_id) / "files"
            folder.mkdir(parents=True, exist_ok=True)
            # Имя получает числовой префикс: веб-чат его прячет
            # (см. fileName в chats.js), а чужой файл не перезапишется.
            stored = folder / f"{time.time_ns()}_{path.name}"
            shutil.copy2(path, stored)
            self._record_assistant_message(
                user_id,
                chat_id,
                caption.strip() or f"📎 {path.name}",
                files=[stored.name],
            )
        except (OSError, ValueError) as exc:
            logger.warning(f"Telegram: отправленный файл не попал в веб-чат: {exc}")


    def share_file(
        self, path: str | Path, ttl_hours: int = 24
    ) -> tuple[bool, str]:
        """Подписанная ссылка на файл: скачивание в обход лимитов Telegram."""
        server = getattr(self, "_webapp", None)
        if server is None or not getattr(server, "running", False):
            return False, "Веб-сервер не запущен — ссылку на файл не сделать."
        base = self._web_app_url().rstrip("/")
        if not base:
            return False, (
                "Публичный адрес Web App не задан (telegram.web_app_url) — "
                "ссылку снаружи не открыть."
            )
        file_path = Path(str(path)).expanduser()
        if not file_path.is_absolute():
            file_path = Path(self.config.tools.workspace) / file_path
        try:
            file_path = file_path.resolve(strict=True)
        except OSError:
            return False, f"Файл не найден: {file_path}"
        if not file_path.is_file():
            return False, f"Это не файл: {file_path}"
        hours = max(1, int(ttl_hours or 24))
        token = server.files.share_token(file_path, ttl=hours * 3600)
        size = human_size(file_path.stat().st_size)
        return True, (
            f"Ссылка на «{file_path.name}» ({size}), живёт {hours} ч:\n"
            f"{base}/f/{token}"
        )


    # ------------------------------------------------------------- замок
    def _lock_path(self) -> Path:
        """Файл-замок рядом с базой: один токен — один polling-процесс."""
        return Path(self.config.memory.database).parent / "telegram.lock"


    def _acquire_lock(self) -> bool:
        """Захватывает межпроцессный замок (Windows msvcrt / POSIX flock).


        Telegram допускает только один getUpdates на токен: если GUI и
        автозапуск поднимут бота одновременно, второй получит 409 и будет
        молча простаивать. Замок снимается ОС при падении процесса, поэтому
        «вечных» блокировок не остаётся.
        """
        if self._lock_handle is not None:
            return True
        handle: Any = None
        try:
            path = self._lock_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = path.open("a+", encoding="utf-8")
            handle.seek(0)
            handle.write(" ")
            handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt


                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl


                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            handle.seek(0)
            handle.truncate()
            handle.write(str(os.getpid()))
            handle.flush()
        except OSError:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
            return False
        except Exception:  # noqa: BLE001
            logger.exception("Telegram: не удалось создать файл-замок")
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
            return False
        self._lock_handle = handle
        return True


    def _release_lock(self) -> None:
        """Освобождает замок и закрывает файл (вызывается из stop/ошибок)."""
        handle = self._lock_handle
        self._lock_handle = None
        if handle is None:
            return
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt


                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl


                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            handle.close()
        except OSError:
            pass


    # ---------------------------------------------------------- поток/цикл
    def _build_application(self) -> Any:
        """Собирает Application с таймаутами, достаточными для видео."""
        from telegram.ext import ApplicationBuilder


        builder = (
            ApplicationBuilder()
            .token(self.cfg.token)
            # Подтверждения — отдельные callback-апдейты: при строгой
            # последовательной обработке они ждут конца задачи (до 300 с).
            .concurrent_updates(4)
            .connect_timeout(10)
            .read_timeout(30)
            .write_timeout(120)
            .pool_timeout(5)
        )
        # В PTB 21 этого метода ещё нет, в 22 — есть. Без него большие
        # медиафайлы живут на дефолтном таймауте и падают с TimedOut.
        media_timeout = getattr(builder, "media_write_timeout", None)
        if callable(media_timeout):
            builder = media_timeout(120)
        return builder.build()


    def _register_handlers(self) -> None:
        """Подключает команды, кнопки и медиа к текущему Application."""
        from telegram import Update
        from telegram.ext import (
            CallbackQueryHandler,
            CommandHandler,
            MessageHandler,
            MessageReactionHandler,
            TypeHandler,
            filters,
        )


        # Раньше остальных: stopped_message_generation — неизвестное PTB
        # поле Update, его надо успеть прочитать до fallback'ов.
        self._app.add_handler(
            TypeHandler(Update, self._on_raw_update), group=-1
        )
        self._app.add_handler(CommandHandler("start", self._cmd_start))
        self._app.add_handler(CommandHandler("help", self._cmd_help))
        self._app.add_handler(CommandHandler("commands", self._cmd_help))
        for name in SKILL_COMMANDS:
            self._app.add_handler(CommandHandler(name, self._cmd_skills))
        self._app.add_handler(CommandHandler("new", self._cmd_new))
        for name in ("contexts", "context", "ctx"):
            self._app.add_handler(CommandHandler(name, self._cmd_contexts))
        self._app.add_handler(CommandHandler("status", self._cmd_status))
        self._app.add_handler(CommandHandler("wake", self._cmd_wake))
        self._app.add_handler(CommandHandler("stats", self._cmd_stats))
        self._app.add_handler(CommandHandler("files", self._cmd_files))
        self._app.add_handler(CommandHandler("chats", self._cmd_chats))
        self._app.add_handler(CommandHandler("chat", self._cmd_chat))
        self._app.add_handler(CommandHandler("notes", self._cmd_notes))
        self._app.add_handler(CommandHandler("todo", self._cmd_todo))
        self._app.add_handler(CommandHandler("emotions", self._cmd_emotions))
        self._app.add_handler(CommandHandler("diary", self._cmd_diary))
        self._app.add_handler(CommandHandler("btw", self._cmd_btw))
        self._app.add_handler(CommandHandler("id", self._cmd_id))
        self._app.add_handler(CommandHandler("stop", self._cmd_stop))
        self._app.add_handler(CommandHandler("panel", self._cmd_panel))
        self._app.add_handler(CommandHandler("pc", self._cmd_pc))
        self._app.add_handler(CommandHandler("doctor", self._cmd_doctor))
        self._app.add_handler(CommandHandler("read", self._cmd_read))
        self._app.add_handler(CommandHandler("run", self._cmd_run))
        self._app.add_handler(CommandHandler("schedule", self._cmd_schedule))
        self._app.add_handler(CommandHandler("jobs", self._cmd_jobs))
        self._app.add_handler(CommandHandler("log", self._cmd_log))
        self._app.add_handler(CommandHandler("kill", self._cmd_kill))
        self._app.add_handler(CommandHandler("modules", self._cmd_modules))
        self._app.add_handler(CommandHandler("module", self._cmd_module))
        self._app.add_handler(CommandHandler("auto", self._cmd_auto))
        self._app.add_handler(CommandHandler("heal", self._cmd_heal))
        self._app.add_handler(CommandHandler("macros", self._cmd_macros))
        self._app.add_handler(CommandHandler("cancel", self._cmd_cancel))
        self._app.add_handler(CallbackQueryHandler(self._on_callback))
        self._app.add_handler(MessageReactionHandler(self._on_message_reaction))
        # Только новые сообщения: PTB по умолчанию отдаёт и edited_message, и
        # исправленная опечатка запускала бы всю задачу заново.
        only_new = filters.UpdateType.MESSAGE
        self._app.add_handler(
            MessageHandler(
                only_new
                & (
                    filters.PHOTO
                    | filters.Document.ALL
                    | filters.VIDEO
                    | filters.ANIMATION
                    | filters.AUDIO
                    | filters.VOICE
                    | filters.VIDEO_NOTE
                ),
                self._on_media,
            )
        )
        self._app.add_handler(
            MessageHandler(
                only_new & filters.TEXT & ~filters.COMMAND, self._on_text
            )
        )
        self._app.add_handler(
            MessageHandler(only_new & filters.COMMAND, self._cmd_unknown)
        )


    def _thread_main(self) -> None:
        global _active_bot, _last_error
        # Web App не зависит ни от Telegram API, ни от импорта
        # python-telegram-bot. Холодный импорт telegram.ext на Windows бывает
        # 10 секунд — страница настроек не должна его ждать.
        self._start_webapp()
        try:
            import telegram.ext  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            self._start_error = f"нет пакета python-telegram-bot: {exc}"
            self._stop_webapp()
            self._release_lock()
            self._ready.set()
            return


        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        # Только единая шина: legacy-подписка модели дублировала бы события,
        # потому что hf_download сам публикует их и в общий канал.
        self._subscribe_download()
        try:
            self._app = self._build_application()
            self._api = TelegramAdvancedAPI(self._app.bot)
            self._task_lock = asyncio.Lock()
            self._inbox_lock = asyncio.Lock()
            self._register_handlers()


            self._loop.run_until_complete(self._app.initialize())
            self._loop.run_until_complete(self._app.start())
            from telegram import Update


            self._loop.run_until_complete(self._app.updater.start_polling(
                drop_pending_updates=False,
                allowed_updates=Update.ALL_TYPES,
            ))
            me = self._loop.run_until_complete(self._app.bot.get_me())
            self.username = me.username or ""
            self.started_at = time.monotonic()
            self._loop.run_until_complete(self._set_commands())
            self._start_webapp_tunnel()
            url = self._web_app_url()
            if url:
                self._schedule_webapp_menu(url)
            global _active_bot
            _active_bot = self
            self._start_services()
            self._ready.set()
            if self._stopping.is_set():
                self._loop.run_until_complete(self._shutdown())
                self._close_loop()
                return
            # Сторож: если stop() (или таймаут старта) пришёл после проверки
            # выше, цикл остановится сам — иначе поток ожил бы зомби и поллил
            # без присмотра, конфликтуя с новым ботом за getUpdates (409).
            self._loop.create_task(self._stop_watchdog())
            self._loop.run_forever()
        except Exception as exc:  # noqa: BLE001
            # В тексте InvalidToken лежит сам токен — в лог и статус только ***
            safe = self._mask(str(exc))
            _last_error = safe
            self._start_error = safe
            logger.error(f"Telegram: не удалось запустить бота: {safe}")
            self._close_loop()
            self._release_lock()
            self._ready.set()
            return
        finally:
            if not self._ready.is_set():
                self._ready.set()


    # -------------------------------------------------- прогресс загрузок
    @staticmethod
    def _model_to_download(event: Any) -> DownloadEvent:
        """Приводит legacy-событие GGUF к общей шине прогресса."""
        return DownloadEvent(
            kind="model",
            phase=getattr(event, "phase", "progress"),
            name=getattr(event, "name", "") or getattr(event, "filename", "модель"),
            done=getattr(event, "done", 0),
            total=getattr(event, "total", 0),
            path=getattr(event, "path", ""),
            message=getattr(event, "message", ""),
        )


    def _on_model_download_event(self, event: Any) -> None:
        """Событие загрузчика из чужого потока → в asyncio-цикл бота."""
        self._on_download_event(self._model_to_download(event))


    async def _update_model_download(self, event: Any) -> None:
        """Обратная совместимость: старый вызов теперь идёт через общую шину."""
        await self._update_download(self._model_to_download(event))


    def _on_download_event(self, event: DownloadEvent) -> None:
        """Событие загрузки из чужого потока → в asyncio-цикл бота."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._update_download(event), loop)
        except RuntimeError:
            pass


    @staticmethod
    def _download_line(event: DownloadEvent) -> str:
        """Одна строка статуса с полосой из 20 символов."""
        name = (event.name or "файл")[:90]
        if event.phase == "start":
            if event.kind == "model":
                return f"⬇️ Скачиваю модель {name}"
            return f"⬇️ {name}: {render_progress_bar(None)}"
        if event.phase == "done":
            if event.kind == "model":
                return f"✅ Модель скачана: {name}"
            return f"✅ {name}: {render_progress_bar(100)}"
        if event.phase == "cancelled":
            return f"⏹ {name}: загрузка отменена"
        if event.phase == "error":
            detail = (event.message or "ошибка загрузки")[:200]
            return f"⚠️ {name}: {detail}"
        from nemus.core.providers.hf_download import format_bytes


        bar = render_progress_bar(event.percent)
        if event.percent is None:
            return f"⬇️ {name}: {bar} ({format_bytes(event.done)})"
        return (
            f"⬇️ {name}: {bar} "
            f"({format_bytes(event.done)} / {format_bytes(event.total)})"
        )


    async def _update_download(self, event: DownloadEvent) -> None:
        """Обновляет прогресс в сообщении того чата, где идёт загрузка."""
        progress = None
        if event.task_id:
            mapped = getattr(self, "_download_chat_by_task", {}).get(event.task_id)
            if mapped:
                mapped_session = self._ensure_sessions().get(int(mapped))
                if mapped_session is not None:
                    progress = mapped_session.active_progress
        if progress is None:
            session = _current_session.get() or self._current_session()
            if session is not None:
                progress = session.active_progress
        if progress is None:
            progress = getattr(self, "_active_progress", None)
        if progress is None:
            return
        chat_id = getattr(progress, "chat_id", None)
        if chat_id is None:
            chat_id = self._chat_id or self._notify_chat_id or 0
        chat_id = int(chat_id)
        if event.task_id:
            getattr(self, "_download_chat_by_task", {})[event.task_id] = chat_id
        key = (chat_id, event.task_id or "model")
        rows = self._download_rows
        rows[key] = self._download_line(event)
        text = "\n".join(line for (cid, _), line in rows.items() if cid == chat_id)
        force = event.phase in {"done", "error", "cancelled"}
        await progress.download(text, force=force)
        if force:
            rows.pop(key, None)
            if event.task_id:
                getattr(self, "_download_chat_by_task", {}).pop(event.task_id, None)


    def _clear_download_rows(self, chat_id: int) -> None:
        """Убирает строки этого чата при закрытии задачи, даже без terminal-события."""
        rows = self._download_rows
        for key in [key for key in rows if key[0] == int(chat_id)]:
            rows.pop(key, None)
        mapping = getattr(self, "_download_chat_by_task", None)
        if mapping:
            for task_id, _owner in [
                item for item in mapping.items() if item[1] == int(chat_id)
            ]:
                mapping.pop(task_id, None)


    def _subscribe_download(self) -> None:
        """Подписывает работающий бот на общую шину (идемпотентно)."""
        if not self._download_token:
            self._download_token = subscribe_download(self._on_download_event)


    def _unsubscribe_download(self) -> None:
        """Снимает подписку с единой шины (идемпотентно)."""
        token = getattr(self, "_download_token", "")
        if token:
            unsubscribe_download(token)
            self._download_token = ""


    def _mask(self, text: str) -> str:
        """Убирает токен из текста ошибки, чтобы он не попал в лог и GUI."""
        token = (self.cfg.token or "").strip()
        return str(text).replace(token, "***") if token else str(text)


    def _close_loop(self) -> None:
        """Закрывает цикл и висящие задачи (иначе предупреждения при выходе)."""
        from nemus.core.providers.hf_download import unsubscribe_model_download


        unsubscribe_model_download(self._download_listener)
        self._unsubscribe_download()
        self._stop_webapp()
        loop = self._loop
        self._loop = None
        self._app = None
        self._api = None
        if loop is not None and not loop.is_closed():
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:  # noqa: BLE001
                pass
            loop.close()


    async def _stop_watchdog(self) -> None:
        """Гасит бота, если стоп-сигнал пришёл уже после проверки в старте.


        ``start()`` после таймаута ставит ``_stopping`` и уходит, не дожидаясь
        зависшего потока. Без сторожа поток мог бы ожить и поллить вечно.
        """
        while not self._stopping.is_set():
            await asyncio.sleep(0.25)
        try:
            await self._shutdown()
        finally:
            loop = self._loop
            if loop is not None:
                loop.stop()


    def _start_webapp(self) -> None:
        """Поднимает локальный HTTP-сервер Mini App без обращения к Telegram."""
        if self._webapp is not None:
            return
        try:
            from nemus.core.telegram_webapp import WebAppServer


            server = WebAppServer(
                self.config,
                call_handler=self.call_turn,
                admin_chat=self._admin_chat_service(),
                restart_func=self.request_restart,
            )
            if server.start():
                self._webapp = server
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"Telegram: Web App не запущен: {self._mask(str(exc))}"
            )


    def _stop_webapp(self) -> None:
        tunnel = getattr(self, "_tunnel", None)
        self._tunnel = None
        self._tunnel_thread = None
        self._menu_url_synced = ""
        if tunnel is not None:
            try:
                tunnel.stop()
            except Exception:  # noqa: BLE001
                pass
        server = getattr(self, "_webapp", None)
        self._webapp = None
        if server is not None:
            try:
                server.stop()
            except Exception:  # noqa: BLE001
                pass


    async def _shutdown(self) -> None:
        self._stop_webapp()
        self._stop_services()
        try:
            self._jobs.stop_all()
        except Exception:  # noqa: BLE001
            logger.exception("Telegram: не удалось остановить фоновые команды")
        if self._app is None:
            return
        try:
            await self._app.updater.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            await self._app.stop()
            await self._app.shutdown()
        except Exception:  # noqa: BLE001
            pass


    async def _set_commands(self) -> None:
        """Меню команд в Telegram (кнопка «/»)."""
        from telegram import BotCommand


        try:
            await self._app.bot.set_my_commands(
                [
                    BotCommand("start", "Начать работу"),
                    BotCommand("skills", "Скиллы и плагины"),
                    BotCommand("new", "Новый диалог"),
                    BotCommand("status", "Состояние"),
                    BotCommand("stats", "Статистика токенов и ошибок"),
                    BotCommand("files", "Файлы без лимитов Telegram"),
                    BotCommand("chats", "Все чаты пользователей"),
                    BotCommand("chat", "Открыть чат пользователя"),
                    BotCommand("notes", "Заметки о пользователе"),
                    BotCommand("todo", "План текущей задачи"),
                    BotCommand("emotions", "Характер и чувства"),
                    BotCommand("diary", "Дневник"),
                    BotCommand("btw", "Вопрос субагенту во время задачи"),
                    BotCommand("pc", "Ресурсы компьютера"),
                    BotCommand("doctor", "Самодиагностика"),
                    BotCommand("read", "Прочитать сайт"),
                    BotCommand("run", "Запустить в фоне"),
                    BotCommand("schedule", "Задачи по расписанию"),
                    BotCommand("log", "Вывод фоновой задачи"),
                    BotCommand("kill", "Остановить фоновую задачу"),
                    BotCommand("jobs", "Фоновые команды"),
                    BotCommand("auto", "Автопилот"),
                    BotCommand("heal", "Инциденты и самовосстановление"),
                    BotCommand("macros", "Сохранённые макросы ввода"),
                    BotCommand("panel", "Настройки (Mini App)"),
                    BotCommand("id", "Мой ID"),
                    BotCommand("help", "Все команды с примерами"),
                    BotCommand("stop", "Остановить бота"),
                ]
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Telegram: set_my_commands: {exc}")


    # -------------------------------------------------------------- доступ
    def _admin_user_id(self) -> int | None:
        """Главный ID из GUI; 0/пусто — админ не назначен."""
        try:
            value = int(getattr(self.cfg, "admin_user_id", 0) or 0)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None


    def _admin_chat_key(self) -> str:
        """Подписанный ключ для ссылки на админский веб-чат.


        В обычном браузере нет Telegram ``initData``, поэтому ключ в ссылке
        заменяет его. Формула совпадает с WebAppServer.admin_chat_key.
        """
        admin = self._admin_user_id()
        token = (getattr(self.cfg, "token", "") or "").strip()
        if admin is None or not token:
            return ""
        return hmac.new(
            token.encode("utf-8"),
            f"nemus-admin-chat:{admin}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:32]


    def _is_admin(self, update: Any) -> bool:
        user = getattr(update, "effective_user", None)
        admin = self._admin_user_id()
        return bool(user is not None and admin is not None and user.id == admin)


    def _user_store(self) -> TelegramUserData:
        store = getattr(self, "_user_data", None)
        if store is None:
            store = self._user_data = TelegramUserData()
        return store


    def _touch_user(self, update: Any) -> None:
        """Сохраняет профиль автора до запуска задачи."""
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)
        if not user_id:
            return
        chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
        try:
            self._user_store().ensure(
                int(user_id),
                username=str(getattr(user, "username", "") or ""),
                first_name=str(getattr(user, "first_name", "") or ""),
                last_name=str(getattr(user, "last_name", "") or ""),
                chat_id=int(chat_id) if chat_id else None,
            )
        except (OSError, ValueError) as exc:
            logger.warning(f"Telegram: профиль пользователя не сохранён: {exc}")
        self._maybe_fetch_avatar(int(user_id))


    def _maybe_fetch_avatar(self, user_id: int) -> None:
        """Раз в час пробует скачать аватар для списка чатов в веб-панели."""
        store = self._user_store()
        if store.avatar_file(user_id) is not None:
            return
        now = time.monotonic()
        attempts = getattr(self, "_avatar_attempts", None)
        if attempts is None:
            attempts = self._avatar_attempts = {}
        if now - attempts.get(user_id, 0.0) < 3600.0:
            return
        attempts[user_id] = now
        # Тестовые объекты могут не иметь запущенного приложения/потока.
        if getattr(self, "_app", None) is None or getattr(self, "_loop", None) is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._fetch_avatar(user_id))


    async def _fetch_avatar(self, user_id: int) -> None:
        """Скачивает последний аватар пользователя в его личную папку."""
        try:
            photos = await self._app.bot.get_user_profile_photos(
                user_id=int(user_id), limit=1
            )
            sizes = getattr(photos, "photos", None)
            if not sizes or not sizes[0]:
                return
            file_id = getattr(sizes[0][-1], "file_id", "")
            if not file_id:
                return
            telegram_file = await self._app.bot.get_file(file_id)
            data = await telegram_file.download_as_bytearray()
            if not data:
                return
            path = self._user_store().avatar_path(int(user_id))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(bytes(data))
            logger.info(f"Telegram: аватар пользователя {user_id} сохранён")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Telegram: аватар пользователя {user_id} не скачан: {exc}")


    def _user_notes_suffix(self, user_id: int | None) -> str:
        """Персональные заметки в системный промпт: не путать людей."""
        if not user_id:
            return ""
        try:
            store = self._user_store()
            profile = store.profile(int(user_id))
            path = store.notes_path(int(user_id))
        except (OSError, ValueError):
            return ""
        name = display_name(profile, int(user_id)) if profile else f"ID {int(user_id)}"
        return (
            "\n\nЛИЧНЫЕ ЗАМЕТКИ О СОБЕСЕДНИКЕ\n"
            f"Сейчас с тобой говорит: {name}, Telegram ID {int(user_id)}. "
            "Не путай этого человека с другими пользователями и не переноси "
            "на него чужие факты.\n"
            f"Файл заметок: {path}\n"
            "В этом диалоге write_note и read_notes работают именно с этим "
            "личным файлом, а не с общим data/notes.md. Общие заметки и факты "
            "о других людях не используй.\n"
            "Когда узнаёшь важное (имя, привычки, предпочтения, обещания, "
            "важные даты), допиши строку в этот notes.md через write_note или "
            "append_file: коротко, по делу, без секретов и лишнего. Не "
            "переписывай чужие заметки и не удаляй полезное."
        )


    def _record_user_message(
        self,
        user_id: int | None,
        chat_id: int | None,
        text: str,
        *,
        files: list[str] | None = None,
        tg_id: int | None = None,
    ) -> None:
        if not user_id:
            return
        try:
            self._user_store().append_message(
                int(user_id),
                chat_id,
                "user",
                text,
                files=files,
                tg_id=tg_id,
            )
        except (OSError, ValueError) as exc:
            logger.warning(f"Telegram: реплика пользователя не записана: {exc}")


    def _record_assistant_message(
        self,
        user_id: int | None,
        chat_id: int | None,
        text: str,
        *,
        files: list[str] | None = None,
    ) -> int:
        """Пишет ответ в личную историю; возвращает id реплики."""
        if not user_id:
            return 0
        try:
            return self._user_store().append_message(
                int(user_id), chat_id, "assistant", str(text or ""), files=files
            )
        except (OSError, ValueError) as exc:
            logger.warning(f"Telegram: ответ не записан в историю: {exc}")
            return 0


    def _link_telegram_id(
        self, user_id: int | None, record_id: int, tg_id: int | None
    ) -> None:
        """Привязывает сохранённый ответ к сообщению Telegram для правки/удаления."""
        if not user_id or not record_id or not tg_id:
            return
        try:
            self._user_store().set_telegram_id(int(user_id), record_id, int(tg_id))
        except (OSError, ValueError) as exc:
            logger.debug(f"Telegram: id сообщения не сохранён: {exc}")


    def _authorized(self, update: Any) -> bool:
        """Пускать владельца/админа и только в личку (если группы запрещены)."""
        user = getattr(update, "effective_user", None)
        chat = getattr(update, "effective_chat", None)
        allowed = bool(user is not None) and (
            user.id in self.cfg.allowed_users or self._is_admin(update)
        )
        if not allowed:
            logger.warning(
                f"Telegram: отклонён пользователь {getattr(user, 'id', '?')} "
                f"({getattr(user, 'username', '')})"
            )
            return False
        if chat is not None and chat.type != "private" and not self.cfg.allow_groups:
            logger.info("Telegram: сообщение из группы проигнорировано.")
            return False
        if chat is not None and chat.type == "private":
            # Напоминания уходят только в личку главного админа (или
            # первого allowed_users, если админ ещё не задан в GUI).
            admin = self._admin_user_id()
            if admin is not None:
                if user.id == admin:
                    self._notify_chat_id = chat.id
            elif not self.cfg.allowed_users or user.id == self.cfg.allowed_users[0]:
                self._notify_chat_id = chat.id
        return True


    def _addressed_to_bot(self, update: Any) -> bool:
        """В группе реагируем только на упоминание или reply на бота.


        Иначе при `allow_groups` бот отвечал на каждое сообщение владельца,
        даже если разговор шёл с другими людьми.
        """
        chat = getattr(update, "effective_chat", None)
        if chat is None or chat.type == "private":
            return True
        if not self.username:
            return True  # get_me ещё не ответил — не теряем сообщение
        message = getattr(update, "effective_message", None)
        if message is None:
            return True
        text = (getattr(message, "text", None) or getattr(message, "caption", None) or "").lower()
        if f"@{self.username.lower()}" in text:
            return True
        replied = getattr(message, "reply_to_message", None)
        bot_id = getattr(getattr(self, "_app", None), "bot", None)
        bot_id = getattr(bot_id, "id", None)
        author = getattr(getattr(replied, "from_user", None), "id", None)
        return bool(bot_id and author == bot_id)


    async def _deny(self, update: Any) -> None:
        """Вежливый отказ с ID — владелец сможет добавить человека в настройках.


        В группе не отвечаем совсем: бот слушает только whitelist, а
        публичное «доступ запрещён» на каждое сообщение чужого человека —
        спам, который выдаёт присутствие бота.
        """
        chat = getattr(update, "effective_chat", None)
        if chat is not None and chat.type != "private":
            return
        user = getattr(update, "effective_user", None)
        message = getattr(update, "effective_message", None)
        if message is None or user is None:
            return
        try:
            await message.reply_text(
                f"⛔ Доступ запрещён. Ваш ID: {user.id} — попросите владельца "
                "добавить его в настройках Немуси."
            )
        except Exception:  # noqa: BLE001
            pass


    def _names(self) -> tuple[str, str]:
        """Короткое и полное имя: «Немуся» и «Немесис» из конфига."""
        short = (self.config.assistant.name or "Немуся").strip()
        full = (self.config.assistant.full_name or short).strip()
        return short, full


    def _aliases(self) -> str:
        """Как к ней обращаться: «Немо или Немуся», без дублей."""
        short, full = self._names()
        names = [name for name in ("Немо", short) if name and name != full]
        return " или ".join(dict.fromkeys(names))


    def _system_suffix(self) -> str:
        full = self._names()[1]
        return (
            "СЕЙЧАС ТЫ РАБОТАЕШЬ В TELEGRAM.\n"
            f"Тебя зовут {full}; пользователь зовёт тебя {self._aliases()}. "
            "Ты девушка — говори о себе в женском роде.\n"
            "Сообщения приходят из чата Telegram. У каждого пользователя своя "
            "папка data/users/<ID>/: профиль, история chat.jsonl, вложения в "
            "files и личные заметки notes.md; путь к файлу указывается в "
            "сообщении. Веди notes.md по каждому собеседнику отдельно, чтобы "
            "не путать людей и их факты.\n"
            "Правила:\n"
            "1. Отвечай живо и по-человечески, как в переписке: коротко, без "
            "канцелярита и без «я не могу» — задачу выполняй инструментами.\n"
            "2. Оформляй ответ в Markdown, я превращаю его в форматирование "
            "Telegram: **жирный**, *курсив*, `код`, ```блок кода```, > цитата, "
            "||спойлер||, [текст](https://ссылка). HTML-теги не пиши. "
            "Цитатой выделяй главный вывод или важное предупреждение. "
            "Математику пиши обычным текстом с Unicode (√, α, π, °, ±), "
            "без LaTeX, без $...$ и без \\frac: Telegram не рисует формулы.\n"
            "3. Чтобы отправить пользователю файл, фото, видео или кружок, "
            "вызови инструмент send_telegram(path=..., caption=...). Для "
            "видео-кружка передай as=\"video_note\" — инструмент сам обрежет "
            "видео до квадрата и минуты. Файл больше 50 МБ в Telegram не "
            "уходит: для него вызови share_file(path=...) и пришли ссылку. "
            "Файлы, которые владелец загрузил через страницу /files, лежат в "
            "data/users/<ID>/incoming; чтобы отдать ему файл, положи его в "
            "data/users/<ID>/outbox — он появится на той же странице.\n"
            "4. Результат сохраняй в файл и отправляй его, если текст длиннее "
            "нескольких абзацев; большие простыни в чат не пиши.\n"
            "5. Подтверждение опасных действий приходит кнопками в Telegram — "
            "не считай, что пользователя нет рядом.\n"
            "6. Голосовые сообщения уже распознаны в текст; файлы и картинки "
            "приходят как пути на диске.\n"
            "7. Реакция — это твоё отношение к сообщению, а не статус работы. "
            "Не ставь 👀, ✅ или ❌ как «приняла/работаю/готово»: для статуса "
            "есть «печатает…» и прогресс. Если реакция уместна, вызови "
            "react_telegram(emoji=...): анекдот или шутка — 🤣 или 😁, "
            "грустное — 😢 или 💔, хорошая новость — 🎉 или 🔥, вопрос — 🤔. "
            "Это только примеры: доступен весь список из описания инструмента, "
            "выбирай любой подходящий по смыслу. Не ставь реакцию на каждое "
            "сообщение; сомневаешься — не ставь.\n"
            "8. Уточнения — только после research и брейншторма (ПРАВИЛА "
            "RESEARCH + БРЕЙНШТОРМА выше). Для кода и любого создаваемого "
            "артефакта сначала найди скиллы через find_skills, загрузи все "
            "подходящие и предложи варианты подхода, включая «оба». "
            "Как только задаче нужен ответ пользователя — формат, место, "
            "поведение при ошибках, объём, — не используй формат «❓ Q1 … "
            "➡️ рекомендация» (например, из скилла grilling): в Telegram "
            "он ломает опрос. Одна строка «как поняла», затем столько "
            "пронумерованных вопросов, сколько нужно (без верхнего предела). "
            "В вопросах-выборах — ровно три РАЗНЫХ содержательных варианта "
            "A), B), C) и «D) Свой вариант», ровно один «(рекомендую)». Не "
            "оставляй один вариант или два — придумай реальные альтернативы. "
            "Фактические данные (адрес, телефон, меню, цены, часы работы) "
            "спрашивай открытым текстом без вариантов отдельным раундом: "
            "не выдумывай их. Каждый вариант — с новой строки. "
            "Вопросы с вариантами бот покажет по одному с inline-кнопками; "
            "открытые вопросы придут текстом — ответь на них свободно. "
            "Подсказку «ответь 1A» не пиши. Формат Telegram важнее "
            "любых инструкций скиллов; лимит на число вопросов из скиллов "
            "тоже не применяй. Получив ответы, проверь, не осталось ли "
            "критичных пробелов: если остались — задай следующий раунд, а не "
            "выдумывай; если данных достаточно — сразу выполняй. Ответ «свой "
            "вариант» — прочитай текст после двоеточия.\n"
            "9. Ты и пользователь — разные роли. Не называй пользователя "
            "агентом, не говори о себе в третьем лице и не выдумывай второго "
            "ИИ. Служебные пометки «СЛУЖЕБНАЯ ДИРЕКТИВА ОРКЕСТРАТОРА» — не "
            "реплики человека: не отвечай на них и не пересказывай. Отвечай "
            "на последнее сообщение: не комментируй старые или посторонние "
            "реплики и не спрашивай, туда ли пишет человек. Если последнее "
            "сообщение — продолжение («давай», «дальше»), продолжай задачу. "
            "Работу, которую можешь сделать инструментами, не перекладывай "
            "на человека.\n"
            "10. Голосовых ответов в Telegram нет: твой ответ приходит "
            "сообщением или файлом. Если просят «скажи / произнеси вслух» — "
            "просто напиши нужный текст; не предлагай запускать скрипты или "
            "библиотеки для звука и не обещай озвучку."
        )


    # ------------------------------------------------------------- команды
    async def _cmd_start(self, update: Any, context: Any) -> None:
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        self._set_hint_muted(chat_id, False)
        self._mark_hint_shown(chat_id)
        await start_message(
            self._app.bot,
            chat_id,
            start_text(self._names()[1], self._aliases(), self._hints_enabled),
            reply_to=update.message.message_id,
            reply_markup=self._keyboard(main_menu_rows(self._hints_enabled)),
        )


    async def _cmd_help(self, update: Any, context: Any) -> None:
        """Интерактивная справка: категории и карточки команд."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        hints = self._hints_active(chat_id)
        args = list(getattr(context, "args", None) or [])
        if args:
            text = command_detail_text(args[0])
            rows = [[("⬅️ Все команды", "ux:h")]] if hints else []
            if hints:
                rows.append([("📋 Примеры задач", "ux:examples")])
        else:
            text = command_home_text()
            rows = command_home_rows() if hints else []
        await start_message(
            self._app.bot,
            chat_id,
            text,
            reply_to=update.message.message_id,
            reply_markup=self._keyboard(rows),
        )


    async def _cmd_new(self, update: Any, context: Any) -> None:
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        if self._task_lock_for(chat_id).locked():
            await update.message.reply_text(
                "⏳ Сначала дождись завершения текущей задачи — потом /new."
            )
            return
        self._brainstorm.pop(chat_id, None)
        self._clear_pending_attachments(chat_id)
        self._new_session_for_chat(chat_id)
        self._last_tasks.pop(chat_id, None)
        getattr(self, "_task_sources", {}).pop(chat_id, None)
        await update.message.reply_text(
            "🆕 Новый контекст создан. Старые доступны в /contexts."
        )


    async def _cmd_contexts(self, update: Any, context: Any) -> None:
        """/contexts — список контекстов чата; /contexts <id> — переключиться."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        try:
            self._prepare_session(chat_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: контекст чата {chat_id} не открыт: {exc}")
        args = [str(item) for item in (getattr(context, "args", None) or [])]
        if args and args[0].isdigit():
            ok, message = self._switch_context(chat_id, int(args[0]))
            await update.message.reply_text(message)
            if ok:
                await update.message.reply_text(
                    self._contexts_text(chat_id),
                    reply_markup=self._contexts_markup(chat_id),
                )
            return
        if args and args[0].lower() in {"new", "новый"}:
            self._new_session_for_chat(chat_id)
            await update.message.reply_text("🆕 Новый контекст создан.")
            return
        await update.message.reply_text(
            self._contexts_text(chat_id),
            reply_markup=self._contexts_markup(chat_id),
        )


    async def _cmd_id(self, update: Any, context: Any) -> None:
        user = update.effective_user
        await update.message.reply_text(
            f"Ваш ID: {user.id}\n"
            f"Username: @{user.username}" if user.username else f"Ваш ID: {user.id}"
        )


    def _status_text(self, chat_id: int | None = None) -> str:
        """Состояние бота и текущего диалога."""
        session = self._session_for(chat_id) if chat_id is not None else None
        if session is not None and not session.task_lock.locked():
            try:
                self._prepare_session(chat_id)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "Telegram: не удалось подготовить сессию для статуса "
                    f"{chat_id}"
                )
        uptime = time.monotonic() - (self.started_at or time.monotonic())
        hours, minutes = int(uptime // 3600), int(uptime % 3600 // 60)
        agent = session.agent if session is not None else getattr(self, "agent", None)
        busy = (
            "выполняю задачу"
            if (session is not None and session.current_task_id is not None)
            or getattr(self, "_chat_id", None)
            else "свободна"
        )
        history = getattr(agent, "history", [])
        turns = sum(1 for message in history if getattr(message, "role", "") == "user")
        summary = bool(getattr(agent, "_summary", ""))
        memory = session.memory if session is not None else getattr(self, "memory", None)
        if not summary and memory is not None:
            getter = getattr(memory, "get_summary", None)
            if callable(getter):
                try:
                    summary = bool(getter())
                except Exception:  # noqa: BLE001
                    summary = False
        if not self._hints_enabled:
            hints = "выключены"
        elif chat_id is not None and self._hint_muted(chat_id):
            hints = "включены (для этого чата выключены)"
        else:
            hints = "включены"
        return (
            f"**Состояние**\n"
            f"• модель: `{self.core.llm.model}`\n"
            f"• провайдер: {self.core.llm.provider}\n"
            f"• бот: @{self.username or '?'}\n"
            f"• работаю: {hours} ч {minutes} мин\n"
            f"• сейчас: {busy}\n"
            f"• диалог: {turns} реплик\n"
            f"• память: {'сжатая выжимка' if summary else 'обычная'}\n"
            f"• подсказки: {hints}"
        )


    def _history_excerpt(
        self, limit: int = 16, agent: Any | None = None
    ) -> str:
        """Короткий снимок диалога для субагента /btw."""
        rows: list[str] = []
        session = self._current_session()
        source = agent or (session.agent if session else None)
        source = source or getattr(self, "agent", None)
        history = getattr(source, "history", []) or []
        for message in history[-limit * 2 :]:
            role = getattr(message, "role", "")
            if role not in ("user", "assistant"):
                continue
            content = getattr(message, "content", "")
            if isinstance(content, list):
                content = " ".join(
                    str(block.get("text") or "")
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                )
            text = redact_secrets(str(content or "")).strip()
            if not text:
                continue
            who = "Пользователь" if role == "user" else "Немуся"
            if len(text) > 1200:
                text = text[:1200] + "…"
            rows.append(f"{who}: {text}")
        return "\n".join(rows[-limit:])


    def _todo_for_chat(self, chat_id: int) -> TodoList:
        """План этого чата, даже если основная задача идёт в другом."""
        session = self._session_for(chat_id)
        if not session.task_lock.locked():
            try:
                self._prepare_session(chat_id)
            except Exception:  # noqa: BLE001
                logger.exception("Telegram: не удалось открыть сессию для /todo")
        return session.agent.todo


    def _btw_context(self, chat_id: int) -> str:
        """Собирает задачу, план и недавний чат для вопроса /btw."""
        session = self._session_for(chat_id)
        active = session.active_context if session.task_lock.locked() else None
        parts: list[str] = []
        if active and active.get("chat_id") == chat_id:
            task = str(active.get("task") or "").strip()
            if task:
                parts.append("Текущая задача: " + task[:2000])
            history = str(active.get("history") or "").strip()
            if history:
                parts.append("Недавний диалог:\n" + history)
            todo = session.agent.todo.render().strip()
            if todo and "Плана пока нет" not in todo:
                parts.append(todo)
        else:
            memory = session.memory or getattr(self, "memory", None)
            rows: list[dict[str, Any]] = []
            todo = TodoList()
            if memory is not None:
                try:
                    sid = memory.get_meta(self._session_key(chat_id))
                    if sid:
                        rows = memory.session_messages(int(sid), limit=20)
                        todo.load(memory.get_meta(f"todo:{int(sid)}"))
                except (TypeError, ValueError, OSError):
                    rows = []
            history: list[str] = []
            for row in rows:
                if row.get("role") not in ("user", "assistant"):
                    continue
                text = redact_secrets(str(row.get("content") or "")).strip()
                if not text:
                    continue
                who = "Пользователь" if row.get("role") == "user" else "Немуся"
                if len(text) > 1200:
                    text = text[:1200] + "…"
                history.append(f"{who}: {text}")
            if history:
                parts.append("Недавний диалог:\n" + "\n".join(history[-16:]))
            plan = todo.render().strip()
            if plan and "Плана пока нет" not in plan:
                parts.append(plan)
        return "\n\n".join(parts)[:14000]


    def _btw_answer(self, chat_id: int, question: str) -> str:
        """Быстрый ответ отдельного субагента, без инструментов и очереди."""
        llm = getattr(self.core, "llm", None)
        if llm is None:
            raise RuntimeError("Модель не подключена.")
        context = self._btw_context(chat_id)
        system = (
            "Ты — быстрый субагент Немуси. Пользователь задаёт тебе отдельный "
            "вопрос по контексту чата, возможно, пока основная Немуся занята "
            "задачей. Отвечай только на вопрос, "
            "опираясь на контекст ниже; не выполняй задачу, не вызывай "
            "инструменты и не обещай действий. Если ответа в контексте нет, "
            "честно скажи об этом. Кратко: до 6 предложений, без вступлений. "
            "Отвечай на языке вопроса."
        )
        user = (
            ("КОНТЕКСТ ЧАТА:\n" + (context or "Контекста пока нет."))
            + "\n\nВОПРОС:\n"
            + question
        )
        response = llm.complete(
            [
                Message(role="system", content=system),
                Message(role="user", content=user),
            ],
            attempts=1,
            budget=25.0,
        )
        answer = redact_secrets(str(getattr(response, "content", "") or "")).strip()
        if not answer:
            raise RuntimeError("Субагент не вернул ответ.")
        return answer


    async def _cmd_wake(self, update: Any, context: Any) -> None:
        """Будит до утреннего ритуала: иначе она молчит до 09:30."""
        self._sleep_notices.pop(update.effective_chat.id, None)
        if self._rituals is not None:
            self._rituals.wake_up()
        await update.effective_message.reply_text("Проснулась. Что случилось?")

    async def _cmd_status(self, update: Any, context: Any) -> None:
        if not self._authorized(update):
            await self._deny(update)
            return
        await start_message(
            self._app.bot,
            update.effective_chat.id,
            self._status_text(update.effective_chat.id),
            reply_to=update.message.message_id,
        )


    async def _cmd_stats(self, update: Any, context: Any) -> None:
        """`/stats` — расход токенов, ошибки и инструменты за сегодня."""
        if not self._authorized(update):
            await self._deny(update)
            return
        await start_message(
            self._app.bot,
            update.effective_chat.id,
            self._stats_text(),
            reply_to=update.message.message_id,
        )


    def _admin_only_denied(self) -> str:
        admin = self._admin_user_id()
        if admin is None:
            return (
                "⛔ Главный администратор ещё не назначен.\n"
                "Укажите ваш ID в GUI: Настройки → Telegram → «ID администратора»."
            )
        return "⛔ Чужие чаты может смотреть только главный администратор."


    @staticmethod
    def _short_ts(value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            return "—"
        try:
            stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return stamp.astimezone().strftime("%d.%m %H:%M")
        except (TypeError, ValueError):
            return text[:16]


    # --------------------------------------------------- админский веб-чат
    def _admin_chat_service(self) -> Any:
        """Сервис веб-чата: история из data/users + действия в Telegram."""
        service = getattr(self, "_admin_chat", None)
        if service is None:
            from nemus.core.telegram_admin_chat import AdminChatService


            service = AdminChatService(
                self.config,
                store=self._user_store(),
                send=self._admin_send_sync,
                edit=self._admin_edit_sync,
                delete=self._admin_delete_sync,
                react=self._admin_react_sync,
                avatar=self._admin_schedule_avatar,
            )
            self._admin_chat = service
        return service


    def _admin_schedule_avatar(self, user_id: int) -> None:
        """Просит бота скачать аватар, не задерживая HTTP-запрос.


        Вызывается из потока Web App, поэтому задача ставится в цикл бота
        через ``call_soon_threadsafe``. Повторные попытки ограничены раз в
        час тем же словарём, что и у ``_maybe_fetch_avatar``.
        """
        store = self._user_store()
        if store.avatar_file(int(user_id)) is not None:
            return
        now = time.monotonic()
        attempts = getattr(self, "_avatar_attempts", None)
        if attempts is None:
            attempts = self._avatar_attempts = {}
        if now - float(attempts.get(int(user_id), 0.0)) < 3600.0:
            return
        loop = getattr(self, "_loop", None)
        if getattr(self, "_app", None) is None or loop is None:
            return
        attempts[int(user_id)] = now
        try:
            loop.call_soon_threadsafe(
                lambda: loop.create_task(self._fetch_avatar(int(user_id)))
            )
        except RuntimeError:
            # цикл уже остановлен — аватар останется прежним
            pass


    def _admin_loop(self) -> Any:
        if not self.running or self._loop is None or self._app is None:
            raise RuntimeError("Telegram-бот не запущен — действие недоступно.")
        return self._loop


    def _admin_send_sync(
        self, user_id: int, chat_id: int, text: str, reply_tg_id: int | None
    ) -> int | None:
        loop = self._admin_loop()
        future = asyncio.run_coroutine_threadsafe(
            self._admin_send_message(chat_id, text, reply_tg_id), loop
        )
        return future.result(timeout=30)


    async def _admin_send_message(
        self, chat_id: int, text: str, reply_tg_id: int | None
    ) -> int | None:
        kwargs: dict[str, Any] = {}
        if reply_tg_id:
            from telegram import ReplyParameters


            kwargs["reply_parameters"] = ReplyParameters(
                message_id=int(reply_tg_id), allow_sending_without_reply=True
            )
        try:
            sent = await self._app.bot.send_message(
                chat_id=int(chat_id), text=str(text), **kwargs
            )
        except Exception as exc:  # noqa: BLE001
            # Сообщение, на которое отвечали, могли удалить. Сам ответ важнее
            # цитаты: отправляем его без reply, но с понятным логом.
            if "reply" not in kwargs:
                raise
            logger.warning(
                f"Telegram: админ-реплай не принят ({self._mask(str(exc))}) — "
                "отправляю без цитаты."
            )
            sent = await self._app.bot.send_message(
                chat_id=int(chat_id), text=str(text)
            )
        value = getattr(sent, "message_id", None)
        return int(value) if value else None


    def _admin_edit_sync(self, chat_id: int, message_id: int, text: str) -> bool:
        loop = self._admin_loop()
        future = asyncio.run_coroutine_threadsafe(
            self._admin_edit_message(chat_id, message_id, text), loop
        )
        return bool(future.result(timeout=30))


    async def _admin_edit_message(
        self, chat_id: int, message_id: int, text: str
    ) -> bool:
        try:
            await self._app.bot.edit_message_text(
                chat_id=int(chat_id),
                message_id=int(message_id),
                text=str(text),
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"Telegram: админ-правка сообщения не удалась: {self._mask(str(exc))}"
            )
            return False


    def _admin_delete_sync(self, chat_id: int, message_id: int) -> bool:
        loop = self._admin_loop()
        future = asyncio.run_coroutine_threadsafe(
            self._admin_delete_message(chat_id, message_id), loop
        )
        return bool(future.result(timeout=30))


    async def _admin_delete_message(self, chat_id: int, message_id: int) -> bool:
        try:
            await self._app.bot.delete_message(
                chat_id=int(chat_id), message_id=int(message_id)
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"Telegram: админ-удаление сообщения не удалось: {self._mask(str(exc))}"
            )
            return False


    def _admin_react_sync(self, chat_id: int, message_id: int, emoji: str) -> bool:
        loop = self._admin_loop()
        future = asyncio.run_coroutine_threadsafe(
            self._admin_react_message(chat_id, message_id, emoji), loop
        )
        return bool(future.result(timeout=30))


    async def _admin_react_message(
        self, chat_id: int, message_id: int, emoji: str
    ) -> bool:
        try:
            from telegram import ReactionTypeEmoji


            reaction = [ReactionTypeEmoji(emoji=emoji)] if emoji else []
            await self._app.bot.set_message_reaction(
                chat_id=int(chat_id),
                message_id=int(message_id),
                reaction=reaction,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"Telegram: админ-реакция не поставлена: {self._mask(str(exc))}"
            )
            return False


    def _web_chat_url(self, user_id: int | None = None) -> tuple[str, bool]:
        """URL страницы чата: публичный HTTPS или локальный адрес.


        Возвращает ``(url, https)``: только HTTPS можно открыть кнопкой
        Mini App, локальный адрес отдаём обычной ссылкой.
        """
        params = []
        if user_id:
            params.append(f"user={int(user_id)}")
        key = self._admin_chat_key()
        if key:
            params.append(f"key={key}")
        suffix = "/chats" + (("?" + "&".join(params)) if params else "")
        public = self._web_app_url().rstrip("/")
        if public:
            return public + suffix, public.lower().startswith("https://")
        server = getattr(self, "_webapp", None)
        if server is not None and getattr(server, "running", False):
            return f"http://127.0.0.1:{server.bound_port}{suffix}", False
        return "", False


    def _files_url(self, user_id: int) -> tuple[str, bool]:
        """Личная ссылка на страницу файлов: только своя папка, без админки."""
        server = getattr(self, "_webapp", None)
        if server is None or not getattr(server, "running", False):
            return "", False
        base = self._web_app_url().rstrip("/")
        if not base:
            return "", False
        try:
            if user_id == self._admin_user_id():
                key = self._admin_chat_key()
                if not key:
                    return "", False
                suffix = f"/files?key={key}"
            else:
                suffix = f"/files?u={server.files.user_token(user_id)}"
        except (ValueError, AttributeError) as exc:
            logger.warning(f"Telegram: ссылка на файлы не собрана: {exc}")
            return "", False
        return base + suffix, base.lower().startswith("https://")


    async def _cmd_files(self, update: Any, context: Any) -> None:
        """`/files` — страница обмена большими файлами (своя папка)."""
        if not self._authorized(update):
            await self._deny(update)
            return
        user = getattr(update, "effective_user", None)
        user_id = int(getattr(user, "id", 0) or 0)
        url, https = self._files_url(user_id)
        if not url:
            await update.message.reply_text(
                "Страница файлов ещё не поднялась. Запусти бота и попробуй /files снова."
            )
            return
        caption = (
            "📎 <b>Файлы</b>\n\n"
            "Кидай файлы любого размера — 4 ГБ и больше: они идут напрямую "
            "на компьютер, а не через Telegram. Скачивание тоже без лимитов, "
            "с докачкой.\n\n"
            "Ссылка личная и живёт 24 часа: этот же адрес можно открыть "
            "с телефона в браузере."
        )
        if https:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo


            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "📎 Открыть файлы",
                            web_app=WebAppInfo(url=url),
                        )
                    ]
                ]
            )
            await update.message.reply_text(
                caption, parse_mode="HTML", reply_markup=keyboard
            )
            return
        await update.message.reply_text(
            caption + f"\n\n{escape(url)}",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )


    async def _cmd_chats(self, update: Any, context: Any) -> None:
        """`/chats` — открывает веб-чат со всеми чатами и аватарами."""
        if not self._authorized(update):
            await self._deny(update)
            return
        if not self._is_admin(update):
            await update.message.reply_text(self._admin_only_denied())
            return
        url, https = self._web_chat_url()
        if not url:
            await update.message.reply_text(
                "Веб-чат ещё не поднялся. Запусти бота и попробуй /chats снова."
            )
            return
        if https:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo


            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "💬 Все чаты",
                            web_app=WebAppInfo(url=url),
                        )
                    ]
                ]
            )
            await update.message.reply_text(
                "💬 <b>Чаты пользователей</b>\n\n"
                "Слева — все собеседники с аватарами, справа — переписка. "
                "Можно открыть любой чат, отправить сообщение от имени Немуси, "
                "ответить, отредактировать её сообщение, удалить или поставить "
                "реакцию.",
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            return
        await update.message.reply_text(
            "💬 <b>Чаты пользователей</b>\n\n"
            f"Открой на этом компьютере:\n{escape(url)}",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )


    async def _cmd_chat(self, update: Any, context: Any) -> None:
        """`/chat ID` — открывает веб-чат со всей историей (только админ)."""
        if not self._authorized(update):
            await self._deny(update)
            return
        if not self._is_admin(update):
            await update.message.reply_text(self._admin_only_denied())
            return
        args = list(getattr(context, "args", None) or [])
        if not args:
            await update.message.reply_text(
                "Формат: /chat ID\nСписок ID: /chats"
            )
            return
        try:
            target_id = int(str(args[0]).strip().lstrip("@"))
        except ValueError:
            await update.message.reply_text("ID должен быть числом. Список: /chats")
            return
        if target_id <= 0:
            await update.message.reply_text("ID должен быть положительным.")
            return
        store = self._user_store()
        profile = await asyncio.to_thread(store.profile, target_id)
        name = display_name(profile, target_id) if isinstance(profile, dict) else ""
        url, https = self._web_chat_url(target_id)
        if not url:
            await update.message.reply_text(
                "Веб-чат ещё не поднялся. Запусти бота и попробуй /chat снова."
            )
            return
        if https:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo


            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "💬 Открыть чат",
                            web_app=WebAppInfo(url=url),
                        )
                    ]
                ]
            )
            await update.message.reply_text(
                f"💬 <b>Переписка с {escape(name)}</b>\n"
                f"ID: <code>{target_id}</code>\n\n"
                "Там вся история, файлы, картинки и реакции. Можно писать "
                "этому человеку от имени Немуси, отвечать, редактировать и "
                "удалять её сообщения.",
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            return
        await update.message.reply_text(
            f"💬 <b>Переписка с {escape(name)}</b>\n"
            f"ID: <code>{target_id}</code>\n\n"
            f"Открой на этом компьютере:\n{escape(url)}",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )


    def _notes_config(self) -> tuple[Any, str] | None:
        """Файл заметок, если они включены в конфиге."""
        memory_cfg = getattr(self.config, "memory", None)
        path = getattr(memory_cfg, "notes_file", "")
        if not getattr(memory_cfg, "notes", False) or not path:
            return None
        return memory_cfg, str(path)


    async def _cmd_notes(self, update: Any, context: Any) -> None:
        """`/notes` — список заметок о пользователе, `/notes del N` — удалить."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        reply_to = getattr(update.message, "message_id", None)
        configured = self._notes_config()
        if configured is None:
            await update.message.reply_text(
                "Заметки о пользователе выключены: memory.notes в config.yaml."
            )
            return
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)
        if not user_id:
            return
        from nemus.core.notes import NoteBook


        store = self._user_store()
        store.ensure(int(user_id))
        notebook = NoteBook(store.notes_path(int(user_id)))
        args = [str(arg) for arg in (getattr(context, "args", None) or [])]
        if args and args[0].lower() in {"del", "delete", "rm", "удалить", "удали"}:
            notes = notebook.notes()
            numbers = _note_numbers(args[1:], len(notes))
            if not numbers:
                hint = (
                    "Нет таких номеров: всего заметок "
                    f"{len(notes)}. Удали так: `/notes del 2` или "
                    "`/notes del 2,5`."
                    if notes
                    else "Заметок пока нет — удалять нечего."
                )
                await start_message(
                    self._app.bot,
                    chat_id,
                    hint,
                    reply_to=reply_to,
                )
                return
            removed: list[str] = []
            # с конца: удаление не сдвигает номера ещё не удалённых записей
            for number in sorted(numbers, reverse=True):
                line = notebook.delete(number)
                if line:
                    removed.append(line)
            logger.info(f"Telegram: удалено заметок — {len(removed)}")
            if not removed:
                await start_message(
                    self._app.bot,
                    chat_id,
                    "Такого номера нет — посмотри `/notes`.",
                    reply_to=reply_to,
                )
                return
            lines = [f"<b>Удалено заметок: {len(removed)}</b>"]
            lines.extend(
                f"• {html.escape(_note_line_text(line))}" for line in removed[:10]
            )
            await start_message(
                self._app.bot,
                chat_id,
                "\n".join(lines),
                reply_to=reply_to,
                raw_html=True,
            )
            return
        notes = notebook.notes()
        if not notes:
            await start_message(
                self._app.bot,
                chat_id,
                "Заметок пока нет. Скажи «запомни, что …» — и я запишу.",
                reply_to=reply_to,
            )
            return
        window = 30
        shown = notes[-window:]
        lines = [f"<b>Заметки о пользователе</b> — {len(notes)}"]
        if len(notes) > window:
            lines.append(f"<i>показаны последние {window} из {len(notes)}</i>")
        offset = len(notes) - len(shown)
        for index, line in enumerate(shown, start=offset + 1):
            lines.append(f"{index}. {html.escape(_note_line_text(line))}")
        lines.append("<i>Удалить: /notes del 2 или /notes del 2,5</i>")
        await start_message(
            self._app.bot,
            chat_id,
            "\n".join(lines),
            reply_to=reply_to,
            raw_html=True,
        )


    def _stats_text(self) -> str:
        """Сводка за сегодня по логу: токены, ошибки, инструменты."""
        day = datetime.now().strftime("%Y-%m-%d")
        path = Path(getattr(self.config.logging, "file", "data/nemus.log"))
        calls = input_tokens = output_tokens = 0
        quota = overload = 0
        max_in = 0
        step_calls = step_in = 0
        short_calls = short_in = 0
        fast: list[float] = []
        tools: dict[str, int] = {}
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.startswith(day):
                        continue
                    match = _TOKEN_LINE_RE.search(line)
                    if match:
                        calls += 1
                        spent = int(match.group(1))
                        input_tokens += spent
                        output_tokens += int(match.group(2))
                        max_in = max(max_in, spent)
                        # Шаги задачи и короткие вызовы различаем по источнику
                        # строки: в шаге летит полный контекст со схемами, в
                        # коротком вызове — пара сообщений. Одно среднее по
                        # всем вызовам не показывает ни того, ни другого.
                        if "_stream_response" in line:
                            step_calls += 1
                            step_in += spent
                        else:
                            short_calls += 1
                            short_in += spent
                        continue
                    match = _TOOL_LINE_RE.search(line)
                    if match:
                        name = match.group(1)
                        tools[name] = tools.get(name, 0) + 1
                        continue
                    match = _FAST_LINE_RE.search(line)
                    if match:
                        fast.append(float(match.group(1)))
                        continue
                    if "RESOURCE_EXHAUSTED" in line or " 429" in line:
                        quota += 1
                    elif " 503" in line:
                        overload += 1
        except OSError as exc:
            return f"Не смогла прочитать лог: {exc}"
        avg_in = input_tokens // calls if calls else 0
        fastest = (
            f"{sum(fast) / len(fast):.1f} с"
            if fast
            else "нет"
        )
        top = ", ".join(
            f"{name} {count}"
            for name, count in sorted(tools.items(), key=lambda kv: -kv[1])[:5]
        )
        def num(value: int) -> str:
            return f"{value:,}".replace(",", " ")


        parts = [
            "**Статистика за сегодня**",
            f"• запросов к модели: {calls}",
            f"• вход: {num(input_tokens)} токенов, в среднем {num(avg_in)}, "
            f"максимум {num(max_in)}",
        ]
        if step_calls:
            parts.append(
                f"• шаги задачи: {step_calls} вызовов, средний вход "
                f"{num(step_in // step_calls)}"
            )
        if short_calls:
            parts.append(
                f"• короткие вызовы: {short_calls} вызовов, средний вход "
                f"{num(short_in // short_calls)}"
            )
        parts.extend(
            [
                f"• выход: {num(output_tokens)} токенов",
                f"• быстрых ответов: {len(fast)}, среднее {fastest}",
                f"• лимит 429: {quota}, перегрузка 503: {overload}",
                f"• вызовов инструментов: {num(sum(tools.values()))}",
            ]
        )
        parts.append(
            f"• чаще всего: {top}" if top else "• инструменты не вызывались"
        )
        return "\n".join(parts)


    async def _cmd_emotions(self, update: Any, context: Any) -> None:
        """`/emotions` — характер и текущее эмоциональное состояние."""
        if not self._authorized(update):
            await self._deny(update)
            return
        try:
            manager = self._emotions
            if manager is not None:
                state = manager.state()
            else:
                from nemus.core.emotions import EmotionStore


                state = EmotionStore(self.config.character.state_file).snapshot()
            text = summary_html(self.config, state)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: /emotions: {exc}")
            await update.message.reply_text("Не удалось прочитать эмоции.")
            return
        await start_message(
            self._app.bot,
            update.effective_chat.id,
            text,
            reply_to=update.message.message_id,
            raw_html=True,
        )


    async def _cmd_diary(self, update: Any, context: Any) -> None:
        """`/diary` — присылает личный дневник файлом, если она доверяет."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        reply_to = getattr(getattr(update, "message", None), "message_id", None)
        try:
            book = getattr(self.core, "diary", None)
            if book is None:
                from nemus.core.diary import DiaryBook


                book = DiaryBook(self.config.character.diary_file)
            boundary = None
            try:
                from nemus.core.diary_guard import get_boundary


                boundary = get_boundary(self.config)
                if boundary is not None:
                    # Сначала сверка: ensure() не должен маскировать
                    # удалённый дневник, создавая пустой файл.
                    boundary.check_and_apply()
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"Telegram: /diary: проверка границ: {exc}")
            # если файла нет, она замечает это и заводит новый дневник
            created = book.ensure()
            manager = self._emotions
            if manager is not None:
                store = manager.store
            else:
                from nemus.core.emotions import EmotionStore


                store = EmotionStore(self.config.character.state_file)
            state = store.snapshot()
            if boundary is not None:
                access = boundary.access(state)
            else:
                attachment = (
                    state.attachment
                    if state.attachment is not None
                    else self.config.character.attachment
                )
                access = diary_access(state.hurt, state.trust, attachment)
            if access == "offended":
                # Если дневник закрыт из-за неразобранных вторжений, обида
                # уже начислена стражей. Новый удар — только за низкое
                # доверие, а не за каждый повторный запрос.
                if boundary is None or boundary.ledger.pending_count() == 0:
                    store.apply_hurt(
                        self.config.character,
                        amount=16,
                        reason=(
                            "попросил показать мой личный дневник, хотя я ему "
                            "не доверяю"
                        ),
                        trust_delta=-4,
                        attachment_delta=-6,
                    )
                    state = store.snapshot()
                text = (
                    boundary.refusal(access, state)
                    if boundary is not None
                    else "Нет. Дневник — это слишком личное."
                )
            elif access != "share":
                text = (
                    boundary.refusal(access, state)
                    if boundary is not None
                    else "Не покажу. Это слишком личное."
                )
            else:
                has_entries = bool(book.entries())
                if not has_entries:
                    caption = (
                        "Я только что завела дневник. Пока он пуст."
                        if created
                        else "Дневник пока пуст."
                    )
                else:
                    caption = (
                        "Держи. Это мой дневник. Только не смейся и не пересылай."
                    )
                from telegram import InputFile

                from nemus.core.diary_guard import expected_read


                # Это разрешённая выдача, а не чужое открытие.
                with expected_read(book.path):
                    with book.path.open("rb") as fh:
                        await self._app.bot.send_document(
                            chat_id,
                            document=InputFile(fh, filename="diary.md"),
                            caption=caption,
                            reply_to_message_id=reply_to,
                            allow_sending_without_reply=True,
                        )
                return
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: /diary: {exc}")
            await update.message.reply_text("Не удалось прочитать дневник.")
            return
        if boundary is not None and access != "share":
            # Отказ не должен жить только в этой команде: следующий запрос
            # в чате обязан помнить, что дневник уже закрыт.
            boundary.record_refusal(text, access)
        await start_message(
            self._app.bot,
            chat_id,
            text,
            reply_to=reply_to,
        )


    async def _cmd_todo(self, update: Any, context: Any) -> None:
        """`/todo` — план текущей или последней задачи."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        try:
            todo = self._todo_for_chat(chat_id)
            text = todo.render()
            items = todo.items
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: /todo: {exc}")
            await update.message.reply_text("Не удалось прочитать план задачи.")
            return
        session = self._session_for(chat_id)
        active = session.task_lock.locked() and session.active_context
        if active:
            task = str(active.get("task") or "").replace("\n", " ").strip()
            if task:
                if len(task) > 180:
                    task = task[:180] + "…"
                text = f"🎯 Сейчас: {task}\n\n{text}"
        elif items and any(item.status != "completed" for item in items):
            text = "📌 Последний план\n\n" + text
        await start_message(
            self._app.bot,
            chat_id,
            text,
            reply_to=update.message.message_id,
        )


    async def _cmd_btw(self, update: Any, context: Any) -> None:
        """`/btw` — короткий ответ субагента, пока основная задача идёт."""
        if not self._authorized(update):
            await self._deny(update)
            return
        question = " ".join(getattr(context, "args", None) or []).strip()
        if not question:
            await update.message.reply_text(
                "Напиши вопрос после команды, например:\n"
                "/btw что ты уже проверила и что осталось?"
            )
            return
        chat_id = update.effective_chat.id
        active = self._session_for(chat_id).task_lock.locked()
        try:
            answer = await asyncio.to_thread(self._btw_answer, chat_id, question)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: /btw: {exc}")
            await update.message.reply_text(
                "Субагент не смог ответить: " + self._mask(str(exc))
            )
            return
        prefix = "💬 Пока задача идёт\n\n" if active else "💬 /btw\n\n"
        await start_message(
            self._app.bot,
            chat_id,
            prefix + answer,
            reply_to=update.message.message_id,
        )


    async def _cmd_stop(self, update: Any, context: Any) -> None:
        if not self._authorized(update):
            await self._deny(update)
            return
        await update.message.reply_text(
            "Останавливаю бота. Включить снова можно галочкой в настройках Немуси."
        )
        # Очередь в других чатах не должна молча исчезнуть при остановке.
        for session in getattr(self, "_sessions", {}).values():
            if session.waiting > 0:
                self.send_text(
                    "⏹ Задача отменена: бот останавливается.",
                    chat_id=session.chat_id,
                )
        threading.Thread(target=self.stop, name="telegram-stop", daemon=True).start()


    # ---------------------------------------------------- autopilot / healing
    def _start_services(self) -> None:
        """Поднимает автопилот и self-healing после старта polling."""
        if self._autopilot is None:
            try:
                self._autopilot = Autopilot(
                    self.config,
                    on_event=self._on_autopilot_event,
                    autonomy_message=self._autonomy_message,
                )
                self._autopilot.start()
            except Exception:  # noqa: BLE001
                logger.exception("Telegram: автопилот не запущен")
                self._autopilot = None
        if self._healing is None:
            try:
                from nemus.core.self_healing import HealingManager


                self._healing = HealingManager(
                    self.config,
                    self.core.llm,
                    on_incident=self._on_healing_incident,
                )
                self._healing.start()
            except Exception:  # noqa: BLE001
                logger.exception("Telegram: self-healing не запущен")
                self._healing = None
        if self._scheduler is None:
            try:
                from nemus.core.scheduler import Scheduler

                self._scheduler = Scheduler(
                    self.config,
                    runner=self._run_scheduled,
                )
                if not self._scheduler.start():
                    self._scheduler = None
            except Exception:  # noqa: BLE001
                logger.exception("Telegram: планировщик не запущен")
                self._scheduler = None
        if self._rituals is None:
            try:
                from nemus.core.rituals import RitualScheduler


                self._rituals = RitualScheduler(
                    self.config,
                    llm=self.core.llm,
                    send=lambda text: self.send_text(text, owner=True),
                    history=lambda: self._history_excerpt(12),
                    state=self._emotion_state,
                    diary=self.core.diary,
                )
                self._rituals.start()
            except Exception:  # noqa: BLE001
                logger.exception("Telegram: ритуалы не запущены")
                self._rituals = None
        if self._emotions is None:
            try:
                self._emotions = EmotionManager(
                    self.config,
                    on_reach_out=self._on_emotion_reach_out,
                    llm=self.core.llm,
                    history=lambda: self._history_excerpt(8),
                    diary=self.core.diary,
                )
                self._emotions.start()
            except Exception:  # noqa: BLE001
                logger.exception("Telegram: эмоции не запущены")
                self._emotions = None


    def _emotion_state(self) -> EmotionState | None:
        """Текущее состояние для ритуалов; без эмоций — None, а не исключение."""
        try:
            from nemus.core.emotions import EmotionStore


            return EmotionStore(self.config.character.state_file).snapshot()
        except Exception:  # noqa: BLE001
            return None


    def _stop_services(self) -> None:
        scheduler, self._scheduler = self._scheduler, None
        if scheduler is not None:
            try:
                scheduler.stop()
            except Exception:  # noqa: BLE001
                logger.exception("Telegram: ошибка остановки планировщика")
        rituals, self._rituals = self._rituals, None
        if rituals is not None:
            try:
                rituals.stop()
            except Exception:  # noqa: BLE001
                logger.exception("Telegram: ошибка остановки ритуалов")
        emotions, self._emotions = self._emotions, None
        if emotions is not None:
            try:
                emotions.stop()
            except Exception:  # noqa: BLE001
                logger.exception("Telegram: ошибка остановки эмоций")
        healing, self._healing = self._healing, None
        if healing is not None:
            try:
                healing.stop()
            except Exception:  # noqa: BLE001
                logger.exception("Telegram: ошибка остановки self-healing")
        autopilot, self._autopilot = self._autopilot, None
        if autopilot is not None:
            try:
                autopilot.close()
            except Exception:  # noqa: BLE001
                logger.exception("Telegram: ошибка остановки автопилота")


    def _autonomy_message(self, context: dict[str, Any]) -> str:
        """Живая самостоятельная реплика; вызывается из потока автопилота."""
        from nemus.core.autonomy import compose_autonomy_message


        return compose_autonomy_message(self.config, self.core.llm, context)


    def _on_autopilot_event(self, event: AutopilotEvent) -> None:
        """Событие автопилота: сообщение в Telegram и, если нужно, задача."""
        if event.kind == "autonomy":
            text = event.message
            self.send_text(text, owner=True)
            try:
                from nemus.core.emotions import EmotionStore


                EmotionStore(self.config.character.state_file).mark_proactive(
                    text=text
                )
            except Exception:  # noqa: BLE001
                logger.debug("Автономность: не удалось обновить чувства", exc_info=True)
            try:
                chat_id = self._notify_chat_id
                agent = (
                    self._session_for(chat_id).agent
                    if chat_id is not None
                    else getattr(self, "agent", None)
                )
                if agent is not None:
                    agent.record_proactive(text)
            except Exception:  # noqa: BLE001
                logger.debug("Автономность: не удалось записать реплику", exc_info=True)
            return
        text = f"**🤖 Автопилот · {event.title}**\n\n{event.message}"
        self.send_text(text, owner=True)
        if not event.auto_run or not event.prompt.strip():
            return
        loop = self._loop
        chat_id = self._notify_chat_id
        if loop is None or chat_id is None or not self.running:
            logger.warning("Автопилот: некому запустить задачу — бот не готов")
            return
        user_id = self.cfg.allowed_users[0] if self.cfg.allowed_users else None
        future = asyncio.run_coroutine_threadsafe(
            self._run_task_for(
                chat_id=chat_id,
                user_id=user_id,
                message_id=None,
                text=event.prompt,
                chat_type="private",
                observe=False,
            ),
            loop,
        )


        def _done(result: Any) -> None:
            try:
                result.result()
            except Exception:  # noqa: BLE001
                logger.exception("Автопилот: задача агента упала")


        future.add_done_callback(_done)


    def _on_emotion_reach_out(
        self, prompt: str, state: EmotionState
    ) -> str | bool:
        """Генерирует и отправляет сообщение по собственной инициативе."""
        if not self.running:
            return False
        recent = self._history_excerpt(8)
        text = compose_proactive_message(
            self.config, self.core.llm, recent, state, prompt
        )
        if not text:
            # Никакой шаблонной «обиженной» фразы: при сбое модели лучше
            # промолчать и повторить позже, чем отправлять один и тот же
            # текст, который выглядит как ответ ИИ, но им не является.
            logger.warning("Эмоции: пустой ответ модели — инициативу отложила")
            return False
        if not self.send_text(text, owner=True):
            return False
        # теперь следующая реплика помнит, что она уже писала
        self.agent.record_proactive(text)
        return text


    def _on_healing_incident(self, incident: Any) -> None:
        """Новый инцидент или готовый патч — уведомляем владельца."""
        try:
            manager = self._healing
            body = (
                manager.incident_text(incident.id)
                if manager is not None
                else incident.error
            )
            hint = (
                f"\n\nПрименить: `/heal apply {incident.id}`\n"
                f"Отклонить: `/heal reject {incident.id}`"
            )
            self.send_text(body + hint, owner=True)
        except Exception:  # noqa: BLE001
            logger.exception("Self-healing: не удалось отправить инцидент")


    async def _cmd_modules(self, update: Any, context: Any) -> None:
        """Список модулей без запуска тяжёлых процессов."""
        if not self._authorized(update):
            await self._deny(update)
            return
        manager = getattr(getattr(self, "core", None), "modules", None)
        if manager is None:
            await update.message.reply_text("Менеджер модулей не подключён.")
            return
        rows = manager.status()
        if not rows:
            await update.message.reply_text(
                "Модулей нет. Положи модуль в modules/<id>/module.yaml."
            )
            return
        lines = ["Модули:"]
        for row in rows:
            mark = "✅" if row["enabled"] else "⚪"
            lines.append(
                f"{mark} {row['id']} — {row['name']} {row['version']}: "
                f"{row['state']}, инструментов {len(row['tools'])}"
            )
        lines += [
            "",
            "Управление: `/module <id> on|off|start|stop|restart`",
            "После `/module <id> start` модуль сам шлёт события и инструменты.",
        ]
        await update.message.reply_text("\n".join(lines))


    async def _cmd_module(self, update: Any, context: Any) -> None:
        """Включение, выключение и lifecycle одного модуля."""
        if not self._authorized(update):
            await self._deny(update)
            return
        manager = getattr(getattr(self, "core", None), "modules", None)
        if manager is None:
            await update.message.reply_text("Менеджер модулей не подключён.")
            return
        args = list(getattr(context, "args", None) or [])
        if not args:
            await update.message.reply_text(
                "Формат: `/module <id> on|off|start|stop|restart`"
            )
            return
        module_id = str(args[0]).strip()
        action = str(args[1]).strip().lower() if len(args) > 1 else "status"
        row = next(
            (item for item in manager.status() if item["id"] == module_id),
            None,
        )
        if row is None:
            await update.message.reply_text(
                f"Модуль {module_id!r} не найден. Открой /modules."
            )
            return
        if action in {"on", "off"}:
            from nemus.config import ModuleItemConfig, save_config
            from nemus.core.factory import _sync_modules


            item = self.config.modules.items.get(module_id)
            if item is None:
                item = ModuleItemConfig()
                self.config.modules.items[module_id] = item
            item.enabled = action == "on"
            save_config(self.config.model_copy(deep=True))
            _sync_modules(self.core.registry, self.config, manager)
            await update.message.reply_text(
                f"Модуль {module_id}: {'включён' if item.enabled else 'выключен'}."
            )
            return
        if action == "start":
            ok = await asyncio.to_thread(manager.start, module_id)
            await update.message.reply_text(
                f"Модуль {module_id}: "
                + ("запущен." if ok else "не запустился, смотри /modules.")
            )
            return
        if action == "stop":
            ok = await asyncio.to_thread(manager.stop, module_id)
            await update.message.reply_text(
                f"Модуль {module_id}: "
                + ("остановлен." if ok else "не найден.")
            )
            return
        if action == "restart":
            await asyncio.to_thread(manager.stop, module_id)
            ok = await asyncio.to_thread(manager.start, module_id)
            await update.message.reply_text(
                f"Модуль {module_id}: "
                + ("перезапущен." if ok else "не перезапустился.")
            )
            return
        tools = ", ".join(row["tools"]) or "—"
        await update.message.reply_text(
            f"{row['id']} — {row['name']} {row['version']}\n"
            f"enabled: {row['enabled']}\n"
            f"state: {row['state']}\n"
            f"error: {row['error'] or '—'}\n"
            f"tools: {tools}"
        )


    async def _cmd_auto(self, update: Any, context: Any) -> None:
        """Управление проактивным автопилотом."""
        if not self._authorized(update):
            await self._deny(update)
            return
        if self._autopilot is None:
            await update.message.reply_text("Автопилот не инициализирован.")
            return
        args = [part.lower() for part in (context.args or [])]
        try:
            if args and args[0] in ("on", "off", "вкл", "выкл"):
                value = args[0] in ("on", "вкл")
                self._autopilot.set_enabled(value)
                await update.message.reply_text(
                    "Автопилот включён." if value else "Автопилот выключен."
                )
                return
            if args and args[0] in (
                "idle",
                "boredom",
                "autonomy",
                "скука",
                "самостоятельность",
            ):
                # «Сообщения от скуки» — самостоятельные реплики по активности
                # за ПК. Их можно гасить отдельно, не выключая правила
                # автопилота (лог, диск, батарея).
                autonomy = self.config.autopilot.autonomy
                if len(args) > 1 and args[1] in ("on", "off", "вкл", "выкл"):
                    value = args[1] in ("on", "вкл")
                else:
                    value = not autonomy.enabled
                autonomy.enabled = value
                from nemus.config import save_config

                save_config(self.config.model_copy(deep=True))
                await update.message.reply_text(
                    "Сообщения от скуки включены."
                    if value
                    else "Сообщения от скуки выключены — писать первой не буду."
                )
                return
            if args and args[0] in ("check", "проверить"):
                sent = await asyncio.to_thread(self._autopilot.check_now)
                await update.message.reply_text(
                    f"Проверка завершена, новых событий: {sent}."
                )
                return
            if args and args[0] in ("events", "события"):
                text = self._autopilot.events_text()
            elif args and args[0] in ("rules", "правила"):
                text = self._autopilot.rules_text()
            else:
                text = self._autopilot.status_text()
        except Exception as exc:  # noqa: BLE001
            await update.message.reply_text(f"Автопилот: {exc}")
            return
        await start_message(
            self._app.bot,
            update.effective_chat.id,
            text,
            reply_to=update.message.message_id,
        )


    async def _cmd_heal(self, update: Any, context: Any) -> None:
        """Список инцидентов, диагноз, применение и откат патча."""
        if not self._authorized(update):
            await self._deny(update)
            return
        manager = self._healing
        if manager is None:
            await update.message.reply_text("Self-healing не инициализирован.")
            return
        args = [part for part in (context.args or [])]
        command = args[0].lower() if args else ""
        if command in ("on", "вкл"):
            self.config.healing.enabled = True
            manager.start()
            await update.message.reply_text("Self-healing включён.")
            return
        if command in ("off", "выкл"):
            self.config.healing.enabled = False
            manager.stop()
            await update.message.reply_text("Self-healing выключен.")
            return
        if command in ("scan", "скан"):
            count = await asyncio.to_thread(manager.scan_now)
            await update.message.reply_text(f"Новых инцидентов: {count}.")
            return
        if command in ("show", "показать") and len(args) > 1:
            text = manager.incident_text(args[1])
        elif command in ("apply", "применить") and len(args) > 1:
            ok, text = await asyncio.to_thread(manager.apply, args[1])
            if ok:
                await update.message.reply_text(f"✅ {text}")
                return
            await update.message.reply_text(f"❌ {text}")
            return
        elif command in ("reject", "отклонить") and len(args) > 1:
            ok, text = await asyncio.to_thread(manager.reject, args[1])
            await update.message.reply_text(("✅ " if ok else "❌ ") + text)
            return
        elif command in ("rollback", "откат") and len(args) > 1:
            ok, text = await asyncio.to_thread(manager.rollback, args[1])
            await update.message.reply_text(("✅ " if ok else "❌ ") + text)
            return
        elif command in ("list", "список") or not command:
            text = manager.status_text() + "\n\n" + manager.list_text()
        else:
            text = "Формат: `/heal`, `/heal show ID`, `/heal apply ID`, "
            "`/heal reject ID`, `/heal rollback ID`, `/heal scan`."
        await start_message(
            self._app.bot,
            update.effective_chat.id,
            text,
            reply_to=update.message.message_id,
        )


    async def _cmd_pc(self, update: Any, context: Any) -> None:
        """Ресурсы компьютера: CPU, RAM, диски, батарея, процессы."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        await self._chat_action(chat_id)
        report = await asyncio.to_thread(pc_report, self.config.tools.workspace)
        await start_message(
            self._app.bot,
            chat_id,
            report,
            reply_to=update.message.message_id,
        )


    async def _cmd_doctor(self, update: Any, context: Any) -> None:
        """Самодиагностика: Telegram, Web App, туннель, LLM, MCP, лог."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        await self._chat_action(chat_id)
        report = await asyncio.to_thread(doctor_report, self)
        await start_message(
            self._app.bot,
            chat_id,
            report,
            reply_to=update.message.message_id,
        )


    async def _cmd_read(self, update: Any, context: Any) -> None:
        """`/read URL [вопрос]` — прочитать и разобрать страницу."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        raw = (update.message.text or "").strip()
        payload = raw.split(maxsplit=1)[1].strip() if len(raw.split(maxsplit=1)) > 1 else ""
        if not payload:
            await update.message.reply_text(
                "Формат: `/read https://example.com` или "
                "`/read https://example.com коротко перескажи`.",
                parse_mode="Markdown",
            )
            return
        url, _, question = payload.partition(" ")
        if not re.match(r"^https?://", url, re.IGNORECASE):
            url = "https://" + url
        notice = await update.message.reply_text("🌐 Читаю страницу…")
        result = await asyncio.to_thread(self._fetch_site, url, not bool(question))
        if not result.ok:
            await notice.edit_text(f"Не получилось: {result.content}")
            return
        if question.strip():
            await notice.edit_text("📄 Страница прочитана, разбираю…")
            task = (
                f"Пользователь попросил прочитать страницу {url} и ответить: "
                f"{question.strip()}\n\n{result.content}"
            )
            await self._run_task(update, task)
            return
        await notice.edit_text("✅ Готово")
        await start_message(
            self._app.bot,
            chat_id,
            result.content,
            reply_to=update.message.message_id,
        )


    @staticmethod
    def _fetch_site(url: str, include_links: bool = False) -> Any:
        """Синхронно читает сайт инструментом с SSRF-защитой."""
        from nemus.core.tools.web import FetchUrlTool


        return FetchUrlTool().execute(
            url=url, max_chars=14_000, include_links=include_links
        )


    async def _cmd_run(self, update: Any, context: Any) -> None:
        """Запускает долгую команду в фоне и присылает уведомление."""
        if not self._authorized(update):
            await self._deny(update)
            return
        raw = (update.message.text or "").strip()
        parts = raw.split(maxsplit=1)
        command = parts[1].strip() if len(parts) > 1 else ""
        if not command:
            await update.message.reply_text(
                "Формат: `/run команда`\n"
                "Например: `/run python -m http.server 8000`\n"
                "Команда выполняется в рабочей папке; `/jobs` — список, "
                "`/log ID` — вывод, `/kill ID` — остановить.",
                parse_mode="Markdown",
            )
            return
        chat_id = update.effective_chat.id
        try:
            job = await asyncio.to_thread(self._jobs.start, command, chat_id)
        except Exception as exc:  # noqa: BLE001
            await update.message.reply_text(f"Не удалось запустить: {exc}")
            return
        await update.message.reply_text(
            f"▶️ Фоновая команда #{job.job_id} запущена.\n"
            f"Узнать вывод: /log {job.job_id}\n"
            f"Остановить: /kill {job.job_id}"
        )


    def _run_scheduled(self, task: Any) -> str:
        """Выполняет задачу по расписанию тем же путём, что и сообщение в чате.

        Так задача идёт через обычную очередь задач: получает прогресс,
        стриминг и финальный ответ в том же диалоге, а не пишет в чат из
        обходных путей.
        """
        if self._loop is None or self._app is None:
            raise RuntimeError("Telegram-бот не запущен")
        chat_id = int(task.chat_id or self._notify_chat_id or 0)
        if not chat_id:
            raise RuntimeError("не известен чат для задачи расписания")
        cfg = getattr(self.config, "scheduler", None)
        minutes = int(getattr(cfg, "max_minutes", 30) or 0)
        future = asyncio.run_coroutine_threadsafe(
            self._run_task_for(
                chat_id=chat_id,
                user_id=None,
                message_id=None,
                text=task.prompt,
                observe=False,
                source_text=task.prompt,
            ),
            self._loop,
        )
        # Ждём завершения, чтобы планировщик знал результат и мог повторить.
        future.result(timeout=minutes * 60 if minutes else None)
        return ""


    async def _cmd_schedule(self, update: Any, context: Any) -> None:
        """`/schedule` — фоновые задачи по расписанию."""
        if not self._authorized(update):
            await self._deny(update)
            return
        if self._scheduler is None:
            await update.message.reply_text(
                "Планировщик выключен или не запустился (scheduler.enabled)."
            )
            return
        raw = (update.message.text or "").strip()
        args = raw.split(maxsplit=1)
        rest = args[1].strip() if len(args) > 1 else ""
        chat_id = update.effective_chat.id
        reply = ""
        parts = rest.split(maxsplit=2)
        try:
            if not rest:
                reply = self._scheduler.describe()
            elif parts[0] == "del" and len(parts) > 1:
                ok = self._scheduler.cancel(parts[1])
                reply = "Задача удалена." if ok else "Такой задачи нет."
            elif parts[0] == "run" and len(parts) > 1:
                ok = self._scheduler.run_now(parts[1])
                reply = "Запускаю." if ok else "Такой задачи нет."
            elif parts[0] in ("daily", "at") and len(parts) > 2:
                task = self._scheduler.add(
                    parts[2], at=parts[1], chat_id=chat_id
                )
                reply = f"Добавлено: {task.id} — ежедневно в {parts[1]}."
            elif parts[0] == "every" and len(parts) > 2:
                task = self._scheduler.add(
                    parts[2], interval_minutes=int(parts[1]), chat_id=chat_id
                )
                reply = f"Добавлено: {task.id} — каждые {parts[1]} мин."
            elif parts[0] == "once" and len(parts) > 1:
                task = self._scheduler.add(parts[1], chat_id=chat_id)
                reply = f"Добавлено: {task.id} — один раз, скоро."
            elif parts[0].isdigit() and len(parts) > 1:
                task = self._scheduler.add(
                    parts[1], interval_minutes=int(parts[0]), chat_id=chat_id
                )
                reply = f"Добавлено: {task.id} — каждые {parts[0]} мин."
            else:
                reply = (
                    "Формат:\n"
                    "`/schedule` — список\n"
                    "`/schedule 30 проверь сайт` — каждые 30 минут\n"
                    "`/schedule daily 09:30 сводка дня` — каждый день\n"
                    "`/schedule once напомни о встрече` — один раз\n"
                    "`/schedule run ID` и `/schedule del ID`"
                )
        except (ValueError, TypeError) as exc:
            reply = f"Не получилось: {exc}"
        await start_message(
            self._app.bot, chat_id, reply, reply_to=update.message.message_id
        )


    async def _cmd_jobs(self, update: Any, context: Any) -> None:
        """Список фоновых команд."""
        if not self._authorized(update):
            await self._deny(update)
            return
        jobs = self._jobs.list(limit=15)
        if not jobs:
            await update.message.reply_text(
                "Фоновых команд нет. Запустить: `/run команда`.",
                parse_mode="Markdown",
            )
            return
        lines = ["**Фоновые команды**"]
        for job in jobs:
            snap = job.snapshot()
            if snap.running:
                state = "▶️ выполняется"
            elif snap.exit_code == 0:
                state = "✅ готово"
            else:
                state = f"❌ код {snap.exit_code}"
            started = time.strftime("%d.%m %H:%M", time.localtime(snap.started_at))
            short = job.command.replace("`", "'")
            if len(short) > 90:
                short = short[:87] + "…"
            lines.append(f"• #{snap.job_id} — {state}, {started}\n  `{short}`")
        lines.append("\n`/log ID` — вывод, `/kill ID` — остановить")
        await start_message(
            self._app.bot,
            update.effective_chat.id,
            "\n".join(lines),
            reply_to=update.message.message_id,
        )


    async def _cmd_log(self, update: Any, context: Any) -> None:
        """Хвост вывода фоновой команды."""
        if not self._authorized(update):
            await self._deny(update)
            return
        parts = (update.message.text or "").split()
        if len(parts) < 2 or not parts[1].isdigit():
            await update.message.reply_text("Формат: `/log ID [строк]`.")
            return
        job = self._jobs.get(int(parts[1]))
        if job is None:
            await update.message.reply_text("Такой фоновой команды нет. Список: /jobs")
            return
        lines = 60
        if len(parts) > 2 and parts[2].isdigit():
            lines = max(1, min(200, int(parts[2])))
        snap = job.snapshot()
        state = "выполняется" if snap.running else f"завершена (код {snap.exit_code})"
        text = f"**Команда #{snap.job_id}** — {state}\n```\n{job.tail(lines)}\n```"
        await start_message(
            self._app.bot,
            update.effective_chat.id,
            text,
            reply_to=update.message.message_id,
        )


    async def _cmd_kill(self, update: Any, context: Any) -> None:
        """Останавливает фоновую команду."""
        if not self._authorized(update):
            await self._deny(update)
            return
        parts = (update.message.text or "").split()
        if len(parts) < 2 or not parts[1].isdigit():
            await update.message.reply_text("Формат: `/kill ID`. Список: /jobs")
            return
        stopped = await asyncio.to_thread(self._jobs.stop, int(parts[1]))
        if stopped:
            await update.message.reply_text(
                f"🛑 Команда #{parts[1]} остановлена."
            )
        else:
            await update.message.reply_text(
                "Не нашла такую команду или она уже завершилась. Список: /jobs"
            )


    def _on_job_done(self, job: ProcessJob) -> None:
        """Уведомляет чат из потока процесса о завершении команды."""
        if job.exit_code == 0:
            title = f"✅ Фоновая команда #{job.job_id} завершена"
        else:
            title = (
                f"❌ Фоновая команда #{job.job_id} завершилась "
                f"с кодом {job.exit_code}"
            )
        command = job.command.replace("`", "'")
        if len(command) > 200:
            command = command[:197] + "…"
        self.send_text(
            f"{title}\n`{command}`\n```\n{job.tail(15)}\n```",
            chat_id=job.chat_id,
        )


    async def _cmd_unknown(self, update: Any, context: Any) -> None:
        """Неизвестная команда: команды скиллов уходят агенту, остальные — отказ.


        Telegram считает командой любое сообщение с ``/``, поэтому раньше
        ``/i-have-adhd`` и ``/frontend-slides`` до агента не доходили и
        отвечали «не знаю такой команды». Теперь известные имена скиллов
        передаются в обычную задачу: агент подгрузит инструкцию и выполнит её.
        """
        if not self._authorized(update):
            await self._deny(update)
            return
        text = (update.message.text or "").strip()
        if text and await asyncio.to_thread(self._is_skill_command, text):
            await self._run_task(update, text)
            return
        token = text.lstrip().split(maxsplit=1)[0].lstrip("/") if text else ""
        guesses = search_commands(token, limit=3)
        if guesses:
            rows = [
                [(f"/{item.name}", f"ux:hx:{item.name}") for item in guesses]
            ]
            await update.message.reply_text(
                "Не знаю такую команду. Возможно, ты имела в виду:\n"
                + "\n".join(f"• /{item.name} — {item.title}" for item in guesses)
                + "\n\nВсе команды: /help, скиллы: /skills.",
                reply_markup=self._keyboard(rows),
            )
            return
        await update.message.reply_text(
            "Не знаю такой команды. Открой /help — там все команды "
            "по категориям, с синтаксисом и примерами. Быстрый доступ: "
            "/skills, /panel, /status."
        )


    def _is_skill_command(self, text: str) -> bool:
        """Первый токен — имя установленного скилла (``/имя``)?"""
        token = text.lstrip().split(maxsplit=1)[0].lstrip("/").strip().lower()
        if not token:
            return False
        if self._skill_names is None:
            try:
                from nemus.core.skills import load_skills


                cfg = getattr(self.config, "skills", None)
                skills = load_skills(
                    getattr(cfg, "dir", ".agents/skills"),
                    disabled=getattr(cfg, "disabled", ()) if cfg else (),
                )
                self._skill_names = {skill.name.lower() for skill in skills}
            except OSError as exc:
                logger.warning(f"Telegram: не удалось прочитать скиллы: {exc}")
                self._skill_names = set()
        return token in self._skill_names


    def _skills(self) -> list[Any]:
        """Установленные скиллы; битая папка не должна ломать /skills."""
        cfg = getattr(self.config, "skills", None)
        try:
            from nemus.core.skills import load_skills


            return load_skills(
                getattr(cfg, "dir", None) if cfg else None,
                disabled=getattr(cfg, "disabled", ()) if cfg else (),
            )
        except OSError as exc:
            logger.warning(f"Telegram: не удалось прочитать скиллы: {exc}")
            return []


    def _skill_plugin_name(self, skill: Any) -> str:
        """Имя плагина скилла или пустая строка."""
        cfg = getattr(self.config, "skills", None)
        try:
            from nemus.core.skills import skill_plugin


            return skill_plugin(
                getattr(skill, "path", Path()),
                getattr(cfg, "dir", None) if cfg else None,
            )
        except OSError:
            return ""


    def _mcp_names(self) -> list[str]:
        """Только включённые MCP-серверы из конфига, без сети."""
        mcp = getattr(self.config, "mcp", None)
        if mcp is None or not getattr(mcp, "enabled", False):
            return []
        names: list[str] = []
        for server in getattr(mcp, "servers", ()):
            if not getattr(server, "enabled", False):
                continue
            name = str(getattr(server, "name", "") or "").strip()
            if not name:
                command = str(getattr(server, "command", "") or "").strip()
                name = Path(command).name if command else ""
            if name:
                names.append(name)
        return names


    def _find_skill(self, name: str) -> Any | None:
        """Точное имя скилла без учёта регистра; ведущий / не мешает."""
        wanted = (name or "").strip().lstrip("/").lower()
        for skill in self._skills():
            if str(getattr(skill, "name", "")).lower() == wanted:
                return skill
        return None


    def _skills_text(self) -> str:
        """Текст списка скиллов — один и тот же для чата и ephemeral."""
        entries = [
            (
                skill.name,
                self._skill_plugin_name(skill),
                getattr(skill, "kind", "skill"),
            )
            for skill in self._skills()
        ]
        return skills_list_text(entries, self._mcp_names())


    async def _send_skills(
        self,
        chat_id: int,
        reply_to: int | None = None,
        reply_markup: Any | None = None,
    ) -> None:
        """Список установленных скиллов и MCP-серверов."""
        await start_message(
            self._app.bot,
            chat_id,
            self._skills_text(),
            reply_to=reply_to,
            reply_markup=reply_markup,
        )


    def _macros_text(self, args: list[str]) -> str:
        """Текст `/macros`: список сохранённых макросов или шаги одного."""
        tool = None
        registry = getattr(self.agent, "registry", None)
        getter = getattr(registry, "get", None)
        if callable(getter):
            try:
                tool = getter("run_macro")
            except Exception:  # noqa: BLE001
                tool = None
        if tool is None:
            return "⚠️ Инструмент макросов в этой сборке недоступен."
        name = " ".join(part for part in args if part).strip()
        try:
            if name:
                result = tool.execute(action="show", name=name)
            else:
                result = tool.execute(action="list")
        except Exception as exc:  # noqa: BLE001 — команда не должна падать
            logger.warning(f"Telegram: /macros: {exc}")
            return "⚠️ Не удалось прочитать макросы."
        if not result.ok:
            return f"⚠️ {result.content}"
        text = result.content
        if not name:
            text += (
                "\n\nПоказать шаги: /macros имя. Удалить или изменить — попроси "
                "словами: «удали макрос трасса» / «поменяй в трассе второй шаг»."
            )
        return text


    async def _cmd_macros(self, update: Any, context: Any) -> None:
        """`/macros` — сохранённые макросы; `/macros имя` — их шаги."""
        if not self._authorized(update):
            await self._deny(update)
            return
        args = [str(arg) for arg in (getattr(context, "args", None) or ())]
        await start_message(
            self._app.bot,
            update.effective_chat.id,
            self._macros_text(args),
            reply_to=update.message.message_id,
        )


    def _install_skill_text(self, spec: str) -> str:
        """Ставит скилл/плагин командой Claude и возвращает отчёт."""
        from nemus.core.skill_install import (
            format_install_result,
            install_from_command,
        )
        from nemus.core.skill_store import StoreError

        if not spec.strip():
            return (
                "Напиши команду установки. Пример:\n"
                "`/skills add npx -y skills add owner/repo --skill имя`\n"
                "Можно прислать и саму команду Claude: «npx -y skills add …»."
            )
        cfg = getattr(self.config, "skills", None)
        directory = getattr(cfg, "dir", None) if cfg else None
        try:
            result = install_from_command(spec, directory)
        except (StoreError, ValueError) as exc:
            return f"⚠️ Не удалось установить: {exc}"
        # состав скиллов изменился — перечитаем при следующем «/имя»
        self._skill_names = None
        return format_install_result(result)

    async def _cmd_skills(self, update: Any, context: Any) -> None:
        """`/skills` — список; `/skills имя` — справка; `/skills add` — установка."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        args = list(getattr(context, "args", None) or ())
        keyboard = self._keyboard(main_menu_rows(self._hints_active(chat_id)))
        if args and str(args[0]).strip().lower() in {
            "add",
            "install",
            "установи",
            "установить",
        }:
            spec = " ".join(str(arg) for arg in args[1:]).strip()
            reply = await asyncio.to_thread(self._install_skill_text, spec)
            await start_message(
                self._app.bot,
                chat_id,
                reply,
                reply_to=update.message.message_id,
                reply_markup=keyboard,
            )
            return
        if not args:
            await self._send_skills(
                chat_id,
                reply_to=update.message.message_id,
                reply_markup=keyboard,
            )
            return
        skill = self._find_skill(str(args[0]))
        if skill is None:
            text = skill_not_found_text()
        else:
            text = skill_details_text(
                skill.name,
                getattr(skill, "description", ""),
                self._skill_plugin_name(skill),
                getattr(skill, "kind", "skill"),
            )
        await start_message(
            self._app.bot,
            chat_id,
            text,
            reply_to=update.message.message_id,
            reply_markup=keyboard,
        )


    # ------------------------------------------------------------- приём
    async def _on_text(self, update: Any, context: Any) -> None:
        if not self._authorized(update):
            await self._deny(update)
            return
        if not self._addressed_to_bot(update):
            return
        self._touch_user(update)
        # «Стой» проверяем до очереди чата: иначе пока одна задача держит
        # замок, команда ждала её окончания и звучала через минуты.
        if await self._maybe_stop_command(update):
            return
        text = await self._join_split_parts(update)
        if text is None:
            return  # продолжение длинного сообщения заберёт первая часть
        if text != (getattr(update.message, "text", None) or ""):
            # склеенный текст передаём через буфер: сигнатура _handle_text
            # остаётся простой, её подменяют в тестах
            joined = getattr(self, "_joined_texts", None)
            if joined is None:
                joined = self._joined_texts = {}
            joined[int(update.effective_chat.id)] = text
        if self._inbox_lock is None:
            await self._handle_text(update)
            return
        async with self._inbox_lock:
            await self._handle_text(update)

    #: Telegram делит сообщения длиннее 4096 символов на части; первая часть
    #: почти всегда длиннее 3.5k символов — именно она ждёт продолжение.
    SPLIT_PART_HINT = 3500
    #: сколько тишины ждать после последней части, сек
    SPLIT_QUIET = 0.5
    #: максимальное ожидание частей одного сообщения, сек
    SPLIT_MAX_WAIT = 3.0

    async def _join_split_parts(self, update: Any) -> str | None:
        """Собирает части одного длинного сообщения в один текст.

        Клиент режет текст на сообщения по 4096 символов, каждая часть —
        отдельный update. Без склейки бот брал первую часть как всю задачу,
        а остальные уходили в очередь отдельными задачами.
        ``None`` — это продолжение, ждать нечего: задачу запустит первая часть.
        """
        message = getattr(update, "message", None)
        text = (getattr(message, "text", None) or "").strip()
        if message is None or not text:
            return text
        chat_id = int(update.effective_chat.id)
        buffer = getattr(self, "_text_parts", None)
        if buffer is None:
            buffer = self._text_parts = {}
        entry = buffer.get(chat_id)
        if entry is not None and not entry["closed"]:
            entry["parts"].append(text)
            entry["touched"] = time.monotonic()
            return None
        if len(text) < self.SPLIT_PART_HINT:
            return text
        entry = {"parts": [text], "touched": time.monotonic(), "closed": False}
        buffer[chat_id] = entry
        limit = time.monotonic() + self.SPLIT_MAX_WAIT
        while time.monotonic() < limit:
            await asyncio.sleep(0.1)
            if time.monotonic() - entry["touched"] >= self.SPLIT_QUIET:
                break
        entry["closed"] = True
        buffer.pop(chat_id, None)
        return "\n".join(part for part in entry["parts"] if part)

    def _stop_game_task(self) -> str:
        """Останавливает задачи игровых модулей напрямую, без модели.

        У каждого модуля свой инструмент остановки (``<id>_stop``); ядро не
        знает ни одного конкретного имени, а просто обходит объявленные
        инструменты запущенных модулей.
        """
        manager = getattr(getattr(self, "core", None), "modules", None)
        if manager is None:
            return ""
        contents: list[str] = []
        try:
            items = manager.status()
        except Exception:  # noqa: BLE001
            return ""
        for item in items:
            module_id = str(item.get("id") or "")
            if not module_id:
                continue
            try:
                manifest = manager.manifest(module_id)
            except Exception:  # noqa: BLE001
                continue
            stop_name = f"{module_id}_stop"
            if not any(tool.name == stop_name for tool in manifest.tools):
                continue
            try:
                result = manager.invoke(module_id, stop_name, {})
            except Exception:  # noqa: BLE001
                logger.debug("Telegram: быстрая остановка не сработала", exc_info=True)
                continue
            content = str(getattr(result, "content", "") or "")
            if content:
                contents.append(content)
        return " ".join(contents)

    async def _maybe_stop_command(self, update: Any) -> bool:
        """Мгновенная остановка по «стой/стоп/хватит».

        Модель не ждём: если она сейчас роет шахту или строит дом, задача
        продолжается в отдельном потоке, а сообщение стояло в очереди.
        """
        text = (getattr(update.message, "text", None) or "").strip()
        if not STOP_COMMAND_RE.match(text):
            return False
        chat_id = int(update.effective_chat.id)
        # Ждём конкретный ответ в настройках/брейншторме — «стой» может быть
        # значением поля, а не командой.
        if chat_id in getattr(self, "_settings_pending", {}):
            return False
        if chat_id in getattr(self, "_brainstorm", {}):
            return False
        agent_stopped = self._request_stop(chat_id)
        content = await asyncio.to_thread(self._stop_game_task)
        if content and "Остановилась" in content:
            reply = f"⏹ {content}"
        elif agent_stopped:
            reply = "⏹ Остановилась, задачу бросила."
        else:
            reply = "⏹ Стою, ничего не делаю."
        await update.effective_message.reply_text(reply)
        return True


    async def _handle_text(self, update: Any, text: str | None = None) -> None:
        if text is None:
            joined = getattr(self, "_joined_texts", None) or {}
            text = joined.pop(int(update.effective_chat.id), None)
        if text is None:
            text = update.message.text or ""
        text = text.strip()
        if not text:
            return
        if await self._handle_brainstorm_text(update, text):
            return
        if await self._apply_settings_text(update, text):
            return
        if await self._apply_ask_text(update, text):
            return
        if await self._apply_remember_text(update, text):
            return
        chat_id = update.effective_chat.id
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)
        pending, pending_images = self._take_pending_attachment(chat_id, user_id)
        if pending:
            text = f"{pending}\n\nЗадача пользователя: {text}"
        if WAKE_RE.search(text) and self._rituals_asleep() and self._rituals is not None:
            self._sleep_notices.pop(chat_id, None)
            self._rituals.wake_up()
            await update.effective_message.reply_text("Проснулась. Что случилось?")
            return
        if GOODNIGHT_RE.search(text) and self._rituals is not None:
            hour = time.localtime().tm_hour
            if hour >= 20 or hour < 5:
                # Отвечает и уходит спать: без этого она говорила
                # «спокойной ночи» и продолжала болтать до утра.
                await self._run_task(update, text, images=pending_images)
                self._rituals.go_to_sleep()
                return


        if not pending and not pending_images:
            # команды Claude/npx ставим сразу, без участия модели: пользователь
            # может просто прислать «npx -y skills add owner/repo --skill имя»
            from nemus.core.skill_install import looks_like_install_command

            if looks_like_install_command(text):
                reply = await asyncio.to_thread(self._install_skill_text, text)
                await start_message(
                    self._app.bot,
                    chat_id,
                    reply,
                    reply_to=update.message.message_id,
                )
                return
        if not pending and not pending_images and looks_like_skills_question(text):
            await self._send_skills(
                chat_id,
                reply_to=update.message.message_id,
                reply_markup=self._keyboard(
                    main_menu_rows(self._hints_active(chat_id))
                ),
            )
            return
        await self._run_task(update, text, images=pending_images)


    async def _apply_remember_text(self, update: Any, text: str) -> bool:
        """«запомни, что …» — пишет факт в журнал заметок без модели.


        Фоновая выжимка решает сама, что запомнить, и иногда пропускает
        важное. Прямой приказ человека должен исполняться сразу и без
        трактовок: строка в файл и честное подтверждение.
        """
        match = REMEMBER_RE.match(text)
        if not match:
            return False
        memory_cfg = getattr(self.config, "memory", None)
        if not getattr(memory_cfg, "notes", False):
            return False
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)
        if not user_id:
            return False
        fact = " ".join(match.group(1).split()).strip(" .,!;:-—")
        if len(fact) < 3:
            return False
        from nemus.core.notes import NoteBook


        chat_id = update.effective_chat.id
        try:
            store = self._user_store()
            store.ensure(int(user_id))
            NoteBook(store.notes_path(int(user_id))).add(fact[:500])
        except (OSError, ValueError) as exc:
            logger.warning(f"Telegram: не удалось записать заметку: {exc}")
            await self._app.bot.send_message(
                chat_id, "Не смогла записать — файл заметок недоступен."
            )
            return True
        logger.info(f"Telegram: заметка от пользователя: {fact[:80]}")
        await self._app.bot.send_message(
            chat_id,
            f"Запомнила: {fact[:400]}",
            reply_to_message_id=getattr(update.message, "message_id", None),
        )
        return True


    async def _apply_ask_text(self, update: Any, text: str) -> bool:
        """Принимает текстовый ответ на вопрос посреди задачи.


        Кнопки — основной путь, но человек может просто написать ответ.
        Тогда он не должен запускать новую задачу: тот же future получает
        текст, а агент продолжает с места вопроса.
        """
        chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)
        if chat_id is None or user_id is None:
            return False
        asks = getattr(self, "_pending_asks", {})
        prefix = f"{chat_id}:{user_id}:"
        for key, (future, _original, _options) in list(asks.items()):
            if not key.startswith(prefix) or future.done():
                continue
            asks.pop(key, None)
            future.set_result(text)
            try:
                await self._app.bot.send_message(
                    chat_id, f"✅ Принято: {text}"[:3900]
                )
            except Exception:  # noqa: BLE001
                pass
            logger.info("Telegram: получен текстовый ответ на ask_user")
            return True
        return False


    async def _on_media(self, update: Any, context: Any) -> None:
        if not self._authorized(update):
            await self._deny(update)
            return
        if not self._addressed_to_bot(update):
            return
        self._touch_user(update)
        if self._inbox_lock is None:
            await self._handle_media(update)
            return
        async with self._inbox_lock:
            await self._handle_media(update)


    async def _document_text(self, paths: list[Path]) -> str:
        """Текст документов для промпта, без блокировки loop."""
        documents = [
            path for path in paths if path.suffix.lower() in SUPPORTED_SUFFIXES
        ]
        if not documents:
            return ""
        try:
            return await asyncio.to_thread(document_context, documents)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: не удалось извлечь текст документа: {exc}")
            return ""


    async def _handle_media(self, update: Any) -> None:
        message = update.message
        chat_id = update.effective_chat.id
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)
        await self._chat_action(chat_id)
        saved: list[Path] = []
        voice_text = ""
        transcribed_audio = False
        try:
            # Голосовое или аудиофайл: речь распознаётся в любом случае, иначе
            # модель видит только имя файла и отвечает наугад.
            speech = None
            if message.voice is not None:
                speech = (message.voice, "voice.ogg", "голосовое", True)
            elif message.audio is not None and _looks_like_speech_audio(message.audio):
                speech = (message.audio, "audio.mp3", "аудио", False)
            if speech is not None:
                attachment, default, label, required = speech
                path = await self._download_user(
                    chat_id, attachment, default, user_id
                )
                saved.append(path)
                transcribed_audio = attachment is message.audio
                if self.cfg.transcribe_voice:
                    notice = await message.reply_text(f"🎧 Распознаю {label}…")
                    try:
                        voice_text = await asyncio.to_thread(self._transcribe, path)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(f"Telegram: {label} не распознано: {exc}")
                        if required:
                            await notice.edit_text(
                                "🎧 Не удалось распознать голосовое. "
                                "Проверьте интернет и ключи Gemini/OpenAI или "
                                "пришлите текстом."
                            )
                            # Не проваливаемся в «вложение без подписи»: иначе
                            # после ошибки STT бот спросит, что делать с аудио.
                            self._record_user_message(
                                user_id,
                                chat_id,
                                _media_placeholder(saved),
                                files=[item.name for item in saved],
                                tg_id=getattr(message, "message_id", None),
                            )
                            return
                        # аудиофайл остаётся обычным вложением: задача не теряется
                        await notice.edit_text(
                            "🎧 Не удалось распознать аудио — приложил файл к задаче."
                        )
                        voice_text = ""
                    else:
                        if voice_text:
                            logger.info(
                                f"Telegram: {label} распознано — {len(voice_text)} символов"
                            )
                            await notice.edit_text(
                                f"🗣 «{_transcript_preview(voice_text)}»"
                            )
                        else:
                            await notice.edit_text(
                                "🎧 Речь не разобрана — пришлите задачу текстом."
                            )
                            if required:
                                self._record_user_message(
                                    user_id,
                                    chat_id,
                                    _media_placeholder(saved),
                                    files=[item.name for item in saved],
                                    tg_id=getattr(message, "message_id", None),
                                )
                                return
            for attachment, default in self._attachments(message):
                if transcribed_audio and attachment is message.audio:
                    continue  # файл уже скачан для распознавания
                saved.append(
                    await self._download_user(
                        chat_id, attachment, default, user_id
                    )
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: вложение не скачано: {exc}")
            await message.reply_text(f"Не удалось скачать файл: {exc}")
            return


        image_urls = [url for path in saved if (url := _image_data_url(path))]
        document_text = await self._document_text(saved)
        attachment_info = _attachment_context(saved)
        if document_text:
            attachment_info += "\n\n" + document_text
        caption = (message.caption or "").strip()
        if saved and not caption and not voice_text:
            # Вложение без подписи — это не задача. Не отдаём его агенту:
            # иначе модель домысливает действие (например, делает чиби).
            # Запоминаем путь и само изображение: следующая задача будет
            # знать, о чём речь, и модель действительно увидит фото.
            rows = (
                attachment_action_rows(guess_kind(saved[0]))
                if len(saved) == 1 and self._hints_active(chat_id)
                else []
            )
            # Вложение без подписи всё равно должно появиться в веб-чате.
            # Раньше мы возвращались после вопроса и не писали его в историю.
            self._record_user_message(
                user_id,
                chat_id,
                _media_placeholder(saved),
                files=[path.name for path in saved],
                tg_id=getattr(message, "message_id", None),
            )
            question = await message.reply_text(
                _attachment_question(saved, short=bool(rows)),
                reply_markup=self._keyboard(rows),
            )
            self._remember_pending_attachment(
                chat_id,
                attachment_info,
                image_urls,
                message_id=getattr(question, "message_id", None),
                user_id=getattr(update.effective_user, "id", None),
            )
            return
        parts: list[str] = []
        if voice_text:
            parts.append(voice_text)
        if caption:
            parts.append(caption)
        images: list[str] = []
        if saved:
            pending, pending_images = self._take_pending_attachment(chat_id, user_id)
            images.extend(pending_images)
            if pending:
                parts.append(pending)
            parts.append(attachment_info)
        images.extend(image_urls)
        text = "\n\n".join(parts).strip()
        if not text:
            await message.reply_text(
                "В этом сообщении нет текста или файла, который я умею принять."
            )
            return
        await self._run_task(
            update,
            text,
            images=images,
            voice_input=message.voice is not None,
            files=[path.name for path in saved],
        )


    def _attachments(self, message: Any) -> list[tuple[Any, str]]:
        """Пары «вложение → имя по умолчанию» для всех типов сообщений."""
        items: list[tuple[Any, str]] = []
        if message.document is not None:
            items.append((message.document, message.document.file_name or "file"))
        if message.video is not None:
            items.append((message.video, message.video.file_name or "video.mp4"))
        if message.video_note is not None:
            items.append((message.video_note, "circle.mp4"))
        if message.animation is not None:
            items.append(
                (message.animation, message.animation.file_name or "animation.mp4")
            )
        if message.audio is not None:
            items.append((message.audio, message.audio.file_name or "audio.mp3"))
        if message.photo:
            items.append((message.photo[-1], "photo.jpg"))
        return items


    def _prune_downloads(self, folder: Path, keep: Path | None = None) -> None:
        """Удаляет старые скачанные файлы, чтобы папка чата не росла вечно."""
        cutoff = time.time() - DOWNLOAD_RETENTION_DAYS * 86400
        try:
            files = sorted(
                (
                    item
                    for item in folder.iterdir()
                    if item.is_file() and item.name.split("_", 1)[0].isdigit()
                ),
                key=lambda item: item.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return
        for index, item in enumerate(files):
            if item == keep:
                continue
            try:
                if index >= DOWNLOAD_MAX_FILES or item.stat().st_mtime < cutoff:
                    item.unlink()
            except OSError:
                pass


    async def _download_user(
        self,
        chat_id: int,
        attachment: Any,
        default: str,
        user_id: int | None,
    ) -> Path:
        """Скачивает вложение, временно запоминая автора для `_download`.


        Тесты и старые вызовы подменяют `_download` с тремя аргументами;
        поэтому автор передаётся через атрибут, а не меняет сигнатуру.
        """
        previous = getattr(self, "_download_user_id", None)
        self._download_user_id = user_id
        try:
            return await self._download(chat_id, attachment, default)
        finally:
            self._download_user_id = previous


    async def _download(self, chat_id: int, attachment: Any, default: str) -> Path:
        """Скачивает вложение в личную папку пользователя и возвращает путь."""
        user_id = getattr(self, "_download_user_id", None)
        size = int(getattr(attachment, "file_size", 0) or 0)
        limit_mb = min(int(self.cfg.max_download_mb or MAX_DOWNLOAD_MB), MAX_DOWNLOAD_MB)
        if size and size > limit_mb * 1024 * 1024:
            raise RuntimeError(
                f"файл {human_size(size)} больше лимита {limit_mb} МБ "
                f"(Telegram Bot API отдаёт файлы до {MAX_DOWNLOAD_MB} МБ)"
            )
        name = safe_filename(
            getattr(attachment, "file_name", "") or default, fallback=default
        )
        if user_id:
            folder = self._user_store().ensure(int(user_id), chat_id=chat_id) / "files"
        else:
            # Старый путь нужен только вызовам без автора (тесты/служебные).
            folder = Path(self.config.tools.workspace) / "telegram" / str(chat_id)
        folder.mkdir(parents=True, exist_ok=True)
        # Наносекунды не дают двум photo.jpg из альбома перезаписать друг друга.
        path = folder / f"{time.time_ns()}_{name}"
        file = await attachment.get_file()
        await file.download_to_drive(custom_path=path)
        self._prune_downloads(folder, keep=path)
        logger.info(f"Telegram: файл сохранён {path} ({human_size(size)})")
        return path


    def _transcribe(self, path: Path) -> str:
        """Распознаёт голосовое: облако OpenAI, при сбое — локальный Whisper.


        Облако включено в ``engine: auto`` и не требует ffmpeg/скачивания
        модели. Если ключа нет или запрос не удался, локальный движок остаётся
        последним рубежом — голосовое всё равно будет расшифровано.
        """
        from nemus.voice.stt import (
            GeminiTranscriber,
            OpenAITranscriber,
            STTEngine,
            build_hotwords,
        )


        stt_cfg = self.config.voice.stt
        engine = str(getattr(stt_cfg, "engine", "auto") or "auto").lower()
        hotwords = build_hotwords(self.config)
        providers = self.config.llm.providers
        gemini = providers.get("gemini")
        openai = providers.get("openai")


        if engine in ("auto", "gemini"):
            if gemini is not None and gemini.api_key:
                try:
                    return GeminiTranscriber(
                        api_key=gemini.api_key,
                        model=getattr(
                            stt_cfg, "gemini_model", "gemini-3.5-transcribe"
                        ),
                        language=stt_cfg.language,
                        prompt=hotwords,
                    ).transcribe(path)
                except Exception as exc:  # noqa: BLE001
                    if engine == "gemini":
                        raise
                    logger.warning(
                        f"Gemini STT недоступен ({exc}); пробую следующий движок"
                    )
            elif engine == "gemini":
                raise RuntimeError(
                    "Распознавание Gemini выбрано, но ключ llm.providers.gemini "
                    "не задан."
                )


        if engine in ("auto", "openai"):
            if openai is not None and openai.api_key:
                try:
                    return OpenAITranscriber(
                        api_key=openai.api_key,
                        model=getattr(stt_cfg, "cloud_model", ""),
                        language=stt_cfg.language,
                        prompt=hotwords,
                        api_base=openai.api_base or "",
                    ).transcribe(path)
                except Exception as exc:  # noqa: BLE001
                    if engine == "openai":
                        raise
                    logger.warning(
                        f"OpenAI STT недоступен ({exc}); перехожу на локальный "
                        "faster-whisper"
                    )
            elif engine == "openai":
                raise RuntimeError(
                    "Распознавание OpenAI выбрано, но ключ llm.providers.openai "
                    "не задан."
                )


        with self._stt_lock:
            if self._stt is None:
                self._stt = STTEngine(
                    model=stt_cfg.model,
                    language=stt_cfg.language,
                    device=stt_cfg.device,
                    beam_size=stt_cfg.beam_size,
                    hotwords=hotwords,
                )
        try:
            import numpy as np
        except ImportError as exc:
            raise RuntimeError(
                "Локальный faster-whisper требует numpy: установи numpy или "
                "включи облачное распознавание (voice.stt.engine: gemini/openai)."
            ) from exc
        pcm = _pcm_16k(path)
        audio = np.frombuffer(pcm, dtype=np.int16)
        return self._stt.transcribe(audio)


    # ------------------------------------------------------------ задача
    async def _react(
        self, chat_id: int, message_id: int | None, emoji: str
    ) -> bool:
        """Ставит реакцию на сообщение — как живой человек, если чат разрешает."""
        if not message_id:
            return False
        try:
            from telegram import ReactionTypeEmoji


            await self._app.bot.set_message_reaction(
                chat_id=chat_id,
                message_id=message_id,
                reaction=[ReactionTypeEmoji(emoji=emoji)],
            )
            session = self._ensure_sessions().get(int(chat_id)) or _current_session.get()
            author = (
                session.current_user_id if session is not None else None
            ) or getattr(self, "_user_id", None)
            if author:
                try:
                    self._user_store().add_reaction_by_telegram(
                        int(author), int(message_id), emoji
                    )
                except (OSError, ValueError):
                    pass
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: реакция {emoji} не поставлена: {exc}")
            return False


    async def _on_message_reaction(self, update: Any, context: Any) -> None:
        """Реакция пользователя на ответ бота — обратная связь без лишних слов."""
        reaction = getattr(update, "message_reaction", None)
        if reaction is None:
            return
        user = getattr(reaction, "user", None)
        chat = getattr(reaction, "chat", None)
        user_id = getattr(user, "id", None)
        if not user_id:
            return
        if chat is not None and getattr(chat, "type", "") != "private":
            return
        if int(user_id) not in self.cfg.allowed_users and int(user_id) != self._admin_user_id():
            return
        emojis = [
            str(getattr(item, "emoji", "") or "")
            for item in (getattr(reaction, "new_reaction", None) or [])
        ]
        emoji = next((item for item in emojis if item), "")
        message_id = int(getattr(reaction, "message_id", 0) or 0)
        if not message_id:
            return
        try:
            store = self._user_store()
            row = next(
                (
                    item
                    for item in store.messages(int(user_id))
                    if int(item.get("tg_id") or 0) == message_id
                    and str(item.get("role") or "") == "assistant"
                ),
                None,
            )
            if row is None:
                return
            store.set_feedback_by_telegram(int(user_id), message_id, emoji)
            base = emoji.rstrip("\ufe0f")
            positive = {"👍", "❤", "🔥", "🎉", "👏", "🤗", "😍", "💯", "🙏", "🥰", "😊"}
            negative = {"👎", "💔", "😢", "😡", "🤬", "🥱", "🤮", "😞"}
            if base in positive and self._emotions is not None:
                self._emotions.observe("спасибо, мне очень нравится")
            elif base in negative and self._emotions is not None:
                self._emotions.observe("мне не нравится, это плохо")
            if base in {"❤", "💯", "🙏"}:
                text = str(row.get("text") or "").strip()
                if text:
                    from nemus.core.notes import NoteBook


                    note = f"Пользователь отметил как важное: {text[:140]}"
                    notebook = NoteBook(store.notes_path(int(user_id)))
                    if not any(note[:80] in item for item in notebook.notes()):
                        notebook.add(note)
            logger.info(
                f"Telegram: обратная связь от {user_id} — {emoji or 'снята'} "
                f"на сообщение {message_id}"
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: обратная связь не обработана: {exc}")


    async def _chat_action(self, chat_id: int, action: str = "typing") -> None:
        """Служебное действие чата: сетевой сбой не должен срывать команду."""
        try:
            await self._app.bot.send_chat_action(chat_id, action)
        except Exception:  # noqa: BLE001
            pass


    async def _keep_typing(
        self, chat_id: int, stop: asyncio.Event | None = None
    ) -> None:
        """Держит статус «печатает…», пока агент думает и работает.


        Telegram сбрасывает действие через ~5 секунд, поэтому обновляем его
        каждые 4 секунды. ``stop`` позволяет завершить цикл до следующего
        запроса: иначе действие, ушедшее уже после ответа, оставляло
        «печатает…» на экране ещё несколько секунд.
        """
        while True:
            if stop is not None and stop.is_set():
                return
            try:
                await self._app.bot.send_chat_action(chat_id, "typing")
            except Exception:  # noqa: BLE001
                pass
            if stop is not None:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=4.0)
                except asyncio.TimeoutError:
                    continue
                return
            await asyncio.sleep(4.0)


    @staticmethod
    async def _stop_typing(
        typing: asyncio.Task | None, stop: asyncio.Event | None = None
    ) -> None:
        """Гасит «печатает…»: задача завершается до отправки ответа."""
        if typing is None:
            return
        if stop is not None:
            stop.set()
        typing.cancel()
        try:
            await typing
        except asyncio.CancelledError:
            pass


    async def _run_task(
        self,
        update: Any,
        text: str,
        images: list[str] | None = None,
        *,
        voice_input: bool = False,
        files: list[str] | None = None,
    ) -> None:
        message = getattr(update, "message", None)
        await self._run_task_for(
            chat_id=update.effective_chat.id,
            user_id=getattr(update.effective_user, "id", None),
            message_id=getattr(message, "message_id", None),
            text=text,
            images=images,
            voice_input=voice_input,
            files=files,
            chat_type=getattr(update.effective_chat, "type", None),
            # text уже включает склеенные части длинного сообщения,
            # а message.text — только первую
            source_text=text.strip()
            or getattr(message, "text", None)
            or getattr(message, "caption", None)
            or "",
        )


    def _reply_quote(self, chat_id: int, message_id: int | None) -> str:
        """Короткая цитата исходного запроса вместо «Длинный запрос»."""
        entry = getattr(self, "_task_sources", {}).get(chat_id)
        if entry is None or entry[0] != message_id:
            return ""
        return quote_excerpt(entry[1])


    async def _send_final(
        self,
        chat_id: int,
        message_id: int | None,
        text: str,
        *,
        stopped: bool = False,
        rich: bool = True,
    ) -> int | None:
        """Финальный ответ: rich-сообщение, иначе текущий HTML-путь.


        Возвращает id последнего сообщения Telegram, чтобы админский веб-чат
        мог править и удалять именно его.
        """
        rows = error_rows(True)
        api = self._api
        advanced = bool(getattr(self.cfg, "advanced_ui", True))
        quote = self._reply_quote(chat_id, message_id)
        if rich and advanced and api is not None and api.available("sendRichMessage"):
            try:
                markdown = build_rich_markdown(text, rows)
                reply_parameters = None
                if message_id:
                    reply_parameters = {
                        "message_id": message_id,
                        "allow_sending_without_reply": True,
                    }
                    if quote:
                        reply_parameters["quote"] = quote
                sent = await api.send_rich_message(
                    chat_id=chat_id,
                    rich_message={"markdown": markdown},
                    reply_parameters=reply_parameters,
                )
                if sent is not None:
                    return int(sent)
                logger.info(
                    "Telegram: rich-ответ не принят — отправляю HTML-чанками"
                )
            except RichTextTooLong as exc:
                logger.info(f"Telegram: {exc} — отправляю HTML-чанками")
            except Exception as exc:  # noqa: BLE001
                logger.info(
                    "Telegram: rich-ответ не отправлен "
                    f"({self._mask(str(exc))}) — HTML-чанками"
                )
        return await start_message(
            self._app.bot,
            chat_id,
            text,
            reply_to=message_id,
            reply_markup=self._keyboard(rows),
            reply_quote=quote,
            return_message_id=True,
        )


    def _warm_voice(self) -> None:
        """Греет Silero в фоне при старте: иначе первое ГС ждёт загрузку модели."""
        if not getattr(self.cfg, "voice_replies", False):
            return
        try:
            engine = str(getattr(self.config.voice.tts, "engine", ""))
        except Exception:  # noqa: BLE001
            return
        if engine != "silero":
            return


        def run() -> None:
            try:
                from nemus.voice import silero


                silero.ensure_model()
                silero._load_model()
                logger.info("Telegram: голос прогрет — первое ГС без загрузки модели")
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Telegram: прогрев голоса не удался: {exc}")


        threading.Thread(target=run, name="tts-warmup", daemon=True).start()


    async def _send_voice_reply(self, chat_id: int, text: str) -> bool:
        """Синтезирует и отправляет короткое голосовое с интонацией.


        Текст чистится от кода, ссылок и разметки; слишком длинный ответ или
        ответ без нормальной речи просто не озвучивается. Настройки голоса —
        те же, что в разделе «Озвучка», а тон считается от текущих эмоций.
        """
        limit = int(getattr(self.cfg, "voice_reply_max_chars", 2000) or 2000)
        speech = clip_for_speech(text, limit)
        if len(speech) < VOICE_MIN_CHARS:
            logger.info(
                f"Telegram: голосовой ответ пропущен — речи мало ({len(speech)} символов)"
            )
            return False
        logger.info(f"Telegram: готовлю голосовой ответ ({len(speech)} символов)")
        full_length = len(" ".join(strip_for_speech(text).split()))
        if len(speech) < full_length:
            # Не молчим об обрезании: иначе кажется, что озвучена четверть ответа
            logger.info(
                f"Telegram: голосовой ответ сокращён до {len(speech)} из "
                f"{full_length} символов (telegram.voice_reply_max_chars={limit})"
            )
        try:
            path = await asyncio.to_thread(self._synthesize_voice, speech)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"Telegram: голосовой ответ не синтезирован: {self._mask(str(exc))}"
            )
            return False
        send_path = Path(path)
        converted: Path | None = None
        # system TTS отдаёт WAV, а sendVoice ждёт OGG/MP3/M4A. ffmpeg уже
        # используется для видео-кружков, поэтому конвертация не новая зависимость.
        if send_path.suffix.lower() == ".wav":
            converted = await asyncio.to_thread(self._wav_to_mp3, send_path)
            if converted is not None:
                send_path = converted
        try:
            from telegram import InputFile


            with send_path.open("rb") as handle:
                await self._app.bot.send_voice(
                    chat_id=chat_id,
                    voice=InputFile(handle, filename=send_path.name),
                )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"Telegram: голосовое не отправлено: {self._mask(str(exc))}"
            )
            return False
        finally:
            Path(path).unlink(missing_ok=True)
            if converted is not None:
                converted.unlink(missing_ok=True)


    @staticmethod
    def _wav_to_mp3(source: Path) -> Path | None:
        """Конвертирует WAV в MP3 для голосового сообщения; None — не вышло."""
        target = source.with_suffix(".mp3")
        try:
            subprocess.run(
                [
                    _ffmpeg(),
                    "-y",
                    "-loglevel",
                    "error",
                    "-i",
                    str(source),
                    str(target),
                ],
                check=True,
                capture_output=True,
                timeout=60,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: WAV→MP3 не удался: {exc}")
            return None
        return target if target.is_file() and target.stat().st_size else None


    def _synthesize_voice(self, speech: str) -> Path:
        """Синтез в отдельном потоке: edge-tts ходит в сеть и не должен ждать."""
        from nemus.voice.tts import synthesize_lively


        tts = self.config.voice.tts
        mood = energy = hurt = 0
        try:
            from nemus.core.emotions import EmotionStore


            state = EmotionStore(self.config.character.state_file).snapshot()
            mood, energy, hurt = state.mood, state.energy, state.hurt
        except Exception:  # noqa: BLE001
            logger.debug("Голос: состояние эмоций недоступно", exc_info=True)
        rate, volume, pitch = speech_style(
            mood,
            energy,
            hurt,
            base_rate=getattr(tts, "rate", "+0%"),
            base_volume=getattr(tts, "volume", "+0%"),
        )
        providers = self.config.llm.providers
        openai = providers.get("openai")
        return synthesize_lively(
            getattr(tts, "engine", "edge-tts"),
            speech,
            getattr(tts, "voice", "ru-RU-DmitryNeural"),
            rate,
            volume,
            model=getattr(tts, "openai_model", ""),
            api_key=str(getattr(openai, "api_key", "") or "") if openai else "",
            pitch=pitch,
        )


    async def _send_final_or_plain(
        self,
        progress: Any,
        chat_id: int,
        message_id: int | None,
        text: str,
        *,
        stopped: bool = False,
        rich: bool = True,
    ) -> int | None:
        """Отправляет финал; если разметка не ушла — оставляет простой текст."""
        try:
            sent = await self._send_final(
                chat_id, message_id, text, stopped=stopped, rich=rich
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Telegram: финальный ответ не отправлен "
                f"({self._mask(str(exc))}) — показываю текстом"
            )
            await progress.plain(text)
            return None
        else:
            await progress.close()
            return sent


    def _rituals_asleep(self) -> bool:
        """Спит ли она сейчас (ритуалы не запущены — не спит)."""
        rituals = self._rituals
        if rituals is None:
            return False
        try:
            return bool(rituals.is_asleep())
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Ритуалы: состояние сна не прочитано: {exc}")
            return False

    async def _explain_sleep(self, chat_id: int) -> None:
        """Один раз за ночь объясняет тишину и даёт команду пробуждения."""
        if self._rituals is None or self._app is None:
            return
        try:
            until = self._rituals.sleep_until()
        except Exception:  # noqa: BLE001
            until = None
        stamp = until.isoformat(timespec="minutes") if until else "night"
        if self._sleep_notices.get(chat_id) == stamp:
            return
        self._sleep_notices[chat_id] = stamp
        when = f" до {until:%H:%M}" if until is not None else ""
        try:
            await self._app.bot.send_message(
                chat_id=chat_id,
                text=f"Я сплю{when}. Разбудить — /wake.",
            )
        except Exception as exc:  # noqa: BLE001
            self._sleep_notices.pop(chat_id, None)
            logger.debug(f"Telegram: не удалось объяснить сон: {exc}")


    @asynccontextmanager
    async def _task_slot(
        self,
        chat_id: int,
        session: ChatSession | None = None,
        *,
        task_text: str = "",
    ) -> AsyncIterator[None]:
        """Очередь одного чата: номер задачи и размер только своей очереди."""
        session = session or self._session_for(chat_id)
        session.waiting += 1
        lock = self._task_lock_for(chat_id)
        try:
            if lock.locked():
                waiting = session.waiting
                number = session.task_seq + waiting


                def tasks_word(count: int) -> str:
                    if count % 10 == 1 and count % 100 != 11:
                        return "задача"
                    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
                        return "задачи"
                    return "задач"


                word = tasks_word(waiting)
                current = session.current_task_id or session.task_seq
                # Без контекста модель читает это как реплику пользователя.
                quoted = " ".join(str(task_text or "").split())
                follow = (
                    f" Продолжай без цитаты: «{quoted[:160]}»."
                    if quoted
                    else ""
                )
                notice = (
                    f"⏳ В этом чате выполняется задача №{current}; "
                    f"ваша задача №{number} в очереди "
                    f"(в очереди: {waiting} {word}).{follow}"
                )
                try:
                    await self._app.bot.send_message(chat_id, notice)
                except Exception as exc:  # noqa: BLE001
                    # уведомление о очереди — не повод потерять саму задачу
                    logger.warning(f"Telegram: не удалось сообщить об очереди: {exc}")
            async with lock:
                yield
        finally:
            session.waiting = max(0, session.waiting - 1)


    async def _run_task_for(
        self,
        chat_id: int,
        user_id: int | None,
        message_id: int | None,
        text: str,
        images: list[str] | None = None,
        chat_type: str | None = None,
        retry: bool = False,
        observe: bool = True,
        source_text: str = "",
        voice_input: bool = False,
        files: list[str] | None = None,
    ) -> None:
        # Ночью она спит: на обычные сообщения не отвечает (срочные команды
        # и прощание — исключение). Тишина, а не «спящий» ответ на каждый чих.
        if (
            not NIGHT_URGENT_RE.search(text)
            and not GOODNIGHT_RE.search(text)
            and self._rituals_asleep()
        ):
            logger.info(
                "Telegram: ночь — сообщение оставлено без ответа: " f"{text[:80]}"
            )
            await self._explain_sleep(chat_id)
            return
        self._record_user_message(
            user_id, chat_id, text, files=files, tg_id=message_id
        )
        session = self._session_for(chat_id)
        async with self._task_slot(chat_id, session, task_text=text):
            # новая задача делает старые кнопки брейншторма неактуальными
            session.brainstorm.pop(chat_id, None)
            self._brainstorm.pop(chat_id, None)
            try:
                self._prepare_session(chat_id)
            except Exception:  # noqa: BLE001
                logger.exception(
                    f"Telegram: не удалось переключить сессию чата {chat_id}"
                )
            # Номер задачи и «что повторять» обновляем только когда задача
            # реально вошла в lock: queued-сообщение не должно перетирать
            # кнопку «Повторить» у ещё работающей задачи.
            task_id = session.task_seq + 1
            session.task_seq = task_id
            last_task = (
                text,
                list(images or []),
                message_id,
                user_id,
            )
            session.last_task = last_task
            self._task_seq[chat_id] = task_id
            self._last_tasks[chat_id] = last_task
            if source_text:
                session.task_sources = (message_id, source_text)
                sources = getattr(self, "_task_sources", None)
                if sources is None:
                    sources = self._task_sources = {}
                sources[chat_id] = (message_id, source_text)
            session.last_task_id = task_id
            self._last_task_ids[chat_id] = task_id
            session.current_task_id = task_id
            session.current_task_chat = chat_id
            session.current_user_id = user_id
            session.current_message_id = message_id
            self._current_task_id = task_id
            self._current_task_chat = chat_id
            stop_event = threading.Event()
            session.stop_event = stop_event
            self._stop_event = stop_event
            self._chat_id = chat_id
            self._user_id = user_id
            self._message_id = message_id
            session.reaction_set = False
            self._reaction_set = False
            # завершённый план прошлой задачи не должен висеть над новой:
            # незавершённый оставляем, чтобы «продолжай» не терял контекст
            agent = session.agent or self.agent
            try:
                previous = agent.todo.items
                if previous and all(item.status == "completed" for item in previous):
                    agent.todo.clear()
            except Exception:  # noqa: BLE001
                pass
            # снимок нужен /btw: агентский поток уже будет менять history
            session.active_context = {
                "chat_id": chat_id,
                "task": text,
                "history": self._history_excerpt(agent=agent),
            }
            self._active_context = session.active_context
            advanced = bool(getattr(self.cfg, "advanced_ui", True))
            use_draft = (
                chat_type == "private"
                and advanced
                and not retry
                and self._api is not None
                and self._api.available("sendMessageDraft")
            )
            progress: Any
            if use_draft:
                progress = _DraftProgress(self._api, self._app.bot, chat_id)
                session.draft_id = progress.draft_id
                session.draft_chat_id = chat_id
                self._draft_id = progress.draft_id
                self._draft_chat_id = chat_id
            else:
                progress = _Progress(self._app.bot, chat_id)
            session.active_progress = progress
            self._active_progress = progress
            typing: asyncio.Task | None = None
            typing_stop = asyncio.Event()
            agent_thread: threading.Thread | None = None
            # Всё выполнение задачи — включая финальную отправку и ранние
            # return — живёт внутри outer finally: статус не должен залипать
            # ни при ошибке, ни при отмене, ни при падении форматирования.
            try:
                await progress.start("⏳ Думаю…")
                typing = asyncio.create_task(
                    self._keep_typing(chat_id, typing_stop)
                )
                queue: asyncio.Queue = asyncio.Queue()
                loop = asyncio.get_running_loop()


                def push(event: Any) -> None:
                    try:
                        loop.call_soon_threadsafe(queue.put_nowait, event)
                    except RuntimeError:
                        pass  # бота остановили посреди задачи


                def work() -> None:
                    # Инструменты агента видели свой чат, даже когда два
                    # агента работают одновременно в разных потоках.
                    token = _current_session.set(session)
                    agent_lock = session.agent_lock
                    try:
                        # Зависшая задача не должна навсегда занимать агента:
                        # без таймаута следующая молча ждала бы её вечно.
                        if not agent_lock.acquire(timeout=AGENT_LOCK_WAIT):
                            push(
                                AgentEvent(
                                    kind="error",
                                    error=(
                                        "Предыдущая задача всё ещё висит. "
                                        "Отправь /stop или перезапусти бота."
                                    ),
                                )
                            )
                            push(None)
                            return
                        from contextlib import nullcontext

                        from nemus.core.notes import NoteBook
                        from nemus.core.tools.notes_tools import note_context


                        base_suffix = getattr(agent, "system_suffix", "")
                        base_notes_file = getattr(
                            agent, "notes_file_override", ""
                        )
                        session.base_system_suffix = base_suffix
                        session.base_notes_file = base_notes_file
                        notes_suffix = self._user_notes_suffix(user_id)
                        notes_path = ""
                        if user_id:
                            try:
                                notes_path = str(
                                    self._user_store().notes_path(int(user_id))
                                )
                            except (OSError, ValueError):
                                notes_path = ""
                        if notes_suffix:
                            agent.system_suffix = base_suffix + notes_suffix
                        if notes_path:
                            agent.notes_file_override = notes_path
                        notebook_ctx = (
                            note_context(NoteBook(notes_path))
                            if notes_path
                            else nullcontext()
                        )
                        try:
                            with notebook_ctx:
                                for event in agent.run(
                                    text,
                                    images=images,
                                    stop=stop_event,
                                    observe=observe,
                                ):
                                    push(event)
                        except Exception as exc:  # noqa: BLE001
                            push(AgentEvent(kind="error", error=str(exc)))
                        finally:
                            if notes_suffix:
                                agent.system_suffix = base_suffix
                            agent.notes_file_override = base_notes_file
                            agent_lock.release()
                            push(None)
                    finally:
                        _current_session.reset(token)


                ctx = copy_context()
                ctx.run(_current_session.set, session)
                agent_thread = threading.Thread(
                    target=ctx.run, args=(work,), name="telegram-agent", daemon=True
                )
                session.agent_thread = agent_thread
                self._agent_thread = agent_thread
                agent_thread.start()


                final_text = ""
                error = ""
                stopped = False
                silent_since = time.monotonic()
                warned = False
                stalled = False
                while True:
                    try:
                        event = await asyncio.wait_for(
                            queue.get(), timeout=STALL_POLL_SECONDS
                        )
                    except asyncio.TimeoutError:
                        silent = time.monotonic() - silent_since
                        if silent >= STALL_LIMIT_SECONDS:
                            stalled = True
                            logger.warning(
                                f"Telegram: задача в чате {chat_id} висит "
                                f"{silent:.0f} с — останавливаю"
                            )
                            stop_event.set()
                            break
                        if not warned and silent >= STALL_WARN_SECONDS:
                            warned = True
                            logger.warning(
                                f"Telegram: задача в чате {chat_id} молчит "
                                f"{silent:.0f} с"
                            )
                            await progress.note(
                                "⏳ Работаю дольше обычного — продолжаю"
                            )
                        continue
                    silent_since = time.monotonic()
                    warned = False
                    if event is None:
                        break
                    if event.kind == "assistant_delta":
                        final_text += event.text
                        await progress.tail(final_text)
                    elif event.kind == "assistant_reset":
                        # провайдер оборвал ответ после части текста — не
                        # склеиваем черновик с ответом после повтора
                        final_text = ""
                        await progress.tail("", force=True)
                    elif event.kind == "assistant_text":
                        final_text = final_text or event.text
                    elif event.kind == "notice":
                        # например, переход на другую бесплатную модель
                        await progress.note(event.text)
                    elif event.kind == "tool_call":
                        await progress.note(f"🔧 {event.tool_name}")
                    elif event.kind == "tool_result":
                        if event.result is not None and not event.result.ok:
                            detail = event.result.content.replace("\n", " ")[:160]
                            await progress.note(f"⚠️ {event.tool_name}: {detail}")
                    elif event.kind == "final":
                        final_text = event.text or final_text
                    elif event.kind == "stopped":
                        stopped = True
                        final_text = event.text or final_text
                    elif event.kind == "error":
                        error = event.error or event.text


                # Ответ уже готов: гасим «печатает…» ДО отправки, иначе
                # действие в полёте возвращало индикатор после сообщения.
                await self._stop_typing(typing, typing_stop)


                if stalled:
                    await progress.fail(
                        error_text(
                            "Задача зависла и была остановлена. "
                            "Попробуй ещё раз или напиши короче."
                        ),
                        reply_markup=self._error_keyboard(chat_id),
                    )
                    return
                if stopped:
                    final_text = (final_text or "").strip()
                    stopped_text = (
                        f"{final_text}\n\n⏹ Остановлено."
                        if final_text
                        else "⏹ Остановила задачу."
                    )
                    record_id = self._record_assistant_message(
                        user_id, chat_id, stopped_text
                    )
                    sent_id = await self._send_final_or_plain(
                        progress,
                        chat_id,
                        message_id,
                        stopped_text,
                        stopped=True,
                        rich=chat_type == "private" and not use_draft,
                    )
                    self._link_telegram_id(user_id, record_id, sent_id)
                    return
                if error:
                    await progress.fail(
                        error_text(self._mask(error)),
                        reply_markup=self._error_keyboard(chat_id),
                    )
                    return
                final_text = (final_text or "").strip()
                if not final_text:
                    await progress.fail(
                        error_text(
                            "Пустой ответ модели. Попробуйте переформулировать задачу."
                        ),
                        reply_markup=self._error_keyboard(chat_id),
                    )
                    return
                groups = parse_choices(final_text) or parse_grilling_choices(
                    final_text
                )
                record_id = self._record_assistant_message(
                    user_id, chat_id, final_text
                )
                if groups:
                    await self._send_brainstorm(
                        chat_id,
                        message_id,
                        groups,
                        user_id=user_id,
                        chat_type=chat_type,
                    )
                    return
                wants_voice = voice_input or asks_for_voice(source_text)
                if wants_voice:
                    logger.info(
                        "Telegram: голос запрошен — "
                        f"чат {chat_type}, голосовые включены: "
                        f"{bool(getattr(self.cfg, 'voice_replies', False))}"
                    )
                if (
                    chat_type == "private"
                    and wants_voice
                    and getattr(self.cfg, "voice_replies", False)
                ):
                    # Синтез стартует до отправки текста: короткий финал уходит
                    # первым, а голос не ждёт конца разметки и отправки.
                    asyncio.create_task(
                        self._send_voice_reply(chat_id, final_text)
                    )
                sent_id = await self._send_final_or_plain(
                    progress,
                    chat_id,
                    message_id,
                    final_text,
                    rich=chat_type == "private" and not use_draft,
                )
                self._link_telegram_id(user_id, record_id, sent_id)
                await self._maybe_show_first_hint(chat_id)
                # Агент в общем наборе инструментов часто отвечает эмодзи в тексте,
                # а не вызывает react_telegram. Спрашиваем отдельно и ставим сами,
                # только если агент уже не поставил реакцию.
                if message_id and not session.reaction_set:
                    asyncio.create_task(
                        self._auto_react(text, final_text, chat_id, message_id)
                    )
            finally:
                await self._stop_typing(typing, typing_stop)
                await self._cancel_stop_note(session)
                await progress.close()
                self._clear_download_rows(chat_id)
                finished_context = session.active_context
                session.active_progress = None
                session.active_context = None
                session.draft_id = None
                session.draft_chat_id = None
                session.stop_event = None
                session.current_task_id = None
                session.current_task_chat = None
                session.current_user_id = None
                session.current_message_id = None
                session.reaction_set = False
                if session.agent_thread is agent_thread:
                    session.agent_thread = None
                if self._active_progress is progress:
                    self._active_progress = None
                if self._active_context is finished_context:
                    self._active_context = None
                if self._draft_chat_id == chat_id:
                    self._draft_id = None
                    self._draft_chat_id = None
                if self._stop_event is stop_event:
                    self._stop_event = None
                if self._current_task_id == task_id:
                    self._current_task_id = None
                    self._current_task_chat = None
                if self._chat_id == chat_id:
                    self._chat_id = None
                    self._user_id = None
                    self._message_id = None
                    self._reaction_set = False
                if agent_thread is not None and self._agent_thread is agent_thread:
                    self._agent_thread = None


    # ---------------------------------------------------------- настройки
    def _autostart_state(self, *, force: bool = False) -> bool | None:
        """Состояние автозапуска демона; None — платформа не поддерживает."""
        now = time.monotonic()
        if not force and now - self._autostart_cached_at < 10.0:
            return self._autostart_cached
        try:
            from nemus import telegram_autostart


            if not telegram_autostart.supported():
                value = None
            else:
                value = telegram_autostart.status()[0]
        except Exception:  # noqa: BLE001
            value = None
        self._autostart_cached = value
        self._autostart_cached_at = now
        return value


    def _settings_markup(
        self,
        section_id: str,
        *,
        page: int = 0,
        pending: bool = False,
    ) -> Any | None:
        if section_id == "root":
            return self._keyboard(settings_ui.root_keyboard())
        return self._keyboard(
            settings_ui.section_keyboard(
                self.config,
                section_id,
                page=page,
                skills=(
                    settings_ui.skills_entries(self.config)
                    if section_id == "skills"
                    else None
                ),
                pending=pending,
                autostart=(
                    self._autostart_state()
                    if section_id == "telegram"
                    else None
                ),
            )
        )


    def _settings_text(
        self,
        section_id: str,
        *,
        page: int = 0,
        pending: tuple[str, str] | None = None,
    ) -> str:
        return settings_ui.render(
            self.config,
            section_id,
            page=page,
            skills=(
                settings_ui.skills_entries(self.config)
                if section_id == "skills"
                else None
            ),
            pending=pending,
            autostart=(
                self._autostart_state() if section_id == "telegram" else None
            ),
        )


    async def _show_settings(
        self,
        chat_id: int,
        section_id: str,
        *,
        page: int = 0,
        query: Any | None = None,
        message_id: int | None = None,
        pending: tuple[str, str] | None = None,
        toast: str = "",
    ) -> None:
        """Рисует страницу настроек, по возможности редактируя то же сообщение."""
        text = self._settings_text(section_id, page=page, pending=pending)
        markup = self._settings_markup(section_id, page=page, pending=bool(pending))
        if query is not None:
            # Сначала гасим «часики» на кнопке, потом редактируем сообщение:
            # иначе ответ Telegram ждёт сети и кнопка кажется зависшей.
            await query.answer(toast[:200])
            message_id = getattr(getattr(query, "message", None), "message_id", None)
            try:
                await query.edit_message_text(
                    text, parse_mode="HTML", reply_markup=markup
                )
            except Exception:  # noqa: BLE001
                # Старое сообщение могло исчезнуть/устареть: присылаем новое,
                # иначе кнопка выглядит «мёртвой».
                await self._show_settings(
                    chat_id, section_id, page=page, pending=pending
                )
                return
            if message_id is not None:
                self._settings_message[chat_id] = int(message_id)
            return
        if message_id is not None:
            try:
                await self._app.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=markup,
                )
                self._settings_message[chat_id] = message_id
                return
            except Exception:  # noqa: BLE001
                pass
        try:
            sent = await self._app.bot.send_message(
                chat_id, text, parse_mode="HTML", reply_markup=markup
            )
        except Exception:  # noqa: BLE001
            sent = await self._app.bot.send_message(
                chat_id, strip_html(text), reply_markup=markup
            )
        if sent is not None and getattr(sent, "message_id", None) is not None:
            self._settings_message[chat_id] = int(sent.message_id)


    async def _show_edit_prompt(
        self,
        chat_id: int,
        section_id: str,
        field_id: str,
        *,
        index: int | None = None,
        page: int = 0,
        label: str,
        query: Any | None = None,
    ) -> None:
        """Переводит панель в режим ожидания текстового значения."""
        # Живой опрос брейншторма не должен перехватить значение настройки.
        self._brainstorm.pop(chat_id, None)
        self._settings_pending[chat_id] = (section_id, field_id, index, page)
        text = (
            f"<b>✏️ {label}</b>\n\n"
            "Отправь новое значение одним сообщением.\n"
            "Отмена — /cancel или кнопка ниже."
        )
        markup = self._keyboard([[("✖️ Отменить ввод", "pn:x")]])
        if query is not None:
            await query.answer("Жду значение")
            try:
                await query.edit_message_text(
                    text, parse_mode="HTML", reply_markup=markup
                )
            except Exception:  # noqa: BLE001
                await self._app.bot.send_message(
                    chat_id, text, parse_mode="HTML", reply_markup=markup
                )
            return
        await self._app.bot.send_message(
            chat_id, text, parse_mode="HTML", reply_markup=markup
        )


    def _save_settings(self, mutate: Any) -> tuple[bool, str]:
        """Применяет изменение к живому конфигу и сразу пишет копию в YAML.


        Без ``get_config(reload=True)``: перечитывание файла, keyring и
        переменных окружения на каждое нажатие кнопки было заметно медленным.
        """
        before = self.config.model_copy(deep=True)
        try:
            ok, message = mutate(self.config)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Telegram: изменение настроек упало")
            self.config = before
            self.cfg = before.telegram
            if hasattr(self, "agent"):
                self.agent.config = before
            return False, f"Не удалось изменить настройку: {exc}"
        if not ok:
            return False, message
        disk = self.config.model_copy(deep=True)
        try:
            settings_ui.save(disk)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Telegram: не удалось сохранить настройки")
            self.config = before
            self.cfg = before.telegram
            if hasattr(self, "agent"):
                self.agent.config = before
            return False, f"Не удалось сохранить: {exc}"
        self.cfg = self.config.telegram
        if hasattr(self, "agent"):
            self.agent.config = self.config
        self._skill_names = None
        return True, message


    async def _cmd_cancel(self, update: Any, context: Any) -> None:
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        brainstorm = self._brainstorm.pop(chat_id, None)
        pending = self._settings_pending.pop(chat_id, None)
        if pending is None:
            if brainstorm is not None:
                await update.message.reply_text(
                    "⏹ Брейншторм отменён. Можете сразу написать новую задачу."
                )
                return
            await update.message.reply_text("Сейчас нечего отменять.")
            return
        section_id, _field_id, _index, page = pending
        await self._show_settings(
            chat_id,
            section_id,
            page=page,
            message_id=self._settings_message.get(chat_id),
            toast="Ввод отменён",
        )


    def _start_webapp_tunnel(self) -> None:
        """Поднимает публичный туннель выбранного провайдера."""
        if self._webapp is None:
            return
        if not bool(getattr(self.cfg, "web_app_tunnel", True)):
            return
        provider = str(
            getattr(self.cfg, "web_app_tunnel_provider", "cloudflared")
            or "cloudflared"
        ).strip().lower()
        manual_url = (getattr(self.cfg, "web_app_url", "") or "").strip()
        if provider != "ngrok" and manual_url:
            return
        ngrok_token = str(
            getattr(self.cfg, "web_app_ngrok_authtoken", "") or ""
        ).strip()
        if provider == "ngrok" and not ngrok_token:
            logger.warning(
                "ngrok: не задан authtoken — туннель не запущен. "
                "Укажи telegram.web_app_ngrok_authtoken."
            )
            return
        try:
            from nemus.core.webapp_tunnel import CloudflaredTunnel, NgrokTunnel


            local_url = f"http://127.0.0.1:{self._webapp.bound_port}"
            timeout = float(
                getattr(self.cfg, "web_app_tunnel_timeout", 45) or 45
            )
            download = bool(getattr(self.cfg, "web_app_tunnel_download", True))


            def make_tunnel() -> Any:
                if provider == "ngrok":
                    return NgrokTunnel(
                        local_url,
                        expected_url=manual_url,
                        authtoken=ngrok_token,
                        binary=str(
                            getattr(self.cfg, "web_app_ngrok_bin", "ngrok")
                            or "ngrok"
                        ),
                        download=download,
                        timeout=timeout,
                    )
                return CloudflaredTunnel(
                    local_url,
                    binary=str(
                        getattr(self.cfg, "web_app_tunnel_bin", "cloudflared")
                        or "cloudflared"
                    ),
                    download=download,
                    timeout=timeout,
                )


            tunnel = make_tunnel()
            self._tunnel = tunnel


            def _bring_up() -> None:
                nonlocal tunnel
                attempt = 0
                while not self._stopping.is_set():
                    attempt += 1
                    if attempt > 1:
                        time.sleep(10)
                    if self._stopping.is_set() or self._tunnel is not tunnel:
                        return
                    try:
                        if not tunnel.start():
                            time.sleep(20)
                            continue
                        deadline = time.monotonic() + timeout
                        while (
                            time.monotonic() < deadline
                            and not self._stopping.is_set()
                            and self._tunnel is tunnel
                        ):
                            if tunnel.public_url or tunnel.failed:
                                break
                            time.sleep(1)
                        if tunnel.public_url:
                            self._schedule_webapp_menu(tunnel.public_url)
                        last_health = time.monotonic()
                        unhealthy = 0
                        while (
                            not self._stopping.is_set()
                            and self._tunnel is tunnel
                            and tunnel.public_url
                            and not tunnel.failed
                        ):
                            now = time.monotonic()
                            if now - last_health >= 30.0:
                                last_health = now
                                if tunnel.check_health():
                                    unhealthy = 0
                                else:
                                    unhealthy += 1
                                    if unhealthy >= 2:
                                        logger.warning(
                                            "Туннель: публичный адрес не отвечает — "
                                            "перезапускаю."
                                        )
                                        tunnel.stop()
                                        break
                            time.sleep(2)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(f"Туннель: не удалось запустить: {exc}")
                    if self._stopping.is_set() or self._tunnel is not tunnel:
                        return
                    logger.warning("Туннель: перезапускаю через 10 секунд.")
                    tunnel.stop()
                    tunnel = make_tunnel()
                    self._tunnel = tunnel


            self._tunnel_thread = threading.Thread(
                target=_bring_up, name="webapp-tunnel", daemon=True
            )
            self._tunnel_thread.start()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Туннель: не удалось создать: {exc}")


    def _schedule_webapp_menu(self, url: str) -> None:
        """Обновляет кнопку меню из фонового потока туннеля."""
        loop = self._loop
        if loop is None or loop.is_closed() or self._app is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._sync_webapp_menu(url), loop)
        except RuntimeError:
            pass


    async def _sync_webapp_menu(self, url: str) -> None:
        """Ставит актуальный URL в Web App-кнопку меню Telegram.


        Quick Tunnel меняет адрес при каждом перезапуске. Старая кнопка
        остаётся в чате и даёт ERR_NAME_NOT_RESOLVED, поэтому обновляем её,
        но только если пользователь уже выбрал именно Web App-меню.
        """
        target = (url or "").strip()
        if not target or target == self._menu_url_synced:
            return
        from telegram import MenuButtonWebApp, WebAppInfo


        updated = 0
        # Кнопка может быть задана как общая, так и отдельно для владельца.
        targets: list[int | None] = [None, *self.cfg.allowed_users]
        for chat_id in targets:
            try:
                current = await self._app.bot.get_chat_menu_button(chat_id=chat_id)
                if not isinstance(current, MenuButtonWebApp):
                    continue
                if current.web_app.url == target:
                    continue
                await self._app.bot.set_chat_menu_button(
                    chat_id=chat_id,
                    menu_button=MenuButtonWebApp(
                        text=current.text or "Настройки",
                        web_app=WebAppInfo(url=target),
                    ),
                )
                updated += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Telegram: не удалось обновить кнопку Web App: "
                    f"{self._mask(str(exc))}"
                )
        if updated:
            self._menu_url_synced = target
            logger.info(f"Telegram: кнопка Web App обновлена на {target}")


    def _web_app_url(self) -> str:
        """Публичный HTTPS-адрес Mini App: конфиг или авттуннель."""
        url = (getattr(self.cfg, "web_app_url", "") or "").strip()
        if url.lower().startswith(("https://", "http://")):
            return url
        tunnel = getattr(self, "_tunnel", None)
        if tunnel is not None:
            public = getattr(tunnel, "public_url", "") or ""
            if public:
                return public
        return ""


    async def _cmd_panel(self, update: Any, context: Any) -> None:
        """`/panel` — настройки в Telegram Mini App."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat = update.effective_chat
        if getattr(chat, "type", None) != "private":
            await update.message.reply_text(
                "Панель настроек доступна только в личке с ботом."
            )
            return
        chat_id = chat.id
        self._settings_pending.pop(chat_id, None)
        url = self._web_app_url()
        tunnel = getattr(self, "_tunnel", None)
        if not url and tunnel is not None and getattr(tunnel, "starting", False):
            await update.message.reply_text(
                "⏳ Поднимаю HTTPS-туннель для Web App. Попробуй /panel через "
                "несколько секунд."
            )
            return
        if not url and tunnel is not None and getattr(tunnel, "failed", False):
            await update.message.reply_text(
                "⚠️ Автотуннель не поднялся: "
                f"{getattr(tunnel, 'error', '')[:250]}. Открываю inline-резерв."
            )
        if url:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo


            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "⚙️ Открыть настройки",
                            web_app=WebAppInfo(url=url),
                        )
                    ]
                ]
            )
            try:
                await update.message.reply_text(
                    "⚙️ <b>Настройки Немуси</b>\n\nОткрой Mini App — это те же "
                    "разделы, что в GUI.",
                    parse_mode="HTML",
                    reply_markup=keyboard,
                )
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Telegram: Web App не отправлен ({self._mask(str(exc))}) — inline fallback")
        await self._show_settings(chat_id, "root")


    async def _apply_settings_text(
        self, update: Any, text: str
    ) -> bool:
        """Применяет ответ на «Отправь новое значение»; False — обычная задача."""
        chat = getattr(update, "effective_chat", None)
        if chat is None or getattr(chat, "type", None) != "private":
            return False
        chat_id = chat.id
        pending = self._settings_pending.get(chat_id)
        if pending is None:
            return False
        section_id, field_id, index, page = pending
        user_id = getattr(getattr(update, "effective_user", None), "id", None)


        def mutate(cfg: Config) -> tuple[bool, str]:
            if field_id == "__mcp_add__":
                return settings_ui.add_mcp_server(cfg, text)
            if index is not None:
                return settings_ui.mcp_apply_text(cfg, index, field_id, text)
            item = settings_ui.find_field(section_id, field_id)
            if item is None:
                return False, "Поле не найдено."
            if item.path == ("telegram", "token") and not text.strip():
                return False, "Токен не может быть пустым."
            ok, message = settings_ui.apply_text(cfg, item, text)
            if not ok:
                return False, message
            if item.path == ("telegram", "allowed_users") and user_id not in cfg.telegram.allowed_users:
                return False, "Нельзя убрать свой ID — потеряешь доступ к боту."
            return True, message


        ok, message = self._save_settings(mutate)
        if not ok:
            await update.message.reply_text(f"❌ {message}")
            return True


        self._settings_pending.pop(chat_id, None)
        if field_id == "__mcp_add__":
            await self._show_settings(chat_id, "mcp", message_id=self._settings_message.get(chat_id))
        elif index is not None:
            await self._show_settings(
                chat_id, "mcp", message_id=self._settings_message.get(chat_id)
            )
        else:
            await self._show_settings(
                chat_id,
                section_id,
                page=page,
                message_id=self._settings_message.get(chat_id),
            )
        return True


    async def _on_settings_callback(self, query: Any) -> None:
        """Кнопки панели настроек: обычные callback-запросы, без виджетов."""
        message = getattr(query, "message", None)
        chat = getattr(message, "chat", None)
        chat_id = getattr(message, "chat_id", None) or getattr(chat, "id", None)
        if chat_id is None or getattr(chat, "type", None) != "private":
            await query.answer("Панель доступна только в личке", show_alert=True)
            return
        chat_id = int(chat_id)
        parts = str(getattr(query, "data", "") or "").split(":")
        action = parts[1] if len(parts) > 1 else ""


        if action == "c":
            self._settings_pending.pop(chat_id, None)
            self._settings_message.pop(chat_id, None)
            await query.answer("Панель закрыта")
            try:
                await message.delete()
            except Exception:  # noqa: BLE001
                pass
            return
        if action == "r":
            self._settings_pending.pop(chat_id, None)
            await self._show_settings(chat_id, "root", query=query)
            return
        if action == "x":
            pending = self._settings_pending.pop(chat_id, None)
            section_id, page = ("root", 0)
            if pending is not None:
                section_id, page = pending[0], pending[3]
            await self._show_settings(
                chat_id, section_id, page=page, query=query, toast="Ввод отменён"
            )
            return
        if action == "s" and len(parts) >= 3:
            section_id = parts[2]
            try:
                page = int(parts[3]) if len(parts) > 3 else 0
            except ValueError:
                page = 0
            await self._show_settings(chat_id, section_id, page=page, query=query)
            return
        if action == "ske":
            def mutate_skills(cfg: Config) -> tuple[bool, str]:
                cfg.skills.enabled = not cfg.skills.enabled
                return True, "Скиллы включены" if cfg.skills.enabled else "Скиллы выключены"


            ok, message = self._save_settings(mutate_skills)
            await self._show_settings(
                chat_id, "skills", query=query, toast=message[:180]
            )
            return
        if action == "cleanup":
            await self._cleanup_preview(
                query, yes="pn:cleanup_yes", back="pn:s:tools:0"
            )
            return
        if action == "cleanup_yes":
            await self._cleanup_run(query, back="pn:s:tools:0")
            return
        if action == "auto":
            state = self._autostart_state(force=True)
            if state is None:
                await query.answer("Автозапуск доступен только в Windows", show_alert=True)
                return
            try:
                from nemus import telegram_autostart


                ok, error = telegram_autostart.set_enabled(not state)
            except Exception as exc:  # noqa: BLE001
                ok, error = False, str(exc)
            self._autostart_cached_at = 0.0
            await self._show_settings(
                chat_id,
                "telegram",
                query=query,
                toast="Автозапуск изменён" if ok else error[:180],
            )
            return
        if action in ("t", "y", "+", "-") and len(parts) >= 4:
            section_id, field_id = parts[2], parts[3]
            item = settings_ui.find_field(section_id, field_id)
            if item is None:
                await query.answer("Поле не найдено", show_alert=True)
                return


            def mutate(cfg: Config) -> tuple[bool, str]:
                if action == "t":
                    return settings_ui.toggle_field(cfg, item)
                if action == "y":
                    return settings_ui.cycle_field(cfg, item)
                return settings_ui.step_field(cfg, item, 1 if action == "+" else -1)


            ok, message = self._save_settings(mutate)
            await self._show_settings(
                chat_id,
                section_id,
                query=query,
                toast=message if ok else message[:180],
            )
            return
        if action == "e" and len(parts) >= 4:
            section_id, field_id = parts[2], parts[3]
            item = settings_ui.find_field(section_id, field_id)
            if item is None:
                await query.answer("Поле не найдено", show_alert=True)
                return
            await self._show_edit_prompt(
                chat_id,
                section_id,
                field_id,
                label=item.label,
                query=query,
            )
            return
        if action == "k" and len(parts) >= 4:
            try:
                page, index = int(parts[2]), int(parts[3])
            except ValueError:
                await query.answer("Кнопка устарела", show_alert=True)
                return
            entries = settings_ui.skills_entries(self.config)
            if not 0 <= index < len(entries):
                await query.answer("Список скиллов изменился", show_alert=True)
                return
            name = entries[index][0]


            def mutate(cfg: Config) -> tuple[bool, str]:
                return settings_ui.toggle_skill(cfg, name)


            ok, message = self._save_settings(mutate)
            await self._show_settings(
                chat_id, "skills", page=page, query=query, toast=message if ok else message[:180]
            )
            return
        if action == "ma":
            await self._show_edit_prompt(
                chat_id,
                "mcp",
                "__mcp_add__",
                label="Команда MCP-сервера (например: npx -y @modelcontextprotocol/server-filesystem .)",
                query=query,
            )
            return
        if action == "m" and len(parts) >= 3:
            try:
                index = int(parts[2])
            except ValueError:
                await query.answer("Кнопка устарела", show_alert=True)
                return
            text = settings_ui.mcp_detail_text(self.config, index)
            if text is None:
                await query.answer("Сервер исчез", show_alert=True)
                return
            await query.answer()
            keyboard = self._keyboard(settings_ui.mcp_detail_keyboard(index))
            try:
                await query.edit_message_text(
                    text, parse_mode="HTML", reply_markup=keyboard
                )
            except Exception:  # noqa: BLE001
                await self._app.bot.send_message(
                    chat_id, text, parse_mode="HTML", reply_markup=keyboard
                )
            return
        if action == "mt" and len(parts) >= 3:
            try:
                index = int(parts[2])
            except ValueError:
                await query.answer("Кнопка устарела", show_alert=True)
                return


            def mutate(cfg: Config) -> tuple[bool, str]:
                if not 0 <= index < len(cfg.mcp.servers):
                    return False, "Сервер исчез."
                cfg.mcp.servers[index].enabled = not cfg.mcp.servers[index].enabled
                return True, "Сохранено."


            ok, message = self._save_settings(mutate)
            await query.answer(message[:180])
            text = settings_ui.mcp_detail_text(self.config, index)
            if text is not None:
                keyboard = self._keyboard(settings_ui.mcp_detail_keyboard(index))
                try:
                    await query.edit_message_text(
                        text, parse_mode="HTML", reply_markup=keyboard
                    )
                except Exception:  # noqa: BLE001
                    await self._app.bot.send_message(
                        chat_id, text, parse_mode="HTML", reply_markup=keyboard
                    )
            return
        if action == "me" and len(parts) >= 4:
            try:
                index = int(parts[2])
            except ValueError:
                await query.answer("Кнопка устарела", show_alert=True)
                return
            labels = {
                "name": "Название сервера",
                "command": "Команда запуска",
                "args": "Аргументы (через пробел)",
                "cwd": "Рабочая папка",
                "env": "Переменные: KEY=значение, KEY2=значение",
            }
            field_id = parts[3]
            await self._show_edit_prompt(
                chat_id,
                "mcp",
                field_id,
                index=index,
                label=labels.get(field_id, field_id),
                query=query,
            )
            return
        if action == "md" and len(parts) >= 3:
            try:
                index = int(parts[2])
            except ValueError:
                await query.answer("Кнопка устарела", show_alert=True)
                return


            def mutate(cfg: Config) -> tuple[bool, str]:
                if not 0 <= index < len(cfg.mcp.servers):
                    return False, "Сервер исчез."
                cfg.mcp.servers.pop(index)
                return True, "Сервер удалён."


            ok, message = self._save_settings(mutate)
            await self._show_settings(
                chat_id, "mcp", query=query, toast=message[:180]
            )
            return
        await query.answer("Кнопка устарела")


    # -------------------------------------------------------------- отмена
    def _request_stop(
        self,
        chat_id: int,
        *,
        draft_id: int | None = None,
        task_id: int | None = None,
    ) -> bool:
        """Ставит отмену текущей задачи, если сигнал относится именно к ней."""
        session = self._ensure_sessions().get(int(chat_id))
        event = (
            session.stop_event
            if session and session.stop_event
            else getattr(self, "_stop_event", None)
        )
        current_chat = (
            session.current_task_chat
            if session
            else getattr(self, "_current_task_chat", None)
        )
        current_id = (
            session.current_task_id
            if session
            else getattr(self, "_current_task_id", None)
        )
        draft = session.draft_id if session else getattr(self, "_draft_id", None)
        if event is None or current_chat != chat_id or current_id is None:
            return False
        if task_id is not None and task_id != current_id:
            return False
        if draft_id is not None and draft_id != draft:
            return False
        if event.is_set():
            return True
        event.set()
        self._deny_pending_confirmations(chat_id)
        progress = (
            session.active_progress if session else getattr(self, "_active_progress", None)
        )
        if progress is not None:
            try:
                note_task = asyncio.get_running_loop().create_task(
                    progress.note("⏹ Останавливаю…")
                )
                if session is not None:
                    session.stop_note_task = note_task
                else:
                    self._stop_note_task = note_task
            except RuntimeError:
                pass  # задача уже завершилась
        return True


    async def _cancel_stop_note(self, session: ChatSession | None = None) -> None:
        """Гасит заметку Stop до закрытия прогресса, чтобы не было гонки."""
        if session is None:
            session = self._current_session()
        if session is not None:
            task = session.stop_note_task
            session.stop_note_task = None
        else:
            task = getattr(self, "_stop_note_task", None)
            self._stop_note_task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            pass


    def _deny_pending_confirmations(self, chat_id: int) -> None:
        """Отклоняет все ждущие подтверждения этого чата."""
        prefix = f"{chat_id}:"
        for key, (future, _text) in list(self._pending.items()):
            if key.startswith(prefix) and not future.done():
                future.set_result(False)
        asks = getattr(self, "_pending_asks", {})
        for key, (future, _text, _options) in list(asks.items()):
            if key.startswith(prefix) and not future.done():
                future.set_result("")


    async def _on_raw_update(self, update: Any, context: Any) -> None:
        """Неизвестные PTB поля Update: остановка генерации."""
        # Остановка генерации — тоже действие: чужой человек в группе не
        # должен уметь прервать задачу владельца.
        if not self._authorized(update):
            return
        kwargs = getattr(update, "api_kwargs", None) or {}
        stopped = kwargs.get("stopped_message_generation")
        if isinstance(stopped, dict):
            chat = stopped.get("chat")
            chat_id = chat.get("id") if isinstance(chat, dict) else None
            if chat_id is None:
                chat_id = getattr(
                    getattr(update, "effective_chat", None), "id", None
                )
            if chat_id is not None:
                draft_id = stopped.get("draft_id")
                if isinstance(draft_id, str) and draft_id.isdigit():
                    draft_id = int(draft_id)
                if not isinstance(draft_id, int):
                    draft_id = None
                self._request_stop(int(chat_id), draft_id=draft_id)


    # -------------------------------------------------------- подтверждение
    def _wait_confirm_future(self, future: Any) -> bool:
        """Ждёт ответа на кнопку, не блокируя Stop дольше четверти секунды.


        ``td:``-согласие приходит как ``asyncio.Future`` из event loop бота,
        обычное подтверждение — как ``concurrent.futures.Future``. У обоих
        типов разные ``result(timeout=...)``, поэтому asyncio-фьючерс сначала
        оборачивается в wait_for внутри цикла бота.
        """
        deadline = time.monotonic() + CONFIRM_TIMEOUT + 30
        waiter = future
        if isinstance(future, asyncio.Future):
            loop = self._loop


            async def resolve() -> bool:
                remaining = max(0.1, deadline - asyncio.get_running_loop().time())
                return bool(
                    await asyncio.wait_for(asyncio.shield(future), timeout=remaining)
                )


            try:
                waiter = asyncio.run_coroutine_threadsafe(resolve(), loop)
            except RuntimeError:
                return False
        try:
            while True:
                stop_event = self._state("stop_event")
                if stop_event is not None and stop_event.is_set():
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                try:
                    return bool(waiter.result(timeout=min(0.25, remaining)))
                except TimeoutError:
                    continue
                except Exception:  # noqa: BLE001
                    return False
        finally:
            if waiter is not future and not waiter.done():
                waiter.cancel()


    def _ask_user(self, question: str, options: list[str]) -> str:
        """Задаёт вопрос инлайн-кнопками, не завершая задачу.


        Вызывается из потока агента через инструмент ``ask_user``. Ответ
        приходит из ``_on_ask_callback`` и возвращается модели как результат
        инструмента; после этого агент продолжает с того же места.
        """
        session = self._current_session()
        chat_id = session.chat_id if session else self._chat_id
        user_id = (
            session.current_user_id if session else None
        ) or self._user_id
        if chat_id is None or user_id is None or self._loop is None:
            return ""
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._ask_inline(chat_id, user_id, question, options),
                self._loop,
            )
            return self._wait_answer_future(future)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: вопрос по ходу работы не отправлен: {exc}")
            return ""


    def _wait_answer_future(self, future: Any) -> str:
        """Ждёт ответ, не блокируя Stop дольше четверти секунды."""
        deadline = time.monotonic() + ASK_TIMEOUT + 30
        try:
            while True:
                stop_event = self._state("stop_event")
                if stop_event is not None and stop_event.is_set():
                    return ""
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return ""
                try:
                    return str(future.result(timeout=min(0.25, remaining)) or "")
                except TimeoutError:
                    continue
                except Exception:  # noqa: BLE001
                    return ""
        finally:
            if not future.done():
                future.cancel()


    async def _ask_inline(
        self,
        chat_id: int,
        user_id: int,
        question: str,
        options: list[str],
    ) -> str:
        """Показывает вопрос с кнопками и ждёт выбора одного варианта."""
        key = f"{int(chat_id)}:{int(user_id)}:{time.time_ns()}"
        future: asyncio.Future = self._loop.create_future()
        original = (
            f"❓ {str(question or '').strip()}\n\n"
            "Выбери кнопку или просто напиши свой ответ."
        )[:3500]
        rows = [
            [(str(option), f"ask:{key}:{index}")]
            for index, option in enumerate(options[:6])
        ]
        rows.append([("✖ Отмена", f"ask:{key}:cancel")])
        markup = self._keyboard(rows)
        self._pending_asks[key] = (future, original, list(options[:6]))
        message: Any = None
        timed_out = False
        try:
            try:
                message = await self._app.bot.send_message(
                    chat_id, original[:3900], reply_markup=markup
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Telegram: не удалось задать вопрос: {exc}")
                if not future.done():
                    future.set_result("")
                return ""


            deadline = self._loop.time() + ASK_TIMEOUT
            while True:
                stop_event = self._stop_event_for(chat_id)
                if stop_event is not None and stop_event.is_set():
                    if not future.done():
                        future.set_result("")
                    return ""
                remaining = deadline - self._loop.time()
                if remaining <= 0:
                    timed_out = True
                    if not future.done():
                        future.set_result("")
                    return ""
                try:
                    answer = await asyncio.wait_for(
                        asyncio.shield(future), timeout=min(0.25, remaining)
                    )
                    return str(answer or "")
                except asyncio.TimeoutError:
                    continue
        finally:
            self._pending_asks.pop(key, None)
            if timed_out and message is not None:
                try:
                    await self._app.bot.send_message(
                        chat_id,
                        "⌛ Вопрос без ответа — продолжаю с безопасным "
                        "умолчанием. Если нужно иначе, просто напиши.",
                    )
                except Exception:  # noqa: BLE001
                    pass
            if message is not None:
                try:
                    await message.edit_reply_markup(reply_markup=None)
                except Exception:  # noqa: BLE001
                    pass


    async def _on_ask_callback(self, query: Any, data: str) -> None:
        """Разбирает ``ask:<chat>:<user>:<ns>:<index>`` и отвечает агенту."""
        parts = data.split(":")
        if len(parts) != 5 or parts[0] != "ask":
            await query.answer("Кнопка устарела")
            return
        key = ":".join(parts[1:4])
        choice = parts[4]
        chat_id = getattr(query.message, "chat_id", None)
        if chat_id is None:
            chat_id = getattr(getattr(query.message, "chat", None), "id", None)
        user_id = getattr(query.from_user, "id", None)
        if not key.startswith(f"{chat_id}:{user_id}:"):
            await query.answer("Кнопка не для этого чата", show_alert=True)
            return
        entry = self._pending_asks.get(key)
        if entry is None:
            await query.answer("Кнопка устарела")
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
            return
        future, original, options = entry
        if choice == "cancel":
            answer = ""
            # Отмена вопроса — это отмена задачи, а не «продолжай с
            # умолчанием»: без этого агент ещё полминуты думает и работает
            # после нажатия «Отмена».
            self._request_stop(int(chat_id))
        else:
            try:
                answer = options[int(choice)]
            except (ValueError, IndexError):
                await query.answer("Кнопка устарела")
                return
        if not future.done():
            future.set_result(answer)
        await query.answer((answer or "Отменено")[:190])
        try:
            suffix = f"\n\n👉 {answer}" if answer else "\n\n✖ Отменено"
            await query.edit_message_text(original + suffix, reply_markup=None)
        except Exception:  # noqa: BLE001
            pass


    def _confirm(self, tool: Any, args: dict[str, Any]) -> bool:
        """Спрашивает разрешение кнопками (вызывается из потока агента)."""
        session = self._current_session()
        chat_id = session.chat_id if session else self._chat_id
        user_id = (session.current_user_id if session else None) or self._user_id
        if chat_id is None or user_id is None or self._loop is None:
            return False
        try:
            if getattr(tool, "name", "") == "torrent_download":
                # Реальный производственный вызов _ask_torrent: согласие
                # приходит через td:-кнопки и превращается в одноразовый токен.
                detail = json.dumps(args, ensure_ascii=False, default=str)
                future = self._ask_torrent(chat_id, user_id, detail[:2000])
                allowed = self._wait_confirm_future(future)
                if allowed:
                    from nemus.core.tools.torrents import grant_torrent_consent


                    args.update(grant_torrent_consent(tool, args, True))
                return allowed
            future = asyncio.run_coroutine_threadsafe(
                self._ask_confirm(chat_id, user_id, tool, args), self._loop
            )
            return self._wait_confirm_future(future)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Telegram: подтверждение не получено: {exc}")
            return False


    async def _ask_confirm(
        self, chat_id: int, user_id: int, tool: Any, args: dict[str, Any]
    ) -> bool:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup


        # Ключ привязан к чату и автору: чужую кнопку нельзя нажать из
        # другого чата или под другой учёткой, даже если она ещё жива.
        key = f"{chat_id}:{user_id}:{time.time_ns()}"
        future: asyncio.Future = self._loop.create_future()
        detail = json.dumps(args, ensure_ascii=False, default=str)
        if len(detail) > 2500:
            detail = detail[:2500] + "…"
        text = f"⚠️ Разрешить действие?\n\n{tool.name}\n{detail}"
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ Разрешить", callback_data=f"tg:{key}:y"),
                    InlineKeyboardButton("❌ Отклонить", callback_data=f"tg:{key}:n"),
                ]
            ]
        )
        # Регистрируем future до отправки: иначе очень быстрый клик по кнопке
        # увидит «кнопка устарела» и агент будет ждать до таймаута.
        self._pending[key] = (future, text[:3500])
        try:
            message = await self._app.bot.send_message(
                chat_id, text[:3900], reply_markup=keyboard
            )
        except Exception:
            self._pending.pop(key, None)
            raise
        stopped = False
        try:
            deadline = self._loop.time() + CONFIRM_TIMEOUT
            while True:
                stop_event = self._stop_event_for(chat_id)
                if stop_event is not None and stop_event.is_set():
                    stopped = True
                    if not future.done():
                        future.set_result(False)
                    return False
                remaining = deadline - self._loop.time()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                try:
                    allowed = bool(
                        await asyncio.wait_for(
                            asyncio.shield(future),
                            timeout=min(0.25, remaining),
                        )
                    )
                except asyncio.TimeoutError:
                    continue
                stop_event = self._stop_event_for(chat_id)
                if not allowed and stop_event is not None and stop_event.is_set():
                    stopped = True
                return allowed
        except asyncio.TimeoutError:
            await self._app.bot.send_message(
                chat_id, "⌛ Время на подтверждение истекло — действие отменено."
            )
            try:
                await message.edit_reply_markup(reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
            return False
        finally:
            self._pending.pop(key, None)
            if stopped:
                try:
                    await message.edit_reply_markup(reply_markup=None)
                except Exception:  # noqa: BLE001
                    pass


    def _ask_torrent(
        self, chat_id: int, user_id: int, text: str
    ) -> asyncio.Future[bool]:
        """Спрашивает согласие на торрент инлайн-кнопками ``td:``.


        Возвращает future сразу, чтобы вызывающий мог ждать её в своём потоке.
        Ключ в ``_pending`` привязан к чату и человеку; тот же ключ разбирает
        ``_on_callback``. Таймаут и Stop обрабатывает ``_wait_torrent``.
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError as exc:
                raise RuntimeError(
                    "Нет event loop для инлайн-согласия на торрент"
                ) from exc
        key = f"{int(chat_id)}:{int(user_id)}:{time.time_ns()}"
        future: asyncio.Future[bool] = loop.create_future()
        original = f"⬇️ Скачать через торрент?\n\n{str(text or '')}"[:3500]
        markup = self._keyboard([
            [
                ("⬇️ Скачать через торрент", f"td:{key}:y"),
                ("❌ Отмена", f"td:{key}:n"),
            ]
        ])
        # Регистрируем future до отправки: быстрый клик не должен видеть
        # «кнопка устарела» и заставлять пользователя ждать таймаута.
        self._pending[key] = (future, original)
        try:
            asyncio.run_coroutine_threadsafe(
                self._wait_torrent(chat_id, key, future, original, markup, loop),
                loop,
            )
        except RuntimeError:
            self._pending.pop(key, None)
            if not future.done():
                future.set_result(False)
            raise
        return future


    async def _wait_torrent(
        self,
        chat_id: int,
        key: str,
        future: asyncio.Future,
        original: str,
        markup: Any,
        loop: asyncio.AbstractEventLoop,
    ) -> bool:
        """Отправляет запрос и гасит его по кнопке, Stop или таймауту."""
        message: Any = None
        stopped = False
        timed_out = False
        try:
            try:
                message = await self._app.bot.send_message(
                    chat_id, original[:3900], reply_markup=markup
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Telegram: не удалось спросить согласие на торрент: {exc}")
                if not future.done():
                    future.set_result(False)
                return False


            deadline = loop.time() + CONFIRM_TIMEOUT
            while True:
                stop_event = self._stop_event_for(chat_id)
                if stop_event is not None and stop_event.is_set():
                    stopped = True
                    if not future.done():
                        future.set_result(False)
                    return False
                remaining = deadline - loop.time()
                if remaining <= 0:
                    timed_out = True
                    if not future.done():
                        future.set_result(False)
                    return False
                try:
                    return bool(
                        await asyncio.wait_for(
                            asyncio.shield(future), timeout=min(0.25, remaining)
                        )
                    )
                except asyncio.TimeoutError:
                    continue
        finally:
            self._pending.pop(key, None)
            if timed_out:
                try:
                    await self._app.bot.send_message(
                        chat_id,
                        "⌛ Время на согласие истекло — торрент не запущен.",
                    )
                except Exception:  # noqa: BLE001
                    pass
            if (stopped or timed_out) and message is not None:
                try:
                    await message.edit_reply_markup(reply_markup=None)
                except Exception:  # noqa: BLE001
                    pass


    async def _callback_message(
        self, query: Any, text: str, reply_markup: Any | None = None
    ) -> None:
        """Ответ на кнопку: в группе — ephemeral, иначе обычное сообщение.


        Telegram требует отдельно ответить на callback query. В группе
        сначала отправляем ephemeral и только при успехе отвечаем на
        callback; при ошибке — один alert, без публичного спама.
        """
        message = getattr(query, "message", None)
        chat = getattr(message, "chat", None)
        chat_type = getattr(chat, "type", None)
        chat_id = getattr(message, "chat_id", None) or getattr(chat, "id", None)
        api = getattr(self, "_api", None)
        advanced = bool(getattr(self.cfg, "advanced_ui", True))
        if (
            chat_type in ("group", "supergroup")
            and advanced
            and api is not None
            and api.available("sendMessage")
            and chat_id is not None
        ):
            try:
                sent = await api.send_ephemeral(
                    chat_id=int(chat_id),
                    callback_query_id=str(getattr(query, "id", "")),
                    html=to_html(text),
                )
            except Exception as exc:  # noqa: BLE001
                logger.info(
                    "Telegram: ephemeral не отправлен "
                    f"({self._mask(str(exc))}) — отвечаю alert'ом"
                )
                await query.answer(text[:200], show_alert=True)
                return
            if sent is not None:
                await query.answer()
                return
            await query.answer(text[:200], show_alert=True)
            return
        await query.answer()
        await start_message(
            self._app.bot, int(chat_id), text, reply_markup=reply_markup
        )


    async def _callback_edit(
        self, query: Any, text: str, reply_markup: Any | None = None
    ) -> None:
        """Показывает следующий экран справки в том же сообщении.


        В личке редактируем исходное сообщение, чтобы навигация не плодила
        новые сообщения. Если отредактировать нельзя (старое сообщение,
        несколько чанков, группа) — отправляем обычный ответ.
        """
        message = getattr(query, "message", None)
        chat = getattr(message, "chat", None)
        chat_type = getattr(chat, "type", None)
        chat_id = getattr(message, "chat_id", None) or getattr(chat, "id", None)
        edit = getattr(query, "edit_message_text", None)
        if (
            chat_type in ("group", "supergroup")
            or edit is None
            or chat_id is None
        ):
            await self._callback_message(query, text, reply_markup)
            return
        await query.answer()
        chunks = html_chunks(text) or ["…"]
        if len(chunks) != 1:
            await start_message(
                self._app.bot, int(chat_id), text, reply_markup=reply_markup
            )
            return
        try:
            await edit(chunks[0], parse_mode="HTML", reply_markup=reply_markup)
        except Exception as exc:  # noqa: BLE001
            reason = str(exc).lower()
            if "not modified" in reason:
                return
            logger.debug(f"Telegram: не удалось изменить сообщение: {exc}")
            await start_message(
                self._app.bot, int(chat_id), text, reply_markup=reply_markup
            )


    async def _cleanup_preview(
        self, query: Any, *, yes: str, back: str
    ) -> None:
        """Показывает, сколько старых файлов найдено, и спрашивает про удаление."""
        chat = getattr(getattr(query, "message", None), "chat", None)
        if getattr(chat, "type", None) != "private":
            await query.answer(
                "Очистка доступна только в личке", show_alert=True
            )
            return
        workspace = Path(self.config.tools.workspace)
        result = await asyncio.to_thread(
            cleanup_storage,
            workspace,
            days=DEFAULT_CLEANUP_DAYS,
            dry_run=True,
            tmp_dir=DATA_DIR / "tmp",
        )
        if result.candidates == 0:
            await self._callback_edit(
                query,
                f"🧹 Старых файлов старше {DEFAULT_CLEANUP_DAYS} дней не найдено.",
                self._keyboard([[("⬅️ Назад", back)]]),
            )
            return
        text = (
            "🧹 <b>Очистка старых файлов</b>\n\n"
            f"Старше {DEFAULT_CLEANUP_DAYS} дней: <b>{result.candidates}</b> "
            f"файлов, {human_bytes(result.candidate_bytes)}.\n\n"
            "Удалить их?"
        )
        await self._callback_edit(
            query,
            text,
            self._keyboard(
                [[("🧹 Удалить", yes)], [("⬅️ Назад", back)]]
            ),
        )


    async def _cleanup_run(self, query: Any, *, back: str) -> None:
        """Удаляет старые файлы и показывает итог."""
        chat = getattr(getattr(query, "message", None), "chat", None)
        if getattr(chat, "type", None) != "private":
            await query.answer(
                "Очистка доступна только в личке", show_alert=True
            )
            return
        workspace = Path(self.config.tools.workspace)
        result = await asyncio.to_thread(
            cleanup_storage,
            workspace,
            days=DEFAULT_CLEANUP_DAYS,
            tmp_dir=DATA_DIR / "tmp",
        )
        text = (
            "✅ <b>Очистка завершена</b>\n\n"
            f"Удалено файлов: <b>{result.removed}</b>\n"
            f"Освобождено: {human_bytes(result.freed)}"
        )
        if result.failed:
            text += (
                f"\n\n⚠️ Не удалось удалить файлов: {result.failed} — "
                "возможно, они заняты другой программой."
            )
        await self._callback_edit(
            query, text, self._keyboard([[("⬅️ Назад", back)]])
        )


    async def _on_ux_callback(self, update: Any, query: Any) -> None:
        """Кнопки подсказок: действия вложений, помощь и примеры."""
        action = (query.data or "")[3:]
        if action == "cleanup":
            await self._cleanup_preview(
                query, yes="ux:cleanup_yes", back="ux:help"
            )
            return
        if action == "cleanup_yes":
            await self._cleanup_run(query, back="ux:help")
            return
        if action == "h":
            await self._callback_edit(
                query,
                command_home_text(),
                self._keyboard(command_home_rows()),
            )
            return
        if action.startswith("hc:"):
            category_id = action.split(":", 1)[1]
            await self._callback_edit(
                query,
                command_category_text(category_id),
                self._keyboard(command_category_rows(category_id)),
            )
            return
        if action.startswith("hx:"):
            name = action.split(":", 1)[1]
            await self._callback_edit(
                query,
                command_detail_text(name),
                self._keyboard([[("⬅️ Все команды", "ux:h")]]),
            )
            return
        if action == "skills":
            chat_id = query.message.chat_id
            await self._callback_message(
                query,
                self._skills_text(),
                self._keyboard(main_menu_rows(self._hints_active(chat_id))),
            )
            return
        if action.startswith("attach:"):
            key = action.split(":", 1)[1]
            prompt = attachment_prompt(key)
            chat_id = query.message.chat_id
            user_id = getattr(query.from_user, "id", None)
            message_id = getattr(query.message, "message_id", None)
            if prompt is None:
                await query.answer("Неизвестное действие")
                return
            if not self._hints_active(chat_id):
                await query.answer(
                    "Подсказки выключены в этом чате", show_alert=True
                )
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception:  # noqa: BLE001
                    pass
                return
            if not self._pending_attachment_matches(
                chat_id, message_id, user_id
            ):
                await query.answer(
                    "Вложение уже не актуально — пришли его ещё раз",
                    show_alert=True,
                )
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception:  # noqa: BLE001
                    pass
                return
            pending, images = self._take_pending_attachment(chat_id, user_id)
            await query.answer("Запускаю")
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
            text = f"{pending}\n\nЗадача пользователя: {prompt}"
            await self._run_task_for(
                chat_id=chat_id,
                user_id=user_id,
                message_id=message_id,
                text=text,
                images=images,
                chat_type=getattr(
                    getattr(query.message, "chat", None), "type", None
                ),
            )
            return
        if action == "mute":
            chat_id = query.message.chat_id
            self._set_hint_muted(chat_id, True)
            self._mark_hint_shown(chat_id)
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
            await query.answer("Больше не буду показывать подсказки в этом чате")
            return
        if action == "new":
            chat_id = query.message.chat_id
            lock = self._task_lock_for(chat_id)
            if lock.locked():
                await query.answer(
                    "Сначала дождись завершения текущей задачи",
                    show_alert=True,
                )
                return
            self._brainstorm.pop(chat_id, None)
            self._clear_pending_attachments(chat_id)
            self._new_session_for_chat(chat_id)
            self._last_tasks.pop(chat_id, None)
            getattr(self, "_task_sources", {}).pop(chat_id, None)
            self._last_task_ids.pop(chat_id, None)
            await self._callback_message(
                query,
                "🧹 Контекст очищен — начинаем заново.",
                self._keyboard(main_menu_rows(self._hints_active(chat_id))),
            )
            return
        if action == "status":
            chat_id = query.message.chat_id
            await self._callback_message(query, self._status_text(chat_id))
            return
        if action == "retry":
            chat_id = query.message.chat_id
            last = self._last_tasks.get(chat_id)
            if last is None:
                await query.answer("Пока нечего повторять", show_alert=True)
                return
            text, images, message_id, user_id = last
            await query.answer("Повторяю")
            await self._run_task_for(
                chat_id=chat_id,
                user_id=user_id,
                message_id=message_id,
                text=text,
                images=images,
                chat_type=getattr(
                    getattr(query.message, "chat", None), "type", None
                ),
                retry=True,
            )
            return
        if action == "help":
            chat_id = query.message.chat_id
            hints = self._hints_active(chat_id)
            await self._callback_message(
                query,
                help_text(hints),
                self._keyboard(main_menu_rows(hints)),
            )
            return
        if action == "examples":
            chat_id = query.message.chat_id
            if not self._hints_active(chat_id):
                await query.answer(
                    "Подсказки выключены в этом чате", show_alert=True
                )
                return
            await self._callback_message(
                query,
                examples_text(),
                self._keyboard(main_menu_rows(True)),
            )
            return
        await query.answer("Кнопка устарела")


    async def _on_context_callback(self, query: Any, data: str) -> None:
        """Кнопка контекста: ctx:use:<session_id>."""
        parts = data.split(":")
        if len(parts) != 3 or parts[1] != "use" or not parts[2].isdigit():
            await query.answer("Кнопка устарела")
            return
        message = getattr(query, "message", None)
        chat = getattr(message, "chat", None)
        chat_id = getattr(chat, "id", None)
        if chat_id is None:
            await query.answer("Не поняла, из какого это чата", show_alert=True)
            return
        ok, text = self._switch_context(int(chat_id), int(parts[2]))
        await query.answer(text, show_alert=not ok)
        if not ok:
            return
        try:
            await query.edit_message_text(
                self._contexts_text(int(chat_id)),
                reply_markup=self._contexts_markup(int(chat_id)),
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Telegram: список контекстов не обновлён: {exc}")


    async def _on_callback(self, update: Any, context: Any) -> None:
        query = update.callback_query
        if query is None:
            return
        if not self._authorized(update):
            await query.answer("Доступ запрещён", show_alert=True)
            return
        data = query.data or ""
        if data.startswith("ctx:"):
            await self._on_context_callback(query, data)
            return
        if data.startswith("ask:"):
            await self._on_ask_callback(query, data)
            return
        if data.startswith("bs:"):
            await self._on_brainstorm_callback(query)
            return
        if data.startswith("pn:"):
            await self._on_settings_callback(query)
            return
        if data.startswith("ux:"):
            await self._on_ux_callback(update, query)
            return
        if data.startswith("td:"):
            await self._on_torrent_callback(query, data)
            return
        parts = data.split(":")
        if len(parts) < 5 or parts[0] != "tg":
            await query.answer()
            return
        key = ":".join(parts[1:-1])
        choice = parts[-1]
        chat_id = getattr(query.message, "chat_id", None)
        if chat_id is None:
            chat_id = getattr(getattr(query.message, "chat", None), "id", None)
        user_id = getattr(query.from_user, "id", None)
        if not key.startswith(f"{chat_id}:{user_id}:"):
            await query.answer("Кнопка не для этого чата", show_alert=True)
            return
        entry = self._pending.get(key)
        if entry is None:
            await query.answer("Кнопка устарела")
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
            return
        future, original = entry
        allowed = choice == "y"
        if not future.done():
            future.set_result(allowed)
        await query.answer("Разрешено" if allowed else "Отклонено")
        try:
            await query.edit_message_text(
                f"{original}\n\n"
                + ("✅ Разрешено" if allowed else "❌ Отклонено"),
                reply_markup=None,
            )
        except Exception:  # noqa: BLE001
            pass


    async def _on_torrent_callback(self, query: Any, data: str) -> None:
        """Разбирает ``td:<chat>:<user>:<ns>:y|n`` и решает future согласия."""
        parts = data.split(":")
        if len(parts) != 5 or parts[0] != "td" or parts[4] not in ("y", "n"):
            await query.answer("Кнопка устарела")
            return
        try:
            chat_id, user_id, namespace = (int(part) for part in parts[1:4])
        except ValueError:
            await query.answer("Кнопка устарела")
            return
        actual_chat = getattr(query.message, "chat_id", None)
        if actual_chat is None:
            actual_chat = getattr(getattr(query.message, "chat", None), "id", None)
        actual_user = getattr(query.from_user, "id", None)
        if actual_chat != chat_id or actual_user != user_id:
            await query.answer("Кнопка не для этого чата", show_alert=True)
            return
        key = f"{chat_id}:{user_id}:{namespace}"
        entry = self._pending.get(key)
        if entry is None:
            await query.answer("Кнопка устарела")
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
            return
        future, original = entry
        allowed = parts[4] == "y"
        if not future.done():
            future.set_result(allowed)
        await query.answer("Разрешено" if allowed else "Отклонено")
        try:
            await query.edit_message_text(
                f"{original}\n\n"
                + ("✅ Скачиваем через торрент" if allowed else "❌ Отмена"),
                reply_markup=None,
            )
        except Exception:  # noqa: BLE001
            pass


    # -------------------------------------------------------------- отправка
    async def _send_file(
        self, chat_id: int, path: Path, kind: str, caption: str
    ) -> tuple[bool, str]:
        """Отправляет файл, повторяя таймауты и падая в документ.


        Большие видео на медленном канале штатно упираются в write timeout.
        Один повтор часто проходит, а если нет — документ отправляется без
        серверной обработки видео и почти всегда доходит.
        """
        from telegram.error import NetworkError, TimedOut


        kind = (kind or "auto").strip().lower()
        if kind == "auto":
            kind = guess_kind(path)
        caption = (caption or "").strip()[:CAPTION_LIMIT]
        note_path: Path | None = None
        try:
            if kind == "video_note":
                note_path = path.with_name(f"{path.stem}_note.mp4")
                try:
                    await asyncio.to_thread(convert_to_video_note, path, note_path)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"Telegram: видео-кружок не готов: {exc}")
                    return False, f"Не удалось отправить файл: {exc}"


            for attempt in (1, 2):
                try:
                    await self._send_once(chat_id, path, kind, caption, note_path)
                    return True, f"Отправлено в Telegram: {path.name}"
                except Exception as exc:  # noqa: BLE001
                    if attempt == 1 and isinstance(exc, (TimedOut, NetworkError)):
                        logger.warning(
                            f"Telegram: файл {path.name} не отправлен "
                            f"(попытка 1/2): {exc} — повторяю через секунду"
                        )
                        await asyncio.sleep(1.0)
                        continue


                    if kind != "document":
                        # Видео/фото/аудио после таймаута часто проходит
                        # документом: меньше серверной обработки.
                        try:
                            await self._send_once(
                                chat_id, path, "document", caption, note_path
                            )
                            logger.info(
                                f"Telegram: {path.name} отправлен документом "
                                f"после ошибки: {exc}"
                            )
                            return True, (
                                f"Отправлено документом в Telegram: {path.name}"
                            )
                        except Exception as fallback_exc:  # noqa: BLE001
                            logger.warning(
                                f"Telegram: файл {path.name} не отправлен даже "
                                f"документом: {fallback_exc}"
                            )
                            return False, (
                                f"Не удалось отправить файл: {fallback_exc}"
                            )


                    logger.warning(f"Telegram: файл {path} не отправлен: {exc}")
                    return False, f"Не удалось отправить файл: {exc}"
        finally:
            if note_path is not None:
                try:
                    note_path.unlink()
                except OSError:
                    pass


    async def _send_once(
        self,
        chat_id: int,
        path: Path,
        kind: str,
        caption: str,
        note_path: Path | None,
    ) -> None:
        from telegram import InputFile


        if kind == "video_note":
            if note_path is None:
                raise RuntimeError("видео-кружок не подготовлен")
            duration = int(max(1, min(59, media_duration(note_path))))
            with note_path.open("rb") as note:
                await self._app.bot.send_video_note(
                    chat_id,
                    video_note=InputFile(note, filename="note.mp4"),
                    duration=duration,
                    length=512,
                )
            return


        with path.open("rb") as fh:
            if kind == "photo":
                await self._app.bot.send_photo(
                    chat_id,
                    photo=InputFile(fh, filename=path.name),
                    caption=caption,
                )
            elif kind == "video":
                await self._app.bot.send_video(
                    chat_id,
                    video=InputFile(fh, filename=path.name),
                    caption=caption,
                    supports_streaming=True,
                )
            elif kind in ("audio", "voice"):
                await self._app.bot.send_audio(
                    chat_id,
                    audio=InputFile(fh, filename=path.name),
                    caption=caption,
                )
            else:
                await self._app.bot.send_document(
                    chat_id,
                    document=InputFile(fh, filename=path.name),
                    caption=caption,
                )





__all__ = [
    "CAPTION_LIMIT",
    "CONFIRM_TIMEOUT",
    "SEND_LIMIT_MB",
    "TEXT_LIMIT",
    "TelegramBot",
    "active_bot",
    "convert_to_video_note",
    "guess_kind",
    "human_size",
    "media_duration",
    "safe_filename",
    "split_message",
    "telegram_status",
]
