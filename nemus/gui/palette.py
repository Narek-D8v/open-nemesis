"""Палитра команд (Ctrl+K): поиск действий по названию и подсказке.

Как в opencode: одна клавиша, строка фильтра, список команд с горячими
клавишами. Палитра не знает о главном окне — ей передают готовый список
``PaletteAction``, поэтому её легко расширять темами, сессиями и хоткеями.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import (
    QDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nemus.gui import i18n
from nemus.gui.theme import qss


@dataclass
class PaletteAction:
    """Одно действие палитры."""

    title: str
    run: Callable[[], None] = field(default=lambda: None)
    hint: str = ""
    keywords: str = ""

    def matches(self, needle: str) -> bool:
        if not needle:
            return True
        haystack = f"{self.title} {self.hint} {self.keywords}".lower()
        return all(part in haystack for part in needle.lower().split())


class CommandPalette(QDialog):
    """Немодальная по поведению, но модальная по фокусу палитра команд."""

    def __init__(self, actions: list[PaletteAction], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("CommandPalette")
        self.setWindowTitle(i18n.tr("palette.window"))
        self.setStyleSheet(qss())
        self.setMinimumSize(560, 420)
        self._actions = list(actions)
        self._shown: list[PaletteAction] = []
        self._chosen: PaletteAction | None = None

        title = QLabel(i18n.tr("palette.title"))
        title.setObjectName("HeaderLabel")
        self.filter = QLineEdit()
        self.filter.setPlaceholderText(i18n.tr("palette.placeholder"))
        self.filter.textChanged.connect(self._refresh)
        self.filter.returnPressed.connect(self._activate_current)
        self.filter.installEventFilter(self)

        self.list = QListWidget()
        self.list.setObjectName("PaletteList")
        self.list.itemActivated.connect(lambda _item: self._activate_current())
        self.list.itemClicked.connect(lambda _item: self._activate_current())

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        layout.addWidget(title)
        layout.addWidget(self.filter)
        layout.addWidget(self.list, 1)
        hint = QLabel(i18n.tr("palette.hint"))
        hint.setObjectName("SubLabel")
        layout.addWidget(hint)

        self._refresh("")
        self.filter.setFocus()

    # ---------------------------------------------------------------- выбор
    def chosen(self) -> PaletteAction | None:
        return self._chosen

    def _refresh(self, text: str) -> None:
        needle = (text or "").strip()
        self._shown = [action for action in self._actions if action.matches(needle)]
        self.list.clear()
        for action in self._shown:
            label = action.title
            if action.hint:
                label = f"{action.title}    ·  {action.hint}"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, action)
            self.list.addItem(item)
        if self._shown:
            self.list.setCurrentRow(0)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802, ANN001
        """↑/↓ водят выбор по списку, не уводя фокус из строки фильтра."""
        if obj is self.filter and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down) and self.list.count():
                row = self.list.currentRow()
                row += -1 if key == Qt.Key.Key_Up else 1
                self.list.setCurrentRow(max(0, min(row, self.list.count() - 1)))
                return True
        return super().eventFilter(obj, event)

    def _activate_current(self) -> None:
        item = self.list.currentItem()
        action = item.data(Qt.ItemDataRole.UserRole) if item else None
        if isinstance(action, PaletteAction):
            self._chosen = action
            self.accept()

    @classmethod
    def choose(
        cls, actions: list[PaletteAction], parent: QWidget | None = None
    ) -> PaletteAction | None:
        """Показывает палитру и возвращает выбранное действие (или None)."""
        dialog = cls(actions, parent)
        dialog.exec()
        action = dialog.chosen()
        dialog.deleteLater()
        return action


__all__ = ["CommandPalette", "PaletteAction"]
