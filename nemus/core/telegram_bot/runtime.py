"""Жизненный цикл бота: запуск, стоп, сервисы, конфиг-вотч."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nemus.core.autopilot import Autopilot, AutopilotEvent
from nemus.core.config_watch import config_stamp, reload_if_changed
from nemus.core.emotions import EmotionManager, EmotionState
from nemus.core.proactive import compose_proactive_message
from nemus.core.process_jobs import ProcessJob
from nemus.core.telegram_api import TelegramAdvancedAPI
from nemus.utils.logger import logger

from . import state
from .state import CONFIG_WATCH_SECONDS, SKILL_COMMANDS, START_TIMEOUT, _current_session

if TYPE_CHECKING:
    from .bot import TelegramBot


def active_bot() -> TelegramBot | None:
    """Запущенный бот (или None) — точка входа для инструмента отправки."""
    return state._active_bot


class RuntimeMixin:
    # ----------------------------------------------------------- публичное
    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and self._app)


    @property
    def starting(self) -> bool:
        """Поток бота жив, но старт ещё не завершён (идёт сборка и сеть)."""
        thread = self._thread
        if thread is None or not thread.is_alive() or self._start_error:
            return False
        return not self._ready.is_set()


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
            # str(exc) у сетевых ошибок telegram бывает пустым — без имени
            # класса в логе видно только «не прошла: » (как 14.12.2026)
            logger.warning(
                "Telegram: проверка Bot API не прошла: "
                f"{self._mask(f'{type(exc).__name__}: {exc}')}"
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
        if self.running:
            return True
        thread = self._thread
        if thread is not None and thread.is_alive():
            # Прошлый поток ещё поднимается или завершается — второй не нужен.
            return self.starting
        state._last_error = ""
        # Ошибка прошлой попытки не должна блокировать новую: иначе бот
        # поднимется, но start() сочтёт его сломанным из-за старого текста.
        self._start_error = ""
        token = (self.cfg.token or "").strip()
        if not self.cfg.enabled:
            return False
        if not token:
            state._last_error = "не задан токен бота"
            logger.warning("Telegram: бот включён, но токен не задан.")
            return False
        if not self.cfg.allowed_users:
            state._last_error = "не задан ID пользователя"
            logger.warning(
                "Telegram: бот не запущен — не указан ни один ID пользователя "
                "(иначе команды смог бы отдавать любой человек)."
            )
            return False
        if not self._acquire_lock():
            state._last_error = (
                "бот уже запущен в другом процессе (GUI или автозапуск) — "
                "останови один из них"
            )
            logger.warning(f"Telegram: {state._last_error}")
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
            state._last_error = (
                self._start_error
                or f"бот не ответил за {int(START_TIMEOUT)} с"
            )
            logger.error(f"Telegram: {state._last_error}")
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
            state._last_error = self._start_error or "бот не запустился"
            logger.error(f"Telegram: {state._last_error}")
            self._stopping.set()
            thread = self._thread
            if thread is not None and thread.is_alive():
                thread.join(timeout=5)
            self._thread = None
            self._release_lock()
            return False
        state._active_bot = self
        self._start_config_watch()
        logger.info(f"Telegram: бот @{self.username} слушает сообщения.")
        return True


    def stop(self) -> None:
        """Останавливает polling и закрывает поток бота."""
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
        state._last_error = ""  # старое сообщение об ошибке больше не актуально
        self._stop_webapp()
        if self._loop is None or self._app is None:
            # Поток мог ещё подниматься (Application не создан). Даём ему
            # увидеть стоп-сигнал и завершиться, иначе он оживёт зомби и
            # начнёт polling рядом с новым ботом (конфликт 409).
            thread = self._thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=10)
            state._active_bot = None if state._active_bot is self else state._active_bot
            self._thread = None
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
        if state._active_bot is self:
            state._active_bot = None
        self._thread = None
        self._loop = None
        self._app = None
        self._agent_thread = None
        self._release_lock()
        logger.info("Telegram: бот остановлен.")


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
        self._app.add_handler(CommandHandler("restart", self._cmd_restart))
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
            if self._stopping.is_set():
                self._close_loop()
                self._release_lock()
                self._ready.set()
                return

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
            state._active_bot = self
            if self._stopping.is_set():
                self._ready.set()
                self._loop.run_until_complete(self._shutdown())
                self._close_loop()
                return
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
            state._last_error = safe
            self._start_error = safe
            logger.error(f"Telegram: не удалось запустить бота: {safe}")
            self._close_loop()
            self._release_lock()
            self._ready.set()
            return
        finally:
            if not self._ready.is_set():
                self._ready.set()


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
                    BotCommand("modules", "Список модулей"),
                    BotCommand("module", "Управление модулем"),
                    BotCommand("macros", "Сохранённые макросы ввода"),
                    BotCommand("panel", "Настройки (Mini App)"),
                    BotCommand("id", "Мой ID"),
                    BotCommand("help", "Все команды с примерами"),
                    BotCommand("restart", "Перезапустить бота"),
                    BotCommand("stop", "Остановить бота"),
                ]
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Telegram: set_my_commands: {exc}")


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

