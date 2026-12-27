"""Основное окно Немуси: сайдбар с волновым индикатором, чат, пилюля ввода."""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from nemus import __version__
from nemus.config import PROJECT_ROOT, save_config
from nemus.core import security, telemetry
from nemus.core.agent import AgentEvent
from nemus.core.download_events import (
    DownloadEvent,
    subscribe_download,
    unsubscribe_download,
)
from nemus.core.providers.hf_download import (
    ModelDownloadEvent,
    format_bytes,
    unsubscribe_model_download,
)
from nemus.core.skill_commands import parse_skill_commands
from nemus.core.skills import load_skills, skill_highlights
from nemus.core.state import AssistState
from nemus.gui import acrylic, i18n, theme
from nemus.gui.dialogs import SettingsDialog
from nemus.gui.palette import CommandPalette, PaletteAction
from nemus.gui.theme import (
    ACCENT_PRIMARY,
    ACCENT_SECONDARY,
    BG,
    STATE_COLORS,
    TEXT_DIM,
    TEXT_DIMMER,
    qss,
)
from nemus.gui.widgets.chat import ChatView
from nemus.gui.widgets.command_editor import CommandEditorDialog
from nemus.gui.widgets.elide import ElidedLabel
from nemus.gui.widgets.mentions import MentionSuggester
from nemus.gui.widgets.pill_input import PillInput
from nemus.gui.widgets.skill_suggest import SkillSuggester
from nemus.gui.widgets.theme_picker import ThemePicker
from nemus.gui.widgets.waveform import WaveformWidget
from nemus.gui.worker import AgentWorker


class _SessionList(QListWidget):
    """Список диалогов в сайдбаре: клик переключает, ПКМ — действия."""

    context_requested = Signal(int, object)  # id диалога + глобальная позиция

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        item = self.itemAt(event.pos())
        session_id = item.data(Qt.ItemDataRole.UserRole) if item else None
        if not isinstance(session_id, int):
            return super().contextMenuEvent(event)
        self.context_requested.emit(session_id, event.globalPos())


def _elide_text(text: str, limit: int = 60) -> str:
    one_line = " ".join(str(text).split())
    return one_line if len(one_line) <= limit else one_line[: limit - 1] + "…"


def _session_context_menu(
    window: MainWindow, parent: QWidget, session_id: int
) -> QMenu:
    """Общее контекстное меню диалога: переименовать/удалить (для списка и для шапки)."""
    menu = QMenu(parent)
    menu.addAction(
        i18n.tr("sessions.rename_one"), lambda: window._rename_session(session_id)
    )
    menu.addAction(
        i18n.tr("sessions.delete_one"), lambda: window._delete_session(session_id)
    )
    return menu


class SessionsDialog(QDialog):
    """Отдельное окно со списком диалогов — открывается кнопкой в шапке чата.

    Клик по строке переключает диалог и закрывает окно; ПКМ по строке —
    переименовать/удалить именно её; кнопки под списком — создание нового
    диалога и работа с выделенной строкой.
    """

    def __init__(self, window: MainWindow) -> None:
        super().__init__(window)
        self._window = window
        self.setObjectName("SessionsDialog")
        self.setWindowTitle(i18n.tr("sessions.window"))
        self.setStyleSheet(qss())
        self.setMinimumSize(380, 420)

        self.session_list = _SessionList()
        self.session_list.setObjectName("SessionList")
        self.session_list.itemClicked.connect(self._on_item_clicked)
        self.session_list.context_requested.connect(self._on_context)

        # список — в карточке, кнопки — в отдельной панели: разные зоны
        card = QFrame()
        card.setObjectName("SessionCard")
        card_box = QVBoxLayout(card)
        card_box.setContentsMargins(4, 4, 4, 4)
        card_box.setSpacing(0)
        card_box.addWidget(self.session_list, 1)

        bar = QFrame()
        bar.setObjectName("SessionBar")
        bar_box = QHBoxLayout(bar)
        bar_box.setContentsMargins(6, 5, 6, 5)
        bar_box.setSpacing(6)
        for text, tip, slot in (
            (i18n.tr("sessions.new_short"), "sessions.new", self._new_session),
            ("✏", "sessions.rename", self._rename_selected),
            ("🗑", "sessions.delete", self._delete_selected),
        ):
            button = QPushButton(text)
            button.setProperty("variant", "ghost")
            button.setToolTip(i18n.tr(tip))
            button.clicked.connect(slot)
            bar_box.addWidget(button)
        bar_box.addStretch(1)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        layout.addWidget(card, 1)
        layout.addWidget(bar)
        self.refresh()

    # ------------------------------------------------------------- список
    def refresh(self) -> None:
        """Перечитывает диалоги из памяти (текущий — с маркером «●»)."""
        memory = self._window._memory
        selected = self._selected_session_id()
        self.session_list.blockSignals(True)
        self.session_list.clear()
        if memory is not None:
            current = memory.current_session_id
            for entry in memory.list_sessions():
                session_id = int(entry["id"])
                title = str(entry["title"])
                # маркер вместо жирного начертания: для шрифта-заглушки
                # DirectWrite не умеет рисовать Bold и сыплет warning в лог
                item = QListWidgetItem(
                    f"● {title}" if session_id == current else title
                )
                item.setData(Qt.ItemDataRole.UserRole, session_id)
                item.setToolTip(
                    i18n.tr(
                        "sessions.count",
                        n=int(entry["messages"]),
                        date=str(entry["updated_at"])[:10],
                    )
                )
                self.session_list.addItem(item)
                if session_id in (selected, current):
                    self.session_list.setCurrentItem(item)
        self.session_list.blockSignals(False)

    def _selected_session_id(self) -> int | None:
        """id выделенной строки (``None`` → кнопки работают с текущим)."""
        item = self.session_list.currentItem()
        session_id = item.data(Qt.ItemDataRole.UserRole) if item else None
        return int(session_id) if isinstance(session_id, int) else None

    # ----------------------------------------------------------- действия
    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        session_id = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(session_id, int):
            return
        self._window._switch_session(session_id)
        # окно — выборщик: выбранный диалог стал текущим → возвращаемся к чату
        memory = self._window._memory
        if memory is not None and memory.current_session_id == session_id:
            self.accept()

    def _on_context(self, session_id: int, pos: Any) -> None:
        _session_context_menu(self._window, self, session_id).exec(pos)

    def _new_session(self) -> None:
        self._window._new_session()

    def _rename_selected(self) -> None:
        self._window._rename_session(self._selected_session_id())

    def _delete_selected(self) -> None:
        self._window._delete_session(self._selected_session_id())


class TimelineDialog(QDialog):
    """Таймлайн диалога: реплики по порядку, двойной клик — откат к ней."""

    def __init__(self, window: MainWindow) -> None:
        super().__init__(window)
        self._window = window
        self.setObjectName("SessionsDialog")
        self.setWindowTitle(i18n.tr("timeline.window"))
        self.setStyleSheet(qss())
        self.setMinimumSize(520, 460)
        self._message_id: int | None = None

        memory = window._memory
        rows = memory.timeline() if memory is not None else []

        title = QLabel(i18n.tr("timeline.title"))
        title.setObjectName("HeaderLabel")
        hint = QLabel(i18n.tr("timeline.hint"))
        hint.setObjectName("SubLabel")
        hint.setWordWrap(True)

        self.list = QListWidget()
        self.list.setObjectName("SessionList")
        for row in rows:
            text = " ".join(str(row.get("content") or "").split())
            if len(text) > 110:
                text = text[:109] + "…"
            mark = "👤" if row.get("role") == "user" else "🤖"
            stamp = str(row.get("ts") or "")[11:16]
            item = QListWidgetItem(f"{mark}  {stamp}  {text or '…'}")
            item.setData(Qt.ItemDataRole.UserRole, int(row["id"]))
            self.list.addItem(item)
        self.list.itemDoubleClicked.connect(lambda _item: self._accept_current())

        empty = QLabel(i18n.tr("timeline.empty") if not rows else "")
        empty.setObjectName("SubLabel")

        rewind = QPushButton(i18n.tr("timeline.rewind"))
        rewind.setProperty("variant", "primary")
        rewind.clicked.connect(self._accept_current)
        close = QPushButton(i18n.tr("timeline.close"))
        close.setProperty("variant", "ghost")
        close.clicked.connect(self.reject)
        bar = QHBoxLayout()
        bar.addStretch(1)
        bar.addWidget(close)
        bar.addWidget(rewind)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        layout.addWidget(title)
        layout.addWidget(hint)
        layout.addWidget(empty)
        layout.addWidget(self.list, 1)
        layout.addLayout(bar)

    def _accept_current(self) -> None:
        item = self.list.currentItem()
        if item is None:
            return
        value = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(value, int):
            self._message_id = value
            self.accept()

    def selected_message_id(self) -> int | None:
        return self._message_id


