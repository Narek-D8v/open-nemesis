"""Попап выбора темы: карточки с названием и акцентным цветом.

Кнопка темы в сайдбаре открывает сетку тем. На карточке — название и
один кружок основного (акцентного) цвета темы, чтобы было легко выбрать.
Клик сразу применяет тему.
"""

from __future__ import annotations

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QGuiApplication, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from nemus.gui import i18n, theme
from nemus.gui.theme import (
    BG,
    BG_ELEVATED,
    BG_HOVER,
    BORDER,
    BORDER_LIGHT,
    FONT_FAMILY,
    TEXT,
    TEXT_DIM,
    TEXT_DIMMER,
)

#: сколько карточек в ряду
COLUMNS = 2

#: ширина попапа
POPUP_WIDTH = 400


def _shell_qss() -> str:
    """Стиль попапа и карточек в цветах текущей темы."""
    return f"""
    QFrame#ThemePanel {{
        background: {BG_ELEVATED};
        border: 1px solid {BORDER_LIGHT};
        border-radius: {theme.RADIUS_2XL}px;
    }}
    QLabel#ThemeTitle {{
        color: {TEXT};
        font-family: {FONT_FAMILY};
        font-size: {theme.FONT_LG}px;
        font-weight: 700;
        background: transparent;
        border: none;
    }}
    QLabel#ThemeHint {{
        color: {TEXT_DIMMER};
        font-family: {FONT_FAMILY};
        font-size: {theme.FONT_SM}px;
        background: transparent;
        border: none;
    }}
    QLabel#ThemeOpacityLabel {{
        color: {TEXT};
        font-family: {FONT_FAMILY};
        font-size: {theme.FONT_SM + 1}px;
        background: transparent;
        border: none;
    }}
    QWidget#ThemeOpacityRow {{
        background: transparent;
        border: none;
    }}
    QSlider#ThemeOpacity {{
        background: transparent;
        border: none;
    }}
    QSlider#ThemeOpacity::groove:horizontal {{
        height: 4px;
        background: {BORDER};
        border-radius: 2px;
    }}
    QSlider#ThemeOpacity::sub-page:horizontal {{
        background: {theme.ACCENT_PRIMARY};
        border-radius: 2px;
    }}
    QSlider#ThemeOpacity::handle:horizontal {{
        width: 14px;
        height: 14px;
        margin: -5px 0;
        border-radius: 7px;
        background: {theme.ACCENT_PRIMARY};
    }}
    QSlider#ThemeOpacity::handle:horizontal:focus {{
        border: 2px solid {TEXT};
    }}
    QFrame#ThemeCard {{
        background: {BG};
        border: 1px solid {BORDER};
        border-radius: {theme.RADIUS_LG}px;
    }}
    QFrame#ThemeCard:hover {{
        background: {BG_HOVER};
        border-color: {BORDER_LIGHT};
    }}
    QFrame#ThemeCard[selected="true"] {{
        border: 2px solid {theme.ACCENT_PRIMARY};
    }}
    QFrame#ThemeCard:focus {{
        border: 2px solid {theme.ACCENT_PRIMARY};
    }}
    QLabel#ThemeCardName {{
        color: {TEXT};
        font-family: {FONT_FAMILY};
        font-size: 12.5px;
        font-weight: 600;
        background: transparent;
        border: none;
    }}
    QLabel#ThemeCardMark {{
        color: {theme.ACCENT_PRIMARY};
        font-family: {FONT_FAMILY};
        font-size: 13px;
        font-weight: 700;
        background: transparent;
        border: none;
    }}
    QLabel#ThemeWallLabel {{
        color: {TEXT_DIM};
        font-family: {FONT_FAMILY};
        font-size: {theme.FONT_SM}px;
        background: transparent;
        border: none;
    }}
    QPushButton#ThemeWallBtn {{
        background: {BG};
        color: {TEXT};
        font-family: {FONT_FAMILY};
        font-size: {theme.FONT_SM}px;
        border: 1px solid {BORDER};
        border-radius: 8px;
        padding: 6px 12px;
    }}
    QPushButton#ThemeWallBtn:hover {{
        background: {BG_HOVER};
        border-color: {BORDER_LIGHT};
    }}
    QPushButton#ThemeWallBtn:disabled {{
        color: {TEXT_DIMMER};
    }}
    """


