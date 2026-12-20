"""Диалог настроек модуля, собранный из ``module.yaml``.

Ядро и GUI не знают полей конкретного модуля: модуль объявляет ``settings``
(ключ, тип, default, подпись), а здесь из этого строится форма. Значения
складываются в ``modules.items.<id>.config`` теми же путями, что читает воркер.
"""

from __future__ import annotations

import copy
import os
import re
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from nemus.config import ModuleItemConfig
from nemus.core.modules.manifest import (
    ModuleManifest,
    ModuleSettingSpec,
    setting_get,
    setting_set,
)
from nemus.gui import i18n
from nemus.gui.theme import TEXT_DIM, qss

_HINT = f"color:{TEXT_DIM};font-size:12px;"

_INT_MIN = -(2**31)
_INT_MAX = 2**31 - 1
_AUTO_VALUES = {
    "default": None,
    "yes": True,
    "no": False,
}


def _type_default(spec: ModuleSettingSpec) -> Any:
    if spec.default is not None:
        return copy.deepcopy(spec.default)
    return {
        "bool": False,
        "int": 0,
        "float": 0.0,
        "list": [],
        "text": "",
    }.get(spec.type, "")


def _split_list(text: str) -> list[str]:
    return [
        item.strip()
        for item in re.split(r"[,;\n]+", str(text or ""))
        if item.strip()
    ]


def _path_key(path: str) -> str:
    """Ключ для сравнения путей без учёта регистра на Windows."""
    return os.path.normcase(os.path.abspath(path))


