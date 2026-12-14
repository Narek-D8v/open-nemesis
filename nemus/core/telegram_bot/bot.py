"""Сборка TelegramBot из миксинов."""

from __future__ import annotations

import asyncio
import threading
from typing import TYPE_CHECKING, Any

from nemus.config import Config
from nemus.core.agent import Agent
from nemus.core.emotions import EmotionManager
from nemus.core.process_jobs import ProcessJobs
from nemus.core.telegram_api import TelegramAdvancedAPI
from nemus.core.telegram_users import TelegramUserData
from nemus.utils.logger import logger

from .admin import AdminMixin
from .automation import AutomationMixin
from .commands import CommandsMixin
from .dialogs import DialogsMixin
from .downloads import DownloadsMixin
from .jobs import JobsMixin
from .media import MediaMixin
from .messaging import MessagingMixin
from .runtime import RuntimeMixin
from .sessions import SessionsMixin
from .settings import SettingsMixin
from .skills_cmds import SkillsMixin
from .state import MAX_DOWNLOAD_MB
from .ui import UIMixin
from .voice import VoiceMixin

if TYPE_CHECKING:
    from .sessions import ChatSession


class TelegramBot(
    SessionsMixin,
    UIMixin,
    RuntimeMixin,
    DownloadsMixin,
    AdminMixin,
    CommandsMixin,
    JobsMixin,
    SkillsMixin,
    AutomationMixin,
    MessagingMixin,
    VoiceMixin,
    MediaMixin,
    SettingsMixin,
    DialogsMixin,
):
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