class MainWindow(QMainWindow):
    """Основное окно (редизайн 2025): тёмная тема, сайдбар, пилюля ввода."""

    model_download_event = Signal(object)
    download_event = Signal(object)
    listen_toggled = Signal(bool)
    realtime_toggled = Signal(bool)
    settings_requested = Signal()
    settings_saved = Signal()
    #: перезапуск всего приложения (кнопка и запрос из Mini App)
    restart_requested = Signal()
    #: полное закрытие приложения (после установки обновления exe)
    quit_requested = Signal()
    speak_request = Signal(str)
    stop_speech = Signal()
    #: текст, введённый в поле ввода во время realtime-сессии
    text_entered = Signal(str)
    #: подсказки /скиллов готовы (номер запроса, команды)
    skill_commands_ready = Signal(int, object)
    #: сценарий-команда просит подтвердить инструмент (фон → главный поток)
    tool_confirm_requested = Signal(str, object)
    #: состояние ассистента изменилось (для окна персонажа)
    state_changed = Signal(object)

    def __init__(self, core: Any = None, app_name: str = "Немуся") -> None:
        super().__init__()
        self.core = core
        self._worker: AgentWorker | None = None
        self._skill_reload_seq = 0
        self._realtime_active = False
        self._sessions_dialog: SessionsDialog | None = None
        #: текст последнего отменённого хода — для повтора
        self._redo_text: str = ""
        #: файлы, изменённые инструментами за текущий ход
        self._changed_files: list[str] = []
        #: подтверждение, ожидающее ответа: (инструмент, аргументы)
        self._pending_confirm: tuple[Any, dict] | None = None
        #: ожидающий ответа запрос подтверждения от сценария
        self._scenario_confirm: dict[str, Any] | None = None
        self._scenario_shortcuts: list[QShortcut] = []
        self.tool_confirm_requested.connect(self._on_tool_confirm_requested)
        self.setWindowTitle(f"{app_name} — Немесис")
        self.resize(1180, 800)
        self.setStyleSheet(qss())
        self.setWindowIcon(self._make_app_icon())

        self._wallpaper: QPixmap | None = None
        self._wallpaper_scaled: QPixmap | None = None
        self._wallpaper_key = ""
        root = QWidget()
        root.setObjectName("RootHost")
        self.setCentralWidget(root)
        layout = QHBoxLayout(root)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(20)

        layout.addWidget(self._build_sidebar(app_name), 0)
        layout.addWidget(self._build_chat_area(), 1)
        self._init_sessions()

        # подписываемся после создания виджетов: прогресс может прийти сразу
        self._download_listener = self._emit_model_download
        self._download_rows: dict[str, str] = {}
        self._download_token = ""
        self.model_download_event.connect(self._on_model_download_event)
        self.download_event.connect(self._on_download_event)
        # hf_download публикует модели и в общую шину: legacy-подписка давала
        # бы по два обновления на каждое событие.
        self._download_token = subscribe_download(self._emit_download)
        self.destroyed.connect(self._unsubscribe_downloads)
        self._download_hide_timer = QTimer(self)
        self._download_hide_timer.setSingleShot(True)
        self._download_hide_timer.timeout.connect(self._hide_download_progress)

        # статус обновляется не только по событиям: телеметрия и план могут
        # измениться из фоновой задачи (планировщик, автопилот)
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(5000)
        self._status_timer.timeout.connect(self._refresh_status)
        self._status_timer.start()
        self._install_shortcuts()
        QTimer.singleShot(0, self._install_scenario_shortcuts)
        self._refresh_status()
        self._load_wallpaper()
        self._sync_acrylic()
        sheet = qss()
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(sheet)
        self.setStyleSheet(sheet)
        self._theme_picker.set_has_wallpaper(self._wallpaper is not None)

    # ---------------------------------------------------------------- brand
    @staticmethod
    def _make_brand_mark(size: int = 40) -> QPixmap:
        """Скруглённый монограммный знак приложения."""
        pm = QPixmap(size, size)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        grad = QLinearGradient(0, 0, size, size)
        grad.setColorAt(0, QColor(ACCENT_PRIMARY))
        grad.setColorAt(1, QColor(ACCENT_SECONDARY))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(grad)
        r = size * 0.28
        path = QPainterPath()
        path.addRoundedRect(0.0, 0.0, float(size), float(size), r, r)
        p.drawPath(path)
        p.setPen(QPen(QColor(BG)))
        font = QFont()
        font.setPointSizeF(size * 0.42)
        font.setBold(True)
        p.setFont(font)
        p.drawText(0, 0, size, size, Qt.AlignmentFlag.AlignCenter, "Н")
        p.end()
        return pm

    def _make_app_icon(self) -> QIcon:
        """Иконка окна — та же монограмма крупнее."""
        return QIcon(self._make_brand_mark(64))

    # -------------------------------------------------------------- sidebar
    def _build_sidebar(self, app_name: str) -> QWidget:
        panel = QWidget()
        panel.setObjectName("Sidebar")
        panel.setFixedWidth(320)
        box = QVBoxLayout(panel)
        box.setContentsMargins(22, 24, 22, 24)
        box.setSpacing(14)

        # Бренд
        brand = QWidget()
        brand_box = QHBoxLayout(brand)
        brand_box.setContentsMargins(0, 0, 0, 0)
        brand_box.setSpacing(12)
        mark = QLabel()
        mark.setPixmap(self._make_brand_mark(40))
        brand_box.addWidget(mark)
        brand_text = QVBoxLayout()
        brand_text.setSpacing(1)
        name = QLabel(app_name)
        name.setStyleSheet(
            f"font-size: 17px; font-weight: 700; color: {ACCENT_PRIMARY};"
        )
        sub = QLabel(i18n.tr("sidebar.sub"))
        sub.setObjectName("SubLabel")
        brand_text.addWidget(name)
        brand_text.addWidget(sub)
        brand_box.addLayout(brand_text)
        brand_box.addStretch(1)
        box.addWidget(brand)

        divider = QFrame()
        divider.setObjectName("Divider")
        divider.setFixedHeight(1)
        box.addWidget(divider)

        # Статус-панель: телеметрия, план, изменённые файлы, MCP. Здесь
        # ровно то, что opencode держит в сайдбаре, а не только в логах.
        status_card = QFrame()
        status_card.setObjectName("Card")
        status_box = QVBoxLayout(status_card)
        status_box.setContentsMargins(14, 12, 14, 12)
        status_box.setSpacing(3)
        status_title = QLabel(i18n.tr("status.title"))
        status_title.setObjectName("SectionLabel")
        self.status_context = QLabel("—")
        self.status_context.setObjectName("StatusLine")
        self.status_context.setWordWrap(True)
        self.status_plan = QLabel("—")
        self.status_plan.setObjectName("StatusLine")
        self.status_plan.setWordWrap(True)
        self.status_files = QLabel("—")
        self.status_files.setObjectName("StatusLine")
        self.status_files.setWordWrap(True)
        self.status_meta = QLabel("")
        self.status_meta.setObjectName("SubLabel")
        self.status_meta.setWordWrap(True)
        for widget in (
            status_title,
            self.status_context,
            self.status_plan,
            self.status_files,
            self.status_meta,
        ):
            status_box.addWidget(widget)
        box.addWidget(status_card)

        # Диалоги живут в отдельном окне (кнопка в шапке чата) —
        # здесь место отдано только индикатору
        box.addStretch(1)

        self.orb = WaveformWidget()
        self.orb.set_state(AssistState.IDLE)
        # realtime-инструменты временно ставят THINKING; предыдущий статус
        # запоминается стеком, чтобы «Думаю…» не осталось после их завершения
        self._realtime_states: list[AssistState] = []
        orb_container = QWidget()
        orb_layout = QHBoxLayout(orb_container)
        orb_layout.setContentsMargins(0, 0, 0, 0)
        orb_layout.addWidget(self.orb)
        box.addWidget(orb_container)

        self.state_label = QLabel(i18n.tr(f"state.{AssistState.IDLE.value}"))
        self.state_label.setObjectName("StateLabel")
        self.state_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._apply_state_label(AssistState.IDLE)

        # длинное имя модели сокращается, а не обрезается посреди слова
        self.model_label = ElidedLabel(self._model_text())
        self.model_label.setObjectName("ModelLabel")
        self.model_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        box.addWidget(self.state_label)
        box.addWidget(self.model_label)
        self.download_bar = QProgressBar()
        self.download_bar.setRange(0, 1000)
        self.download_bar.setTextVisible(False)
        self.download_bar.setFixedHeight(7)
        self.download_bar.setVisible(False)
        self.download_label = QLabel("")
        self.download_label.setObjectName("SubLabel")
        self.download_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.download_label.setWordWrap(True)
        self.download_label.setStyleSheet(f"color: {TEXT_DIMMER};")
        self.download_label.setVisible(False)
        box.addWidget(self.download_bar)
        box.addWidget(self.download_label)
        box.addStretch(2)

        self.listen_btn = QPushButton(i18n.tr("btn.listen"))
        self.listen_btn.setProperty("variant", "primary")
        self.listen_btn.setCheckable(True)
        self.listen_btn.clicked.connect(self._on_listen_clicked)

        self.realtime_btn = QPushButton(i18n.tr("btn.realtime"))
        self.realtime_btn.setProperty("variant", "ghost")
        self.realtime_btn.setCheckable(True)
        self.realtime_btn.clicked.connect(self._on_realtime_clicked)

        clear_btn = QPushButton(i18n.tr("btn.clear"))
        clear_btn.setProperty("variant", "ghost")
        clear_btn.clicked.connect(self._on_clear)

        commands_btn = QPushButton(i18n.tr("btn.commands"))
        commands_btn.setProperty("variant", "ghost")
        commands_btn.setToolTip(i18n.tr("btn.commands_tip"))
        commands_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        commands_btn.clicked.connect(self._open_commands)

        store_btn = QPushButton(i18n.tr("btn.store"))
        store_btn.setProperty("variant", "ghost")
        store_btn.setToolTip(i18n.tr("store.button_tip"))
        store_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        store_btn.clicked.connect(self._open_skill_store)

        restart_btn = QPushButton(i18n.tr("btn.restart"))
        restart_btn.setProperty("variant", "ghost")
        restart_btn.setToolTip(i18n.tr("restart.confirm"))
        restart_btn.clicked.connect(self._on_restart)

        theme_btn = QPushButton(i18n.tr("btn.theme"))
        theme_btn.setProperty("variant", "ghost")
        theme_btn.setToolTip(i18n.tr("btn.theme_tip"))
        theme_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        theme_btn.clicked.connect(self._open_theme_picker)
        self._theme_btn = theme_btn
        self._theme_picker = ThemePicker(self)
        self._theme_picker.chosen.connect(self._apply_theme)
        self._theme_picker.opacity_changed.connect(self._on_acrylic_transparency)
        self._theme_picker.wallpaper_requested.connect(self._choose_wallpaper)
        self._theme_picker.wallpaper_removed.connect(self._clear_wallpaper)
        # при перетаскивании ползунка не перестраиваем QSS на каждый пиксель
        self._acrylic_timer = QTimer(self)
        self._acrylic_timer.setSingleShot(True)
        self._acrylic_timer.setInterval(140)
        self._acrylic_timer.timeout.connect(self._apply_acrylic_transparency)

        settings_btn = QPushButton(i18n.tr("btn.settings"))
        settings_btn.setProperty("variant", "ghost")
        settings_btn.clicked.connect(self._on_settings)

        box.addWidget(self.listen_btn)
        box.addWidget(self.realtime_btn)
        box.addWidget(clear_btn)
        box.addWidget(commands_btn)
        box.addWidget(store_btn)
        box.addWidget(theme_btn)
        box.addWidget(restart_btn)
        box.addWidget(settings_btn)

        return panel

    # ------------------------------------------------------------- chat area
    def _build_chat_area(self) -> QWidget:
        panel = QWidget()
        box = QVBoxLayout(panel)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(14)

        header = QWidget()
        header_box = QHBoxLayout(header)
        header_box.setContentsMargins(4, 0, 4, 0)
        header_box.setSpacing(10)
        title = QLabel(i18n.tr("chat.header"))
        title.setObjectName("HeaderLabel")
        header_box.addWidget(title)
        header_box.addStretch(1)

        # переключатель диалогов: кнопка с выпадающим меню сессий
        self.session_btn = QPushButton(i18n.tr("sessions.button", title="…"))
        self.session_btn.setProperty("variant", "ghost")
        self.session_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        # одна плашка в шапке — она и открывает окно со списком диалогов
        self.session_btn.clicked.connect(self._open_sessions)
        header_box.addWidget(self.session_btn)
        box.addWidget(header)

        self.chat = ChatView()
        # клик по вариантам брейншторма — это ответ пользователя
        self.chat.choice_submitted.connect(self._on_choice_submitted)
        # инлайн-ответ на подтверждение инструмента (вместо модального окна)
        self.chat.confirm_answered.connect(self._on_confirm_answered)
        self.chat.add_system(i18n.tr("chat.welcome"))

        # Пилюля ввода + круглая кнопка отправки
        self.input_pill = QWidget()
        self.input_pill.setObjectName("InputPill")
        pill_layout = QHBoxLayout(self.input_pill)
        pill_layout.setContentsMargins(4, 4, 4, 4)
        pill_layout.setSpacing(8)

        self.input = PillInput()
        self.input.setObjectName("PillInput")
        self.input.setPlaceholderText(i18n.tr("chat.placeholder"))
        self.input.returnPressed.connect(self._on_submit)
        self.input.installEventFilter(self)
        self.input.images_changed.connect(self._update_attachments)

        # подсказки команд из скиллов прямо в поле ввода (без лишних кликов)
        self.suggest = SkillSuggester(self.input, self)
        self.skill_commands_ready.connect(self._on_skill_commands_ready)
        QTimer.singleShot(0, self._reload_skill_commands)
        # «@» — файлы рабочей папки, как в opencode
        self.mentions = MentionSuggester(self.input, self)
        self.mentions.set_root(self._workspace_root())

        self.send_btn = QPushButton("↑")
        self.send_btn.setProperty("variant", "send")
        self.send_btn.setToolTip(i18n.tr("btn.send_tip"))
        self.send_btn.setAccessibleName(i18n.tr("btn.send_tip"))
        self.send_btn.setFixedSize(38, 38)
        self.send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_btn.clicked.connect(self._on_submit)

        pill_layout.addWidget(self.input, 1)
        pill_layout.addWidget(self.send_btn)

        # приложенные изображения: подпись над пилюлей, клик — очистить
        self.attach_label = QLabel("")
        self.attach_label.setObjectName("AttachLabel")
        self.attach_label.setVisible(False)
        self.attach_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.attach_label.mousePressEvent = self._clear_attachments  # type: ignore[method-assign]

        box.addWidget(self.chat, 1)
        box.addWidget(self.attach_label, 0)
        box.addWidget(self.input_pill, 0)

        return panel

    def eventFilter(self, obj: Any, event: QEvent) -> bool:  # noqa: N802
        if obj is self.input:
            if event.type() in (
                QEvent.Type.FocusIn,
                QEvent.Type.FocusOut,
            ):
                active = event.type() == QEvent.Type.FocusIn
                self.input_pill.setProperty("active", active)
                self.input_pill.style().unpolish(self.input_pill)
                self.input_pill.style().polish(self.input_pill)
                return False
        return super().eventFilter(obj, event)

    # -------------------------------------------------------------- sessions
    @property
    def _memory(self) -> Any:
        """Хранилище сессий (``None``, если память отключена)."""
        return getattr(self.core, "memory", None) if self.core is not None else None

    @property
    def _agent(self) -> Any:
        return getattr(self.core, "agent", None) if self.core is not None else None

    def _init_sessions(self) -> None:
        self._refresh_session_button()
        self._restore_session_view()

    def _refresh_session_button(self) -> None:
        memory = self._memory
        if memory is None:
            self.session_btn.setText(i18n.tr("sessions.disabled"))
            self.session_btn.setEnabled(False)
            self._refresh_session_list()
            return
        title = memory.current_session_title()
        if len(title) > 26:
            title = title[:25] + "…"
        self.session_btn.setText(i18n.tr("sessions.button", title=title))
        self.session_btn.setToolTip(i18n.tr("sessions.hint"))
        self._refresh_session_list()

    def _refresh_session_list(self) -> None:
        """Обновляет список в окне диалогов (если оно открыто)."""
        dialog = self._sessions_dialog
        if dialog is not None and dialog.isVisible():
            dialog.refresh()

    def _open_sessions(self) -> None:
        """Открывает (или поднимает) окно со списком диалогов."""
        if self._memory is None:
            return
        if self._sessions_dialog is None:
            self._sessions_dialog = SessionsDialog(self)
        self._sessions_dialog.refresh()
        self._sessions_dialog.show()
        self._sessions_dialog.raise_()
        self._sessions_dialog.activateWindow()

    def _session_action_allowed(self) -> bool:
        """Диалоги не переключаются, пока агент занят, и без памяти."""
        if self._worker is not None:
            self.chat.add_system(i18n.tr("sessions.busy"))
            return False
        return self._memory is not None

    def _switch_session(self, session_id: int) -> None:
        if not self._session_action_allowed():
            # список мог уже выделить чужой диалог — возвращаем выделение
            self._refresh_session_list()
            return
        agent, memory = self._agent, self._memory
        if agent is None:
            return
        try:
            agent.switch_session(session_id)
        except ValueError:
            self._refresh_session_list()
            return
        self._render_session(memory.current_session_title())

    def _new_session(self) -> None:
        if not self._session_action_allowed():
            return
        agent, memory = self._agent, self._memory
        if agent is None:
            return
        agent.new_session()
        self._render_session(memory.current_session_title())

    def _rename_session(self, session_id: int | None = None) -> None:
        """Переименовывает диалог (без аргумента — текущий)."""
        if not self._session_action_allowed():
            return
        memory = self._memory
        session_id = (
            memory.current_session_id if session_id is None else int(session_id)
        )
        title, ok = QInputDialog.getText(
            self,
            i18n.tr("sessions.rename"),
            i18n.tr("sessions.rename_prompt"),
            text=memory.session_title(session_id),
        )
        if not ok or not title.strip():
            return
        memory.rename_session(session_id, title)
        self._refresh_session_button()
        self.chat.add_system(
            i18n.tr("sessions.renamed", title=title.strip()),
        )

    def _delete_session(self, session_id: int | None = None) -> None:
        """Удаляет диалог (без аргумента — текущий) с подтверждением."""
        if not self._session_action_allowed():
            return
        agent, memory = self._agent, self._memory
        if agent is None:
            return
        session_id = (
            memory.current_session_id if session_id is None else int(session_id)
        )
        title = memory.session_title(session_id)
        answer = QMessageBox.question(
            self,
            i18n.tr("sessions.delete"),
            i18n.tr("sessions.confirm_delete", title=title),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        was_current = session_id == memory.current_session_id
        memory.delete_session(session_id)
        self.chat.add_system(i18n.tr("sessions.deleted"))
        if was_current:
            # активный диалог удалён — агент и чат переходят на следующий
            agent.switch_session(memory.current_session_id)
            self._render_session(memory.current_session_title())
        else:
            # текущий диалог не тронут — меню перестроится при следующем открытии
            self._refresh_session_button()

    # ------------------------------------------------ история и ветвление
    def _undo_last_turn(self) -> None:
        """Откатывает последний ход: удаляет реплику пользователя и ответ."""
        if not self._session_action_allowed():
            return
        memory, agent = self._memory, self._agent
        if memory is None or agent is None:
            return
        last = memory.last_user_message()
        if last is None:
            self.chat.add_system(i18n.tr("undo.empty"))
            return
        self._redo_text = str(last.get("content") or "")
        removed = memory.truncate_from(int(last["id"]))
        agent.switch_session(memory.current_session_id)
        self._render_session(memory.current_session_title())
        self.chat.add_system(i18n.tr("undo.done", n=removed))
        self._refresh_status()

    def _redo_last_turn(self) -> None:
        """Повторяет отменённый ход (запускает его заново)."""
        if self._worker is not None:
            self.chat.add_system(i18n.tr("sessions.busy"))
            return
        if not self._redo_text.strip():
            self.chat.add_system(i18n.tr("redo.empty"))
            return
        text = self._redo_text
        self._redo_text = ""
        self.chat.add_system(i18n.tr("redo.running"))
        self._start_agent(text)

    def _fork_session(self) -> None:
        """Создаёт копию текущего диалога и переключается на неё."""
        if not self._session_action_allowed():
            return
        memory, agent = self._memory, self._agent
        if memory is None or agent is None:
            return
        source = memory.current_session_id
        title = memory.current_session_title()
        fork = memory.create_session(f"{title} · {i18n.tr('fork.suffix')}")
        copied = memory.copy_session(source, fork)
        agent.switch_session(fork)
        self._render_session(memory.current_session_title())
        self.chat.add_system(i18n.tr("fork.done", n=copied))

    def _open_timeline(self) -> None:
        """Окно таймлайна: откат к выбранной реплике."""
        if not self._session_action_allowed():
            return
        dialog = TimelineDialog(self)
        if dialog.exec() != TimelineDialog.DialogCode.Accepted:
            return
        message_id = dialog.selected_message_id()
        if message_id is None:
            return
        answer = QMessageBox.question(
            self,
            i18n.tr("timeline.rewind"),
            i18n.tr("timeline.confirm"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        memory, agent = self._memory, self._agent
        if memory is None or agent is None:
            return
        removed = memory.truncate_from(message_id)
        agent.switch_session(memory.current_session_id)
        self._render_session(memory.current_session_title())
        self.chat.add_system(i18n.tr("timeline.done", n=removed))

    def _restore_session_view(self) -> None:
        """Показывает сохранённые реплики активного диалога после запуска."""
        memory = self._memory
        if memory is None or not memory.recent_messages(limit=200):
            return
        self._render_session(memory.current_session_title())

    def _render_session(self, title: str) -> None:
        """Перерисовывает чат содержимым активного диалога."""
        from nemus.core.memory import load_messages_into

        # кнопка в шапке всегда показывает текущий диалог
        self._refresh_session_button()
        memory = self._memory
        rows = memory.recent_messages(limit=200) if memory is not None else []
        self.chat.clear_chat()
        self.chat.add_system(i18n.tr("sessions.showing", title=title))

        messages: list[Any] = []
        load_messages_into(messages, rows)
        name = self.core.config.assistant.name if self.core is not None else "Немуся"
        for message in messages:
            if message.role == "user":
                if isinstance(message.content, str) and message.content:
                    self.chat.add_user(message.content)
            elif message.role == "assistant":
                for call in message.tool_calls or []:
                    self.chat.add_tool_card(call.name, call.arguments)
                if isinstance(message.content, str) and message.content:
                    self.chat.add_assistant(message.content, name)

    # -------------------------------------------------------------- behaviour
    # ---------------------------------------------------- прогресс загрузок
    @staticmethod
    def _model_to_download(event: ModelDownloadEvent) -> DownloadEvent:
        """Приводит legacy-событие GGUF к общей шине прогресса."""
        return DownloadEvent(
            kind="model",
            phase=event.phase,
            name=event.name,
            done=event.done,
            total=event.total,
            path=event.path,
            message=event.message,
        )

    def _emit_model_download(self, event: ModelDownloadEvent) -> None:
        """Вызывается из потока загрузчика — сигнал переводит в GUI-поток."""
        self.model_download_event.emit(event)

    def _emit_download(self, event: DownloadEvent) -> None:
        """Вызывается из потока загрузчика — сигнал переводит в GUI-поток."""
        self.download_event.emit(event)

    def _unsubscribe_downloads(self, *_: Any) -> None:
        unsubscribe_model_download(self._download_listener)
        if self._download_token:
            unsubscribe_download(self._download_token)
            self._download_token = ""

    def _on_model_download_event(self, event: ModelDownloadEvent) -> None:
        """Обратная совместимость: legacy-прогресс модели идёт в общую панель."""
        self._on_download_event(self._model_to_download(event))

    def _render_download_rows(self, final: str = "") -> None:
        lines = list(self._download_rows.values())
        if final:
            lines.append(final)
        self.download_label.setText("\n".join(lines))
        self.download_label.setVisible(True)

    def _on_download_event(self, event: DownloadEvent) -> None:
        """Показывает прогресс файлов, браузера, торрента и моделей."""
        key = event.task_id or "model"
        name = event.name or "файл"
        self._download_hide_timer.stop()
        if event.phase == "start":
            self._download_rows[key] = i18n.tr(
                "download.starting", name=name
            )
            self.download_bar.setRange(0, 0)
            self.download_bar.setVisible(True)
            self._render_download_rows()
            return
        if event.phase == "progress":
            if event.total > 0:
                percent = event.percent or 0
                self._download_rows[key] = i18n.tr(
                    "download.file_progress",
                    name=name,
                    percent=percent,
                    done=format_bytes(event.done),
                    total=format_bytes(event.total),
                )
                self.download_bar.setRange(0, 1000)
                self.download_bar.setValue(percent * 10)
            else:
                self._download_rows[key] = i18n.tr(
                    "download.progress_unknown",
                    name=name,
                    done=format_bytes(event.done),
                )
                self.download_bar.setRange(0, 0)
            self.download_bar.setVisible(True)
            self._render_download_rows()
            return
        if event.phase == "done":
            if event.kind == "model":
                final = i18n.tr("download.done", name=name)
            else:
                final = i18n.tr(
                    "download.file_progress",
                    name=name,
                    percent=100,
                    done=format_bytes(event.done or event.total),
                    total=format_bytes(event.total),
                )
            self.download_bar.setRange(0, 1000)
            self.download_bar.setValue(1000)
            self.download_bar.setVisible(True)
            self._render_download_rows(final)
            self._download_rows.pop(key, None)
            if not self._download_rows:
                self._download_hide_timer.start(8000)
            return
        if event.phase == "cancelled":
            if event.kind == "model":
                final = i18n.tr("download.cancelled")
            else:
                final = i18n.tr("download.file_cancelled", name=name)
            self._render_download_rows(final)
            self.download_bar.setVisible(False)
            self._download_rows.pop(key, None)
            if not self._download_rows:
                self._download_hide_timer.start(5000)
            return
        if event.phase == "error":
            if event.kind == "model":
                final = i18n.tr(
                    "download.failed", msg=(event.message or "")[:180]
                )
            else:
                final = i18n.tr(
                    "download.file_failed",
                    name=name,
                    msg=(event.message or "")[:180],
                )
            self._render_download_rows(final)
            self.download_bar.setVisible(False)
            self._download_rows.pop(key, None)
            if not self._download_rows:
                self._download_hide_timer.start(12000)

    def _hide_download_progress(self) -> None:
        self.download_bar.setVisible(False)
        self.download_label.setVisible(False)

    def _model_text(self) -> str:
        if self.core is not None:
            return i18n.tr("model.prefix", model=self.core.llm.model)
        return i18n.tr("model.demo")

    def _on_submit(self) -> None:
        text = self.input.text().strip()
        if not text or self._worker is not None:
            return
        # открыт список подсказок: Enter выбирает команду, а не отправляет
        if self.suggest.popup_visible() or self.mentions.popup_visible():
            return
        if self._show_skill_help(text):
            return
        if self._try_fast_command(text):
            return
        if self.run_scenario_text(text):
            self.input.take_images()
            self._update_attachments()
            self.input.clear()
            return
        images = self.input.take_images()
        self._update_attachments()
        self.input.clear()
        if self._realtime_active:
            # в realtime текст должен идти в ту же голосовую сессию, а не в
            # отдельного агента с глобальной озвучкой (её микрофон слышит)
            self.text_entered.emit(text)
            return
        self._start_agent(text, images=images)

    def _try_fast_command(self, text: str) -> bool:
        """Мгновенная системная команда (время, громкость, медиа, блокировка)."""
        from nemus.core.fast_commands import try_fast_command

        reply = try_fast_command(text)
        if not reply:
            return False
        self.chat.add_user(text)
        name = ""
        cfg = getattr(self.core, "config", None) if self.core is not None else None
        if cfg is not None:
            name = getattr(cfg.assistant, "name", "")
        self.chat.add_assistant(reply, name)
        self.speak_request.emit(reply)
        self.set_state(AssistState.IDLE)
        return True

    def _show_skill_help(self, text: str) -> bool:
        """«/имя» без задачи — карточка справки, без запроса к модели.

        Показывает, что умеет скилл (его описание и разделы инструкции) и как
        запустить его с задачей. Неизвестная команда — список доступных.
        """
        # имя команды без пробелов и без вложенных слэшей («/usr/bin» — путь)
        match = re.fullmatch(r"/([^\s/]{1,64})", text)
        if match is None:
            return False
        cfg = getattr(self.core, "config", None)
        skills_cfg = getattr(cfg, "skills", None)
        if skills_cfg is None or not getattr(skills_cfg, "enabled", False):
            return False
        self.input.clear()
        name = match.group(1)
        try:
            skills = load_skills(
                getattr(skills_cfg, "dir", None),
                disabled=getattr(skills_cfg, "disabled", ()),
            )
        except OSError:
            skills = []
        available = ", ".join(f"/{item.name}" for item in skills[:12]) or "—"
        skill = next((item for item in skills if item.name.lower() == name.lower()), None)
        if skill is None:
            self.chat.add_system(
                f"{i18n.tr('help.unknown', cmd='/' + name)} "
                f"{i18n.tr('help.available', list=available)}"
            )
            return True
        self.chat.add_skill_help(
            name=skill.name,
            description=skill.description,
            capabilities=skill_highlights(skill.body),
            files=len(skill.files),
            hint=i18n.tr("help.hint", cmd=f"/{skill.name}"),
        )
        return True

    def _on_choice_submitted(self, text: str) -> None:
        """Выбор вариантов брейншторма в чате — отправляем как сообщение."""
        if self._worker is not None or not text.strip():
            return
        if self._realtime_active:
            self.text_entered.emit(text)
            return
        self._start_agent(text)

    def _on_clear(self) -> None:
        if self._worker is not None:
            return
        self.chat.clear_chat()
        self._changed_files = []
        if self.core is not None:
            self.core.agent.reset()
            if self._memory is not None:
                # чистим текущий диалог и в БД — иначе он вернётся после рестарта
                self._memory.clear_messages()
        self.chat.add_system(i18n.tr("chat.cleared"))

    def _on_listen_clicked(self, checked: bool) -> None:
        self.listen_btn.setText(i18n.tr("btn.listen_stop" if checked else "btn.listen"))
        self.listen_toggled.emit(checked)

    def _on_realtime_clicked(self, checked: bool) -> None:
        self.realtime_btn.setText(
            i18n.tr("btn.realtime_stop" if checked else "btn.realtime")
        )
        self.realtime_toggled.emit(checked)

    def set_realtime(self, active: bool) -> None:
        """Обновляет вид кнопки Realtime и блокирует классический голос."""
        self._realtime_active = active
        self.realtime_btn.setChecked(active)
        self.realtime_btn.setText(
            i18n.tr("btn.realtime_stop" if active else "btn.realtime")
        )
        self.listen_btn.setEnabled(not active)

    @property
    def agent_busy(self) -> bool:
        """Агент ещё обрабатывает запрос (нужно голосовому менеджеру)."""
        return self._worker is not None

    def show_realtime_user(self, text: str) -> None:
        self.chat.add_user(text)

    def show_realtime_assistant(self, text: str) -> None:
        name = self.core.config.assistant.name if self.core is not None else "Немуся"
        self.chat.add_assistant(text, name)

    def show_realtime_tool(
        self, name: str, args: dict[str, Any], phase: str, detail: str = ""
    ) -> None:
        """Вызов инструмента в realtime-режиме: карточка и статус в чате.

        Без этого вызовы Gemini Live/OpenAI Realtime оставались бы невидимыми
        в GUI — работа шла, а в чате не было ничего.
        """
        if phase == "start":
            self.chat.add_tool_card(name, args)
            self._realtime_states.append(self.orb.state)
            self.set_state(AssistState.THINKING)
            return
        ok = phase == "ok"
        try:
            self.chat.add_system(
                i18n.tr(
                    "tool.result",
                    name=name,
                    status=i18n.tr("tool.ok" if ok else "tool.fail"),
                )
            )
            if not ok and detail:
                self.chat.add_error(detail)
        finally:
            if self._realtime_states:
                self.set_state(self._realtime_states.pop())

    # ----------------------------------------------------------------- agent
    def submit_text(self, text: str) -> None:
        """Внешний вход (например, из голосового модуля)."""
        if self._worker is not None or not text.strip():
            return
        if self._try_fast_command(text):
            return
        self._start_agent(text)

    def _start_agent(self, text: str, images: list[str] | None = None) -> None:
        self.stop_speech.emit()
        self.chat.add_user(text, images=images)
        if self.core is None:
            self.chat.add_error(i18n.tr("chat.no_core"))
            return

        self._set_busy(True)
        self.set_state(AssistState.THINKING)
        self._changed_files = []
        # блок ответа откроется лениво (stream_delta), чтобы мысли модели
        # успели встать перед ответом, а не после него

        self._worker = AgentWorker(self.core.agent, text, self, images=images)
        self._worker.event.connect(self._on_agent_event)
        self._worker.confirm_requested.connect(self._on_confirm_requested)
        self._worker.question_requested.connect(self._on_question_requested)
        self._worker.finished_run.connect(self._on_run_finished)
        self._worker.start()

    def _on_agent_event(self, event: AgentEvent) -> None:
        if event.kind == "assistant_thought":
            # скрытые рассуждения модели — отдельным блоком «мыслей»
            self.chat.thought_delta(event.text)
            self.set_state(AssistState.THINKING)
        elif event.kind == "assistant_reset":
            # провайдер оборвал ответ после части текста — убираем черновик
            self.chat.stream_reset()
        elif event.kind == "assistant_delta":
            self.chat.stream_delta(event.text)
            self.set_state(AssistState.SPEAKING)
        elif event.kind == "assistant_text":
            # промежуточный текст (если он не пришёл дельтами) — закрываем поток
            self.chat.stream_end(event.text)
        elif event.kind == "notice":
            # служебная строка: например, переход на другую модель из-за лимита
            self.chat.add_system(event.text)
        elif event.kind == "tool_call":
            self.chat.add_tool_card(
                event.tool_name,
                event.tool_args,
                call_id=event.tool_call_id,
            )
            self._track_changed_file(event.tool_name, event.tool_args)
            self.set_state(AssistState.THINKING)
        elif event.kind == "tool_result":
            ok = event.result.ok if event.result else False
            content = event.result.content if event.result else ""
            # результат уходит в карточку вызова: без дублирующей системной
            # строки и без обрезки важного текста ошибки
            self.chat.finish_tool_card(
                event.tool_call_id, event.tool_name, content, ok
            )
            self._refresh_status()
        elif event.kind == "final":
            self.chat.thought_end()
            self.chat.stream_end(event.text)
            if event.text.strip():
                self.speak_request.emit(event.text)
            self._realtime_states.clear()
            self.set_state(AssistState.IDLE)
        elif event.kind == "error":
            self.chat.thought_end()
            self.chat.add_error(event.error if event.error else event.text)
            self._realtime_states.clear()
            self.set_state(AssistState.IDLE)

    def _on_confirm_requested(self, payload: Any) -> None:
        """Подтверждение показывается в ленте чата, а не модальным окном."""
        tool, args = payload
        name = tool if isinstance(tool, str) else getattr(tool, "name", "tool")
        risk = getattr(getattr(tool, "risk", None), "value", "")
        description = getattr(tool, "description", "") if not isinstance(tool, str) else ""
        self._pending_confirm = (tool, dict(args))
        self.chat.ask_confirmation(str(name), dict(args), risk, description)

    def _on_confirm_answered(self, _cid: int, mode: str) -> None:
        """Ответ из инлайн-карточки: разрешить/запомнить/отклонить."""
        pending = self._pending_confirm
        self._pending_confirm = None
        allowed = mode in ("yes", "always")
        tool, args = pending if pending is not None else (None, {})
        if allowed and mode == "always" and tool is not None:
            try:
                security.LAYER.approve(
                    tool if isinstance(tool, str) else tool.name, args
                )
            except Exception:  # noqa: BLE001 — согласие не должно ломать задачу
                pass
        from nemus.core.tools.torrents import grant_torrent_consent

        extra = grant_torrent_consent(tool, args, allowed)
        if self._worker is not None:
            self._worker.resolve_confirmation(allowed, extra=extra)

    def _on_question_requested(self, payload: Any) -> None:
        """Вопрос агента посреди задачи: выбор из вариантов или свой текст."""
        question, options = payload
        answer, accepted = QInputDialog.getItem(
            self,
            i18n.tr("confirm.window"),
            str(question),
            [str(item) for item in options],
            0,
            True,
        )
        if self._worker is not None:
            self._worker.resolve_question(answer if accepted else "")

    def _on_run_finished(self) -> None:
        self.chat.thought_end()
        self.chat.stream_end()
        self._set_busy(False)
        self._realtime_states.clear()
        self.set_state(AssistState.IDLE)
        self._worker = None
        # первая реплика могла назвать диалог — обновляем кнопку и список
        self._refresh_session_button()
        # токены/TTFT/план появляются только после прогона
        self._refresh_status()

    def _set_busy(self, busy: bool) -> None:
        self.input.setEnabled(not busy)
        self.send_btn.setEnabled(not busy)
        self.listen_btn.setEnabled(not busy)
        if not busy:
            self.input.setFocus()

    # --------------------------------------------------- статус и хоткеи
    #: действия и их горячие клавиши по умолчанию (можно переопределить в
    #: ``gui.keybinds`` файла настроек: ``palette: Ctrl+K`` и т. д.)
    DEFAULT_KEYBINDS: dict[str, str] = {
        "palette": "Ctrl+K",
        "new_session": "Ctrl+N",
        "sessions": "Ctrl+L",
        "details": "Ctrl+D",
        "theme": "Ctrl+Shift+T",
        "undo": "Ctrl+Alt+Z",
        "redo": "Ctrl+Alt+Shift+Z",
        "fork": "Ctrl+Shift+F",
        "timeline": "Ctrl+Shift+H",
    }

    def _keybinds(self) -> dict[str, str]:
        cfg = getattr(self.core, "config", None)
        gui_cfg = getattr(cfg, "gui", None)
        custom = getattr(gui_cfg, "keybinds", None) or {}
        binds = dict(self.DEFAULT_KEYBINDS)
        if isinstance(custom, dict):
            for key, value in custom.items():
                if key in binds and isinstance(value, str):
                    binds[key] = value
        return binds

    def _install_shortcuts(self) -> None:
        """Ставит горячие клавиши: каждая — заменяемая из конфига."""
        handlers = {
            "palette": self._open_palette,
            "new_session": self._new_session,
            "sessions": self._open_sessions,
            "details": self._toggle_details,
            "theme": self._cycle_theme,
            "undo": self._undo_last_turn,
            "redo": self._redo_last_turn,
            "fork": self._fork_session,
            "timeline": self._open_timeline,
        }
        self._shortcuts: list[QShortcut] = []
        for name, sequence in self._keybinds().items():
            handler = handlers.get(name)
            if handler is None or not sequence.strip():
                continue
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            shortcut.activated.connect(handler)
            self._shortcuts.append(shortcut)

    def _workspace_root(self):  # noqa: ANN202 — Path, но конфиг может быть None
        from pathlib import Path

        cfg = getattr(self.core, "config", None)
        tools_cfg = getattr(cfg, "tools", None)
        raw = getattr(tools_cfg, "workspace", "") if tools_cfg else ""
        path = Path(raw) if raw else PROJECT_ROOT / "data" / "workspace"
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        return path

    @staticmethod
    def _fmt_int(value: int) -> str:
        return f"{int(value):,}".replace(",", " ")

    def _refresh_status(self) -> None:
        """Обновляет статус-панель: из последнего прогона, плана и файлов."""
        context: list[str] = []
        try:
            runs = telemetry.STORE.runs(1)
        except Exception:  # noqa: BLE001 — статус не должен ломать окно
            runs = []
        if runs:
            run = runs[-1]
            spans = run.get("llm") or []
            last = spans[-1] if spans else {}
            prompt = int(last.get("prompt_tokens") or 0)
            completion = int(last.get("completion_tokens") or 0)
            ttft = float(last.get("ttft_ms") or 0)
            duration = float(run.get("duration_ms") or 0)
            context.append(
                i18n.tr(
                    "status.tokens",
                    prompt=self._fmt_int(prompt),
                    completion=self._fmt_int(completion),
                )
            )
            context.append(
                i18n.tr(
                    "status.speed",
                    ttft=f"{ttft:.0f}" if ttft else "—",
                    duration=f"{duration / 1000:.1f}",
                )
            )
        else:
            context.append(i18n.tr("status.no_data"))
        self.status_context.setText("\n".join(context))

        agent = self._agent
        todo = getattr(agent, "todo", None) if agent is not None else None
        items = list(getattr(todo, "items", []) or []) if todo is not None else []
        if items:
            done = sum(1 for item in items if getattr(item, "status", "") == "completed")
            current = next(
                (
                    getattr(item, "title", "")
                    for item in items
                    if getattr(item, "status", "") == "in_progress"
                ),
                "",
            )
            text = i18n.tr("status.plan", done=done, total=len(items))
            if current:
                text += f"\n● {_elide_text(str(current), 40)}"
            self.status_plan.setText(text)
        else:
            self.status_plan.setText(i18n.tr("status.no_plan"))

        if self._changed_files:
            names = [name.replace("\\", "/").rsplit("/", 1)[-1] for name in self._changed_files]
            shown = ", ".join(names[-3:])
            if len(names) > 3:
                shown += " …"
            self.status_files.setText(i18n.tr("status.files", list=shown))
        else:
            self.status_files.setText(i18n.tr("status.no_files"))

        cfg = getattr(self.core, "config", None)
        mcp_cfg = getattr(cfg, "mcp", None)
        mcp_count = len(getattr(mcp_cfg, "servers", []) or []) if mcp_cfg else 0
        self.status_meta.setText(
            i18n.tr("status.meta", mcp=mcp_count, version=__version__)
        )

    def _track_changed_file(self, tool_name: str, args: dict) -> None:
        """Запоминает файлы, которые тронули инструменты (для сайдбара)."""
        if tool_name not in ("write_file", "append_file", "patch_file"):
            return
        path = str((args or {}).get("path") or "").strip()
        if not path:
            return
        if path not in self._changed_files:
            self._changed_files.append(path)
        self._refresh_status()

    # ----------------------------------------------------------- вложения
    def _update_attachments(self) -> None:
        count = self.input.image_count()
        if count:
            self.attach_label.setText(i18n.tr("attach.count", n=count))
            self.attach_label.setToolTip(i18n.tr("attach.tip"))
            self.attach_label.setVisible(True)
        else:
            self.attach_label.setVisible(False)

    def _clear_attachments(self, _event: Any = None) -> None:
        self.input.clear_images()
        self._update_attachments()

    # --------------------------------------------------------- темы и палитра
    def _sync_acrylic(self) -> bool:
        """Включает/выключает нативное размытие окна под акриловую тему.

        Возвращает True, если поменялся режим прозрачности и QSS надо
        пересобрать.
        """
        want = theme.is_acrylic()
        if want:
            if theme.ACRYLIC_BLUR:
                return False
            ok = acrylic.apply_accent(self, True)
            theme.ACRYLIC_BLUR = bool(ok)
            return bool(ok)
        if theme.ACRYLIC_BLUR:
            acrylic.apply_accent(self, False)
            theme.ACRYLIC_BLUR = False
            return True
        return False

    def _apply_theme(self, name: str) -> None:
        """Переключает тему на лету: QSS + перерисовка HTML-ленты."""
        if self._worker is not None:
            self.chat.add_system(i18n.tr("theme.busy"))
            return
        resolved = theme.apply_theme(name)
        cfg = getattr(self.core, "config", None)
        if cfg is not None:
            try:
                cfg.gui.theme = resolved
                save_config(cfg)
            except Exception as exc:  # noqa: BLE001 — тема важнее записи в файл
                self.chat.add_error(i18n.tr("app.settings_failed", msg=str(exc)))
        self._sync_acrylic()
        self._load_wallpaper()
        self._theme_picker.set_has_wallpaper(self._wallpaper is not None)
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(qss())
        self.setStyleSheet(qss())
        self.update()
        self._apply_state_label(self.orb.state)
        label = dict(theme.available_themes()).get(resolved, resolved)
        memory = self._memory
        if memory is not None:
            self._render_session(memory.current_session_title())
        else:
            self.chat.clear_chat()
        self.chat.add_system(i18n.tr("theme.applied", name=label))
        self._refresh_status()

    def _on_acrylic_transparency(self, value: int) -> None:
        """Ползунок прозрачности: значение применяется с короткой задержкой."""
        theme.set_acrylic_transparency(value)
        cfg = getattr(self.core, "config", None)
        if cfg is not None:
            cfg.gui.acrylic_transparency = theme.ACRYLIC_TRANSPARENCY
        self._acrylic_timer.start()

    def _apply_acrylic_transparency(self) -> None:
        """Сохраняет прозрачность и перекрашивает окно одним проходом."""
        cfg = getattr(self.core, "config", None)
        if cfg is not None:
            try:
                save_config(cfg)
            except Exception as exc:  # noqa: BLE001
                self.chat.add_error(i18n.tr("app.settings_failed", msg=str(exc)))
        sheet = qss()
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(sheet)
        self.setStyleSheet(sheet)

    def _open_theme_picker(self) -> None:
        """Показывает сетку тем над кнопкой «Тема»."""
        self._theme_picker.set_has_wallpaper(self._wallpaper is not None)
        self._theme_picker.open_near(self._theme_btn)

    # ------------------------------------------------------------- обои
    def _load_wallpaper(self) -> None:
        """Загружает обои текущей темы (у каждой темы свой путь)."""
        cfg = getattr(self.core, "config", None)
        gui = getattr(cfg, "gui", None)
        mapping = getattr(gui, "wallpapers", None) or {}
        raw = str(mapping.get(theme.current_theme(), "") or "").strip()
        pix = QPixmap()
        if raw:
            path = Path(raw)
            if not path.is_absolute():
                path = PROJECT_ROOT / path
            if path.is_file():
                pix = QPixmap(str(path))
        self._wallpaper = pix if not pix.isNull() else None
        self._wallpaper_scaled = None
        self._wallpaper_key = ""
        theme.set_wallpaper_active(self._wallpaper is not None)

    def _reload_wallpaper_style(self) -> None:
        """Пересобирает QSS и перерисовывает окно после смены обоев."""
        self._load_wallpaper()
        sheet = qss()
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(sheet)
        self.setStyleSheet(sheet)
        self.update()

    def _choose_wallpaper(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            i18n.tr("theme.wallpaper_title"),
            "",
            i18n.tr("theme.wallpaper_filter"),
        )
        if not path:
            return
        cfg = getattr(self.core, "config", None)
        if cfg is None:
            return
        try:
            wallpapers = dict(getattr(cfg.gui, "wallpapers", {}) or {})
            wallpapers[theme.current_theme()] = path
            cfg.gui.wallpapers = wallpapers
            save_config(cfg)
        except Exception as exc:  # noqa: BLE001
            self.chat.add_error(i18n.tr("app.settings_failed", msg=str(exc)))
            return
        self._reload_wallpaper_style()
        self.chat.add_system(i18n.tr("theme.wallpaper_applied"))

    def _clear_wallpaper(self) -> None:
        cfg = getattr(self.core, "config", None)
        if cfg is None:
            return
        try:
            wallpapers = dict(getattr(cfg.gui, "wallpapers", {}) or {})
            if wallpapers.pop(theme.current_theme(), None) is not None:
                cfg.gui.wallpapers = wallpapers
                save_config(cfg)
        except Exception as exc:  # noqa: BLE001
            self.chat.add_error(i18n.tr("app.settings_failed", msg=str(exc)))
            return
        self._reload_wallpaper_style()
        self.chat.add_system(i18n.tr("theme.wallpaper_removed"))

    def resizeEvent(self, event) -> None:  # noqa: N802
        self._wallpaper_scaled = None
        super().resizeEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        self._paint_wallpaper()

    def _paint_wallpaper(self) -> None:
        """Рисует обои под виджетами окна (в акриле — чуть размытые)."""
        pix = self._wallpaper
        if pix is None or pix.isNull():
            return
        w, h = self.width(), self.height()
        if w <= 0 or h <= 0:
            return
        acrylic_on = theme.is_acrylic() and theme.ACRYLIC_BLUR
        key = f"{w}x{h}"
        if self._wallpaper_scaled is None or self._wallpaper_key != key:
            # обои всегда чёткие: без размытия и без потери деталей
            self._wallpaper_scaled = self._cover_pixmap(pix, w, h)
            self._wallpaper_key = key
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        if acrylic_on:
            # обои прозрачные на ту же величину, что и фон акрила (0% — плотно,
            # 95% — почти прозрачно, сквозь них видно системное размытие)
            opacity = max(0.03, 1.0 - theme.ACRYLIC_TRANSPARENCY / 100.0)
            painter.setOpacity(opacity)
        else:
            opacity = 1.0
        painter.drawPixmap(0, 0, self._wallpaper_scaled)
        painter.setOpacity(1.0)
        if acrylic_on:
            # тот же тёмный слой, что у QMainWindow в теме «Акрил»
            share = theme.acrylic_bg_alpha()
            if share > 0:
                tint = QColor(BG)
                tint.setAlpha(int(255 * share))
                painter.fillRect(self.rect(), tint)
        painter.end()

    @staticmethod
    def _cover_pixmap(pix: QPixmap, width: int, height: int) -> QPixmap:
        """Масштабирует картинку с сохранением пропорций и обрезает по центру."""
        scaled = pix.scaled(
            width, height,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        if scaled.width() != width or scaled.height() != height:
            x = max(0, (scaled.width() - width) // 2)
            y = max(0, (scaled.height() - height) // 2)
            scaled = scaled.copy(x, y, width, height)
        return scaled

    def _cycle_theme(self) -> None:
        names = [name for name, _ in theme.available_themes()]
        if not names:
            return
        current = theme.current_theme()
        index = names.index(current) if current in names else -1
        self._apply_theme(names[(index + 1) % len(names)])

    def _toggle_details(self) -> None:
        """Компактные карточки инструментов ⇄ полный вид."""
        self.chat.set_details(not self.chat.details_expanded)
        key = "details.full" if self.chat.details_expanded else "details.compact"
        self.chat.add_system(i18n.tr(key))

    def _palette_actions(self) -> list[PaletteAction]:
        """Полный список действий палитры (Ctrl+K)."""
        binds = self._keybinds()
        actions = [
            PaletteAction(
                i18n.tr("palette.new"), self._new_session,
                binds["new_session"], "диалог сессия new session",
            ),
            PaletteAction(
                i18n.tr("palette.sessions"), self._open_sessions,
                binds["sessions"], "диалоги список switch sessions",
            ),
            PaletteAction(
                i18n.tr("palette.rename"), lambda: self._rename_session(), "", "переименовать"
            ),
            PaletteAction(
                i18n.tr("palette.undo"), self._undo_last_turn,
                binds["undo"], "откат ход undo",
            ),
            PaletteAction(
                i18n.tr("palette.redo"), self._redo_last_turn,
                binds["redo"], "повтор ход redo",
            ),
            PaletteAction(
                i18n.tr("palette.fork"), self._fork_session,
                binds["fork"], "форк ветка fork",
            ),
            PaletteAction(
                i18n.tr("palette.timeline"), self._open_timeline,
                binds["timeline"], "история лента timeline",
            ),
            PaletteAction(
                i18n.tr("palette.details"), self._toggle_details,
                binds["details"], "карточки инструментов details",
            ),
            PaletteAction(
                i18n.tr("palette.settings"), self._on_settings, "", "настройки settings"
            ),
            PaletteAction(
                i18n.tr("palette.store"), self._open_skill_store, "", "скиллы магазин skills"
            ),
            PaletteAction(
                i18n.tr("palette.commands"), self._open_commands, "",
                "команды сценарии command editor",
            ),
            PaletteAction(
                i18n.tr("palette.clear"), self._on_clear, "", "очистить clear"
            ),
            PaletteAction(
                i18n.tr("palette.restart"), self._on_restart, "", "перезапуск restart"
            ),
        ]
        for name, label in theme.available_themes():
            actions.append(
                PaletteAction(
                    i18n.tr("palette.theme", name=label),
                    lambda selected=name: self._apply_theme(selected),
                    binds["theme"] if name == theme.current_theme() else "",
                    f"тема theme {name}",
                )
            )
        return actions

    def _open_palette(self) -> None:
        action = CommandPalette.choose(self._palette_actions(), self)
        if action is not None:
            action.run()

    def _open_radial_palette(self, extra_actions: list | None = None) -> None:
        """Круговая палитра (Ctrl+Alt+K): колесо действий вокруг курсора."""
        from pathlib import Path

        from nemus.gui.radial_palette import RadialAction, RadialPalette
        from nemus.gui.radial_palette import load_macro_actions

        actions: list[RadialAction] = [
            a for a in (extra_actions or []) if isinstance(a, RadialAction)
        ]
        for item in self._palette_actions():
            actions.append(
                RadialAction(
                    title=item.title,
                    hint=item.hint,
                    keywords=item.keywords,
                    run=item.run,
                )
            )
        # макросы из рабочей папки
        try:
            registry = getattr(self.core, "registry", None)
            tool = registry.get("run_macro") if registry is not None else None
            workspace = Path(getattr(tool, "workspace", "data/workspace") or "data/workspace")
            actions.extend(
                load_macro_actions(
                    workspace / "macros",
                    run_factory=lambda name: (
                        lambda n=name: registry.execute(
                            "run_macro", {"action": "run", "name": n}
                        )
                    ),
                )
            )
        except Exception:  # noqa: BLE001
            pass
        chosen = RadialPalette.choose(actions, self)
        if chosen is not None:
            try:
                chosen.run()
            except Exception:  # noqa: BLE001
                from nemus.utils.logger import logger

                logger.exception("Круговая палитра: действие не выполнено")

    def _on_restart(self) -> None:
        """Подтверждает и просит приложение перезапуститься."""
        answer = QMessageBox.question(
            self,
            i18n.tr("btn.restart"),
            i18n.tr("restart.confirm"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.restart_requested.emit()

    def _on_settings(self) -> None:
        dialog = SettingsDialog(self, core=self.core)
        if dialog.exec() == SettingsDialog.DialogCode.Accepted:
            self._reload_skill_commands()
            # рабочая папка могла измениться — подсказка «@» должна это учесть
            self.mentions.set_root(self._workspace_root())
            self._install_scenario_shortcuts()
            self._refresh_status()
            self.settings_saved.emit()

    # ------------------------------------------------------- команды/сценарии
    def _scenario_engine(self) -> Any:
        return getattr(self.core, "scenarios", None) if self.core is not None else None

    def _open_commands(self) -> None:
        """Открывает визуальный редактор команд-сценариев."""
        engine = self._scenario_engine()
        if engine is None:
            self.chat.add_error(i18n.tr("commands.empty"))
            return
        dialog = CommandEditorDialog(engine, self)
        dialog.exec()
        self._install_scenario_shortcuts()

    def _install_scenario_shortcuts(self) -> None:
        """Вешает горячие клавиши из триггеров сценариев на окно."""
        for shortcut in self._scenario_shortcuts:
            shortcut.setEnabled(False)
        self._scenario_shortcuts = []
        engine = self._scenario_engine()
        if engine is None:
            return
        seen: set[str] = set()
        for scenario in engine.all():
            if not scenario.get("enabled", True):
                continue
            for node in scenario["nodes"]:
                if node["kind"] != "trigger_hotkey":
                    continue
                keys = str(node["params"].get("keys") or "").strip()
                if not keys or keys in seen:
                    continue
                seen.add(keys)
                sequence = QKeySequence(keys)
                if sequence.isEmpty():
                    continue
                shortcut = QShortcut(sequence, self)
                shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
                shortcut.activated.connect(
                    lambda k=keys: self._fire_scenario_hotkey(k)
                )
                self._scenario_shortcuts.append(shortcut)

    def _fire_scenario_hotkey(self, keys: str) -> None:
        engine = self._scenario_engine()
        if engine is None:
            return
        try:
            names = engine.handle_hotkey(keys)
        except Exception as exc:  # noqa: BLE001
            self.chat.add_error(f"Команда: {exc}")
            return
        if names:
            self.chat.add_system(
                i18n.tr("scenario.triggered", names=", ".join(names))
            )

    def run_scenario_text(self, text: str) -> bool:
        """Быстрый путь сценариев до LLM.

        True — фраза совпала с командой (в том числе на паузе cooldown):
        тогда в LLM её не отдаём. После запуска в чат придёт короткая квитанция.
        """
        engine = self._scenario_engine()
        if engine is None or not getattr(engine, "enabled", True):
            return False
        try:
            routed = engine.route_text(text)
        except Exception as exc:  # noqa: BLE001
            self.chat.add_error(f"Команда: {exc}")
            return False
        matched = routed.get("matched") or []
        if not matched:
            return False
        launched = routed.get("launched") or []
        suppressed = routed.get("suppressed") or []
        if launched:
            self.chat.add_system(
                i18n.tr("scenario.triggered", names=", ".join(launched))
            )
            pending = getattr(self, "_pending_scenario_runs", None)
            if pending is None:
                pending = self._pending_scenario_runs = []
            pending.extend(routed.get("runs") or [])
            if pending:
                QTimer.singleShot(150, self._poll_scenario_receipts)
        if suppressed:
            self.chat.add_system(
                i18n.tr("scenario.cooldown", names=", ".join(suppressed))
            )
        return True

    def _poll_scenario_receipts(self) -> None:
        """Короткие квитанции о завершении команд из быстрого пути."""
        pending = getattr(self, "_pending_scenario_runs", None) or []
        keep: list[dict[str, Any]] = []
        for run in pending:
            result = run.get("result")
            future = run.get("future")
            if result is None and future is not None:
                if not future.done():
                    keep.append(run)
                    continue
                try:
                    result = future.result()
                except Exception as exc:  # noqa: BLE001
                    try:
                        self.chat.add_error(
                            f"Команда «{run.get('name')}»: {exc}"
                        )
                    except RuntimeError:
                        # окно уже закрыто — квитанцию показать некуда
                        self._pending_scenario_runs = []
                        return
                    continue
            if result is not None:
                receipt = getattr(result, "receipt", None)
                text = receipt() if callable(receipt) else str(result)
                try:
                    if getattr(result, "ok", True):
                        self.chat.add_system(text)
                    else:
                        self.chat.add_error(text)
                except RuntimeError:
                    self._pending_scenario_runs = []
                    return
        self._pending_scenario_runs = keep
        if keep:
            try:
                QTimer.singleShot(200, self._poll_scenario_receipts)
            except RuntimeError:
                self._pending_scenario_runs = []

    def _on_tool_confirm_requested(self, name: str, args: Any) -> None:
        """Подтверждение инструмента из сценария (вызывается в главном потоке)."""
        holder = self._scenario_confirm
        body = i18n.tr(
            "scenario.confirm_body",
            tool=name,
            args=json.dumps(args or {}, ensure_ascii=False)[:300],
        )
        answer = QMessageBox.question(
            self,
            i18n.tr("scenario.confirm_title"),
            body,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if holder is not None:
            holder["ok"] = answer == QMessageBox.StandardButton.Yes
            holder["event"].set()

    def _open_skill_store(self) -> None:
        """Открывает магазин скиллов в отдельном окне (не модально для чата)."""
        from nemus.gui.skill_store import SkillStoreDialog

        cfg = getattr(self.core, "config", None)
        skills_cfg = getattr(cfg, "skills", None)
        directory = getattr(skills_cfg, "dir", None) if skills_cfg else None
        dialog = SkillStoreDialog(self, directory=directory)
        dialog.installed.connect(self._on_skill_installed)
        dialog.removed.connect(self._on_skill_removed)
        dialog.updated.connect(self._on_skill_updated)
        dialog.exec()
        dialog.deleteLater()

    def _on_skill_installed(self, name: str) -> None:
        """Скилл из магазина сразу включается в работу, без перезапуска."""
        cfg = getattr(self.core, "config", None)
        skills_cfg = getattr(cfg, "skills", None)
        if skills_cfg is not None and not getattr(skills_cfg, "enabled", False):
            skills_cfg.enabled = True
            try:
                save_config(cfg)
            except OSError as exc:
                self.chat.add_error(i18n.tr("app.settings_failed", msg=str(exc)))
            # сам тумблер ничего не включает в ядре — просим приложение
            # пересобрать конфиг и инструменты скиллов
            self.settings_saved.emit()
            self.chat.add_system(i18n.tr("store.enabled_chat"))
        self._reload_skill_commands()
        self.chat.add_system(i18n.tr("store.installed_chat", name=name))

    def _on_skill_removed(self, name: str) -> None:
        """Удалённый скилл сразу пропадает из подсказок и системного промпта."""
        self._reload_skill_commands()
        self.chat.add_system(i18n.tr("store.removed_chat", name=name))

    def _on_skill_updated(self, name: str) -> None:
        """Обновлённый скилл подхватывается сразу — со следующего запроса."""
        self._reload_skill_commands()
        self.chat.add_system(i18n.tr("store.updated_chat", name=name))

    def _reload_skill_commands(self) -> None:
        """Перечитывает скиллы в фоне и обновляет подсказки /команд."""
        cfg = getattr(self.core, "config", None)
        skills_cfg = getattr(cfg, "skills", None)
        self._skill_reload_seq += 1
        seq = self._skill_reload_seq
        if skills_cfg is None or not getattr(skills_cfg, "enabled", False):
            self.suggest.set_commands([])
            return
        directory = getattr(skills_cfg, "dir", None)
        disabled = tuple(getattr(skills_cfg, "disabled", ()) or ())

        def work() -> None:
            try:
                skills = load_skills(directory, disabled=disabled)
            except OSError:
                skills = []
            commands = parse_skill_commands(skills)
            try:
                self.skill_commands_ready.emit(seq, commands)
            except RuntimeError:
                pass  # окно уже закрыто

        threading.Thread(
            target=work, name="skills-reload", daemon=True
        ).start()

    def _on_skill_commands_ready(self, seq: int, commands: object) -> None:
        """Применяет подсказки, только если это ответ на последний запрос."""
        if seq == self._skill_reload_seq:
            self.suggest.set_commands(commands)

    # ------------------------------------------------------------- state/close
    def _apply_state_label(self, state: AssistState) -> None:
        _, accent = STATE_COLORS.get(state, STATE_COLORS[AssistState.IDLE])
        self.state_label.setText(f"●   {i18n.tr(f'state.{state.value}')}")
        self.state_label.setStyleSheet(f"color: {accent};")

    def set_state(self, state: AssistState) -> None:
        self.orb.set_state(state)
        self._apply_state_label(state)
        if state == AssistState.IDLE:
            self.model_label.setStyleSheet(f"color: {TEXT_DIMMER};")
        else:
            self.model_label.setStyleSheet(f"color: {TEXT_DIM};")
        self.state_changed.emit(state)

    def closeEvent(self, event) -> None:  # noqa: N802
        if getattr(self, "_tray_available", False):
            event.ignore()
            self.hide()
        else:
            event.accept()


__all__ = ["MainWindow"]
