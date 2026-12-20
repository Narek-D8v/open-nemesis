"""Упоминание файлов через ``@`` в поле ввода промпта.

Пользователь набирает ``@`` — под полем раскрывается список файлов рабочей
папки; ``@gui/main`` сужает его до ``gui/main_window.py``. Выбор подставляет
относительный путь, остальной текст промпта остаётся на месте. Это тот же
приём, что в opencode: файл попадает в контекст без ручного копирования пути.
"""

from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import QObject, Qt
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import QCompleter, QLineEdit

from nemus.gui.theme import ACCENT_PRIMARY, BG_ELEVATED, BORDER, ON_ACCENT, TEXT

#: служебные каталоги, которые не показываем в подсказке
_SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "node_modules",
    "venv",
    ".venv",
    "env",
    "dist",
    "build",
    ".idea",
    ".vscode",
}

#: сколько файлов индексируем максимум (подсказка не должна подвисать)
_MAX_FILES = 4000

_POPUP_QSS = f"""
QAbstractItemView {{
    background: {BG_ELEVATED};
    color: {TEXT};
    border: 1px solid {BORDER};
    border-radius: 10px;
    padding: 5px;
    outline: 0;
    selection-background-color: {ACCENT_PRIMARY};
}}
QAbstractItemView::item {{
    padding: 7px 10px;
    border-radius: 7px;
    color: {TEXT};
}}
QAbstractItemView::item:hover {{
    background: {BG_ELEVATED};
}}
QAbstractItemView::item:selected {{
    background: {ACCENT_PRIMARY};
    color: {ON_ACCENT};
}}
"""


class MentionSuggester(QObject):
    """Автодополнение ``@путь`` файлами рабочей папки."""

    def __init__(self, line_edit: QLineEdit, parent: QObject | None = None) -> None:
        super().__init__(parent or line_edit)
        self._edit = line_edit
        self._root: Path | None = None
        self._files: list[str] = []
        self._loaded = False

        self._model = QStandardItemModel(self)
        self._completer = QCompleter(self._model, self)
        self._completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self._completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self._completer.setMaxVisibleItems(10)
        self._completer.setWidget(line_edit)
        self._completer.activated[str].connect(self._on_activated)

        popup = self._completer.popup()
        popup.setStyleSheet(_POPUP_QSS)
        popup.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._popup_open = False

        line_edit.textEdited.connect(self._on_typed)

    # --------------------------------------------------------------- публичное
    def set_root(self, root: str | os.PathLike[str] | None) -> None:
        """Задаёт рабочую папку; список файлов перечитывается лениво."""
        self._root = Path(root) if root else None
        self._files = []
        self._loaded = False

    def popup_visible(self) -> bool:
        return self._popup_open

    def hide(self) -> None:
        self._popup_open = False
        self._completer.popup().hide()

    # ---------------------------------------------------------------- служебное
    def _ensure_files(self) -> list[str]:
        if self._loaded:
            return self._files
        self._loaded = True
        root = self._root
        if root is None or not root.exists():
            return self._files
        found: list[str] = []
        try:
            for current, dirs, names in os.walk(root):
                dirs[:] = [
                    item
                    for item in dirs
                    if item not in _SKIP_DIRS and not item.startswith(".")
                ]
                for name in names:
                    path = Path(current) / name
                    try:
                        relative = path.relative_to(root).as_posix()
                    except ValueError:
                        continue
                    found.append(relative)
                    if len(found) >= _MAX_FILES:
                        break
                if len(found) >= _MAX_FILES:
                    break
        except OSError:
            pass
        found.sort(key=str.lower)
        self._files = found
        return self._files

    def _mention_token(self) -> tuple[str, int]:
        """Возвращает ``(текст после @, позиция @)`` или ``("", -1)``."""
        text = self._edit.text()
        position = self._edit.cursorPosition()
        head = text[:position]
        index = head.rfind("@")
        if index < 0:
            return "", -1
        # @ должен начинать слово: «почта@дом» — не упоминание
        if index > 0 and not head[index - 1].isspace():
            return "", -1
        token = head[index + 1 :]
        if any(char.isspace() for char in token):
            return "", -1
        return token, index

    def _on_typed(self, _text: str) -> None:
        needle, position = self._mention_token()
        if position < 0:
            self.hide()
            return
        files = self._ensure_files()
        if not files:
            self.hide()
            return
        # модель перестраиваем по нужному суффиксу: QCompleter ищет по любому
        # вхождению, но список должен оставаться коротким
        needle_low = needle.lower()
        matches = [item for item in files if needle_low in item.lower()]
        matches.sort(key=lambda item: (not item.lower().startswith(needle_low), item.lower()))
        self._model.clear()
        for item in matches[:200]:
            self._model.appendRow(QStandardItem(item))
        if not matches:
            self.hide()
            return
        self._completer.setCompletionPrefix("")
        rect = self._edit.rect()
        rect.setWidth(self._edit.width())
        self._completer.complete(rect)
        popup = self._completer.popup()
        popup.setMinimumWidth(max(360, self._edit.width()))
        model = popup.model()
        self._popup_open = model is not None and model.rowCount() > 0
        if self._popup_open and model is not None:
            popup.setCurrentIndex(model.index(0, 0))

    def _on_activated(self, text: str) -> None:
        """Подставляет выбранный путь вместо набранного ``@...``."""
        if not text:
            return
        _, position = self._mention_token()
        current = self._edit.text()
        cursor = self._edit.cursorPosition()
        if position < 0:
            position = cursor
        head = current[:position]
        tail = current[cursor:].lstrip()
        insert = f"@{text} "
        new_text = f"{head}{insert}{tail}" if tail else head + insert
        self.hide()
        self._edit.setText(new_text)
        self._edit.setCursorPosition(len(head) + len(insert))
        self._edit.setFocus()


__all__ = ["MentionSuggester"]
