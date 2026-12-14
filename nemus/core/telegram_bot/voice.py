"""Голосовые ответы и реакции на сообщения."""

from __future__ import annotations

import asyncio
import subprocess
import threading
from pathlib import Path
from typing import Any

from nemus.core.providers import Message
from nemus.core.telegram_voice import (
    VOICE_MIN_CHARS,
    clip_for_speech,
    speech_style,
    strip_for_speech,
)
from nemus.utils.logger import logger

from .common import _ffmpeg
from .state import _REACTION_SYSTEM, CREATE_NO_WINDOW, _current_session
from .status import _reaction_from_reply


class VoiceMixin:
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