class _SettingSection(QWidget):
    """Сворачиваемая тема настроек: заголовок-кнопка и тело с полями."""

    def __init__(
        self,
        title: str,
        count: int,
        expanded: bool,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._title = title
        self._count = count

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self._toggle = QPushButton()
        self._toggle.setProperty("variant", "section")
        self._toggle.setCheckable(True)
        self._toggle.setChecked(expanded)
        self._toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        layout.addWidget(self._toggle)

        self._body = QWidget()
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(6, 0, 0, 0)
        self._body_layout.setSpacing(12)
        layout.addWidget(self._body)

        self._toggle.toggled.connect(self._apply)
        self._apply(expanded)

    def add(self, widget: QWidget) -> None:
        self._body_layout.addWidget(widget)

    def _apply(self, expanded: bool) -> None:
        self._body.setVisible(expanded)
        arrow = "▾" if expanded else "▸"
        self._toggle.setText(f"{arrow}  {self._title}  ·  {self._count}")


class _ElidedLabel(QLabel):
    """Подпись, которая сама сокращает длинный текст под свою ширину."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full_text = ""
        self.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.set_full_text(text)

    def set_full_text(self, text: str) -> None:
        self._full_text = text
        self._apply()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._apply()

    def _apply(self) -> None:
        width = max(0, self.width() - 2)
        text = self._full_text
        if width and self.fontMetrics().horizontalAdvance(text) > width:
            text = self.fontMetrics().elidedText(
                self._full_text, Qt.TextElideMode.ElideMiddle, width
            )
        super().setText(text)


class _FilesWidget(QWidget):
    """Список выбранных файлов карточками: добавить пачку и убрать любой.

    ``type: files`` в манифесте задаёт несколько схем, поэтому строка с
    путями через «;» не годится: не видно, что уже выбрано, и нельзя убрать
    один файл, не правя текст вручную. Здесь каждый путь — отдельная карточка
    с кнопкой «✕», а добавление идёт через обычный диалог файлов.
    """

    def __init__(
        self,
        spec: ModuleSettingSpec,
        value: Any,
        dialog: QWidget,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._dialog = dialog
        self._paths: list[str] = []
        self._last_dir = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(QLabel(spec.widget_label()))
        self._count = QLabel()
        self._count.setStyleSheet(_HINT)
        head.addWidget(self._count)
        head.addStretch(1)
        layout.addLayout(head)

        self._list_box = QWidget()
        self._list = QVBoxLayout(self._list_box)
        self._list.setContentsMargins(0, 0, 0, 0)
        self._list.setSpacing(6)
        layout.addWidget(self._list_box)

        footer = QHBoxLayout()
        footer.setSpacing(8)
        self._btn_add = QPushButton(i18n.tr("modules.files_add"))
        self._btn_add.setProperty("variant", "ghost")
        self._btn_add.clicked.connect(self._browse)
        footer.addWidget(self._btn_add)
        self._btn_clear = QPushButton(i18n.tr("modules.files_clear"))
        self._btn_clear.setProperty("variant", "ghost")
        self._btn_clear.clicked.connect(self.clear)
        footer.addWidget(self._btn_clear)
        footer.addStretch(1)
        layout.addLayout(footer)

        self.set_paths(value)

    # ------------------------------------------------------------------ api
    def paths(self) -> list[str]:
        return list(self._paths)

    def set_paths(self, value: Any) -> None:
        if isinstance(value, (list, tuple)):
            raw = [str(item) for item in value if str(item).strip()]
        elif value:
            raw = [item.strip() for item in str(value).split(";") if item.strip()]
        else:
            raw = []
        seen: set[str] = set()
        self._paths = []
        for path in raw:
            key = _path_key(path)
            if key in seen:
                continue
            seen.add(key)
            self._paths.append(path)
        self._rebuild()

    def clear(self) -> None:
        if not self._paths:
            return
        self._paths = []
        self._rebuild()

    # -------------------------------------------------------------- private
    def _rebuild(self) -> None:
        while self._list.count():
            item = self._list.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        if not self._paths:
            empty = QLabel(i18n.tr("modules.files_empty"))
            empty.setObjectName("FileCardEmpty")
            empty.setWordWrap(True)
            self._list.addWidget(empty)
        else:
            for path in self._paths:
                self._list.addWidget(self._card(path))

        self._count.setText(
            i18n.tr("modules.files_count", count=len(self._paths))
        )
        self._count.setVisible(bool(self._paths))
        self._btn_clear.setVisible(bool(self._paths))

    def _card(self, path: str) -> QWidget:
        card = QFrame()
        card.setObjectName("FileCard")
        card.setToolTip(path)
        row = QHBoxLayout(card)
        row.setContentsMargins(12, 8, 8, 8)
        row.setSpacing(10)

        info = QVBoxLayout()
        info.setSpacing(1)
        name = _ElidedLabel(os.path.basename(path) or path)
        name.setObjectName("FileCardTitle")
        info.addWidget(name)
        folder = _ElidedLabel(os.path.dirname(path) or ".")
        folder.setObjectName("FileCardPath")
        info.addWidget(folder)
        row.addLayout(info, 1)

        remove = QPushButton("✕")
        remove.setProperty("variant", "file-remove")
        remove.setToolTip(i18n.tr("modules.files_remove"))
        remove.setAccessibleName(i18n.tr("modules.files_remove"))
        remove.setCursor(Qt.CursorShape.PointingHandCursor)
        remove.setFixedSize(26, 26)
        remove.clicked.connect(
            lambda _checked=False, target=path: self._remove(target)
        )
        row.addWidget(remove)
        return card

    def _remove(self, path: str) -> None:
        key = _path_key(path)
        self._paths = [item for item in self._paths if _path_key(item) != key]
        self._rebuild()

    def _browse(self) -> None:
        start = self._last_dir
        if not start and self._paths:
            start = os.path.dirname(self._paths[-1])
        pattern = "Schematics (*.schem *.json *.litematic);;Все файлы (*)"
        chosen, _ = QFileDialog.getOpenFileNames(
            self._dialog,
            i18n.tr("modules.files_add"),
            start,
            pattern,
        )
        if not chosen:
            return
        seen = {_path_key(item) for item in self._paths}
        for path in chosen:
            key = _path_key(path)
            if key in seen:
                continue
            seen.add(key)
            self._paths.append(path)
        self._last_dir = os.path.dirname(chosen[-1])
        self._rebuild()


class ModuleSettingsDialog(QDialog):
    """Форма настроек одного модуля; ничего не пишет на диск сама."""

    def __init__(
        self,
        manifest: ModuleManifest,
        item: ModuleItemConfig | None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.manifest = manifest
        self.item = item or ModuleItemConfig()
        self.result_item: ModuleItemConfig | None = None
        self._widgets: list[tuple[ModuleSettingSpec, QWidget]] = []

        self.setWindowTitle(
            i18n.tr("modules.settings_title", name=manifest.name or manifest.id)
        )
        self.setStyleSheet(qss())
        self.resize(640, 620)
        self.setMinimumSize(520, 420)
        self._build()

    # ------------------------------------------------------------------ build
    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        title = QLabel(self.manifest.name or self.manifest.id)
        title.setObjectName("HeaderLabel")
        layout.addWidget(title)

        meta = QLabel(f"{self.manifest.id} · {self.manifest.version}")
        meta.setStyleSheet(_HINT)
        layout.addWidget(meta)

        if self.manifest.description:
            desc = QLabel(self.manifest.description)
            desc.setWordWrap(True)
            desc.setStyleSheet(_HINT)
            layout.addWidget(desc)

        sub = QLabel(i18n.tr("modules.settings_sub"))
        sub.setWordWrap(True)
        sub.setStyleSheet(_HINT)
        layout.addWidget(sub)

        body = QWidget()
        form = QVBoxLayout(body)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(14)

        self.chk_enabled = QCheckBox(i18n.tr("modules.enabled"))
        self.chk_enabled.setChecked(bool(self.item.enabled))
        form.addWidget(self.chk_enabled)

        auto_row = QVBoxLayout()
        auto_row.setSpacing(4)
        auto_label = QLabel(i18n.tr("modules.auto_start"))
        auto_row.addWidget(auto_label)
        self.cb_auto = QComboBox()
        self.cb_auto.addItem(i18n.tr("modules.auto_default"), "default")
        self.cb_auto.addItem(i18n.tr("modules.auto_yes"), "yes")
        self.cb_auto.addItem(i18n.tr("modules.auto_no"), "no")
        current = "default"
        if self.item.auto_start is True:
            current = "yes"
        elif self.item.auto_start is False:
            current = "no"
        index = self.cb_auto.findData(current)
        self.cb_auto.setCurrentIndex(max(0, index))
        auto_row.addWidget(self.cb_auto)
        auto_hint = QLabel(i18n.tr("modules.auto_hint"))
        auto_hint.setWordWrap(True)
        auto_hint.setStyleSheet(_HINT)
        auto_row.addWidget(auto_hint)
        form.addLayout(auto_row)

        settings = self.manifest.settings
        if settings:
            line = QFrame()
            line.setFrameShape(QFrame.Shape.HLine)
            line.setStyleSheet(f"color:{TEXT_DIM};")
            form.addWidget(line)
        sections = self._setting_sections()
        if sections:
            for index, (title, specs) in enumerate(sections):
                section = _SettingSection(
                    title, len(specs), expanded=index == 0
                )
                for spec in specs:
                    section.add(self._setting_widget(spec))
                form.addWidget(section)
        else:
            for spec in settings:
                form.addWidget(self._setting_widget(spec))
        if not settings:
            empty = QLabel(i18n.tr("modules.no_settings"))
            empty.setWordWrap(True)
            empty.setStyleSheet(_HINT)
            form.addWidget(empty)
        form.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.btn_reset = QPushButton(i18n.tr("modules.reset"))
        self.btn_reset.setProperty("variant", "ghost")
        self.btn_reset.clicked.connect(self._reset)
        cancel = QPushButton(i18n.tr("btn.cancel"))
        cancel.setProperty("variant", "ghost")
        cancel.clicked.connect(self.reject)
        save = QPushButton(i18n.tr("btn.save"))
        save.setProperty("variant", "primary")
        save.clicked.connect(self._accept)
        buttons.addWidget(self.btn_reset)
        buttons.addStretch(1)
        buttons.addWidget(cancel)
        buttons.addWidget(save)
        layout.addLayout(buttons)

    def _setting_sections(
        self,
    ) -> list[tuple[str, list[ModuleSettingSpec]]]:
        """Настройки по темам в объявленном порядке; без тем — пусто.

        Настройки без ``group`` попадают в последнюю секцию «Основные».
        """
        groups = self.manifest.settings_groups
        if not groups:
            return []
        buckets: dict[str, list[ModuleSettingSpec]] = {g.id: [] for g in groups}
        rest: list[ModuleSettingSpec] = []
        for spec in self.manifest.settings:
            if spec.group in buckets:
                buckets[spec.group].append(spec)
            else:
                rest.append(spec)
        sections = [
            (group.widget_label(), buckets[group.id])
            for group in groups
            if buckets[group.id]
        ]
        if rest:
            sections.append((i18n.tr("modules.group_main"), rest))
        return sections

    def _setting_widget(self, spec: ModuleSettingSpec) -> QWidget:
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        value = setting_get(
            self.item.config, spec.key, _type_default(spec)
        )
        widget: QWidget
        if spec.type == "files":
            widget = _FilesWidget(spec, value, self)
            layout.addWidget(widget)
        elif spec.type == "file":
            widget = self._file_widget(spec, value)
            layout.addWidget(widget)
        elif spec.type == "bool":
            widget = QCheckBox(spec.widget_label())
            widget.setChecked(bool(value))
            layout.addWidget(widget)
        else:
            label = QLabel(spec.widget_label())
            layout.addWidget(label)
            widget = self._input_widget(spec)
            self._set_value(spec, widget, value)
            layout.addWidget(widget)

        if spec.description:
            hint = QLabel(spec.description)
            hint.setWordWrap(True)
            hint.setStyleSheet(_HINT)
            layout.addWidget(hint)
        self._widgets.append((spec, widget))
        return box

    def _file_widget(self, spec: ModuleSettingSpec, value: Any) -> QWidget:
        """Выбор одного файла через диалог.

        Путь хранится в конфиге модуля: воркер читает его как обычно, GUI не
        копирует файлы в проект — пользователь сам выбирает их.
        """
        box = QWidget()
        row = QHBoxLayout(box)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        edit = QLineEdit()
        if isinstance(value, (list, tuple)):
            edit.setText("; ".join(str(item) for item in value if item))
        elif value:
            edit.setText(str(value))
        row.addWidget(edit, 1)
        button = QPushButton(i18n.tr("modules.browse"))
        button.setProperty("variant", "ghost")

        def browse() -> None:
            pattern = "Schematics (*.schem *.json *.litematic);;Все файлы (*)"
            start = edit.text().split(";")[0].strip()
            chosen, _ = QFileDialog.getOpenFileName(
                self, i18n.tr("modules.browse"), start, pattern
            )
            if chosen:
                edit.setText(chosen)

        button.clicked.connect(browse)
        row.addWidget(button)
        return box

    def _input_widget(self, spec: ModuleSettingSpec) -> QWidget:
        if spec.type == "select":
            combo = QComboBox()
            for option in spec.options:
                text = option.label or str(option.value)
                combo.addItem(text, option.value)
            return combo
        if spec.type == "int":
            spin = QSpinBox()
            spin.setRange(
                _INT_MIN if spec.min is None else int(spec.min),
                _INT_MAX if spec.max is None else int(spec.max),
            )
            if spec.step:
                spin.setSingleStep(max(1, int(spec.step)))
            return spin
        if spec.type == "float":
            spin = QDoubleSpinBox()
            spin.setDecimals(3 if (spec.step or 0) < 0.01 else 2)
            spin.setRange(
                float("-1e9") if spec.min is None else float(spec.min),
                float("1e9") if spec.max is None else float(spec.max),
            )
            spin.setSingleStep(float(spec.step or 0.1))
            return spin
        if spec.type == "text":
            edit = QPlainTextEdit()
            edit.setFixedHeight(90)
            if spec.placeholder:
                edit.setPlaceholderText(spec.placeholder)
            return edit
        edit = QLineEdit()
        if spec.placeholder:
            edit.setPlaceholderText(spec.placeholder)
        if spec.secret:
            edit.setEchoMode(QLineEdit.EchoMode.Password)
        if spec.type == "list":
            edit.setPlaceholderText(i18n.tr("modules.list_placeholder"))
        return edit

    @staticmethod
    def _set_value(spec: ModuleSettingSpec, widget: QWidget, value: Any) -> None:
        if spec.type == "bool":
            assert isinstance(widget, QCheckBox)
            widget.setChecked(bool(value))
        elif spec.type == "select":
            assert isinstance(widget, QComboBox)
            index = widget.findData(value)
            if index < 0:
                widget.addItem(str(value), value)
                index = widget.count() - 1
            widget.setCurrentIndex(index)
        elif spec.type == "int":
            assert isinstance(widget, QSpinBox)
            try:
                widget.setValue(int(value))
            except (TypeError, ValueError):
                widget.setValue(0)
        elif spec.type == "float":
            assert isinstance(widget, QDoubleSpinBox)
            try:
                widget.setValue(float(value))
            except (TypeError, ValueError):
                widget.setValue(0.0)
        elif spec.type == "text":
            assert isinstance(widget, QPlainTextEdit)
            widget.setPlainText(str(value or ""))
        elif spec.type == "files":
            assert isinstance(widget, _FilesWidget)
            widget.set_paths(value)
        elif spec.type == "file":
            edits = widget.findChildren(QLineEdit)
            if not edits:
                return
            if isinstance(value, (list, tuple)):
                edits[0].setText("; ".join(str(item) for item in value if item))
            else:
                edits[0].setText(str(value or ""))
        else:
            assert isinstance(widget, QLineEdit)
            if spec.type == "list" and isinstance(value, (list, tuple)):
                widget.setText(", ".join(str(item) for item in value))
            else:
                widget.setText(str(value or ""))

    @staticmethod
    def _read_value(spec: ModuleSettingSpec, widget: QWidget) -> Any:
        if spec.type == "bool":
            assert isinstance(widget, QCheckBox)
            return widget.isChecked()
        if spec.type == "select":
            assert isinstance(widget, QComboBox)
            return widget.currentData()
        if spec.type == "int":
            assert isinstance(widget, QSpinBox)
            return widget.value()
        if spec.type == "float":
            assert isinstance(widget, QDoubleSpinBox)
            return widget.value()
        if spec.type == "text":
            assert isinstance(widget, QPlainTextEdit)
            return widget.toPlainText().strip()
        if spec.type == "files":
            assert isinstance(widget, _FilesWidget)
            return widget.paths()
        if spec.type == "file":
            # В диалоге создаётся контейнер с QLineEdit внутри.
            edits = widget.findChildren(QLineEdit)
            text = edits[0].text().strip() if edits else ""
            items = [item.strip() for item in text.split(";") if item.strip()]
            return items[0] if items else ""
        assert isinstance(widget, QLineEdit)
        text = widget.text().strip()
        return _split_list(text) if spec.type == "list" else text

    # ---------------------------------------------------------------- actions
    def _reset(self) -> None:
        for spec, widget in self._widgets:
            self._set_value(spec, widget, _type_default(spec))

    def _accept(self) -> None:
        config = copy.deepcopy(dict(self.item.config))
        for spec, widget in self._widgets:
            setting_set(config, spec.key, self._read_value(spec, widget))
        auto = _AUTO_VALUES.get(str(self.cb_auto.currentData()), None)
        self.result_item = ModuleItemConfig(
            enabled=self.chk_enabled.isChecked(),
            auto_start=auto,
            config=config,
        )
        self.accept()


__all__ = ["ModuleSettingsDialog"]
