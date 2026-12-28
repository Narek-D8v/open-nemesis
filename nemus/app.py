"""Сборка и запуск приложения Немуся."""

from __future__ import annotations

import gc
import sys
import os
import threading
import time
from typing import Any

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QInputDialog

from nemus import __version__
from nemus.config import get_config
from nemus.core.agent import build_system_prompt
from nemus.core.config_watch import WATCH_SECONDS, config_stamp, reload_if_changed
from nemus.core import security
from nemus.core.factory import GUI_AGENT_SUFFIX, Core, build_core
from nemus.core.scenarios import ScenarioActions
from nemus.core.state import AssistState
from nemus.core.tools.base import Tool
from nemus.gui import i18n, theme
from nemus.gui.avatar import AvatarManager
from nemus.gui.dialogs import ConfirmDialog
from nemus.gui.main_window import MainWindow
from nemus.gui.tray import Tray
from nemus.utils.instance_lock import acquire_gui_lock, release_gui_lock
from nemus.utils.logger import logger, setup_logging
from nemus.voice.realtime import RealtimeCallbacks, RealtimeState
from nemus.voice.wake_skills import WakeSkill, build_skills, match_skill


def _install_excepthook() -> None:
    """Логирует необработанные исключения вместо тихого падения приложения.

    Без этого любая ошибка в слоте Qt или в фоновом потоке либо уносит
    процесс (PyQt), либо оставляет приложение в сломанном состоянии с
    трейсбеком в stderr, который пользователь никогда не видит.
    """
    previous = sys.excepthook

    def _hook(exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            logger.opt(exception=(exc_type, exc, tb)).error(
                "Необработанное исключение в главном потоке"
            )
        except Exception:  # noqa: BLE001
            pass
        previous(exc_type, exc, tb)

    def _thread_hook(args: Any) -> None:
        try:
            name = getattr(getattr(args, "thread", None), "name", "?")
            logger.opt(
                exception=(args.exc_type, args.exc_value, args.traceback)
            ).error(f"Исключение в фоновом потоке {name}")
        except Exception:  # noqa: BLE001
            pass

    sys.excepthook = _hook
    threading.excepthook = _thread_hook


class VoiceBridge(QObject):
    """Мост потокобезопасных событий голоса в главный поток Qt."""

    text_ready = Signal(str)
    state_changed = Signal(object)
    amplitude_changed = Signal(float)
    wake_detected = Signal()


class ReminderBridge(QObject):
    """Мост срабатывания напоминания (фоновый поток → главный поток Qt)."""

    fired = Signal(str)


class HotkeyBridge(QObject):
    """Потокобезопасные вызовы из обработчиков горячих клавиш в Qt."""

    ask = Signal(str)
    speak = Signal(str)
    notify = Signal(str, str)
    ptt = Signal()
    palette = Signal()
    stop_ui = Signal()


class AutopilotBridge(QObject):
    """Мост событий автопилота (фоновый поток → главный поток Qt)."""

    event = Signal(object)


class EmotionBridge(QObject):
    """Мост инициативных сообщений эмоций в главный поток Qt."""

    message = Signal(str)


class ModuleBridge(QObject):
    """Мост событий модулей: фоновая шина → главный поток Qt."""

    event = Signal(str, object)


class ScenarioBridge(QObject):
    """Мост уведомлений от сценариев-команд (фон → главный поток Qt)."""

    notified = Signal(str)


def _quiet_hours(start: str, end: str) -> bool:
    """Тихие часы для голосовых объявлений."""
    from nemus.core.autopilot import in_quiet_hours

    return in_quiet_hours(start, end)


_STATE_MAP = {
    RealtimeState.CONNECTING: AssistState.THINKING,
    RealtimeState.READY: AssistState.LISTENING,
    RealtimeState.LISTENING: AssistState.LISTENING,
    RealtimeState.THINKING: AssistState.THINKING,
    RealtimeState.SPEAKING: AssistState.SPEAKING,
    RealtimeState.ERROR: AssistState.ERROR,
    RealtimeState.CLOSED: AssistState.IDLE,
}


class RealtimeBridge(QObject):
    """Мост событий realtime-сессии в GUI + потокобезопасное подтверждение."""

    user_text = Signal(str)
    assistant_text = Signal(str)
    state_changed = Signal(object)
    error = Signal(str)
    confirm_requested = Signal(object)
    ask_requested = Signal(object)
    #: вызов инструмента realtime-сессией: (имя, аргументы, фаза, детали)
    tool = Signal(str, object, str, str)

    def __init__(self, window: MainWindow, parent: Any = None) -> None:
        super().__init__(parent)
        self.window = window
        self._ready = threading.Event()
        self._value = False
        self._confirm_args: dict[str, Any] | None = None
        self._ask_ready = threading.Event()
        self._ask_value = ""
        self.confirm_requested.connect(self._on_confirm_requested)
        self.ask_requested.connect(self._on_ask_requested)

    def confirm(self, tool: Tool, args: dict[str, Any]) -> bool:
        """Вызывается из потока realtime-сессии (блокирует его до ответа GUI)."""
        self._ready.clear()
        self._value = False
        self._confirm_args = args
        self.confirm_requested.emit((tool, dict(args)))
        self._ready.wait()
        return self._value

    def _on_confirm_requested(self, payload: Any) -> None:
        tool, args = payload
        allowed = ConfirmDialog.ask(tool, args, self.window)
        from nemus.core.tools.torrents import grant_torrent_consent

        extra = grant_torrent_consent(tool, args, allowed)
        if allowed and extra and self._confirm_args is not None:
            self._confirm_args.update(extra)
        self._value = allowed
        self._ready.set()

    def ask(self, question: str, options: list[str]) -> str:
        """Ответ на ask_user из фонового потока (блокирует до выбора в GUI)."""
        self._ask_ready.clear()
        self._ask_value = ""
        self.ask_requested.emit((str(question), [str(item) for item in options]))
        self._ask_ready.wait()
        return self._ask_value

    def _on_ask_requested(self, payload: Any) -> None:
        question, options = payload
        answer, accepted = QInputDialog.getItem(
            self.window,
            i18n.tr("confirm.window"),
            str(question),
            [str(item) for item in options],
            0,
            True,
        )
        self._ask_value = answer if accepted else ""
        self._ask_ready.set()


class NemusApp:
    """Оркестратор жизненного цикла приложения."""

    def __init__(self, argv: list[str] | None = None) -> None:
        # cyclic GC разбирает Qt-виджеты и нативные ресурсы (PyAV/RNNoise) в
        # неподходящий момент и роняет процесс — отключаем его на всё время
        # жизни приложения. Объекты освобождаются обычным счётчиком ссылок.
        gc.disable()
        self.config = get_config()
        i18n.set_language(self.config.gui.language)
        self._ui_language = i18n.current_language()
        # палитра применяется до создания виджетов: цвета берутся при сборке
        theme.set_acrylic_transparency(self.config.gui.acrylic_transparency)
        theme.apply_theme(self.config.gui.theme)
        self.qapp = QApplication(argv if argv is not None else sys.argv)
        self.qapp.setApplicationName(self.config.assistant.name)
        self.qapp.setApplicationVersion(__version__)
        self.qapp.setQuitOnLastWindowClosed(False)
        self.qapp.aboutToQuit.connect(self._shutdown)

        # MCP подключается в фоне: окно не должно ждать stdio-серверы.
        self.core: Core = build_core(self.config, mcp_async=True)
        self.window = MainWindow(self.core, self.config.assistant.name)
        #: горячая синхронизация с Telegram-демоном: файл настроек общий,
        #: поэтому права, сделанные в демоне, видны здесь без перезапуска
        self._config_stamp = config_stamp()
        self._config_timer = QTimer(self.window)
        self._config_timer.setInterval(max(1000, int(WATCH_SECONDS * 1000)))
        self._config_timer.timeout.connect(self._check_external_config)
        self._config_timer.start()
        self._apply_window_flags()
        self.window.listen_toggled.connect(self._handle_listen_toggle)
        self.window.settings_saved.connect(self._on_settings_saved)
        self.window.restart_requested.connect(self._restart_app)
        self.window.quit_requested.connect(self._quit)
        self.window.speak_request.connect(self._handle_speak_request)
        self.window.stop_speech.connect(self._handle_stop_speech)
        self.window.text_entered.connect(self._on_realtime_text)

        # --- персонаж (аватар) поверх окон
        self.avatar = AvatarManager(self.window)
        self.window.state_changed.connect(self.avatar.set_state)
        self._tts_guard = 0
        self._tts_guard_lock = threading.Lock()

        # --- напоминания ---
        self.reminder_bridge = ReminderBridge(self.window)
        self.reminder_bridge.fired.connect(self._on_reminder_fired)
        if self.core.reminder is not None:
            self.core.reminder.on_fire = self.reminder_bridge.fired.emit

        # --- голос ---
        self.voice = None
        #: запуск wake-слушателя идёт в фоне: создание модели Vosk на главном
        #: потоке подвешивало окно на несколько секунд после старта
        self._voice_lock = threading.Lock()
        self._wake_starting = False
        self._wake_generation = 0
        self._session_from_wake = False
        self._wake_skills = build_skills(self.config.voice.wake_word)
        self.bridge = VoiceBridge(self.window)
        self.bridge.text_ready.connect(self._on_voice_text)
        self.bridge.state_changed.connect(self.window.set_state)
        self.bridge.wake_detected.connect(self._on_wake_detected)
        self.bridge.amplitude_changed.connect(
            lambda a: self.window.orb.set_amplitude(a)
        )
        self._setup_tts()

        # --- сценарии-команды (визуальный редактор «Команды»)
        self._scenario_confirm_lock = threading.Lock()
        self.scenario_bridge = ScenarioBridge(self.window)
        self.scenario_bridge.notified.connect(self._on_scenario_notified)
        self._setup_scenarios()

        # --- проактивный автопилот ---
        self.autopilot: Any = None
        self.autopilot_bridge = AutopilotBridge(self.window)
        self.autopilot_bridge.event.connect(self._on_autopilot_event)

        # --- инициатива по скуке (то же, что в Telegram) ---
        self.emotions: Any = None
        self.emotion_bridge = EmotionBridge(self.window)
        self.emotion_bridge.message.connect(self._on_proactive_message)

        # --- режим реального времени ---
        self.realtime = None
        self.rt_bridge = RealtimeBridge(self.window, self.window)
        self.rt_bridge.user_text.connect(self.window.show_realtime_user)
        self.rt_bridge.assistant_text.connect(self.window.show_realtime_assistant)
        self.rt_bridge.tool.connect(self.window.show_realtime_tool)
        self.rt_bridge.state_changed.connect(self._on_realtime_state)
        self.rt_bridge.error.connect(self._on_realtime_error)
        self.window.realtime_toggled.connect(self._handle_realtime_toggle)

        # --- события модулей ---
        self.module_bridge = ModuleBridge(self.window)
        self.module_bridge.event.connect(self._on_module_event)
        #: не даём игровому чату генерировать инициативу чаще, чем раз в 2 мин
        self._module_initiative_at = 0.0
        if self.core.modules is not None:
            # подписчик живёт в потоке шины модулей: только emit, без виджетов
            self.core.modules.subscribe(self._forward_module_event)
        self._companion_last = time.monotonic()
        self._companion_timer = QTimer(self.window)
        self._companion_timer.setInterval(3000)
        self._companion_timer.timeout.connect(self._companion_tick)

        self.tray: Tray | None = None
        self._setup_tray()

        # --- игровой режим: тишина, ничего лишнего, буст игры
        self._game_applied: bool | None = None
        self._game_suspended: dict[str, bool] = {
            "voice": False, "avatar": False, "services": False,
        }
        self._game_timer = QTimer(self.window)
        self._game_timer.setInterval(500)
        self._game_timer.timeout.connect(self._check_game_mode)
        self._game_boost_stop: threading.Event | None = None

        # --- Telegram-бот (запускается после показа окна) ---
        self.telegram: Any = None
        self._tg_watchdog_last = 0.0
        self._tg_watchdog = QTimer(self.window)
        self._tg_watchdog.setInterval(5000)
        self._tg_watchdog.timeout.connect(self._watchdog_telegram)
        self._tg_retry_timer = QTimer(self.window)
        self._tg_retry_timer.setSingleShot(True)
        self._tg_retry_timer.timeout.connect(self._start_telegram)
        self._setup_telegram()

        # --- NemoGuard: GUI следит, что сторож жив, и поднимает его сама
        self._guard_watchdog_last = 0.0
        self._guard_watchdog = QTimer(self.window)
        self._guard_watchdog.setInterval(10000)
        self._guard_watchdog.timeout.connect(self._watchdog_nemoguard)

    def _apply_window_flags(self) -> None:
        """Применяет оконные флаги из конфига (окно поверх других)."""
        self.window.setWindowFlag(
            Qt.WindowType.WindowStaysOnTopHint, self.config.gui.always_on_top
        )
        if self.window.isVisible():
            self.window.show()

    def _setup_telegram(self) -> None:
        """Создаёт бота по конфигу (сам запуск — отдельным шагом в run)."""
        self.telegram = None
        if not self.config.telegram.enabled:
            return
        try:
            from nemus.core.telegram_bot import TelegramBot

            self.telegram = TelegramBot(self.config, self.core)
            # Mini App просит перезапуск → перезапускаем окно в его потоке,
            # а не пытаемся убить процесс из HTTP-потока
            self.telegram.restart_hook = self.window.restart_requested.emit
        except Exception:  # noqa: BLE001
            logger.exception("Telegram: не удалось создать бота")

    def _telegram_can_start(self) -> bool:
        """Есть ли включённый Telegram с токеном и владельцем."""
        cfg = self.config.telegram
        return bool(
            cfg.enabled
            and (cfg.token or "").strip()
            and cfg.allowed_users
        )

    def _arm_telegram_retry(self, delay_ms: int = 3000) -> None:
        """Планирует одну повторную попытку запуска Telegram в GUI."""
        if getattr(self, "_shutdown_done", False):
            return
        timer = getattr(self, "_tg_retry_timer", None)
        if timer is not None and timer.isActive():
            return
        if timer is None:
            timer = QTimer(self.window)
            timer.setSingleShot(True)
            timer.timeout.connect(self._start_telegram)
            self._tg_retry_timer = timer
        timer.start(delay_ms)

    def _start_telegram(self) -> None:
        """Поднимает бота в фоне, не задерживая старт окна."""
        if getattr(self, "_shutdown_done", False):
            return
        if not self._telegram_can_start():
            return
        if self.telegram is None:
            self._setup_telegram()
        bot = self.telegram
        if bot is not None and bot.starting:
            # Бот уже поднимается: второй поток дал бы конфликт getUpdates.
            return
        if bot is not None and not bot.running:
            try:
                started = bot.start(wait=False)
            except Exception:  # noqa: BLE001
                logger.exception("Telegram: не удалось запустить бота")
                self._arm_telegram_retry()
                return
            # headless-демон может ещё завершаться (он уступает открытому
            # GUI), а поток бота может упасть при старте — повторим запуск.
            if not started:
                self._arm_telegram_retry()

    def _restart_telegram(self) -> None:
        """Пересоздаёт бота после смены токена/ID в настройках."""
        if self.telegram is not None:
            try:
                self.telegram.stop()
            except Exception:  # noqa: BLE001
                logger.exception("Telegram: не удалось остановить бота")
            self.telegram = None
        self._setup_telegram()
        self._start_telegram()

    def _watchdog_telegram(self) -> None:
        """Проверяет бота в GUI и поднимает его, если поток polling умер."""
        if getattr(self, "_shutdown_done", False):
            return
        if not self._telegram_can_start():
            return
        bot = self.telegram
        if bot is not None and bot.healthy:
            self._tg_watchdog_last = 0.0
            return
        if bot is not None and bot.starting:
            # Старт занимает несколько секунд (ядро, сеть). Не мешаем: иначе
            # старый поток остаётся жив и в процессе поднимаются два бота.
            return
        now = time.monotonic()
        if now - self._tg_watchdog_last < 15.0:
            self._arm_telegram_retry(3000)
            return
        self._tg_watchdog_last = now
        if bot is not None and bot.running:
            logger.warning(
                "Telegram в GUI не отвечает (поток или polling остановлен) — "
                "перезапускаю бота."
            )
            self._restart_telegram()
            return
        logger.warning("Telegram в GUI не работает — запускаю бота.")
        self._start_telegram()

    def _watchdog_nemoguard(self) -> None:
        """Проверяет сторож NemoGuard и поднимает его, если процесс упал."""
        if getattr(self, "_shutdown_done", False):
            return
        try:
            from nemoguard import client as guard_client
        except Exception:  # noqa: BLE001
            return
        try:
            if not guard_client.is_configured():
                return
            if guard_client.status().get("daemon_pid"):
                return
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"GUI: состояние NemoGuard недоступно: {exc}")
            return
        now = time.monotonic()
        if now - getattr(self, "_guard_watchdog_last", 0.0) < 15.0:
            return
        self._guard_watchdog_last = now
        logger.warning("NemoGuard: сторож не запущен — поднимаю.")
        try:
            if not guard_client.ensure_daemon_running():
                logger.warning("NemoGuard: не удалось поднять сторожа.")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"NemoGuard: ошибка запуска сторожа: {exc}")

    def _start_autopilot(self) -> None:
        """Поднимает watcher-сервис; выключенный режим просто спит."""
        if self.autopilot is not None:
            return
        try:
            from nemus.core.autopilot import Autopilot

            self.autopilot = Autopilot(
                self.config,
                on_event=self.autopilot_bridge.event.emit,
                autonomy_message=self._autonomy_message,
            )
            self.autopilot.start()
        except Exception:  # noqa: BLE001
            logger.exception("Автопилот: не удалось запустить")
            self.autopilot = None

    def _stop_autopilot(self) -> None:
        if self.autopilot is not None:
            try:
                self.autopilot.close()
            except Exception:  # noqa: BLE001
                logger.exception("Автопилот: не удалось остановить")
            self.autopilot = None

    def _start_emotions(self) -> None:
        """Поднимает фоновый менеджер «соскучилась» в GUI."""
        if self.emotions is not None or not self.config.character.enabled:
            return
        try:
            from nemus.core.emotions import EmotionManager
            from nemus.core.proactive import history_excerpt

            self.emotions = EmotionManager(
                self.config,
                on_reach_out=self._on_emotion_reach_out,
                llm=self.core.llm,
                history=lambda: history_excerpt(self.core.agent.history, 8),
                diary=self.core.diary,
            )
            self.emotions.start()
        except Exception:  # noqa: BLE001
            logger.exception("Эмоции GUI: не удалось запустить менеджер")
            self.emotions = None

    # ------------------------------------------------------------- сценарии
    def _setup_scenarios(self) -> None:
        """Подключает действия сценариев к окну, голосу и инструментам."""
        engine = getattr(self.core, "scenarios", None)
        if engine is None:
            return
        engine.actions = ScenarioActions(
            notify=self.scenario_bridge.notified.emit,
            speak=self.window.speak_request.emit,
            run_tool=self._run_scenario_tool,
        )

    def _on_scenario_notified(self, text: str) -> None:
        if text.strip():
            self.window.chat.add_system(f"▶ {text}")

    def _start_scenarios(self) -> None:
        engine = getattr(self.core, "scenarios", None)
        if engine is not None and engine.enabled:
            engine.start()

    def _scenario_confirm(self, name: str, args: dict[str, Any]) -> bool:
        """Спрашивает человека в главном потоке (из фонового потока сценария)."""
        if not self._scenario_confirm_lock.acquire(timeout=1):
            return False
        try:
            event = threading.Event()
            holder: dict[str, Any] = {"ok": False, "event": event}
            self.window._scenario_confirm = holder
            self.window.tool_confirm_requested.emit(name, dict(args))
            event.wait(timeout=120)
            self.window._scenario_confirm = None
            return bool(holder.get("ok"))
        finally:
            self._scenario_confirm_lock.release()

    def _run_scenario_tool(self, name: str, args: dict[str, Any]) -> str:
        """Действие «Инструмент» из сценария: CommandGuard → права → запуск."""
        from nemus.core.permissions import Decision

        tool = self.core.registry.get(name)
        if tool is None:
            raise ValueError(f"Инструмент '{name}' не найден.")
        blocked = security.LAYER.blocked_reason(name, args)
        if blocked:
            raise PermissionError(f"запрещено политикой безопасности: {blocked}")
        decision = self.core.permissions.check(tool, args)
        if decision == Decision.DENY:
            raise PermissionError(f"инструмент '{name}' запрещён политикой.")
        if decision == Decision.ASK:
            if not self._scenario_confirm(name, args):
                raise PermissionError(f"пользователь отклонил вызов '{name}'.")
            security.LAYER.approve(name, args)
        result = self.core.registry.execute(name, args)
        content = str(getattr(result, "content", "") or "")
        if not getattr(result, "ok", True):
            raise RuntimeError(content or f"{name} завершился с ошибкой")
        return content

    def _stop_emotions(self) -> None:
        if self.emotions is None:
            return
        try:
            self.emotions.stop()
        except Exception:  # noqa: BLE001
            logger.exception("Эмоции GUI: не удалось остановить менеджер")
        self.emotions = None

    def _on_emotion_reach_out(self, prompt: str, state: Any) -> str | bool:
        """Генерирует инициативу; показ в чате — через Qt-сигнал."""
        from nemus.core.proactive import compose_proactive_message, history_excerpt

        history = history_excerpt(getattr(self.core.agent, "history", []), 8)
        text = compose_proactive_message(
            self.config, self.core.llm, history, state, prompt
        )
        if not text:
            return False
        self.emotion_bridge.message.emit(text)
        return text

    def _on_proactive_message(self, text: str) -> None:
        """Инициатива в главном потоке: чат, история диалога и озвучка."""
        body = (text or "").strip()
        if not body:
            return
        self.window.chat.add_assistant(body, self.config.assistant.name)
        try:
            self.core.agent.record_proactive(body)
        except Exception:  # noqa: BLE001
            logger.debug("Эмоции GUI: не удалось записать инициативу", exc_info=True)
        companion = self.config.voice.companion
        if companion.enabled and companion.speak_events:
            quiet = companion.quiet_hours_enabled and _quiet_hours(
                companion.quiet_hours_start, companion.quiet_hours_end
            )
            if not quiet:
                self._handle_speak_request(body)

    def _on_autopilot_event(self, event: Any) -> None:
        """Событие автопилота в главном потоке: чат, голос и авто-задача."""
        if event is None:
            return
        companion = self.config.voice.companion
        message = str(getattr(event, "message", "") or "").strip()
        if not message:
            return
        autonomy = str(getattr(event, "kind", "")) == "autonomy"
        if autonomy:
            self.window.chat.add_assistant(message, self.config.assistant.name)
            try:
                from nemus.core.emotions import EmotionStore

                EmotionStore(self.config.character.state_file).mark_proactive(
                    text=message
                )
            except Exception:  # noqa: BLE001
                logger.debug("Автономность: не удалось обновить чувства", exc_info=True)
            try:
                self.core.agent.record_proactive(message)
            except Exception:  # noqa: BLE001
                logger.debug("Автономность: не удалось записать реплику", exc_info=True)
        else:
            self.window.chat.add_assistant(
                f"🤖 Автопилот: {message}", self.config.assistant.name
            )
        if companion.enabled and companion.speak_events:
            quiet = companion.quiet_hours_enabled and _quiet_hours(
                companion.quiet_hours_start, companion.quiet_hours_end
            )
            if not quiet:
                self._handle_speak_request(message)
        prompt = str(getattr(event, "prompt", "") or "").strip()
        if not autonomy and bool(getattr(event, "auto_run", False)) and prompt:
            logger.info(
                f"Автопилот: запускаю задачу {getattr(event, 'rule_id', '?')}"
            )
            self.window.submit_text(prompt)

    def _autonomy_message(self, context: dict[str, Any]) -> str:
        """Живая реплика по активности; вызывается из потока автопилота."""
        from nemus.core.autonomy import compose_autonomy_message

        return compose_autonomy_message(self.config, self.core.llm, context)

    def _setup_tts(self) -> None:
        from nemus.voice.tts import TTSEngine, resolve_openai_key

        vc = self.config.voice.tts
        self.tts = TTSEngine(
            voice=vc.voice,
            rate=vc.rate,
            volume=vc.volume,
            engine=vc.engine,
            model=vc.openai_model,
            api_key=resolve_openai_key(self.config.llm.providers),
        )
        self._hook_tts_level(self.tts)

    def _hook_tts_level(self, tts: Any) -> None:
        """Если TTS умеет отдавать громкость воспроизведения, рот персонажа двигается по ней.

        Движок вызывает колбэк ~20 раз в секунду со значением 0..1
        (``nemus.utils.avatar_state.rms_level`` считает его из блока PCM).
        Без этого губы идут по буквам произносимого текста.
        """
        avatar = getattr(self, "avatar", None)
        if tts is None or avatar is None:
            return
        for name in ("set_level_callback", "set_audio_level_callback"):
            setter = getattr(tts, name, None)
            if callable(setter):
                try:
                    setter(avatar.set_speech_level)
                except Exception:  # noqa: BLE001
                    pass
                return

    def _active_tts(self) -> Any:
        """TTS, который сейчас озвучивает ответы GUI.

        В классическом режиме «Слушать» это движок VoiceManager: именно его
        останавливает запись команды. В остальных случаях — глобальный TTS.
        """
        voice = self.voice
        if voice is not None and not getattr(voice, "wake_only", False):
            tts = getattr(voice, "tts", None)
            if tts is not None:
                return tts
        return self.tts

    def _handle_speak_request(self, text: str) -> None:
        tts = self._active_tts()
        if tts is None:
            return
        # персонаж двигает губами по буквам этого текста (и по громкости, если она есть)
        avatar = getattr(self, "avatar", None)
        if avatar is not None:
            try:
                avatar.say(text)
            except Exception:  # noqa: BLE001
                pass
        # голос тоже живой: обида и усталость звучат иначе, чем радость
        try:
            from nemus.core.emotions import EmotionStore

            state = EmotionStore(self.config.character.state_file).snapshot()
            tts.apply_emotion(
                mood=state.mood,
                energy=state.energy,
                hurt=state.hurt,
            )
        except Exception:  # noqa: BLE001
            pass
        if self.realtime is not None:
            # Realtime-микрофон слышит этот TTS, но его звук не попадает в
            # AEC-опору. Глушим микрофон, пока речь не закончится.
            self._mute_realtime_for_tts(tts)
        tts.speak(text, block=False)

    def _voice_busy(self) -> bool:
        """True, пока агент занят — VoiceManager не должен записывать ответ."""
        return bool(getattr(self.window, "agent_busy", False))

    def _mute_realtime_for_tts(self, tts: Any) -> None:
        # номер поколения: озвучка, остановленная или перекрытая новой,
        # не должна снять mute, поставленный более поздним запросом
        with self._tts_guard_lock:
            self._tts_guard += 1
            epoch = self._tts_guard
        self._set_realtime_mic_muted(True)
        threading.Thread(
            target=self._unmute_realtime_after_tts,
            args=(tts, epoch),
            daemon=True,
            name="tts-mic-guard",
        ).start()

    def _unmute_realtime_after_tts(self, tts: Any, epoch: int) -> None:
        # ждём, пока TTS-очередь опустеет и текущая фраза договорит; тишина
        # должна продержаться непрерывно — иначе можно снять mute в паузе
        # между очередью и синтезом следующей фразы.
        deadline = time.monotonic() + 180.0
        quiet_since: float | None = None
        while time.monotonic() < deadline:
            if self._tts_busy(tts):
                quiet_since = None
            else:
                now = time.monotonic()
                if quiet_since is None:
                    quiet_since = now
                elif now - quiet_since >= 0.3:
                    break
            time.sleep(0.05)
        with self._tts_guard_lock:
            if self._tts_guard != epoch:
                return  # речь остановили или поставили новую — mute не трогаем
        self._set_realtime_mic_muted(False)

    @staticmethod
    def _tts_busy(tts: Any) -> bool:
        busy = getattr(tts, "busy", None)
        if busy is not None:
            return bool(busy)
        return bool(getattr(tts, "is_speaking", False))

    def _set_realtime_mic_muted(self, muted: bool) -> None:
        rt = self.realtime
        setter = getattr(rt, "set_mic_muted", None)
        if not callable(setter):
            return
        try:
            setter(muted)
        except Exception:  # noqa: BLE001
            logger.debug("Не удалось переключить mute realtime-микрофона", exc_info=True)

    def _on_realtime_text(self, text: str) -> None:
        """Текст из поля ввода во время Realtime — в ту же сессию, без TTS."""
        if not text.strip():
            return
        if self.realtime is None:
            self.window.submit_text(text)
            return
        self.window.show_realtime_user(text)
        try:
            self.realtime.send_text(text)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Realtime: не удалось отправить текст")
            self.window.chat.add_error(str(exc))

    def _on_reminder_fired(self, text: str) -> None:
        """Напоминание сработало: реплика в чате, озвучка и Telegram."""
        message = i18n.tr("remind.fired", text=text)
        self.window.chat.add_assistant(message, self.config.assistant.name)
        self._handle_speak_request(message)
        if self.telegram is not None and self.telegram.running:
            if not self.telegram.send_text(message, owner=True):
                logger.warning(
                    "Напоминание показано в окне, но отправить в Telegram "
                    "не удалось."
                )

    # --------------------------------------------------------- wake skills
    def _on_voice_text(self, text: str) -> None:
        """Текст локального STT: сначала навык wake word, иначе — агент."""
        if not text.strip():
            return
        skill = match_skill(text, self._wake_skills)
        if skill is not None and self._run_wake_skill(skill, text):
            return
        # фраза из команды-сценария выполняется сразу, без запроса к модели
        if self.window.run_scenario_text(text):
            return
        self.window.submit_text(text)

    def _run_wake_skill(self, skill: WakeSkill, text: str) -> bool:
        """Выполняет навык напрямую, если инструмент разрешён политикой."""
        from nemus.core.permissions import Decision

        tool = self.core.registry.get(skill.tool)
        if tool is None:
            logger.warning(
                f"Навык «{skill.name}»: инструмент '{skill.tool}' не найден."
            )
            return False
        if self.core.permissions.check(tool, skill.arguments) != Decision.ALLOW:
            # Опасное действие — пусть агент покажет подтверждение.
            logger.info(f"Навык «{skill.name}» требует подтверждения — отдаю агенту.")
            return False
        logger.info(f"Навык wake word «{skill.name}» → {skill.tool}")
        self.window.chat.add_user(text)
        self.window.set_state(AssistState.THINKING)
        try:
            result = self.core.registry.execute(skill.tool, skill.arguments)
            reply = result.content if result.ok else f"Не получилось: {result.content}"
            self.window.chat.add_assistant(reply, self.config.assistant.name)
        finally:
            # сбой навыка не должен оставлять GUI в «Думаю…»
            self.window.set_state(AssistState.IDLE)
        self._handle_speak_request(reply)
        return True

    def _handle_stop_speech(self) -> None:
        tts = self._active_tts()
        if tts is not None:
            tts.stop()
        avatar = getattr(self, "avatar", None)
        if avatar is not None:
            try:
                avatar.say("")
                avatar.set_speech_level(0.0)
            except Exception:  # noqa: BLE001
                pass
        # если остановили речь, микрофон Realtime больше не нужно глушить;
        # смена поколения не даст старым watchdog-потокам снять mute позже
        with self._tts_guard_lock:
            self._tts_guard += 1
        if self.realtime is not None:
            self._set_realtime_mic_muted(False)

    # ------------------------------------------------------------------ tray
    def _toggle_game_mode(self) -> None:
        """Переключает игровой режим из меню в трее."""
        from nemus.core import game_mode

        game_mode.toggle("tray")

    def _setup_tray(self) -> None:
        from PySide6.QtWidgets import QSystemTrayIcon

        if not QSystemTrayIcon.isSystemTrayAvailable():
            logger.warning("Системный трей недоступен.")
            self.window._tray_available = False
            return

        self.window._tray_available = True
        self.tray = Tray(self.window)
        self.tray.show_window.connect(self._show_window)
        self.tray.toggle_game_mode.connect(self._toggle_game_mode)
        self.tray.quit_requested.connect(self._quit)
        self.tray.show()

    def _show_window(self) -> None:
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()

    # ------------------------------------------------------- горячие клавиши
    def _hotkey_notify(self, title: str, message: str) -> None:
        """Короткий ответ на действие горячей клавиши: трей и чат."""
        try:
            self.window.chat.add_system(f"{title}: {message}")
        except Exception:  # noqa: BLE001
            pass
        if self.tray is not None:
            try:
                from PySide6.QtWidgets import QSystemTrayIcon

                self.tray.showMessage(
                    title,
                    message[:400],
                    QSystemTrayIcon.MessageIcon.Information,
                    4000,
                )
            except Exception:  # noqa: BLE001
                pass

    def _hotkey_ptt(self) -> None:
        """Push-to-talk: запись речи сразу, без слова активации."""
        voice = self.voice
        if voice is not None and not getattr(voice, "wake_only", True):
            if voice.trigger_listen():
                return
        try:
            self._stop_realtime(rearm=False)
        except Exception:  # noqa: BLE001
            pass
        self._start_voice()

    def _hotkey_palette(self) -> None:
        """Круговая палитра поверх всего, без перехода в главное окно."""
        from nemus.gui.radial_palette import RadialAction

        extra: list[RadialAction] = []
        # первые два сектора заняты тем, что нужно чаще всего: игра и перевод
        try:
            from nemus.core import game_mode
            from nemus.core import translator as _translator

            extra.append(
                RadialAction(
                    title="Игровой режим",
                    hint="включить или выключить",
                    keywords="игра game",
                    run=lambda: game_mode.toggle("palette"),
                )
            )
            tcfg = getattr(self.config, "translate", None)
            target = getattr(tcfg, "target_lang", "auto") if tcfg is not None else "auto"

            def _translate() -> None:
                if not _translator.translate_selection_or_window(target):
                    _translator.open_translator_popup("", target)

            extra.append(
                RadialAction(
                    title="Переводчик",
                    hint="перевести выделенное или окно",
                    keywords="перевод translate",
                    run=_translate,
                )
            )
        except Exception:  # noqa: BLE001
            pass
        sc = getattr(self, "_shortcut_actions", None)
        if sc is not None:
            handlers = sc.handlers()
            # анти-АФК — в первых секторах, пока в колесе всего 8 мест
            afk_fn = handlers.get("anti_afk")
            if afk_fn is not None:
                extra.append(
                    RadialAction(
                        title="Анти-АФК",
                        hint="не давать ПК уснуть и шевелить мышь",
                        keywords="анти-афк afk sleep",
                        run=afk_fn,
                    )
                )
            labels = (
                ("look", "Взгляд", "спросить агента, что на экране", "экран see_screen look"),
                ("stop", "Стоп-кран", "прервать действие и отпустить клавиши", "стоп отмена"),
                ("repeat_macro", "Повтор макроса", "запустить последний макрос", "макрос repeat"),
                ("explain_code", "Объяснить код", "причина бага и правка", "код explain"),
                ("scan_file", "Проверить файл", "Windows Defender", "проверка скан scan"),
                ("copy_clean", "Чистый путь", "скопировать путь или команду", "копировать copy"),
                ("speak_selection", "Озвучить", "прочитать выделенное", "озвучка speak"),
                ("note_selection", "В заметки", "сохранить выделенное", "заметка note"),
            )
            for key, title, hint, kw in labels:
                fn = handlers.get(key)
                if fn is not None:
                    extra.append(
                        RadialAction(title=title, hint=hint, keywords=kw, run=fn)
                    )
        self.window._open_radial_palette(extra)

    def _hotkey_stop_ui(self) -> None:
        self._handle_stop_speech()
        if self.realtime is not None:
            try:
                self._set_realtime_mic_muted(False)
            except Exception:  # noqa: BLE001
                pass

    def _quit(self) -> None:
        self._shutdown()
        if self.tray:
            self.tray.hide()
        self.qapp.quit()

    def _forward_module_event(self, event: Any) -> None:
        """Вызывается из потока шины модулей: только сигнал в Qt."""
        self.module_bridge.event.emit(getattr(event, "module_id", "?"), event)

    def _on_module_event(self, module_id: str, event: Any) -> None:
        """Главный поток Qt: в чат — только chat_events модуля.

        Служебные события (``memory_indexed``, healthcheck, подключение)
        остаются в логе и не засоряют переписку.
        """
        name = getattr(event, "name", "?")
        manager = getattr(getattr(self, "core", None), "modules", None)
        try:
            manifest = manager.manifest(module_id) if manager is not None else None
        except Exception:  # noqa: BLE001
            manifest = None
        if manifest is None or name not in set(manifest.agent.chat_events):
            return
        data = getattr(event, "data", {}) or {}
        text = str(data.get("text") or data.get("message") or "").strip()
        line = f"🔌 {module_id}: {name}"
        if text:
            line += f" — {text[:300]}"
        self.window.chat.add_system(line)
        if name == "player_mention":
            self._maybe_module_initiative(module_id, data)

    def _maybe_module_initiative(
        self, module_id: str, data: dict[str, Any]
    ) -> None:
        """Упоминание в среде модуля → короткая инициатива в чате Немуси.

        Только генерация текста: в среду модуля ничего не отправляется без
        отдельного решения агента и подтверждения. Частота ограничена, чтобы
        болтовня в модуле не превращалась в поток запросов к LLM.
        """
        if not self.config.character.proactive_enabled:
            return
        text = str(data.get("text") or "").strip()
        player = str(data.get("player") or "игрок").strip()
        if not text:
            return
        now = time.monotonic()
        if now - self._module_initiative_at < 120:
            return
        self._module_initiative_at = now
        threading.Thread(
            target=self._module_initiative_worker,
            args=(module_id, player, text[:500]),
            daemon=True,
            name="module-initiative",
        ).start()

    def _module_initiative_worker(
        self, module_id: str, player: str, text: str
    ) -> None:
        """Фоновый LLM-вызов; результат уходит в GUI через Qt-сигнал."""
        from nemus.core.emotions import EmotionStore
        from nemus.core.proactive import compose_proactive_message, history_excerpt

        try:
            state = EmotionStore(self.config.character.state_file).snapshot()
            history = history_excerpt(getattr(self.core.agent, "history", []), 8)
            module_name = module_id
            manifest = getattr(self.core.modules, "manifest", None)
            if callable(manifest):
                found = manifest(module_id)
                module_name = getattr(found, "name", module_id) or module_id
            prompt = (
                f"В модуле «{module_name}» участник {player} обратился к тебе: "
                f"«{text}». Ответь коротко и по-человечески; если просят "
                "помочь — предложи, что можешь сделать."
            )
            reply = compose_proactive_message(
                self.config, self.core.llm, history, state, prompt
            )
            if reply:
                self.emotion_bridge.message.emit(reply)
        except Exception:  # noqa: BLE001
            logger.debug("Модуль: не удалось сгенерировать инициативу", exc_info=True)

    def _check_external_config(self) -> None:
        """Подхватывает правки config.yaml, сделанные демоном или другим окном.

        Ядро, эмоции и автопилот держат ссылку на тот же объект конфига,
        поэтому значения меняются на месте и не требуют пересборки.
        """
        try:
            changed, stamp = reload_if_changed(self.config, self._config_stamp)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"GUI: config.yaml изменился, но не прочитался: {exc}")
            return
        if stamp == self._config_stamp:
            return
        self._config_stamp = stamp
        if not changed:
            return
        core_config = getattr(self.core, "config", None)
        if core_config is not None and core_config is not self.config:
            self.core.config = self.config
        if any(path.startswith("gui.") for path in changed):
            self._apply_window_flags()
        self.window.model_label.setText(self.window._model_text())
        shown = ", ".join(changed[:8])
        if len(changed) > 8:
            shown += f" и ещё {len(changed) - 8}"
        logger.info(f"GUI: применила изменения config.yaml без перезапуска: {shown}")

    def _restart_app(self) -> None:
        """Перезапуск окна по кнопке: аккуратно всё гасим и стартуем заново.

        Запускаем новую копию только после остановки сервисов и снятия
        ``gui.lock``, иначе новая копия увидит замок старой и выйдет.
        """
        if getattr(self, "_restarting", False):
            return
        self._restarting = True
        logger.info("GUI: перезапуск по кнопке")
        self.window.setEnabled(False)
        try:
            self._shutdown()
            release_gui_lock()
            from nemus.core.restart import spawn_replacement

            if not spawn_replacement():
                raise RuntimeError("новая копия не запустилась")
        except Exception as exc:  # noqa: BLE001
            self._restarting = False
            self.window.setEnabled(True)
            self.window.chat.add_error(i18n.tr("restart.failed", msg=str(exc)))
            return
        self.qapp.quit()

    def _shutdown(self) -> None:
        """Гасит фоновые аудио-потоки при выходе (иначе падение при завершении)."""
        if getattr(self, "_shutdown_done", False):
            return
        self._shutdown_done = True
        timer = getattr(self, "_config_timer", None)
        if timer is not None:
            timer.stop()
        game_timer = getattr(self, "_game_timer", None)
        if game_timer is not None:
            game_timer.stop()
        tg_watchdog = getattr(self, "_tg_watchdog", None)
        if tg_watchdog is not None:
            tg_watchdog.stop()
        tg_retry_timer = getattr(self, "_tg_retry_timer", None)
        if tg_retry_timer is not None:
            tg_retry_timer.stop()
        guard_watchdog = getattr(self, "_guard_watchdog", None)
        if guard_watchdog is not None:
            guard_watchdog.stop()
        live_stop = getattr(self, "_live_stop", None)
        if live_stop is not None:
            live_stop.set()
        try:
            from nemus.core import anti_afk

            anti_afk.stop("выход из приложения")
        except Exception:  # noqa: BLE001
            logger.debug("Анти-АФК: не удалось остановить при выходе")
        if self.core is not None and self.core.reminder is not None:
            try:
                self.core.reminder.clear()
            except Exception:  # noqa: BLE001
                pass
        self._stop_emotions()
        avatar = getattr(self, "avatar", None)
        if avatar is not None:
            try:
                # окно аватара остаётся жить отдельным процессом
                avatar.stop(detach=True)
            except Exception:  # noqa: BLE001
                pass
        engine = getattr(self.core, "scenarios", None) if self.core is not None else None
        if engine is not None:
            try:
                engine.stop()
            except Exception:  # noqa: BLE001
                pass
        if self.telegram is not None:
            try:
                self.telegram.stop()
            except Exception:  # noqa: BLE001
                pass
            self.telegram = None
        # GUI уступает управление headless-демону: без этого после закрытия
        # окна бот молчит до следующего входа в Windows (у задачи нет триггера
        # на закрытие GUI, а надзиратель ждёт снятия gui.lock).
        if self.config.telegram.enabled:
            try:
                from nemus import telegram_autostart

                if telegram_autostart.is_enabled():
                    ok, error = telegram_autostart.start_now()
                    if ok:
                        logger.info(
                            "GUI закрыт — запускаю headless-демона "
                            "«Немуся Telegram»."
                        )
                    else:
                        logger.warning(
                            f"Не удалось поднять headless-демона после выхода "
                            f"из GUI: {error}"
                        )
            except Exception:  # noqa: BLE001
                logger.debug("Не удалось передать управление headless-демону")
        if self.core is not None and self.core.telegram_memory is not None:
            try:
                self.core.telegram_memory.close()
            except Exception:  # noqa: BLE001
                pass
            self.core.telegram_memory = None
        self._stop_autopilot()
        if self.core is not None and self.core.modules is not None:
            try:
                self.core.modules.close()
            except Exception:  # noqa: BLE001
                logger.exception("Не удалось остановить модули")
        if self.core is not None:
            try:
                self.core.llm.close()
            except Exception:  # noqa: BLE001
                pass
        if self.realtime is not None:
            try:
                self.realtime.stop()
            except Exception:  # noqa: BLE001
                pass
            self.realtime = None
        self._stop_wake_only()

    # ------------------------------------------------------------- handlers
    def _handle_listen_toggle(self, active: bool) -> None:
        if active:
            self._stop_realtime(rearm=False)
            self._start_voice()
        else:
            self._stop_voice()
            self._start_wake_only()

    def _start_wake_only(self) -> None:
        """Держит микрофон в режиме слежения только за wake-word'ом.

        Создание VoiceManager и модели Vosk занимает секунды, поэтому идёт в
        фоновом потоке: окно и чат остаются отзывчивыми сразу после старта.
        """
        if self.realtime is not None:
            return
        if not self._should_run_wake_only():
            return
        with self._voice_lock:
            if self.voice is not None or self._wake_starting:
                return
            self._wake_starting = True
            self._wake_generation += 1
            generation = self._wake_generation
        threading.Thread(
            target=self._start_wake_only_bg,
            args=(generation,),
            daemon=True,
            name="wake-start",
        ).start()

    def _start_wake_only_bg(self, generation: int) -> None:
        """Фоновый запуск wake-слушателя; результат применяется под замком."""
        manager: Any = None
        try:
            from nemus.voice.manager import VoiceManager

            manager = VoiceManager(
                config=self.config,
                on_text=self.bridge.text_ready.emit,
                on_state=self.bridge.state_changed.emit,
                on_amplitude=self.bridge.amplitude_changed.emit,
                on_wake=self.bridge.wake_detected.emit,
                wake_only=True,
                busy=self._voice_busy,
            )
            if not manager.start():
                manager = None
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Голос недоступен: {exc}")
            manager = None
        with self._voice_lock:
            current = generation == self._wake_generation
            if current:
                self._wake_starting = False
            keep = (
                manager is not None
                and current
                and not getattr(self, "_shutdown_done", False)
            )
            if keep and self.voice is None:
                self.voice = manager
                return
        if manager is not None:
            try:
                manager.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Остановка wake-слушателя: {exc}")

    def _should_run_wake_only(self) -> bool:
        """Нужен ли фоновый wake-only слушатель (микрофон слушает только wake word)."""
        ww = self.config.voice.wake_word
        return bool(ww.enabled and ww.engine not in ("off", ""))

    def _stop_wake_only(self) -> None:
        with self._voice_lock:
            self._wake_generation += 1
            self._wake_starting = False
            voice, self.voice = self.voice, None
        if voice is not None:
            try:
                voice.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Остановка wake-слушателя: {exc}")

    def _mic_owner(self) -> str:
        return f"gui-{os.getpid()}"

    def _claim_mic(self) -> None:
        try:
            from nemus.voice import mic_guard

            mic_guard.claim_manual(self._mic_owner())
        except Exception:  # noqa: BLE001
            logger.debug("Не удалось отметить ручной микрофон", exc_info=True)

    def _release_mic(self) -> None:
        try:
            from nemus.voice import mic_guard

            mic_guard.release_manual(self._mic_owner())
        except Exception:  # noqa: BLE001
            logger.debug("Не удалось снять отметку микрофона", exc_info=True)

    def _start_voice(self) -> bool:
        if self.voice is not None:
            self._stop_wake_only()
        self._claim_mic()
        try:
            from nemus.voice.manager import VoiceManager
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Голос недоступен: {exc}")
            self.window.chat.add_error(i18n.tr("app.voice_error", exc=exc))
            return False

        on_wake = (
            self.bridge.wake_detected.emit
            if self.config.voice.realtime.wake_activates
            else None
        )
        self.voice = VoiceManager(
            config=self.config,
            on_text=self.bridge.text_ready.emit,
            on_state=self.bridge.state_changed.emit,
            on_amplitude=self.bridge.amplitude_changed.emit,
            on_wake=on_wake,
            wake_only=False,
            busy=self._voice_busy,
        )
        if not self.voice.start():
            self.voice = None
            self._release_mic()
            self.window.chat.add_error(i18n.tr("app.listen_failed"))
            self.window.set_state(AssistState.IDLE)
            self.window.listen_btn.setChecked(False)
            self.window.listen_btn.setText(i18n.tr("btn.listen"))
            self._start_wake_only()
            return False
        return True

    def _stop_voice(self) -> None:
        if self.voice is not None:
            try:
                self.voice.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Остановка голосового ввода: {exc}")
            self.voice = None
        self._release_mic()
        if self.tts is not None:
            self.tts.stop()
        self.window.set_state(AssistState.IDLE)
        self.window.listen_btn.setChecked(False)
        self.window.listen_btn.setText(i18n.tr("btn.listen"))

    # -------------------------------------------------------------- realtime
    def _handle_realtime_toggle(self, active: bool) -> None:
        if active:
            self._session_from_wake = False
            self._start_realtime()
        else:
            self._stop_realtime(rearm=False)
            self._start_wake_only()

    def _realtime_callbacks(self) -> RealtimeCallbacks:
        return RealtimeCallbacks(
            on_state=self.rt_bridge.state_changed.emit,
            on_user_text=self._on_realtime_user_text,
            on_assistant_text=self._on_realtime_assistant_text,
            on_error=self.rt_bridge.error.emit,
            on_tool=self.rt_bridge.tool.emit,
        )

    def _on_realtime_user_text(self, text: str) -> None:
        self._touch_companion()
        self.rt_bridge.user_text.emit(text)

    def _on_realtime_assistant_text(self, text: str) -> None:
        self._touch_companion()
        self.rt_bridge.assistant_text.emit(text)

    def _touch_companion(self) -> None:
        self._companion_last = time.monotonic()
        if self.config.voice.companion.enabled and self.realtime is not None:
            self._companion_timer.start()

    def _start_companion_watch(self) -> None:
        """Запускает таймер паузы после того, как сессия уже создана."""
        self._companion_last = time.monotonic()
        if self.config.voice.companion.enabled and self.realtime is not None:
            self._companion_timer.start()

    def _companion_tick(self) -> None:
        """Закрывает затянувшуюся паузу и возвращает wake-word-режим."""
        companion = self.config.voice.companion
        if not companion.enabled or self.realtime is None:
            self._companion_timer.stop()
            return
        if not self._session_from_wake:
            return
        if time.monotonic() - self._companion_last < max(5, companion.follow_up_seconds):
            return
        logger.info("Голосовой компаньон: пауза — возвращаюсь к wake word")
        self._companion_timer.stop()
        self._stop_realtime(rearm=True)

    def _start_realtime(self) -> None:
        """Кнопка «Realtime»: облачная сессия или локальный аналог по конфигу."""
        if self.realtime is not None:
            return
        self._stop_voice()
        self._claim_mic()
        if self.config.voice.realtime.provider == "local":
            self._start_local_live()
            return
        from nemus.voice.realtime import RealtimeManager

        try:
            self.realtime = RealtimeManager(
                config=self.config,
                registry=self.core.registry,
                permissions=self.core.permissions,
                callbacks=self._realtime_callbacks(),
                confirm=self.rt_bridge.confirm,
                system_prompt=(
                    f"{build_system_prompt(self.config, self.core.registry)}"
                    f"\n\n{GUI_AGENT_SUFFIX}"
                ),
            )
            self.window.set_realtime(True)
            started = self.realtime.start()
        except Exception as exc:  # noqa: BLE001
            logger.exception("Не удалось запустить realtime-сессию")
            self.realtime = None
            self.window.set_realtime(False)
            self.window.set_state(AssistState.IDLE)
            self.window.chat.add_error(
                i18n.tr("app.realtime_start_failed", msg=str(exc))
            )
            self._maybe_rearm_after_fail()
            return
        if not started:
            self.realtime = None
            self._release_mic()
            self.window.set_realtime(False)
            self.window.set_state(AssistState.IDLE)
            self._maybe_rearm_after_fail()

    def _start_local_live(self, ack: str | None = None) -> None:
        """Запускает локальный аналог Realtime (офлайн-диалог)."""
        if self.realtime is not None:
            return
        self._claim_mic()
        from nemus.voice.local_live import LocalLiveSession

        if ack is None:
            ack = (
                self.config.voice.companion.wake_ack
                if self.config.voice.companion.enabled
                else ""
            )
        try:
            self.realtime = LocalLiveSession(
                config=self.config,
                callbacks=self._realtime_callbacks(),
                registry=self.core.registry,
                permissions=self.core.permissions,
                confirm=self.rt_bridge.confirm,
                ask=self.rt_bridge.ask,
                system_prompt=(
                    f"{build_system_prompt(self.config, self.core.registry)}"
                    f"\n\n{GUI_AGENT_SUFFIX}"
                ),
                barge_in=self.config.voice.barge_in,
                llm=self.core.llm,
                memory=self.core.memory,
                modules=self.core.modules,
                ack=ack,
                # диалог после пробуждения всегда возвращается к слову
                # активации по паузе, даже если companionship выключен
                idle_timeout=self.config.voice.companion.follow_up_seconds,
            )
            self.window.set_realtime(True)
            self.window.chat.add_system(i18n.tr("app.local_mode"))
            started = self.realtime.start()
        except Exception as exc:  # noqa: BLE001
            logger.exception("Не удалось запустить локальный режим диалога")
            self.realtime = None
            self.window.set_realtime(False)
            self.window.set_state(AssistState.IDLE)
            self.window.chat.add_error(
                i18n.tr("app.realtime_start_failed", msg=str(exc))
            )
            self._maybe_rearm_after_fail()
            return
        if not started:
            self.realtime = None
            self._release_mic()
            self.window.set_realtime(False)
            self.window.set_state(AssistState.IDLE)
            self.window.chat.add_error(i18n.tr("app.local_failed"))
            self._maybe_rearm_after_fail()

    def _maybe_rearm_after_fail(self) -> None:
        """Если переключение по слову активации сорвалось — вернуть прослушивание."""
        if self._session_from_wake:
            self._session_from_wake = False
            self._rearm_voice()

    def _stop_realtime(self, rearm: bool = True) -> None:
        from_wake = self._session_from_wake
        self._session_from_wake = False  # событие CLOSED не должно rearm-ить повторно
        if self.realtime is not None:
            self.realtime.stop()
            self.realtime = None
        self._release_mic()
        self._companion_timer.stop()
        self.window.set_realtime(False)
        self.window.set_state(AssistState.IDLE)
        if rearm and from_wake:
            self._rearm_voice()

    # ------------------------------------------------------------- wake word
    def _on_wake_detected(self) -> None:
        """Слово активации: облачный Realtime, иначе локальный аналог."""
        if self.realtime is not None:
            return
        pending_command = ""
        if self.voice is not None:
            take_command = getattr(self.voice, "take_wake_command", None)
            if callable(take_command):
                try:
                    pending_command = str(take_command() or "")
                except Exception:  # noqa: BLE001
                    pending_command = ""
        wake_only = self.voice is not None and self.voice.wake_only
        if self.voice is not None and not wake_only:
            # Уже идёт обычное прослушивание команд — не переключаем режим.
            return
        rc = self.config.voice.realtime
        if not rc.wake_activates:
            # wake word не запускает диалог — просто переходим в обычное
            # прослушивание команд (кнопка «Слушать»)
            self._stop_wake_only()
            if self._start_voice():
                self.window.listen_btn.setChecked(True)
                self.window.listen_btn.setText(i18n.tr("btn.listen_stop"))
            return
        logger.info("Слово активации: запускаю режим диалога.")
        self._stop_wake_only()
        self._session_from_wake = True
        # если вместе с именем уже сказана команда, сразу выполняем её;
        # на само имя отвечаем случайным коротким «Слушаю»
        ack = ""
        if not pending_command:
            from nemus.voice.ack import pick_wake_ack

            ack = pick_wake_ack()
        if rc.provider == "local":
            self._start_local_live(ack=ack)
            self._send_wake_command(pending_command)
            self._start_companion_watch()
            return
        if self._realtime_available():
            self._start_realtime()
            self._start_companion_watch()
        elif rc.offline_fallback:
            self.window.chat.add_system(i18n.tr("app.local_no_net"))
            self._start_local_live(ack=ack)
            self._send_wake_command(pending_command)
            self._start_companion_watch()
        else:
            self.window.chat.add_error(i18n.tr("app.realtime_off_local"))
            self._session_from_wake = False
            self._rearm_voice()

    def _send_wake_command(self, command: str) -> None:
        """Отдаёт в только что запущенный диалог команду из фразы с именем."""
        command = (command or "").strip()
        if not command or self.realtime is None:
            return
        send = getattr(self.realtime, "send_text", None)
        if not callable(send):
            return
        try:
            send(command)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Не удалось отдать команду после пробуждения: {exc}")

    def _realtime_available(self) -> bool:
        rc = self.config.voice.realtime
        if not rc.enabled:
            return False
        if not self._provider_key(rc.provider):
            logger.info("Realtime: нет API-ключа — локальный режим.")
            return False
        if not self._has_internet():
            logger.info("Realtime: нет интернета — локальный режим.")
            return False
        return True

    def _provider_key(self, provider: str) -> str:
        from nemus.core.providers.registry import PROVIDER_SPECS

        pc = self.config.llm.providers.get(provider)
        if pc and pc.api_key:
            return pc.api_key
        spec = PROVIDER_SPECS.get(provider)
        if spec and spec.env_key:
            from os import environ

            return environ.get(spec.env_key, "")
        return ""

    @staticmethod
    def _has_internet(timeout: float = 1.5) -> bool:
        import socket

        result = {"ok": False}

        def probe() -> None:
            for host, port in (
                ("generativelanguage.googleapis.com", 443),
                ("api.openai.com", 443),
                ("8.8.8.8", 53),
            ):
                try:
                    socket.create_connection((host, port), timeout=timeout).close()
                    result["ok"] = True
                    return
                except Exception:  # noqa: BLE001
                    continue

        worker = threading.Thread(target=probe, daemon=True, name="net-probe")
        worker.start()
        worker.join(timeout=timeout + 0.5)
        return result["ok"]

    def _rearm_voice(self) -> None:
        """Возвращает микрофон к фоновому прослушиванию слова активации."""
        if self.realtime is not None:
            return
        self._start_wake_only()


    def _on_realtime_state(self, state: Any) -> None:
        if state == RealtimeState.CLOSED:
            from_wake = self._session_from_wake
            self.realtime = None
            self._session_from_wake = False
            self._companion_timer.stop()
            self.window.set_realtime(False)
            self.window.set_state(AssistState.IDLE)
            if from_wake:
                self._rearm_voice()
            else:
                self._start_wake_only()
            return
        mapped = _STATE_MAP.get(state)
        if mapped is not None:
            self.window.set_state(mapped)

    def _on_realtime_error(self, message: str) -> None:
        self.window.chat.add_error(i18n.tr("app.realtime_state", msg=message))

    def _on_settings_saved(self) -> None:
        """Перезагружает конфиг и ядро после сохранения настроек."""
        try:
            self._apply_settings()
        except Exception as exc:  # noqa: BLE001
            # Слот Qt: необработанный exception здесь убивал бы приложение.
            logger.exception("Не удалось применить настройки")
            self.window.chat.add_error(
                i18n.tr("app.settings_failed", msg=str(exc))
            )

    def _apply_settings(self) -> None:
        self._stop_emotions()
        self.config = get_config(reload=True)
        self.core.reload(self.config)
        self._stop_autopilot()
        self._start_autopilot()
        self._start_emotions()
        self._wake_skills = build_skills(self.config.voice.wake_word)
        self.window.core = self.core
        self.window.model_label.setText(self.window._model_text())
        self._apply_window_flags()
        # в игровом режиме аватар не поднимаем: он стартует при выключении режима
        from nemus.core import game_mode

        if not game_mode.is_active():
            self.avatar.restart(self.config.avatar)
        self._restart_telegram()
        if self.realtime is not None:
            self._stop_realtime(rearm=False)
            self._start_realtime()
        elif self.voice is not None and self.voice.wake_only:
            # настройки wake word/навыков применяются сразу
            self._stop_voice()
            self._start_wake_only()
        new_language = i18n.normalize_language(self.config.gui.language)
        if new_language != self._ui_language:
            self._ui_language = new_language
            self.window.chat.add_system(i18n.tr("app.lang_restart"))
        logger.info("Настройки обновлены; ядро пересобрано.")

    # ------------------------------------------------------------ игровой режим
    def _check_game_mode(self) -> None:
        """Следит за файлом состояния игрового режима."""
        from nemus.core import game_mode

        active = game_mode.is_active()
        if active == self._game_applied:
            return
        first = self._game_applied is None
        self._game_applied = active
        self._apply_game_mode(active, notify=not first)

    def _apply_game_mode(self, enabled: bool, notify: bool = False) -> None:
        """Включает/выключает игровой режим в GUI-процессе."""
        from nemus.core import game_mode

        cfg = self.config.game_mode
        suspended = self._game_suspended
        if self.tray is not None:
            try:
                self.tray.set_game_mode(
                    enabled, notify=notify, hotkey=cfg.translate_hotkey
                )
            except Exception:  # noqa: BLE001
                logger.exception("Игровой режим: трей не обновлён")
        if enabled:
            from nemus.utils.avatar_state import lock_pid

            suspended["voice"] = self.voice is not None or self.realtime is not None
            suspended["avatar"] = bool(
                cfg.stop_avatar
                and (
                    self.avatar.active
                    or self.avatar.paused_by_game
                    or lock_pid() is not None
                )
            )
            suspended["services"] = (
                self.autopilot is not None or self.emotions is not None
                or self.telegram is not None
            )
            if self.realtime is not None:
                try:
                    self._stop_realtime(rearm=False)
                except Exception:  # noqa: BLE001
                    logger.exception("Игровой режим: realtime не остановлен")
            self._stop_voice()
            if suspended["avatar"]:
                try:
                    self.avatar.stop()
                except Exception:  # noqa: BLE001
                    logger.exception("Игровой режим: аватар не остановлен")
            self._stop_autopilot()
            self._stop_emotions()
            if self.telegram is not None:
                try:
                    self.telegram.stop()
                except Exception:  # noqa: BLE001
                    logger.exception("Игровой режим: Telegram не остановлен")
            logger.info("GUI: игровой режим включён.")
        else:
            if suspended["avatar"]:
                self.avatar.start(self.config.avatar)
            if suspended["voice"]:
                QTimer.singleShot(0, self._start_wake_only)
            if suspended["services"]:
                self._start_autopilot()
                self._start_emotions()
                self._start_telegram()
                self._start_scenarios()
            suspended.update(voice=False, avatar=False, services=False)
            logger.info("GUI: игровой режим выключен.")
        if cfg.boost:
            try:
                game_mode.apply_boost(enabled)
            except Exception:  # noqa: BLE001
                logger.exception("Игровой режим: буст не сработал")

    def _start_hotkeys(self) -> None:
        """Глобальные клавиши: игровой режим и переводчик."""
        from nemus.core import game_mode, hotkeys, translator

        cfg = self.config.game_mode
        tcfg = getattr(self.config, "translate", None)
        hotkey_translate = (
            getattr(tcfg, "hotkey", "") or cfg.translate_hotkey
            if tcfg is not None
            else cfg.translate_hotkey
        )
        target_lang = cfg.translate_to
        if target_lang == "auto" and tcfg is not None:
            target_lang = getattr(tcfg, "target_lang", "auto") or "auto"

        def _toggle() -> None:
            game_mode.toggle("hotkey")

        def _translate() -> None:
            if not translator.translate_selection_or_window(target_lang):
                translator.open_translator_popup("", target_lang)

        bindings: dict[str, str] = {
            "game_mode": cfg.toggle_hotkey,
            "translate": hotkey_translate,
        }
        handlers: dict[str, Any] = {"game_mode": _toggle, "translate": _translate}
        hcfg = getattr(self.config, "hotkeys", None)
        if hcfg is not None and getattr(hcfg, "enabled", True):
            from nemus.core.shortcut_actions import ShortcutActions

            bridge = HotkeyBridge()
            self._hotkey_bridge = bridge
            bridge.ask.connect(self.window.submit_text)
            bridge.speak.connect(self._handle_speak_request)
            bridge.notify.connect(self._hotkey_notify)
            bridge.ptt.connect(self._hotkey_ptt)
            bridge.palette.connect(self._hotkey_palette)
            bridge.stop_ui.connect(self._hotkey_stop_ui)
            actions = ShortcutActions(
                self.core,
                notify=lambda title, msg: bridge.notify.emit(title, msg),
                ask=lambda prompt: bridge.ask.emit(prompt),
                speak=lambda text: bridge.speak.emit(text),
                ptt=lambda: bridge.ptt.emit(),
                palette=lambda: bridge.palette.emit(),
                stop_agent=lambda: bridge.stop_ui.emit(),
            )
            self._shortcut_actions = actions
            shortcut_handlers = actions.handlers()
            for name, handler in shortcut_handlers.items():
                combo = str(getattr(hcfg, name, "") or "").strip()
                if combo:
                    bindings[name] = combo
                    handlers[name] = handler
            afk_cfg = getattr(self.config, "anti_afk", None)
            if afk_cfg is not None and getattr(afk_cfg, "enabled", True):
                combo = str(getattr(afk_cfg, "hotkey", "") or "").strip()
                if combo and "anti_afk" in shortcut_handlers:
                    bindings["anti_afk"] = combo
                    handlers["anti_afk"] = shortcut_handlers["anti_afk"]
        hotkeys.start_hotkeys(bindings, handlers)

        if getattr(cfg, "live_translate", True):
            try:
                from nemus.core import live_translate

                if getattr(self, "_live_stop", None) is None:
                    self._live_stop = threading.Event()
                live_translate.run_watcher(self._live_stop, target_lang)
            except Exception:  # noqa: BLE001
                logger.exception("Живой перевод не запущен")

        if self._game_boost_stop is None:
            self._game_boost_stop = threading.Event()
            game_mode.run_boost_keeper(self._game_boost_stop)

    # ------------------------------------------------------------------ run
    def run(self) -> int:
        if not self.config.gui.start_minimized:
            self.window.show()
        # LiteLLM (~10 с на Windows) греем после первого показа окна, а не
        # до его создания: иначе импорт задерживает весь интерфейс.
        from nemus.core.llm import warm_up

        threading.Thread(target=warm_up, name="llm-warmup", daemon=True).start()
        # запускаем wake-слушателя уже в event loop, чтобы не блокировать старт
        QTimer.singleShot(0, self._start_wake_only)
        QTimer.singleShot(0, lambda: self.avatar.start(self.config.avatar))
        QTimer.singleShot(100, self._start_autopilot)
        QTimer.singleShot(150, self._start_scenarios)
        QTimer.singleShot(200, self._start_emotions)
        # Telegram-бот стартует после окна: сеть не должна задерживать запуск
        QTimer.singleShot(300, self._start_telegram)
        self._tg_watchdog.start()
        self._guard_watchdog.start()
        QTimer.singleShot(0, self._watchdog_nemoguard)
        self._game_timer.start()
        self._start_hotkeys()
        logger.info(f"Немуся v{__version__} запущена.")
        return self.qapp.exec()


def main() -> int:
    # Собранный exe: достраиваем папки и пример конфига, не трогая данные.
    from nemus.core.bootstrap import ensure_layout

    ensure_layout()
    config = get_config()
    setup_logging(config.logging.level, config.logging.file)
    from nemus.core.diagnostics import log_startup_warnings

    log_startup_warnings(config)
    _install_excepthook()
    gc.disable()

    # Один GUI на данные. Второе окно подняло бы второе ядро и второй
    # экземпляр игрового модуля.
    if not acquire_gui_lock():
        print(
            "Немуся уже открыта в другом окне. Закройте его и запустите снова.",
            file=sys.stderr,
        )
        return 1
    try:
        try:
            app = NemusApp()
        except Exception as exc:  # pragma: no cover
            logger.exception("Не удалось запустить приложение")
            print(f"Ошибка запуска: {exc}", file=sys.stderr)
            return 1
        return app.run()
    finally:
        release_gui_lock()


if __name__ == "__main__":
    raise SystemExit(main())
