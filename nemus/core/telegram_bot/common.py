"""Мелкие помощники: файлы, медиа, подписи."""

from __future__ import annotations

import base64
import shutil
import subprocess
from pathlib import Path
from typing import Any

from nemus.utils.logger import logger

from .state import CREATE_NO_WINDOW, IMAGE_MAX_SIDE, IMAGE_SUFFIXES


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
