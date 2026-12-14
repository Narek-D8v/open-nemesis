"""Приём фото, видео, документов и расшифровка."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from nemus.core.document_text import SUPPORTED_SUFFIXES, document_context
from nemus.core.telegram_ux import attachment_action_rows
from nemus.utils.logger import logger

from .common import (
    _attachment_context,
    _attachment_question,
    _image_data_url,
    _looks_like_speech_audio,
    _media_placeholder,
    _pcm_16k,
    _transcript_preview,
    guess_kind,
    human_size,
    safe_filename,
)
from .state import DOWNLOAD_MAX_FILES, DOWNLOAD_RETENTION_DAYS, MAX_DOWNLOAD_MB


class MediaMixin:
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