class _ThemeCard(QFrame):
    """Карточка темы: кружок акцентного цвета, название и галочка."""

    clicked = Signal(str)

    def __init__(
        self,
        name: str,
        label: str,
        accent: str,
        selected: bool,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._name = name
        self.setObjectName("ThemeCard")
        self.setProperty("selected", "true" if selected else "false")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        # подсказка при наведении: имя для конфига
        self.setToolTip(name)

        box = QHBoxLayout(self)
        box.setContentsMargins(
            theme.SPACE_LG + 1, theme.SPACE_MD + 1,
            theme.SPACE_LG + 1, theme.SPACE_MD + 1,
        )
        box.setSpacing(theme.SPACE_MD + 1)

        dot = QLabel(self)
        dot.setFixedSize(16, 16)
        dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        dot.setStyleSheet(
            f"background: {accent}; border: 1px solid rgba(128, 128, 128, 0.45);"
            " border-radius: 8px;"
        )
        box.addWidget(dot)

        title = QLabel(label, self)
        title.setObjectName("ThemeCardName")
        title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        box.addWidget(title, 1)

        if selected:
            mark = QLabel("✓", self)
            mark.setObjectName("ThemeCardMark")
            mark.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            box.addWidget(mark)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(
            event.position().toPoint()
        ):
            self.clicked.emit(self._name)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit(self._name)
            event.accept()
            return
        super().keyPressEvent(event)


class ThemePicker(QWidget):
    """Попап с сеткой тем; ``chosen`` отдаёт имя выбранной темы."""

    chosen = Signal(str)
    opacity_changed = Signal(int)
    wallpaper_requested = Signal()
    wallpaper_removed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Popup)
        self.setObjectName("ThemePicker")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setWindowTitle(i18n.tr("theme.window"))

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.panel = QFrame(self)
        self.panel.setObjectName("ThemePanel")
        outer.addWidget(self.panel)

        self._box = QVBoxLayout(self.panel)
        self._box.setContentsMargins(14, 12, 14, 14)
        self._box.setSpacing(10)

        self.title = QLabel(i18n.tr("theme.picker_title"))
        self.title.setObjectName("ThemeTitle")
        self._box.addWidget(self.title)

        self.grid = QGridLayout()
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(8)
        self.grid.setVerticalSpacing(8)
        self._box.addLayout(self.grid)

        # ползунок прозрачности: только для темы «Акрил»
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(theme.SPACE_LG)
        self._opacity_label = QLabel("")
        self._opacity_label.setObjectName("ThemeOpacityLabel")
        row.addWidget(self._opacity_label)
        self._opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self._opacity_slider.setObjectName("ThemeOpacity")
        self._opacity_slider.setRange(0, 95)
        self._opacity_slider.setValue(theme.ACRYLIC_TRANSPARENCY)
        self._opacity_slider.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._opacity_slider.setAccessibleName(i18n.tr("theme.opacity"))
        self._opacity_slider.valueChanged.connect(self._on_opacity)
        row.addWidget(self._opacity_slider, 1)
        self._opacity_row = QWidget(self.panel)
        self._opacity_row.setObjectName("ThemeOpacityRow")
        self._opacity_row.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._opacity_row.setLayout(row)
        self._opacity_row.setVisible(False)
        self._box.addWidget(self._opacity_row)

        # обои: свои для каждой темы, меняются вместе с темой
        self._has_wallpaper = False
        wall_row = QHBoxLayout()
        wall_row.setContentsMargins(0, 0, 0, 0)
        wall_row.setSpacing(8)
        self._wall_label = QLabel(i18n.tr("theme.wallpaper_none"))
        self._wall_label.setObjectName("ThemeWallLabel")
        wall_row.addWidget(self._wall_label, 1)
        self._wall_choose = QPushButton(i18n.tr("theme.wallpaper_choose"))
        self._wall_choose.setObjectName("ThemeWallBtn")
        self._wall_choose.setCursor(Qt.CursorShape.PointingHandCursor)
        self._wall_choose.clicked.connect(self._request_wallpaper)
        wall_row.addWidget(self._wall_choose)
        self._wall_remove = QPushButton(i18n.tr("theme.wallpaper_clear"))
        self._wall_remove.setObjectName("ThemeWallBtn")
        self._wall_remove.setCursor(Qt.CursorShape.PointingHandCursor)
        self._wall_remove.clicked.connect(self._remove_wallpaper)
        wall_row.addWidget(self._wall_remove)
        self._wall_row = QWidget(self.panel)
        self._wall_row.setObjectName("ThemeOpacityRow")
        self._wall_row.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._wall_row.setLayout(wall_row)
        self._box.addWidget(self._wall_row)

        self.hint = QLabel(i18n.tr("theme.picker_hint"))
        self.hint.setObjectName("ThemeHint")
        self.hint.setWordWrap(True)
        self._box.addWidget(self.hint)

        self.setStyleSheet(_shell_qss())

    # ------------------------------------------------------------- публичное
    def rebuild(self) -> None:
        """Заново собирает карточки из списка доступных тем."""
        self.setStyleSheet(_shell_qss())
        self.title.setText(i18n.tr("theme.picker_title"))
        self.hint.setText(i18n.tr("theme.picker_hint"))
        while self.grid.count():
            item = self.grid.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        current = theme.current_theme()
        names = theme.available_themes()
        extra = theme.external_themes()
        for index, (name, label) in enumerate(names):
            palette = dict(theme.THEMES.get(name) or extra.get(name) or {})
            card = _ThemeCard(
                name,
                label,
                palette.get("ACCENT_PRIMARY", theme.ACCENT_PRIMARY),
                name == current,
                self.panel,
            )
            card.clicked.connect(self._choose)
            self.grid.addWidget(card, index // COLUMNS, index % COLUMNS)
        for column in range(COLUMNS):
            self.grid.setColumnStretch(column, 1)
        self._wall_label.setText(
            i18n.tr("theme.wallpaper_on")
            if self._has_wallpaper
            else i18n.tr("theme.wallpaper_none")
        )
        self._wall_remove.setEnabled(self._has_wallpaper)
        is_acrylic = current == "acrylic"
        self._opacity_row.setVisible(is_acrylic)
        if is_acrylic:
            self._opacity_slider.blockSignals(True)
            self._opacity_slider.setValue(theme.ACRYLIC_TRANSPARENCY)
            self._opacity_slider.blockSignals(False)
            self._opacity_label.setText(
                i18n.tr("theme.opacity_value", value=theme.ACRYLIC_TRANSPARENCY)
            )

    def open_near(self, anchor: QWidget) -> None:
        """Открывает попап над кнопкой-якорем (или под ней, если нет места)."""
        self.rebuild()
        self.setFixedWidth(POPUP_WIDTH)
        self.adjustSize()
        width, height = self.width(), self.height()
        top_left = anchor.mapToGlobal(QPoint(0, 0))
        screen = QGuiApplication.screenAt(top_left) or QGuiApplication.primaryScreen()
        x, y = top_left.x(), top_left.y() - height - 8
        if screen is not None:
            area = screen.availableGeometry()
            x = min(max(x, area.left()), area.right() - width + 1)
            if y < area.top():
                y = min(top_left.y() + anchor.height() + 8, area.bottom() - height + 1)
            y = max(y, area.top())
        self.move(x, y)
        self.show()
        self.raise_()

    # -------------------------------------------------------------- внутреннее
    def _on_opacity(self, value: int) -> None:
        self._opacity_label.setText(
            i18n.tr("theme.opacity_value", value=value)
        )
        self.opacity_changed.emit(value)

    def _choose(self, name: str) -> None:
        self.hide()
        self.chosen.emit(name)

    def set_has_wallpaper(self, value: bool) -> None:
        """Запомнить, заданы ли обои у текущей темы (для подписи и кнопки)."""
        self._has_wallpaper = bool(value)

    def _request_wallpaper(self) -> None:
        self.hide()
        self.wallpaper_requested.emit()

    def _remove_wallpaper(self) -> None:
        self.hide()
        self.wallpaper_removed.emit()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
            event.accept()
            return
        super().keyPressEvent(event)


__all__ = ["COLUMNS", "POPUP_WIDTH", "ThemePicker"]
