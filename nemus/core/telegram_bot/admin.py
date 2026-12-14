"""Пользователи, доступ, админ-чат и веб-ссылки."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from nemus.config import DATA_DIR
from nemus.core.cleanup import DEFAULT_CLEANUP_DAYS, cleanup_storage, human_bytes
from nemus.core.telegram_commands import (
    command_category_rows,
    command_category_text,
    command_detail_text,
    command_home_rows,
    command_home_text,
)
from nemus.core.telegram_users import TelegramUserData, display_name
from nemus.core.telegram_ux import attachment_prompt, examples_text, help_text, main_menu_rows
from nemus.utils.logger import logger


class AdminMixin:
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

