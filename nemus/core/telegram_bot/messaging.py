"""Приём задач, ответы, правки и реакции."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import shutil
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from contextvars import copy_context
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator

from nemus.core.agent import AgentEvent
from nemus.core.brainstorm import parse_choices, parse_grilling_choices
from nemus.core.language import looks_like_skills_question
from nemus.core.telegram_format import (
    clean_reply,
    html_chunks,
    quote_excerpt,
    strip_html,
)
from nemus.core.telegram_rich import RichTextTooLong, build_rich_markdown
from nemus.core.telegram_ux import error_rows, error_text, main_menu_rows
from nemus.core.telegram_voice import asks_for_voice, clip_for_speech
from nemus.utils.logger import logger

from . import progress
from .common import convert_to_video_note, guess_kind, human_size, media_duration
from .progress import _DraftProgress, _Progress
from .state import (
    AGENT_LOCK_WAIT,
    CAPTION_LIMIT,
    GOODNIGHT_RE,
    NIGHT_URGENT_RE,
    REMEMBER_RE,
    SEND_ATTEMPTS,
    SEND_LIMIT_MB,
    SEND_RETRY_DELAY,
    STALL_LIMIT_SECONDS,
    STALL_POLL_SECONDS,
    STALL_WARN_SECONDS,
    STOP_COMMAND_RE,
    WAKE_RE,
    _current_session,
)

if TYPE_CHECKING:
    from .sessions import ChatSession


class MessagingMixin:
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


        # Сеть до Telegram иногда пропадает на несколько секунд. Одна
        # неудачная попытка раньше теряла сообщение целиком (14.12.2026
        # пропало «Задача зависла и была остановлена»).
        last_error = ""
        for attempt in range(1, SEND_ATTEMPTS + 1):
            try:
                future = asyncio.run_coroutine_threadsafe(_send(), self._loop)
                future.result(timeout=30)
                return True
            except Exception as exc:  # noqa: BLE001
                last_error = self._mask(f"{type(exc).__name__}: {exc}")
                logger.warning(
                    "Telegram: отправка текста не удалась "
                    f"(попытка {attempt}/{SEND_ATTEMPTS}): {last_error}"
                )
                if attempt < SEND_ATTEMPTS:
                    time.sleep(SEND_RETRY_DELAY * attempt)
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
        if await self._maybe_lock_command(update, text):
            return
        if await self._maybe_scenario_command(update, text):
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
                await progress.start_message(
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


    #: сообщение с командой блокировки старше этого возраста не принимаем, сек
    LOCK_MSG_MAX_AGE = 120.0
    #: пауза между заявками на блокировку от одного человека, сек
    LOCK_REQUEST_INTERVAL = 10.0

    def _lock_owner_id(self) -> int | None:
        """Владелец: админ из GUI, иначе первый allowed_users."""
        admin = self._admin_user_id()
        if admin:
            return int(admin)
        allowed = list(getattr(self.cfg, "allowed_users", None) or [])
        return int(allowed[0]) if allowed else None

    async def _maybe_lock_command(self, update: Any, text: str) -> bool:
        """«Заблокируй ноут» и «разблокируй ноут» из Telegram — без модели.

        Защищённый сценарий, а не «есть слово заблокируй»:
        * только владелец (админ или первый allowed_users);
        * пересланные и старые сообщения не считаются командой;
        * свой rate-limit: спам не дёргает замок и не засоряет чат;
        * заявка уходит в NemoGuard с HMAC-подписью, событие — в аудит.
        """
        try:
            from nemoguard import client as guard
            from nemoguard import store as guard_store
        except Exception:  # noqa: BLE001
            return False
        unlock = guard.is_unlock_phrase(text)
        lock = guard.is_lock_phrase(text) if not unlock else False
        if not lock and not unlock:
            return False
        action = "unlock" if unlock else "lock"
        verb = "разблокировать" if unlock else "заблокировать"
        message = getattr(update, "message", None)
        reply = getattr(update, "effective_message", None)

        async def _answer(answer: str) -> None:
            if reply is None:
                return
            try:
                await reply.reply_text(answer)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"Telegram: ответ на блокировку не ушёл: {exc}")

        user_id = int(getattr(getattr(update, "effective_user", None), "id", 0) or 0)
        owner = self._lock_owner_id()
        if owner is None or user_id != owner:
            guard_store.audit(
                f"{action}_denied",
                source=f"telegram:{user_id}",
                reason="не владелец",
            )
            await _answer(f"{verb.capitalize()} экран может только владелец.")
            return True
        forwarded = (
            getattr(message, "forward_date", None)
            or getattr(message, "forward_origin", None)
            or getattr(message, "forward_from", None)
        )
        if forwarded:
            guard_store.audit(
                f"{action}_rejected",
                source=f"telegram:{user_id}",
                reason="пересланное сообщение",
            )
            await _answer(
                f"Пересланное сообщение экран не {('разблокирует' if unlock else 'блокирует')}. "
                "Напиши команду сама."
            )
            return True
        date = getattr(message, "date", None)
        if date is not None:
            now = datetime.now(timezone.utc)
            sent = date if date.tzinfo else date.replace(tzinfo=timezone.utc)
            if (now - sent).total_seconds() > self.LOCK_MSG_MAX_AGE:
                guard_store.audit(
                    f"{action}_rejected",
                    source=f"telegram:{user_id}",
                    reason="старое сообщение",
                )
                await _answer(
                    f"Сообщение старое — не {('разблокирую' if unlock else 'блокирую')}. "
                    "Напиши команду заново."
                )
                return True
        now_mono = time.monotonic()
        last_map = getattr(self, "_lock_request_at", None)
        if last_map is None:
            last_map = self._lock_request_at = {}
        rate_key = f"{user_id}:{action}"
        if now_mono - last_map.get(rate_key, 0.0) < self.LOCK_REQUEST_INTERVAL:
            guard_store.audit(
                f"{action}_rate_limited", source=f"telegram:{user_id}"
            )
            return True
        last_map[rate_key] = now_mono
        if unlock:
            ok, result = await asyncio.to_thread(
                guard.request_unlock,
                f"telegram:{user_id}",
                "команда из Telegram",
            )
        else:
            ok, result = await asyncio.to_thread(
                guard.request_lock,
                f"telegram:{user_id}",
                "команда из Telegram",
            )
        if ok:
            await _answer(
                "🔓 Разблокировала экран NemoGuard."
                if unlock
                else "🔒 Блокирую экран NemoGuard."
            )
        else:
            await _answer(
                f"Не смогла {verb}: {result}"
            )
        return True

    #: пересланное/старое сообщение не запускает сценарий, сек
    SCENARIO_MSG_MAX_AGE = 120.0
    #: минимальный интервал между командами-сценариями от одного человека, сек
    SCENARIO_REQUEST_INTERVAL = 1.0

    async def _scenario_reply(self, reply: Any, text: str) -> None:
        if reply is None:
            return
        try:
            await reply.reply_text(text)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Telegram: ответ о сценарии не ушёл: {exc}")

    async def _delayed_scenario_receipt(
        self, reply: Any, run: dict[str, Any]
    ) -> None:
        """Квитанция, когда сценарий завершился позже короткого ожидания."""
        future = run.get("future")
        name = str(run.get("name") or "")
        try:
            result = await asyncio.wrap_future(future)
            receipt = getattr(result, "receipt", None)
            text = receipt() if callable(receipt) else f"✓ Сценарий «{name}» выполнен"
        except Exception as exc:  # noqa: BLE001
            text = f"✗ Сценарий «{name}»: {exc}"
        await self._scenario_reply(reply, text)

    async def _maybe_scenario_command(self, update: Any, text: str) -> bool:
        """Быстрый путь команд-сценариев до LLM, с фильтром и анти-реплеем.

        * только разрешённые пользователи (``allowed_users``);
        * пересланные и старые сообщения не запускают команду;
        * совпавшая фраза всегда обрабатывается здесь (в LLM не уходит);
        * на паузе cooldown — короткий отказ вместо повторного запуска;
        * ответ — короткая квитанция с длительностью и id запуска.
        """
        engine = getattr(getattr(self, "core", None), "scenarios", None)
        if engine is None or not getattr(engine, "enabled", True):
            return False
        try:
            matched = engine.match_text(text)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Telegram: проверка фразы сценария упала: {exc}")
            return False
        if not matched:
            return False
        reply = getattr(update, "effective_message", None)
        user_id = int(getattr(getattr(update, "effective_user", None), "id", 0) or 0)
        allowed = set()
        for raw in getattr(self.cfg, "allowed_users", None) or []:
            try:
                allowed.add(int(raw))
            except (TypeError, ValueError):
                continue
        if not allowed or user_id not in allowed:
            logger.info(
                f"Telegram: сценарий от чужого пользователя {user_id} — игнорирую."
            )
            return True
        message = getattr(update, "message", None)
        forwarded = (
            getattr(message, "forward_date", None)
            or getattr(message, "forward_origin", None)
            or getattr(message, "forward_from", None)
        )
        date = getattr(message, "date", None)
        stale = False
        if date is not None:
            now = datetime.now(timezone.utc)
            sent = date if date.tzinfo else date.replace(tzinfo=timezone.utc)
            stale = (now - sent).total_seconds() > self.SCENARIO_MSG_MAX_AGE
        if forwarded or stale:
            reason = "пересланное сообщение" if forwarded else "старое сообщение"
            logger.info(f"Telegram: сценарий не запущен ({reason}).")
            await self._scenario_reply(
                reply, f"Команда не запущена: {reason}. Напиши её сама."
            )
            return True
        requires_owner = getattr(engine, "text_requires_owner", None)
        if callable(requires_owner) and requires_owner(text):
            owner = self._lock_owner_id()
            if owner is not None and user_id != owner:
                logger.info(
                    f"Telegram: критичный сценарий от {user_id} — только владелец."
                )
                await self._scenario_reply(
                    reply, "Эту команду может запускать только владелец."
                )
                return True
        now_mono = time.monotonic()
        last_map = getattr(self, "_scenario_request_at", None)
        if last_map is None:
            last_map = self._scenario_request_at = {}
        if (
            now_mono - last_map.get(user_id, 0.0)
            < self.SCENARIO_REQUEST_INTERVAL
        ):
            await self._scenario_reply(
                reply, "⏳ Команды слишком часто — подожди секунду."
            )
            return True
        last_map[user_id] = now_mono
        try:
            routed = await asyncio.to_thread(engine.route_text, text)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Telegram: быстрый путь сценария упал")
            await self._scenario_reply(reply, f"Команда не запустилась: {exc}")
            return True
        if routed.get("suppressed"):
            names = ", ".join(routed.get("suppressed") or [])
            await self._scenario_reply(
                reply, f"⏳ Команда «{names}» уже выполнялась — подожди пару секунд."
            )
            return True
        runs = routed.get("runs") or []
        if not runs:
            return True
        lines: list[str] = []
        delayed: list[dict[str, Any]] = []
        for run in runs:
            name = str(run.get("name") or "")
            result = run.get("result")
            future = run.get("future")
            if result is None and future is not None:
                try:
                    result = await asyncio.wait_for(
                        asyncio.wrap_future(future), timeout=5.0
                    )
                except asyncio.TimeoutError:
                    # «выполняется…» отправим раньше, чем запустим ожидание
                    # финальной квитанции, иначе при гонке на границе 5 с
                    # финальное сообщение может прийти первым
                    delayed.append(run)
                    lines.append(f"▶ Сценарий «{name}» выполняется…")
                    continue
                except Exception as exc:  # noqa: BLE001
                    lines.append(f"✗ Сценарий «{name}»: {exc}")
                    continue
            receipt = getattr(result, "receipt", None)
            if callable(receipt):
                lines.append(str(receipt()))
            else:
                lines.append(f"✓ Сценарий «{name}» выполнен")
        if lines:
            await self._scenario_reply(reply, "\n".join(lines))
        for run in delayed:
            task = asyncio.create_task(
                self._delayed_scenario_receipt(reply, run)
            )
            tasks = getattr(self, "_scenario_receipt_tasks", None)
            if tasks is None:
                tasks = self._scenario_receipt_tasks = set()
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        return True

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
        return await progress.start_message(
            self._app.bot,
            chat_id,
            text,
            reply_to=message_id,
            reply_markup=self._keyboard(rows),
            reply_quote=quote,
            return_message_id=True,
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
                            if not self._break_stale_agent_lock(session, agent_lock):
                                push(
                                    AgentEvent(
                                        kind="error",
                                        error=(
                                            "Предыдущая задача ещё идёт, поэтому "
                                            "эту не начинаю. /stop — и повтори."
                                        ),
                                    )
                                )
                                push(None)
                                return
                            if not agent_lock.acquire(timeout=5.0):
                                push(
                                    AgentEvent(
                                        kind="error",
                                        error=(
                                            "Агент занят другой задачей. "
                                            "Повтори через минуту."
                                        ),
                                    )
                                )
                                push(None)
                                return
                        session.lock_owner = threading.current_thread()
                        base_suffix = getattr(agent, "system_suffix", "")
                        base_notes_file = getattr(agent, "notes_file_override", "")
                        notes_suffix = ""
                        try:
                            from contextlib import nullcontext

                            from nemus.core.notes import NoteBook
                            from nemus.core.tools.notes_tools import note_context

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
                            # Замок отпускается в любом случае: раньше
                            # исключение между acquire и запуском агента
                            # оставляло его запертым навсегда.
                            if notes_suffix:
                                agent.system_suffix = base_suffix
                            agent.notes_file_override = base_notes_file
                            session.lock_owner = None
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
                                "⏳ Ответа пока нет — жду, это может занять "
                                "до 5 минут"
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
                    stalled_notice = (
                        "Задача зависла и была остановлена. "
                        "Попробуй ещё раз или напиши короче."
                    )
                    try:
                        await progress.fail(
                            error_text(stalled_notice),
                            reply_markup=self._error_keyboard(chat_id),
                        )
                    except Exception as exc:  # noqa: BLE001
                        # Telegram мог быть недоступен именно в этот момент:
                        # повторяем через send_text, там есть повторы отправки.
                        logger.warning(
                            "Telegram: не удалось показать статус зависания "
                            f"({type(exc).__name__}: {exc}), шлю обычным текстом"
                        )
                        await asyncio.to_thread(
                            self.send_text,
                            f"❌ {stalled_notice}",
                            chat_id,
                        )
                    return
                if stopped:
                    final_text = clean_reply((final_text or "").strip())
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
                final_text = clean_reply((final_text or "").strip())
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


    # -------------------------------------------------------------- отправка
    def _break_stale_agent_lock(
        self, session: Any, lock: threading.Lock
    ) -> bool:
        """Снимает замок агента, если поток-владелец уже умер.

        Иначе зависшая когда-то задача навсегда блокирует чат, и бот
        требует «дождаться» работы, которой нет.
        """
        holder = getattr(session, "lock_owner", None)
        if holder is not None and holder.is_alive():
            return False
        if not lock.locked():
            return False
        try:
            lock.release()
        except RuntimeError:
            return False
        session.lock_owner = None
        logger.warning(
            "Telegram: замок агента остался от завершённой задачи — освободил"
        )
        return True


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

