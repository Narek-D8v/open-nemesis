"""Визуальный редактор команд (сценариев): граф узлов «триггер → действие».

Слева — список команд по группам с поиском, в центре — холст с карточками-
узлами и связями, справа — свойства выбранного узла. Связь создаётся
перетаскиванием от выходного кружка узла к другому узлу. Всё сохраняется в
``data/scenarios.json`` через :class:`~nemus.core.scenarios.ScenarioEngine`.
"""

from __future__ import annotations

import copy
import json
import math
import time
from typing import Any, Callable

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPainterPathStroker,
    QPen,
    QPolygonF,
    QShortcut,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGraphicsEllipseItem,
    QGraphicsItem,
    QGraphicsPathItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from nemus.core.scenarios import (
    CATEGORIES,
    CONCURRENCY_MODES,
    MAX_RULE_DEPTH,
    NODE_SPECS,
    RULE_CHECKS,
    ScenarioEngine,
    ScenarioImportError,
    new_node,
    node_category_color_key,
    node_summary,
    node_outputs,
    validate_scenario,
)
from nemus.gui.widgets import command_guide as guide
from nemus.gui import i18n
from nemus.gui.theme import (
    ACCENT_DANGER,
    ACCENT_PRIMARY,
    ACCENT_SECONDARY,
    ACCENT_SUCCESS,
    BG,
    BG_ELEVATED,
    BORDER,
    BORDER_LIGHT,
    BORDER_STRONG,
    TEXT,
    TEXT_DIM,
    TEXT_DIMMER,
)

#: размеры карточки узла
NODE_W = 220.0
NODE_H = 64.0
HEADER_H = 28.0
PORT_R = 7.0
GRID_STEP = 28

_CATEGORY_COLORS = {
    "trigger": ACCENT_PRIMARY,
    "flow": ACCENT_SECONDARY,
    "action": ACCENT_SUCCESS,
}


def _elide(text: str, limit: int = 30) -> str:
    one_line = " ".join(str(text).split())
    return one_line if len(one_line) <= limit else one_line[: limit - 1] + "…"


def _tr_or(key: str, fallback: str, **params: Any) -> str:
    text = i18n.tr(key, **params)
    if text == key:
        return fallback.format(**params) if params else fallback
    return text


def _node_title(kind: str) -> str:
    spec = NODE_SPECS.get(kind) or {}
    return _tr_or(f"commands.node.{kind}", str(spec.get("title") or kind))


def _field_label(kind: str, field: str) -> str:
    spec = NODE_SPECS.get(kind) or {}
    for field_spec in spec.get("fields") or []:
        if field_spec.get("name") == field:
            return _tr_or(
                f"commands.field.{kind}.{field}",
                str(field_spec.get("label") or field),
            )
    return field


def _option_label(field: str, value: str) -> str:
    return _tr_or(f"commands.opt.{field}.{value}", guide.OPTION_LABELS.get(value, str(value)))


def _category_label(category: str, fallback: str) -> str:
    return _tr_or(f"commands.cat.{category}", fallback)


def _category_color(kind: str) -> str:
    return _CATEGORY_COLORS.get(node_category_color_key(kind), ACCENT_PRIMARY)


def _node_height(node: dict[str, Any]) -> float:
    """Высота карточки: у узлов с несколькими выходами она больше, подписи не слипаются."""
    count = len(node_outputs(node))
    if count <= 1:
        return NODE_H
    return max(NODE_H, float(HEADER_H + 12 + (count - 1) * 18 + 14))


def _port_label(port_name: str) -> str:
    if port_name.startswith("case_"):
        return port_name.split("_", 1)[1]
    return _tr_or(f"commands.port.{port_name}", port_name)


def _summary(kind: str, params: dict[str, Any]) -> str:
    """Короткая подпись узла на карточке, переведённая через i18n."""
    p = params or {}
    if kind == "trigger_phrase":
        return _tr_or("commands.sum.phrase", "«{text}»", text=p.get("text") or "—")
    if kind == "trigger_hotkey":
        return str(p.get("keys") or "—")
    if kind == "trigger_schedule":
        if p.get("schedule") == "interval":
            return _tr_or(
                "commands.sum.schedule_interval",
                "каждые {n} мин",
                n=p.get("every_minutes"),
            )
        return _tr_or(
            "commands.sum.schedule_daily",
            "ежедневно в {at}",
            at=p.get("at") or "—",
        )
    if kind == "trigger_manual":
        return _tr_or("commands.sum.manual", "запуск кнопкой")
    if kind == "trigger_startup":
        return _tr_or("commands.sum.startup", "при запуске Немуси")
    if kind == "condition_group":
        op = _tr_or(
            "commands.opt.groupop.any" if p.get("op") == "any" else "commands.opt.groupop.all",
            "ИЛИ" if p.get("op") == "any" else "И",
        )
        return _tr_or(
            "commands.sum.cond_group",
            "правил: {n} ({op})",
            n=len(p.get("rules") or []),
            op=op,
        )
    if kind == "switch":
        return _tr_or(
            "commands.sum.switch", "выбор: {value}", value=p.get("value") or "—"
        )
    if kind == "loop":
        return _tr_or(
            "commands.sum.loop", "повторить {n} раз", n=p.get("times")
        )
    if kind == "try_catch":
        return _tr_or("commands.sum.try_catch", "попытка / перехват")
    if kind == "action_stop":
        return _tr_or("commands.sum.stop", "остановить команду")
    if kind == "condition":
        check = p.get("check")
        if check == "process_running":
            return _tr_or(
                "commands.sum.cond_process", "процесс: {value}", value=p.get("value") or "—"
            )
        if check == "file_exists":
            return _tr_or(
                "commands.sum.cond_file", "файл: {value}", value=p.get("value") or "—"
            )
        if check == "file_contains":
            return _tr_or(
                "commands.sum.cond_file_contains",
                "файл {value} содержит {expected}",
                value=p.get("value") or "—",
                expected=p.get("expected") or "—",
            )
        if check == "time_between":
            return _tr_or(
                "commands.sum.cond_time",
                "время {start}–{end}",
                start=p.get("start") or "—",
                end=p.get("end") or "—",
            )
        if check == "weekday":
            return _tr_or(
                "commands.sum.cond_weekday",
                "день недели: {value}",
                value=p.get("value") or "—",
            )
        if check == "window_title":
            return _tr_or(
                "commands.sum.cond_window", "окно: {value}", value=p.get("value") or "—"
            )
        if check == "variable_equals":
            return _tr_or(
                "commands.sum.cond_var",
                "{value} = {expected}",
                value=p.get("value") or "—",
                expected=p.get("expected") or "—",
            )
        return str(check or "—")
    if kind == "delay":
        return _tr_or(
            "commands.sum.delay", "подождать {n} с", n=p.get("seconds")
        )
    if kind == "note":
        return str(p.get("text") or "—")
    if kind == "action_open_url":
        return str(p.get("url") or "—")
    if kind in ("action_notify", "action_speak", "action_type_text"):
        return str(p.get("text") or "—")
    if kind == "action_run_tool":
        return f"{p.get('tool') or '—'} {p.get('args') or ''}".strip()
    if kind == "action_set_variable":
        return _tr_or(
            "commands.sum.set_var",
            "{name} = {value}",
            name=p.get("name") or "—",
            value=p.get("value") or "—",
        )
    if kind == "action_press_key":
        return str(p.get("keys") or "—")
    if kind == "action_run_scenario":
        return _tr_or(
            "commands.sum.run_scenario",
            "запустить «{name}»",
            name=p.get("scenario") or "—",
        )
    if kind == "action_open_path":
        return str(p.get("path") or "—")
    if kind == "action_append_file":
        return _tr_or(
            "commands.sum.append_file",
            "записать в {path}",
            path=p.get("path") or "—",
        )
    return node_summary(kind, p)


#: какие поля нужны правилу в зависимости от типа проверки
_RULE_FIELDS = {
    "process_running": ("value",),
    "file_exists": ("value",),
    "window_title": ("value",),
    "weekday": ("value",),
    "file_contains": ("value", "expected"),
    "variable_equals": ("value", "expected"),
    "variable_contains": ("value", "expected"),
    "number_greater": ("value", "expected"),
    "number_less": ("value", "expected"),
    "time_between": ("start", "end"),
}


def _compact_combo(combo: QComboBox) -> QComboBox:
    """Длинные варианты не должны распирать узкую панель."""
    combo.setSizeAdjustPolicy(
        QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
    )
    combo.setMinimumContentsLength(8)
    return combo


class _InspectorLayout(QVBoxLayout):
    """Колонка «подпись над полем» с тем же addRow, что у QFormLayout."""

    def addRow(self, first: QWidget | str, field: QWidget | None = None) -> None:  # noqa: N802
        if isinstance(first, str):
            first = QLabel(first)
        if isinstance(first, QLabel):
            first.setWordWrap(True)
        self.addWidget(first)
        if field is not None:
            if isinstance(field, QComboBox):
                _compact_combo(field)
            self.addWidget(field)


_STYLE = f"""
QDialog {{ background: {BG}; color: {TEXT}; }}
QLabel, QCheckBox {{ color: {TEXT}; background: transparent; }}
QLabel#HeaderLabel {{ font-size: 18px; font-weight: 700; }}
QLabel#SectionLabel {{ font-size: 14px; font-weight: 700; }}
QLabel#SubLabel {{ color: {TEXT_DIM}; }}
QWidget#InspectorBody, QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; }}
QFrame#Card {{ background: {BG_ELEVATED}; border: 1px solid {BORDER}; border-radius: 10px; }}
QLineEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
    background: {BG}; color: {TEXT}; border: 1px solid {BORDER_LIGHT};
    border-radius: 8px; padding: 5px 8px; selection-background-color: {ACCENT_PRIMARY}; }}
QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{
    border-color: {ACCENT_PRIMARY}; }}
QComboBox QAbstractItemView, QMenu {{
    background: {BG_ELEVATED}; color: {TEXT}; border: 1px solid {BORDER_STRONG}; padding: 4px; }}
QMenu::item {{ padding: 6px 22px; border-radius: 6px; }}
QMenu::item:selected {{ background: {BORDER_STRONG}; }}
QPushButton {{ background: {BG_ELEVATED}; color: {TEXT}; border: 1px solid {BORDER_LIGHT};
    border-radius: 8px; padding: 6px 12px; }}
QPushButton:hover {{ border-color: {ACCENT_PRIMARY}; }}
QPushButton:pressed {{ background: {BORDER}; }}
QPushButton:disabled {{ color: {TEXT_DIMMER}; border-color: {BORDER}; }}
QPushButton[variant="primary"] {{ background: {ACCENT_PRIMARY}; color: {BG};
    border-color: {ACCENT_PRIMARY}; font-weight: 700; padding: 6px 20px; }}
QListWidget {{ background: {BG_ELEVATED}; color: {TEXT}; border: 1px solid {BORDER};
    border-radius: 10px; padding: 4px; outline: 0; }}
QListWidget::item {{ padding: 7px 6px; border-radius: 6px; }}
QListWidget::item:hover {{ background: {BORDER}; }}
QListWidget::item:selected {{ background: {BORDER_STRONG}; color: {TEXT}; }}
QSplitter::handle {{ background: transparent; }}
QCheckBox::indicator {{ width: 14px; height: 14px; border: 1px solid {BORDER_STRONG};
    border-radius: 4px; background: {BG}; }}
QCheckBox::indicator:checked {{ background: {ACCENT_PRIMARY}; border-color: {ACCENT_PRIMARY}; }}
QAbstractScrollArea::corner {{ background: transparent; border: none; }}
QScrollBar:vertical {{ background: transparent; width: 10px; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; }}
QScrollBar::handle {{ background: {BORDER_STRONG}; border-radius: 4px; min-height: 30px; min-width: 30px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
"""


class _NodePalette(QDialog):
    """Быстрое добавление узла: набрал часть названия, нажал Enter."""

    def __init__(self, parent: QWidget, kinds: list[str]) -> None:
        super().__init__(parent, Qt.WindowType.Popup)
        self.kind: str | None = None
        self.resize(280, 320)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        self.edit = QLineEdit()
        self.edit.setPlaceholderText(_tr_or("commands.palette_search", "Найти узел…"))
        self.list = QListWidget()
        layout.addWidget(self.edit)
        layout.addWidget(self.list, 1)
        self.about = QLabel()
        self.about.setWordWrap(True)
        self.about.setObjectName("SubLabel")
        self.about.setMinimumHeight(48)
        layout.addWidget(self.about)
        self.list.currentItemChanged.connect(
            lambda item, _old: self.about.setText(
                guide.NODE_HELP.get(item.data(Qt.ItemDataRole.UserRole), "") if item else ""
            )
        )
        for kind in kinds:
            item = QListWidgetItem(_node_title(kind))
            item.setData(Qt.ItemDataRole.UserRole, kind)
            item.setForeground(QColor(_category_color(kind)))
            self.list.addItem(item)
        self.list.setCurrentRow(0)
        self.edit.textChanged.connect(self._filter)
        self.edit.installEventFilter(self)
        self.list.itemClicked.connect(self._choose)
        self.list.itemActivated.connect(self._choose)
        self.edit.setFocus()

    def _filter(self, text: str) -> None:
        query = text.strip().casefold()
        first = None
        for row in range(self.list.count()):
            item = self.list.item(row)
            help_text = guide.NODE_HELP.get(item.data(Qt.ItemDataRole.UserRole), "")
            hidden = query not in f"{item.text()} {help_text}".casefold()
            item.setHidden(hidden)
            if not hidden and first is None:
                first = item
        self.list.setCurrentItem(first)

    def _choose(self, item: QListWidgetItem | None) -> None:
        if item is not None and not item.isHidden():
            self.kind = item.data(Qt.ItemDataRole.UserRole)
            self.accept()

    def eventFilter(self, obj: Any, event: Any) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._choose(self.list.currentItem())
                return True
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
                rows = [r for r in range(self.list.count()) if not self.list.item(r).isHidden()]
                if rows:
                    now = self.list.currentRow()
                    index = rows.index(now) if now in rows else 0
                    step = 1 if key == Qt.Key.Key_Down else -1
                    self.list.setCurrentRow(rows[(index + step) % len(rows)])
                return True
        return super().eventFilter(obj, event)


class PortItem(QGraphicsEllipseItem):
    """Кружок-разъём на карточке: вход слева, выход справа."""

    def __init__(self, node_item: "NodeItem", port_name: str, is_output: bool) -> None:
        super().__init__(-PORT_R, -PORT_R, PORT_R * 2, PORT_R * 2, node_item)
        self.node_item = node_item
        self.port_name = port_name
        self.is_output = is_output
        self.setZValue(3)
        self.setAcceptHoverEvents(True)
        if is_output:
            color = (
                ACCENT_SUCCESS
                if port_name == "true"
                else ACCENT_DANGER
                if port_name == "false"
                else ACCENT_PRIMARY
            )
            self.setCursor(Qt.CursorShape.CrossCursor)
            self.setToolTip(
                i18n.tr("commands.port_tip_out") + f" ({_port_label(port_name)})"
            )
        else:
            color = BORDER_STRONG
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.setToolTip(i18n.tr("commands.port_tip_in"))
        self.setBrush(QBrush(QColor(BG)))
        self.setPen(QPen(QColor(color), 2))

    def hoverEnterEvent(self, event: Any) -> None:  # noqa: N802
        self.setBrush(QBrush(QColor(self.pen().color())))
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event: Any) -> None:  # noqa: N802
        self.setBrush(QBrush(QColor(BG)))
        super().hoverLeaveEvent(event)


class NodeItem(QGraphicsItem):
    """Карточка узла на холсте: заголовок, краткая суть, разъёмы."""

    def __init__(self, scene_ref: "NodeScene", node: dict[str, Any]) -> None:
        super().__init__()
        self.scene_ref = scene_ref
        self.node = node
        self.setFlags(
            QGraphicsItem.GraphicsItemFlag.ItemIsMovable
            | QGraphicsItem.GraphicsItemFlag.ItemIsSelectable
            | QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )
        self.setZValue(2)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.has_error = False
        self.active = False
        self.drop_target = False
        self.card_h = _node_height(node)
        self.input_port = PortItem(self, "", False)
        outputs = node_outputs(node)
        self.output_ports: dict[str, PortItem] = {
            name: PortItem(self, name, True) for name in outputs
        }
        self.layout_ports()

    def layout_ports(self) -> None:
        self.card_h = _node_height(self.node)
        self.input_port.setPos(0, self.card_h / 2)
        outs = list(self.output_ports.values())
        count = len(outs)
        if count == 1:
            outs[0].setPos(NODE_W, self.card_h / 2)
            return
        for index, port in enumerate(outs):
            port.setPos(NODE_W, HEADER_H + 14.0 + index * 18.0)

    def sync_outputs(self) -> None:
        """Пересоздаёт выходные разъёмы (у Switch число вариантов меняется)."""
        outputs = node_outputs(self.node)
        if outputs == list(self.output_ports.keys()):
            return
        for port in self.output_ports.values():
            port.setParentItem(None)
            if port.scene() is self.scene_ref:
                self.scene_ref.removeItem(port)
        self.output_ports = {
            name: PortItem(self, name, True) for name in outputs
        }
        self.prepareGeometryChange()
        self.layout_ports()
        self.scene_ref.refresh_edges()

    def boundingRect(self) -> QRectF:  # noqa: N802
        return QRectF(-PORT_R - 1, -1, NODE_W + (PORT_R + 1) * 2, self.card_h + 7)

    def paint(self, painter: QPainter, option: Any, widget: Any = None) -> None:
        kind = self.node["kind"]
        params = self.node.get("params") or {}
        color = _category_color(kind)
        rect = QRectF(0, 0, NODE_W, self.card_h)
        card = QPainterPath()
        card.addRoundedRect(rect, 12, 12)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        shadow = QPainterPath()
        shadow.addRoundedRect(rect.translated(0, 4), 12, 12)
        painter.fillPath(shadow, QColor(0, 0, 0, 70))
        painter.fillPath(card, QColor(BG_ELEVATED))
        self.setToolTip(f"{_node_title(kind)}\n{_summary(kind, params)}".strip())
        # шапка в цвете категории
        painter.save()
        painter.setClipPath(card)
        header_fill = QColor(color)
        header_fill.setAlpha(42)
        painter.fillRect(QRectF(0, 0, NODE_W, HEADER_H), header_fill)
        painter.restore()
        painter.setPen(QPen(QColor(color), 1.4))
        painter.drawLine(QPointF(0, HEADER_H), QPointF(NODE_W, HEADER_H))
        if self.active:
            border = QColor(ACCENT_SUCCESS)
        elif self.has_error:
            border = QColor(ACCENT_DANGER)
        elif self.drop_target:
            border = QColor(ACCENT_SUCCESS)
        else:
            border = QColor(ACCENT_PRIMARY if self.isSelected() else BORDER_LIGHT)
        painter.setPen(
            QPen(
                border,
                2.8
                if self.active
                else 2.4
                if (self.isSelected() or self.has_error or self.drop_target)
                else 1.0,
            )
        )
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(card)

        # весь текст рисуем только внутри карточки — наружу не вылезет
        painter.save()
        painter.setClipPath(card)
        font = QFont(painter.font())
        font.setPixelSize(13)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor(TEXT))
        title_rect = QRectF(12, 0, NODE_W - 24, HEADER_H)
        painter.drawText(
            title_rect,
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            painter.fontMetrics().elidedText(
                _node_title(kind),
                Qt.TextElideMode.ElideRight,
                int(title_rect.width()),
            ),
        )
        font.setBold(False)
        font.setPixelSize(12)
        painter.setFont(font)
        painter.setPen(QColor(TEXT_DIM))
        multi = len(self.output_ports) > 1
        summary_rect = QRectF(
            12, HEADER_H, NODE_W - (110 if multi else 24), self.card_h - HEADER_H
        )
        painter.drawText(
            summary_rect,
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            painter.fontMetrics().elidedText(
                " ".join(_summary(kind, params).split()),
                Qt.TextElideMode.ElideRight,
                int(summary_rect.width()),
            ),
        )
        if multi:
            small = QFont(font)
            small.setPixelSize(10)
            painter.setFont(small)
            for name, port in self.output_ports.items():
                if name in ("true", "false"):
                    color = ACCENT_SUCCESS if name == "true" else ACCENT_DANGER
                else:
                    color = TEXT_DIM
                painter.setPen(QColor(color))
                port_rect = QRectF(NODE_W - 92, port.pos().y() - 7, 80, 14)
                painter.drawText(
                    port_rect,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    painter.fontMetrics().elidedText(
                        _port_label(name),
                        Qt.TextElideMode.ElideRight,
                        int(port_rect.width()),
                    ),
                )
        painter.restore()

    def itemChange(self, change: QGraphicsItem.GraphicsItemChange, value: Any) -> Any:
        if (
            change == QGraphicsItem.GraphicsItemChange.ItemPositionChange
            and self.scene_ref.mouseGrabberItem() is not None
        ):
            step = GRID_STEP / 2
            return QPointF(round(value.x() / step) * step, round(value.y() / step) * step)
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            self.node["x"] = round(float(self.pos().x()), 1)
            self.node["y"] = round(float(self.pos().y()), 1)
            self.scene_ref.refresh_edges()
        return super().itemChange(change, value)


class EdgeItem(QGraphicsPathItem):
    """Связь между узлами: кривая Безье со стрелкой на конце."""

    def __init__(self, scene_ref: "NodeScene", edge: dict[str, str]) -> None:
        super().__init__()
        self.scene_ref = scene_ref
        self.edge = edge
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
        self.setZValue(1)
        self.setBrush(Qt.BrushStyle.NoBrush)
        self.update_path()

    def update_path(self) -> None:
        src = self.scene_ref.node_items.get(self.edge["from"])
        dst = self.scene_ref.node_items.get(self.edge["to"])
        if src is None or dst is None:
            self.setPath(QPainterPath())
            return
        port_name = self.edge.get("port") or "out"
        out_port = src.output_ports.get(port_name)
        if out_port is None:
            out_port = next(iter(src.output_ports.values()))
        start = out_port.scenePos()
        end = dst.input_port.scenePos()
        dx = max(70.0, abs(end.x() - start.x()) * 0.5)
        path = QPainterPath(start)
        path.cubicTo(
            start + QPointF(dx, 0),
            end - QPointF(dx, 0),
            end,
        )
        self.setPath(path)

    def shape(self) -> QPainterPath:
        stroker = QPainterPathStroker()
        stroker.setWidth(14)
        return stroker.createStroke(self.path())

    def paint(self, painter: QPainter, option: Any, widget: Any = None) -> None:
        if self.path().isEmpty():
            return
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        selected = self.isSelected()
        color = QColor(ACCENT_PRIMARY if selected else TEXT_DIMMER)
        painter.setPen(QPen(color, 2.6 if selected else 2.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(self.path())
        end = self.path().pointAtPercent(1.0)
        before = self.path().pointAtPercent(0.95)
        angle = math.atan2(end.y() - before.y(), end.x() - before.x())
        size = 9.0
        left = end - QPointF(
            math.cos(angle - 0.45) * size, math.sin(angle - 0.45) * size
        )
        right = end - QPointF(
            math.cos(angle + 0.45) * size, math.sin(angle + 0.45) * size
        )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(color))
        painter.drawPolygon(QPolygonF([end, left, right]))


class NodeScene(QGraphicsScene):
    """Холст редактора: загрузка сценария, связи перетаскиванием, удаление."""

    def __init__(self, dialog: "CommandEditorDialog") -> None:
        super().__init__(dialog)
        self.dialog = dialog
        self.setSceneRect(-4000, -4000, 8000, 8000)
        self.scenario: dict[str, Any] | None = None
        self.node_items: dict[str, NodeItem] = {}
        self.edge_items: list[EdgeItem] = []
        self._connecting: dict[str, Any] | None = None
        self._move_snapshot: dict[str, Any] | None = None
        self.selectionChanged.connect(self.dialog._on_selection_changed)

    # --------------------------------------------------------------- загрузка
    def load(self, scenario: dict[str, Any] | None) -> None:
        self.clear()
        self.node_items = {}
        self.edge_items = []
        self._connecting = None
        self._move_snapshot = None
        self.scenario = scenario
        if scenario is None:
            return
        for node in scenario["nodes"]:
            item = NodeItem(self, node)
            item.setPos(float(node.get("x", 0.0)), float(node.get("y", 0.0)))
            self.addItem(item)
            self.node_items[node["id"]] = item
        for edge in scenario["edges"]:
            item = EdgeItem(self, edge)
            self.addItem(item)
            self.edge_items.append(item)
        for edge_item in self.edge_items:
            edge_item.update_path()

    def refresh_edges(self) -> None:
        for edge_item in self.edge_items:
            edge_item.update_path()

    # ---------------------------------------------------------------- операции
    def add_node(
        self, kind: str, x: float, y: float, *, record_undo: bool = True
    ) -> NodeItem | None:
        if self.scenario is None:
            return None
        if record_undo:
            self.dialog._push_undo()
        node = new_node(kind, x, y)
        self.scenario["nodes"].append(node)
        item = NodeItem(self, node)
        item.setPos(x, y)
        self.addItem(item)
        self.node_items[node["id"]] = item
        self.clearSelection()
        item.setSelected(True)
        self.dialog._schedule_persist()
        return item

    def delete_selected(self) -> None:
        if self.scenario is None:
            return
        nodes = [
            item for item in self.selectedItems() if isinstance(item, NodeItem)
        ]
        edges = [
            item for item in self.selectedItems() if isinstance(item, EdgeItem)
        ]
        if not nodes and not edges:
            return
        self.dialog._push_undo()
        dead_ids = {item.node["id"] for item in nodes}
        dead_edges = {id(item.edge) for item in edges}
        for item in nodes:
            self.scenario["nodes"] = [
                node for node in self.scenario["nodes"] if node["id"] not in dead_ids
            ]
            self.scenario["edges"] = [
                edge
                for edge in self.scenario["edges"]
                if edge["from"] not in dead_ids and edge["to"] not in dead_ids
            ]
            self.node_items.pop(item.node["id"], None)
            self.removeItem(item)
        for item in edges:
            self.scenario["edges"] = [
                edge for edge in self.scenario["edges"] if id(edge) not in dead_edges
            ]
            self.removeItem(item)
        keep: list[EdgeItem] = []
        for item in self.edge_items:
            if (
                id(item.edge) in dead_edges
                or item.edge["from"] in dead_ids
                or item.edge["to"] in dead_ids
            ):
                # связь осталась на холсте картинкой — снимаем её с холста
                if item.scene() is self:
                    self.removeItem(item)
            else:
                keep.append(item)
        self.edge_items = keep
        self.refresh_edges()
        self.dialog._schedule_persist()
        self.dialog._on_selection_changed()

    def prune_stale_edges(self, node_id: str, allowed: list[str]) -> None:
        """Убирает связи из Switch в варианты, которых больше нет."""
        if self.scenario is None:
            return
        dead = [
            item
            for item in self.edge_items
            if item.edge["from"] == node_id
            and (item.edge.get("port") or "")
            and (item.edge.get("port") or "") not in allowed
        ]
        if not dead:
            return
        dead_items = set(id(item) for item in dead)
        dead_edges = {id(item.edge) for item in dead}
        self.scenario["edges"] = [
            edge for edge in self.scenario["edges"] if id(edge) not in dead_edges
        ]
        for item in dead:
            self.removeItem(item)
        self.edge_items = [
            item for item in self.edge_items if id(item) not in dead_items
        ]
        self.dialog._schedule_persist()

    def delete_edge_item(self, edge_item: EdgeItem) -> None:
        if self.scenario is None:
            return
        self.dialog._push_undo()
        dead = id(edge_item.edge)
        self.scenario["edges"] = [
            edge for edge in self.scenario["edges"] if id(edge) != dead
        ]
        self.edge_items = [
            item for item in self.edge_items if id(item.edge) != dead
        ]
        self.removeItem(edge_item)
        self.dialog._schedule_persist()

    def disconnect_node(self, node_item: NodeItem) -> None:
        if self.scenario is None:
            return
        node_id = node_item.node["id"]
        incident = [
            item
            for item in self.edge_items
            if item.edge["from"] == node_id or item.edge["to"] == node_id
        ]
        if not incident:
            return
        self.dialog._push_undo()
        dead = {id(item.edge) for item in incident}
        self.scenario["edges"] = [
            edge for edge in self.scenario["edges"] if id(edge) not in dead
        ]
        for item in incident:
            self.removeItem(item)
        self.edge_items = [item for item in self.edge_items if id(item.edge) not in dead]
        self.dialog._schedule_persist()

    def auto_layout(self) -> None:
        if self.scenario is None:
            return
        self.dialog._push_undo()
        nodes = self.scenario["nodes"]
        depth: dict[str, int] = {node["id"]: 0 for node in nodes}
        for _ in range(len(nodes)):
            changed = False
            for edge in self.scenario["edges"]:
                want = depth.get(edge["from"], 0) + 1
                if want > depth.get(edge["to"], 0):
                    depth[edge["to"]] = want
                    changed = True
            if not changed:
                break
        columns: dict[int, list[dict[str, Any]]] = {}
        for node in nodes:
            columns.setdefault(depth.get(node["id"], 0), []).append(node)
        for column, items in columns.items():
            y_cursor = 40.0
            for node in items:
                x = float(column * 300 + 40)
                y = y_cursor
                y_cursor += _node_height(node) + 24.0
                node["x"], node["y"] = x, y
                item = self.node_items.get(node["id"])
                if item is not None:
                    item.setPos(x, y)
        self.refresh_edges()
        self.dialog._schedule_persist()

    # ------------------------------------------------------------ буфер обмена
    def copy_selected(self) -> bool:
        nodes = [
            item for item in self.selectedItems() if isinstance(item, NodeItem)
        ]
        if not nodes or self.scenario is None:
            return False
        ids = {item.node["id"] for item in nodes}
        self.dialog._clipboard = {
            "nodes": [copy.deepcopy(item.node) for item in nodes],
            "edges": [
                copy.deepcopy(edge)
                for edge in self.scenario["edges"]
                if edge["from"] in ids and edge["to"] in ids
            ],
        }
        self.dialog.status.setText(
            i18n.tr("commands.copied", count=len(nodes))
        )
        return True

    def paste_clipboard(self, at: QPointF | None = None) -> None:
        data = self.dialog._clipboard
        if self.scenario is None or not data or not data.get("nodes"):
            return
        self.dialog._push_undo()
        src_nodes = data["nodes"]
        if at is not None:
            min_x = min(float(node.get("x", 0.0)) for node in src_nodes)
            min_y = min(float(node.get("y", 0.0)) for node in src_nodes)
            offset_x = at.x() - min_x
            offset_y = at.y() - min_y
        else:
            offset_x = 40.0
            offset_y = 40.0
        id_map: dict[str, str] = {}
        new_items: list[NodeItem] = []
        for raw in src_nodes:
            node = new_node(str(raw.get("kind") or ""))
            node["kind"] = raw["kind"]
            node["params"] = copy.deepcopy(raw.get("params") or {})
            node["x"] = float(raw.get("x", 0.0)) + offset_x
            node["y"] = float(raw.get("y", 0.0)) + offset_y
            id_map[raw["id"]] = node["id"]
            self.scenario["nodes"].append(node)
            item = NodeItem(self, node)
            item.setPos(node["x"], node["y"])
            self.addItem(item)
            self.node_items[node["id"]] = item
            new_items.append(item)
        for edge in data.get("edges") or []:
            if edge.get("from") not in id_map or edge.get("to") not in id_map:
                continue
            new_edge: dict[str, str] = {
                "from": id_map[edge["from"]],
                "to": id_map[edge["to"]],
            }
            if edge.get("port"):
                new_edge["port"] = edge["port"]
            self.scenario["edges"].append(new_edge)
            item = EdgeItem(self, new_edge)
            self.addItem(item)
            self.edge_items.append(item)
            item.update_path()
        self.clearSelection()
        for item in new_items:
            item.setSelected(True)
        self.dialog._schedule_persist()

    def duplicate_selected(self) -> None:
        if self.copy_selected():
            self.paste_clipboard()

    # ------------------------------------------------------------- мышь/клавиши
    def _port_at(self, scene_pos: QPointF) -> PortItem | None:
        for item in self.items(scene_pos):
            if isinstance(item, PortItem) and item.contains(item.mapFromScene(scene_pos)):
                return item
        return None

    def _node_at(self, scene_pos: QPointF) -> NodeItem | None:
        for item in self.items(scene_pos):
            if isinstance(item, PortItem):
                return item.node_item
            if isinstance(item, NodeItem):
                return item
        return None

    def _cancel_connection(self) -> None:
        conn = self._connecting
        self._connecting = None
        if conn is not None:
            target = conn.get("target")
            if target is not None and target.scene() is self:
                target.drop_target = False
                target.update()
            path = conn.get("path")
            if path is not None and path.scene() is self:
                self.removeItem(path)

    def mousePressEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            port = self._port_at(event.scenePos())
            if port is not None and port.is_output:
                self._cancel_connection()
                temp = QGraphicsPathItem()
                pen = QPen(QColor(ACCENT_PRIMARY), 2, Qt.PenStyle.DashLine)
                temp.setPen(pen)
                temp.setZValue(5)
                self.addItem(temp)
                self._connecting = {
                    "src": port.node_item.node["id"],
                    "port": port.port_name,
                    "origin": port.scenePos(),
                    "path": temp,
                    "target": None,
                }
                event.accept()
                return
            if self._node_at(event.scenePos()) is not None and self.scenario is not None:
                self._move_snapshot = copy.deepcopy(self.scenario)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:  # noqa: N802
        if self._connecting is not None:
            origin: QPointF = self._connecting["origin"]
            end = event.scenePos()
            dx = max(60.0, abs(end.x() - origin.x()) * 0.5)
            path = QPainterPath(origin)
            path.cubicTo(
                origin + QPointF(dx, 0),
                end - QPointF(dx, 0),
                end,
            )
            self._connecting["path"].setPath(path)
            # подсвечиваем блок, к которому притянем связь
            target = self._node_at(event.scenePos())
            if target is not None and target.node["id"] == self._connecting["src"]:
                target = None
            prev = self._connecting.get("target")
            if prev is not target:
                if prev is not None and prev.scene() is self:
                    prev.drop_target = False
                    prev.update()
                self._connecting["target"] = target
                if target is not None:
                    target.drop_target = True
                    target.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: Any) -> None:  # noqa: N802
        if self._connecting is not None and event.button() == Qt.MouseButton.LeftButton:
            conn = self._connecting
            target = self._node_at(event.scenePos())
            self._cancel_connection()
            drop = event.scenePos()
            if (
                target is None
                and self.scenario is not None
                and (drop - conn["origin"]).manhattanLength() > 40
            ):
                QTimer.singleShot(
                    0,
                    lambda: self.dialog._open_palette(drop, (conn["src"], conn["port"])),
                )
            if self.scenario is not None and target is not None and target.node["id"] != conn["src"]:
                port = "" if conn["port"] == "out" else conn["port"]
                edge: dict[str, str] = {
                    "from": conn["src"],
                    "to": target.node["id"],
                }
                if port:
                    edge["port"] = port
                exists = any(
                    existing["from"] == edge["from"]
                    and existing["to"] == edge["to"]
                    and (existing.get("port") or "") == port
                    for existing in self.scenario["edges"]
                )
                if not exists:
                    self.dialog._push_undo()
                    self.scenario["edges"].append(edge)
                    item = EdgeItem(self, edge)
                    self.addItem(item)
                    self.edge_items.append(item)
                    item.update_path()
                    self.dialog._schedule_persist()
            self._move_snapshot = None
            event.accept()
            return
        super().mouseReleaseEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            snapshot = self._move_snapshot
            self._move_snapshot = None
            if snapshot is not None and self.scenario is not None and snapshot != self.scenario:
                self.dialog._push_undo(snapshot)
            self.dialog._schedule_persist()

    def mouseDoubleClickEvent(self, event: Any) -> None:  # noqa: N802
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self.scenario is not None
            and not self.items(event.scenePos())
        ):
            pos = event.scenePos()
            QTimer.singleShot(0, lambda: self.dialog._open_palette(pos))
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event: Any) -> None:  # noqa: N802
        mods = event.modifiers()
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        key = event.key()
        if ctrl and key == Qt.Key.Key_Z:
            if shift:
                self.dialog._redo()
            else:
                self.dialog._undo()
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_Y:
            self.dialog._redo()
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_C:
            self.copy_selected()
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_V:
            pos = self.dialog.view.mapToScene(
                self.dialog.view.mapFromGlobal(self.dialog.cursor().pos())
            )
            self.paste_clipboard(at=pos)
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_A:
            for item in list(self.node_items.values()) + list(self.edge_items):
                item.setSelected(True)
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_D:
            self.duplicate_selected()
            event.accept()
            return
        arrows = {
            Qt.Key.Key_Left: (-1, 0),
            Qt.Key.Key_Right: (1, 0),
            Qt.Key.Key_Up: (0, -1),
            Qt.Key.Key_Down: (0, 1),
        }
        moving = [i for i in self.selectedItems() if isinstance(i, NodeItem)]
        if key in arrows and moving:
            step = GRID_STEP if shift else GRID_STEP / 2
            if not event.isAutoRepeat():
                self.dialog._push_undo()
            for item in moving:
                item.moveBy(arrows[key][0] * step, arrows[key][1] * step)
            self.dialog._schedule_persist()
            event.accept()
            return
        if key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.delete_selected()
            event.accept()
            return
        if key == Qt.Key.Key_Escape and self._connecting is not None:
            self._cancel_connection()
            event.accept()
            return
        super().keyPressEvent(event)


class NodeView(QGraphicsView):
    """Представление холста: сетка, масштаб по Ctrl+колесо, меню по правой кнопке."""

    zoomChanged = Signal(float)

    def __init__(self, scene: NodeScene, parent: QWidget | None = None) -> None:
        super().__init__(scene, parent)
        self.setRenderHints(
            QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing
        )
        self.setDragMode(QGraphicsView.DragMode.RubberBandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
        self.setBackgroundBrush(QColor(BG))
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMinimumSize(320, 240)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_context_menu)
        self._panning = False
        self._space_held = False
        self._pan_start = QPointF()

    def drawForeground(self, painter: QPainter, rect: QRectF) -> None:  # noqa: N802
        super().drawForeground(painter, rect)
        scene = self.scene()
        if not isinstance(scene, NodeScene) or scene.scenario is None:
            return
        if scene.node_items:
            return
        painter.save()
        painter.resetTransform()
        font = QFont(painter.font())
        font.setPointSizeF(10.5)
        painter.setFont(font)
        painter.setPen(QColor(TEXT_DIM))
        painter.drawText(
            self.viewport().rect().adjusted(40, 40, -40, -40),
            Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
            i18n.tr("commands.canvas_empty_hint"),
        )
        painter.restore()

    def drawBackground(self, painter: QPainter, rect: QRectF) -> None:  # noqa: N802
        painter.fillRect(rect, QColor(BG))
        painter.setPen(QPen(QColor(BORDER_LIGHT), 1))
        start_x = int(rect.left() // GRID_STEP) * GRID_STEP
        start_y = int(rect.top() // GRID_STEP) * GRID_STEP
        points = []
        y = start_y
        while y <= rect.bottom():
            x = start_x
            while x <= rect.right():
                points.append(QPointF(x, y))
                x += GRID_STEP
            y += GRID_STEP
        painter.drawPoints(points)

    def wheelEvent(self, event: Any) -> None:  # noqa: N802
        # колесо — масштаб, Shift+колесо — прокрутка вбок
        delta = event.angleDelta().y()
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            bar = self.horizontalScrollBar()
            bar.setValue(bar.value() - (delta or event.angleDelta().x()))
            event.accept()
            return
        if delta:
            self.zoom_by(1.0015 ** delta)
            event.accept()
            return
        super().wheelEvent(event)

    # ----------------------------------------------------------- двигать холст
    def mousePressEvent(self, event: Any) -> None:  # noqa: N802
        pan_button = event.button() == Qt.MouseButton.MiddleButton or (
            event.button() == Qt.MouseButton.LeftButton and self._space_held
        )
        if pan_button:
            self._panning = True
            self._pan_start = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:  # noqa: N802
        if self._panning:
            delta = event.position() - self._pan_start
            self._pan_start = event.position()
            hbar = self.horizontalScrollBar()
            vbar = self.verticalScrollBar()
            hbar.setValue(int(hbar.value() - delta.x()))
            vbar.setValue(int(vbar.value() - delta.y()))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: Any) -> None:  # noqa: N802
        if self._panning and event.button() in (
            Qt.MouseButton.MiddleButton,
            Qt.MouseButton.LeftButton,
        ):
            self._panning = False
            self.setCursor(
                Qt.CursorShape.OpenHandCursor
                if self._space_held
                else Qt.CursorShape.ArrowCursor
            )
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: Any) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            self._space_held = True
            if not self._panning:
                self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event: Any) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            self._space_held = False
            if not self._panning:
                self.setCursor(Qt.CursorShape.ArrowCursor)
            event.accept()
            return
        super().keyReleaseEvent(event)

    def zoom_by(self, factor: float) -> None:
        current = self.transform().m11()
        target = min(2.5, max(0.35, current * factor))
        if abs(target - current) > 1e-6:
            self.scale(target / current, target / current)
            self.zoomChanged.emit(target)

    def reset_zoom(self) -> None:
        self.resetTransform()
        self.zoomChanged.emit(1.0)

    def fit_contents(self) -> None:
        rect = self.scene().itemsBoundingRect().adjusted(-40, -40, 40, 40)
        if rect.isEmpty():
            self.reset_zoom()
            return
        self.fitInView(rect, Qt.AspectRatioMode.KeepAspectRatio)
        scale = self.transform().m11()
        if scale > 1.5:
            self.reset_zoom()
        elif scale < 0.35:
            self.scale(0.35 / scale, 0.35 / scale)
        self.zoomChanged.emit(self.transform().m11())

    def _on_context_menu(self, pos: Any) -> None:
        scene = self.scene()
        if not isinstance(scene, NodeScene):
            return
        dialog = scene.dialog
        scene_pos = self.mapToScene(pos)
        items = scene.items(scene_pos)
        node_item = next((it for it in items if isinstance(it, NodeItem)), None)
        edge_item = next((it for it in items if isinstance(it, EdgeItem)), None)
        port = next((it for it in items if isinstance(it, PortItem)), None)
        if port is not None and node_item is None:
            node_item = port.node_item
        menu = QMenu(self)
        if node_item is not None:
            if not node_item.isSelected():
                scene.clearSelection()
                node_item.setSelected(True)
            menu.addAction(
                i18n.tr("commands.ctx_duplicate"),
                lambda: scene.duplicate_selected(),
            )
            menu.addAction(
                i18n.tr("commands.ctx_disconnect"),
                lambda: scene.disconnect_node(node_item),
            )
            menu.addSeparator()
            menu.addAction(
                i18n.tr("commands.ctx_delete"),
                lambda: scene.delete_selected(),
            )
        elif edge_item is not None:
            menu.addAction(
                i18n.tr("commands.ctx_delete_edge"),
                lambda: scene.delete_edge_item(edge_item),
            )
        else:
            dialog._fill_add_menu(
                menu,
                lambda kind: dialog._add_node(kind, scene_pos=scene_pos),
            )
            if dialog._clipboard and dialog._clipboard.get("nodes"):
                menu.addSeparator()
                menu.addAction(
                    i18n.tr("commands.ctx_paste"),
                    lambda: scene.paste_clipboard(at=scene_pos),
                )
        if not menu.isEmpty():
            menu.exec(self.mapToGlobal(pos))


class _RenameDialog(QDialog):
    """Переименование команды и смена группы."""

    def __init__(self, parent: QWidget, name: str, group: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(i18n.tr("commands.rename_title"))
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name_edit = QLineEdit(name)
        self.group_edit = QLineEdit(group)
        self.group_edit.setPlaceholderText(i18n.tr("commands.group_placeholder"))
        form.addRow(i18n.tr("commands.rename_name"), self.name_edit)
        form.addRow(i18n.tr("commands.rename_group"), self.group_edit)
        layout.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self) -> tuple[str, str]:
        return self.name_edit.text().strip(), self.group_edit.text().strip()


class CommandEditorDialog(QDialog):
    """Окно редактирования команд (сценариев Немуси)."""

    node_event = Signal(dict)

    def __init__(
        self, engine: ScenarioEngine, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.engine = engine
        self.current: dict[str, Any] | None = None
        self._loading = False
        self._active_node_id: str | None = None
        self._active_started = 0.0
        self._highlight_gen = 0
        self._prev_on_node = engine.on_node
        engine.on_node = self._emit_node_event
        self.node_event.connect(self._on_node_event)
        self._futures: list[tuple[Any, str]] = []
        self._clipboard: dict[str, Any] | None = None
        self._undo_stack: list[dict[str, Any]] = []
        self._redo_stack: list[dict[str, Any]] = []
        self._last_edit_key: tuple[str, str] | None = None
        self._last_edit_time = 0.0
        self._filter_text = ""
        self._issues: list[dict[str, Any]] = []
        self._pending_save = QTimer(self)
        self._pending_save.setSingleShot(True)
        self._pending_save.setInterval(350)
        self._pending_save.timeout.connect(self._save_now)
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(120)
        self._poll_timer.timeout.connect(self._poll_runs)

        self.setWindowTitle(i18n.tr("commands.window"))
        self.setWindowFlag(Qt.WindowType.WindowMinimizeButtonHint, True)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self.setSizeGripEnabled(True)
        self.setStyleSheet(_STYLE)
        area = self.screen().availableGeometry()
        self.resize(
            min(1320, int(area.width() * 0.92)), min(800, int(area.height() * 0.9))
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(6)
        title = QLabel(i18n.tr("commands.title"))
        title.setObjectName("HeaderLabel")
        top.addWidget(title)
        top.addSpacing(8)

        self.undo_btn = QPushButton(i18n.tr("commands.undo"))
        self.undo_btn.setProperty("variant", "ghost")
        self.undo_btn.setToolTip(i18n.tr("commands.undo_tip"))
        self.undo_btn.clicked.connect(self._undo)
        self.redo_btn = QPushButton(i18n.tr("commands.redo"))
        self.redo_btn.setProperty("variant", "ghost")
        self.redo_btn.setToolTip(i18n.tr("commands.redo_tip"))
        self.redo_btn.clicked.connect(self._redo)
        top.addWidget(self.undo_btn)
        top.addWidget(self.redo_btn)
        top.addStretch(1)

        tools = QHBoxLayout()
        tools.setSpacing(6)

        self.add_btn = QPushButton(i18n.tr("commands.add_node"))
        self.add_btn.setProperty("variant", "ghost")
        self.add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._add_menu = QMenu(self)
        self._fill_add_menu(self._add_menu, lambda kind: self._add_node(kind))
        self.add_btn.setMenu(self._add_menu)
        tools.addWidget(self.add_btn)

        self.layout_btn = QPushButton(i18n.tr("commands.auto_layout"))
        self.layout_btn.setProperty("variant", "ghost")
        self.layout_btn.clicked.connect(self._auto_layout)
        tools.addWidget(self.layout_btn)
        tools.addStretch(1)

        self.zoom_out_btn = QPushButton(i18n.tr("commands.zoom_out"))
        self.zoom_out_btn.setProperty("variant", "ghost")
        self.zoom_out_btn.setToolTip(i18n.tr("commands.zoom_out_tip"))
        self.zoom_out_btn.clicked.connect(lambda: self.view.zoom_by(1 / 1.2))
        self.zoom_reset_btn = QPushButton("100%")
        self.zoom_reset_btn.setProperty("variant", "ghost")
        self.zoom_reset_btn.setToolTip(i18n.tr("commands.zoom_reset_tip"))
        self.zoom_reset_btn.clicked.connect(lambda: self.view.reset_zoom())
        self.zoom_in_btn = QPushButton(i18n.tr("commands.zoom_in"))
        self.zoom_in_btn.setProperty("variant", "ghost")
        self.zoom_in_btn.setToolTip(i18n.tr("commands.zoom_in_tip"))
        self.zoom_in_btn.clicked.connect(lambda: self.view.zoom_by(1.2))
        self.fit_btn = QPushButton(i18n.tr("commands.zoom_fit"))
        self.fit_btn.setProperty("variant", "ghost")
        self.fit_btn.setToolTip(i18n.tr("commands.zoom_fit_tip"))
        self.fit_btn.clicked.connect(lambda: self.view.fit_contents())
        tools.addWidget(self.zoom_out_btn)
        tools.addWidget(self.zoom_reset_btn)
        tools.addWidget(self.zoom_in_btn)
        tools.addWidget(self.fit_btn)

        self.run_btn = QPushButton(i18n.tr("commands.run"))
        self.run_btn.setProperty("variant", "primary")
        self.run_btn.clicked.connect(self._run_current)
        help_btn = QPushButton("?")
        help_btn.setToolTip(_tr_or("commands.help_tip", "Горячие клавиши (F1)"))
        help_btn.clicked.connect(self._show_help)
        guide_btn = QPushButton("Гайд")
        guide_btn.setToolTip("Как собирать команды: анимации, все узлы и примеры")
        guide_btn.clicked.connect(self._show_guide)
        top.addWidget(guide_btn)
        top.addWidget(help_btn)
        top.addWidget(self.run_btn)

        self.stop_btn = QPushButton(i18n.tr("commands.stop"))
        self.stop_btn.setProperty("variant", "ghost")
        self.stop_btn.setToolTip(i18n.tr("commands.stop_tip"))
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._stop_current)
        top.addWidget(self.stop_btn)
        root.addLayout(top)
        root.addLayout(tools)

        body = QSplitter(Qt.Orientation.Horizontal)
        body.setChildrenCollapsible(False)
        body.setHandleWidth(10)

        # --- левая панель: список команд
        left = QWidget()
        left.setMinimumWidth(210)
        left_box = QVBoxLayout(left)
        left_box.setContentsMargins(0, 0, 0, 0)
        left_box.setSpacing(8)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText(i18n.tr("commands.search"))
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._on_search_changed)
        left_box.addWidget(self.search_edit)
        self.list = QListWidget()
        self.list.setObjectName("CommandList")
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.list.currentItemChanged.connect(self._on_item_changed)
        self.list.itemChanged.connect(self._on_item_check)
        self.list.itemDoubleClicked.connect(self._on_item_double_clicked)
        left_box.addWidget(self.list, 1)
        list_buttons = QGridLayout()
        new_btn = QPushButton(i18n.tr("commands.new"))
        new_btn.setProperty("variant", "ghost")
        new_btn.clicked.connect(self._new_scenario)
        rename_btn = QPushButton(i18n.tr("commands.rename_btn"))
        rename_btn.setProperty("variant", "ghost")
        rename_btn.setToolTip(i18n.tr("commands.rename_tip"))
        rename_btn.clicked.connect(self._rename_scenario)
        self.delete_btn = QPushButton(i18n.tr("commands.delete"))
        self.delete_btn.setProperty("variant", "ghost")
        self.delete_btn.clicked.connect(self._delete_scenario)
        export_btn = QPushButton(i18n.tr("commands.export"))
        export_btn.setProperty("variant", "ghost")
        export_btn.setToolTip(i18n.tr("commands.export_tip"))
        export_btn.clicked.connect(self._export_current)
        import_btn = QPushButton(i18n.tr("commands.import"))
        import_btn.setProperty("variant", "ghost")
        import_btn.setToolTip(i18n.tr("commands.import_tip"))
        import_btn.clicked.connect(self._import_scenario)
        list_buttons.addWidget(new_btn, 0, 0, 1, 2)
        list_buttons.addWidget(rename_btn, 1, 0)
        list_buttons.addWidget(self.delete_btn, 1, 1)
        list_buttons.addWidget(export_btn, 2, 0)
        list_buttons.addWidget(import_btn, 2, 1)
        left_box.addLayout(list_buttons)
        body.addWidget(left)

        # --- центр: холст
        self.scene = NodeScene(self)
        self.view = NodeView(self.scene, self)
        self.view.zoomChanged.connect(self._on_zoom_changed)
        body.addWidget(self.view)

        # --- правая панель: свойства узла
        right = QFrame()
        right.setMinimumWidth(250)
        right.setObjectName("Card")
        right_box = QVBoxLayout(right)
        right_box.setContentsMargins(12, 12, 12, 12)
        right_box.setSpacing(8)
        self.inspector_title = QLabel(i18n.tr("commands.properties"))
        self.inspector_title.setObjectName("SectionLabel")
        right_box.addWidget(self.inspector_title)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.inspector_body = QWidget()
        self.inspector_body.setObjectName("InspectorBody")
        self.inspector_form = _InspectorLayout(self.inspector_body)
        self.inspector_form.setContentsMargins(0, 0, 12, 0)
        self.inspector_form.setSpacing(6)
        self.inspector_form.setAlignment(Qt.AlignmentFlag.AlignTop)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(self.inspector_body)
        right_box.addWidget(scroll, 1)
        self.node_delete_btn = QPushButton(i18n.tr("commands.node_delete"))
        self.node_delete_btn.setProperty("variant", "ghost")
        self.node_delete_btn.clicked.connect(self._delete_selected_nodes)
        self.node_delete_btn.setVisible(False)
        right_box.addWidget(self.node_delete_btn)
        body.addWidget(right)

        body.setStretchFactor(0, 0)
        body.setStretchFactor(1, 1)
        body.setStretchFactor(2, 0)
        body.setSizes([250, 720, 300])
        root.addWidget(body, 1)
        self.validation_label = QLabel("")
        self.validation_label.setWordWrap(True)
        self.validation_label.setVisible(False)
        self.validation_label.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.validation_scroll = QScrollArea()
        self.validation_scroll.setWidgetResizable(True)
        self.validation_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.validation_scroll.setMaximumHeight(72)
        self.validation_scroll.setWidget(self.validation_label)
        self.validation_scroll.setVisible(False)
        root.addWidget(self.validation_scroll)
        self.status = QLabel("")
        self.status.setObjectName("SubLabel")
        self.status.setWordWrap(True)
        self.status.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        root.addWidget(self.status)

        self._save_shortcut = QShortcut(QKeySequence.StandardKey.Save, self)
        self._save_shortcut.activated.connect(self._on_save_shortcut)
        for keys, action in (
            ("Ctrl++", lambda: self.view.zoom_by(1.2)),
            ("Ctrl+=", lambda: self.view.zoom_by(1.2)),
            ("Ctrl+-", lambda: self.view.zoom_by(1 / 1.2)),
            ("Ctrl+0", lambda: self.view.reset_zoom()),
        ):
            QShortcut(QKeySequence(keys), self).activated.connect(action)
        for keys, action in (
            ("F1", self._show_help),
            ("F5", self._run_current),
            ("Shift+F5", self._stop_current),
            ("Ctrl+F", lambda: (self.search_edit.setFocus(), self.search_edit.selectAll())),
            ("Ctrl+N", self._new_scenario),
            ("F2", self._rename_scenario),
            ("Ctrl+K", lambda: self._open_palette()),
            ("Ctrl+1", lambda: self.view.fit_contents()),
        ):
            QShortcut(QKeySequence(keys), self).activated.connect(action)
        self._update_undo_buttons()
        self._reload_list()
        self._populate_inspector(None)
        self._update_run_button()
        self._body = body
        settings = QSettings("Nemusya", "CommandEditor")
        geometry = settings.value("geometry")
        if geometry is not None:
            self.restoreGeometry(geometry)
        sizes = settings.value("splitter")
        if sizes is not None:
            body.restoreState(sizes)

    def _store_layout(self) -> None:
        settings = QSettings("Nemusya", "CommandEditor")
        settings.setValue("geometry", self.saveGeometry())
        settings.setValue("splitter", self._body.saveState())

    def showEvent(self, event: Any) -> None:  # noqa: N802
        super().showEvent(event)
        QTimer.singleShot(0, self._center_view)
        settings = QSettings("Nemusya", "CommandEditor")
        if not settings.value("guide_seen"):
            settings.setValue("guide_seen", "1")
            QTimer.singleShot(200, self._show_guide)

    def _show_help(self) -> None:
        text = _tr_or(
            "commands.help_text",
            "Двойной клик по холсту или Ctrl+K — добавить узел\n"
            "Потянуть связь в пустое место — новый узел сразу со связью\n"
            "Колесо — масштаб, Shift+колесо — вбок\n"
            "Средняя кнопка или Пробел+мышь — двигать холст\n"
            "Ctrl+1 — показать всё, Ctrl+0 — 100%\n"
            "Стрелки — сдвинуть узлы (с Shift крупнее)\n"
            "Ctrl+C / V / D — копировать, вставить, дублировать\n"
            "Ctrl+Z / Y — отменить, повторить\n"
            "F5 — запустить, Shift+F5 — остановить\n"
            "Ctrl+N — новая команда, F2 — переименовать, Ctrl+F — поиск",
        )
        QMessageBox.information(self, _tr_or("commands.help_title", "Горячие клавиши"), text)

    def _open_palette(
        self, scene_pos: QPointF | None = None, source: tuple[str, str] | None = None
    ) -> None:
        if self.current is None:
            return
        kinds = [k for k in NODE_SPECS if not (source and k.startswith("trigger_"))]
        palette = _NodePalette(self, kinds)
        anchor = (
            self.view.mapFromScene(scene_pos)
            if scene_pos is not None
            else self.view.viewport().rect().center() - QPoint(140, 160)
        )
        point = self.view.viewport().mapToGlobal(anchor)
        area = self.screen().availableGeometry()
        palette.move(
            max(area.left(), min(point.x(), area.right() - palette.width())),
            max(area.top(), min(point.y(), area.bottom() - palette.height())),
        )
        if palette.exec() != QDialog.DialogCode.Accepted or palette.kind is None:
            return
        before = {n["id"] for n in self.current["nodes"]}
        self._add_node(palette.kind, scene_pos=scene_pos)
        added = [n for n in self.current["nodes"] if n["id"] not in before]
        if source and added and source[0] in self.scene.node_items:
            edge = {"from": source[0], "to": added[0]["id"]}
            if source[1] != "out":
                edge["port"] = source[1]
            self.current["edges"].append(edge)
            item = EdgeItem(self.scene, edge)
            self.scene.addItem(item)
            self.scene.edge_items.append(item)
            self._schedule_persist()
            self._refresh_validation()

    # ------------------------------------------------------------------ меню
    def _fill_add_menu(self, menu: QMenu, callback: Callable[[str], None]) -> None:
        for category, fallback in CATEGORIES:
            section = menu.addMenu(_category_label(category, fallback))
            section.setToolTipsVisible(True)
            for kind, spec in NODE_SPECS.items():
                if spec["category"] != category:
                    continue
                action = section.addAction(
                    _node_title(kind),
                    lambda checked=False, k=kind: callback(k),
                )
                action.setToolTip(guide.NODE_HELP.get(kind, ""))

    def _on_zoom_changed(self, scale: float) -> None:
        self.zoom_reset_btn.setText(f"{int(round(scale * 100))}%")

    def _on_save_shortcut(self) -> None:
        if self.current is None:
            return
        self._save_now()
        self.status.setText(i18n.tr("commands.saved"))

    def _update_run_button(self) -> None:
        self.run_btn.setEnabled(self.current is not None)

    def keyPressEvent(self, event: Any) -> None:  # noqa: N802
        # Esc сначала отменяет связь и снимает выбор, и только потом закрывает окно
        if event.key() == Qt.Key.Key_Escape:
            if self.scene._connecting is not None:
                self.scene._cancel_connection()
                event.accept()
                return
            if self.scene.selectedItems():
                self.scene.clearSelection()
                event.accept()
                return
        super().keyPressEvent(event)

    # ------------------------------------------------------------------ список
    def _reload_list(self, select_id: str | None = None) -> None:
        self._loading = True
        self.list.blockSignals(True)
        self.list.clear()
        scenarios = self.engine.all()
        query = self._filter_text.strip().casefold()
        if query:
            scenarios = [
                scenario
                for scenario in scenarios
                if query in str(scenario.get("name") or "").casefold()
                or query in str(scenario.get("group") or "").casefold()
            ]
        groups: dict[str, list[dict[str, Any]]] = {}
        for scenario in scenarios:
            groups.setdefault(scenario.get("group") or "", []).append(scenario)
        selected_item: QListWidgetItem | None = None
        for group, items in groups.items():
            if len(groups) > 1 or group:
                header = QListWidgetItem(group or i18n.tr("commands.ungrouped"))
                header.setFlags(Qt.ItemFlag.NoItemFlags)
                font = QFont(header.font())
                font.setBold(True)
                header.setFont(font)
                header.setForeground(QColor(TEXT_DIMMER))
                self.list.addItem(header)
            for scenario in items:
                item = QListWidgetItem(scenario["name"])
                item.setData(Qt.ItemDataRole.UserRole, scenario["id"])
                item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsSelectable
                    | Qt.ItemFlag.ItemIsUserCheckable
                )
                item.setCheckState(
                    Qt.CheckState.Checked
                    if scenario.get("enabled", True)
                    else Qt.CheckState.Unchecked
                )
                triggers = sum(
                    1
                    for node in scenario["nodes"]
                    if node["kind"].startswith("trigger_")
                )
                actions = sum(
                    1
                    for node in scenario["nodes"]
                    if node_category_color_key(node["kind"]) == "action"
                )
                item.setToolTip(
                    i18n.tr(
                        "commands.item_tip",
                        triggers=triggers,
                        actions=actions,
                    )
                )
                self.list.addItem(item)
                if select_id is not None and scenario["id"] == select_id:
                    selected_item = item
        self.list.blockSignals(False)
        self._loading = False
        if selected_item is not None:
            self.list.setCurrentItem(selected_item)
            scenario_id = selected_item.data(Qt.ItemDataRole.UserRole)
            if self.scene.scenario is not self.engine.find(scenario_id):
                self._open_scenario(scenario_id)
        elif not scenarios:
            if query:
                self.status.setText(i18n.tr("commands.search_empty", query=self._filter_text))
            if not query:
                self.current = None
                self._loading = True
                self.scene.load(None)
                self._loading = False
                self._populate_inspector(None)
                self._refresh_validation()
                self.status.setText(i18n.tr("commands.empty"))
        elif self.current is None:
            row = 1 if self.list.count() > 1 and self.list.item(0).flags() == Qt.ItemFlag.NoItemFlags else 0
            if self.list.count() > row and self.list.item(row).flags() != Qt.ItemFlag.NoItemFlags:
                self.list.setCurrentRow(row)
        self._update_run_button()

    def _on_search_changed(self, text: str) -> None:
        self._filter_text = text
        self._reload_list(select_id=self.current["id"] if self.current else None)

    def _on_item_double_clicked(self, item: QListWidgetItem) -> None:
        scenario_id = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(scenario_id, str):
            return
        if self.current is None or self.current["id"] != scenario_id:
            self._open_scenario(scenario_id)
        self._rename_scenario()

    def _on_item_changed(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        if self._loading or current is None:
            return
        scenario_id = current.data(Qt.ItemDataRole.UserRole)
        if not isinstance(scenario_id, str):
            return
        if self.current is not None and self.current["id"] == scenario_id:
            return
        self._save_now()
        self._open_scenario(scenario_id)

    def _open_scenario(self, scenario_id: str) -> None:
        scenario = self.engine.find(scenario_id)
        if scenario is None:
            return
        self.current = scenario
        self._undo_stack = []
        self._redo_stack = []
        self._last_edit_key = None
        self._update_undo_buttons()
        self._loading = True
        self.scene.load(scenario)
        self._loading = False
        self._populate_inspector(None)
        self._refresh_validation()
        self._update_run_button()
        self._center_view()

    def _on_item_check(self, item: QListWidgetItem) -> None:
        if self._loading:
            return
        scenario_id = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(scenario_id, str):
            return
        enabled = item.checkState() == Qt.CheckState.Checked
        self.engine.set_enabled(scenario_id, enabled)
        if self.current is not None and self.current["id"] == scenario_id:
            self.current["enabled"] = enabled

    def _new_scenario(self) -> None:
        name, ok = QInputDialog.getText(
            self, i18n.tr("commands.window"), i18n.tr("commands.new_prompt")
        )
        if not ok:
            return
        name = name.strip()
        if not name:
            return
        self._save_now()
        try:
            created = self.engine.create(name)
        except ValueError as exc:
            QMessageBox.warning(self, i18n.tr("commands.window"), str(exc))
            return
        self.current = created
        self._reload_list(select_id=created["id"])

    def _rename_scenario(self) -> None:
        if self.current is None:
            return
        dialog = _RenameDialog(
            self, self.current.get("name") or "", self.current.get("group") or ""
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        name, group = dialog.values()
        if not name:
            return
        self._save_now()
        self.current["name"] = name[:80]
        self.current["group"] = group[:40]
        try:
            self.engine.update(self.current)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, i18n.tr("commands.window"), str(exc))
            return
        self._reload_list(select_id=self.current["id"])
        self.status.setText(i18n.tr("commands.renamed"))

    def _delete_scenario(self) -> None:
        if self.current is None:
            return
        answer = QMessageBox.question(
            self,
            i18n.tr("commands.window"),
            i18n.tr("commands.delete_confirm", name=self.current["name"]),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._pending_save.stop()
        scenario_id = self.current["id"]
        self.current = None
        self._undo_stack = []
        self._redo_stack = []
        self.engine.delete(scenario_id)
        remaining = self.engine.all()
        self.current = remaining[0] if remaining else None
        self._reload_list(select_id=self.current["id"] if self.current else None)
        if self.current is None:
            self._loading = True
            self.scene.load(None)
            self._loading = False
            self._populate_inspector(None)
            self._refresh_validation()
        self._update_run_button()

    # -------------------------------------------------------- отмена / повтор
    def _push_undo(self, snapshot: dict[str, Any] | None = None) -> None:
        if self.current is None:
            return
        state = copy.deepcopy(snapshot if snapshot is not None else self.current)
        if self._undo_stack and self._undo_stack[-1] == state:
            return
        self._undo_stack.append(state)
        del self._undo_stack[:-60]
        self._redo_stack.clear()
        self._update_undo_buttons()

    def _update_undo_buttons(self) -> None:
        self.undo_btn.setEnabled(bool(self._undo_stack))
        self.redo_btn.setEnabled(bool(self._redo_stack))

    def _undo(self) -> None:
        if self.current is None or not self._undo_stack:
            self.status.setText(i18n.tr("commands.undo_empty"))
            return
        self._pending_save.stop()
        self._redo_stack.append(copy.deepcopy(self.current))
        state = self._undo_stack.pop()
        self._apply_state(state)
        self.status.setText(i18n.tr("commands.undo_done"))

    def _redo(self) -> None:
        if self.current is None or not self._redo_stack:
            self.status.setText(i18n.tr("commands.redo_empty"))
            return
        self._pending_save.stop()
        self._undo_stack.append(copy.deepcopy(self.current))
        state = self._redo_stack.pop()
        self._apply_state(state)
        self.status.setText(i18n.tr("commands.redo_done"))

    def _apply_state(self, state: dict[str, Any]) -> None:
        self.current = copy.deepcopy(state)
        self._last_edit_key = None
        try:
            self.engine.update(self.current)
        except Exception as exc:  # noqa: BLE001
            self.status.setText(i18n.tr("commands.save_failed", error=str(exc)))
        self._loading = True
        self.scene.load(self.current)
        self._loading = False
        self._populate_inspector(None)
        self._update_undo_buttons()
        self._refresh_validation()

    # ---------------------------------------------------------------- холст
    def _center_view(self) -> None:
        if self.current is None or not self.current["nodes"]:
            self.view.reset_zoom()
            self.view.centerOn(0, 0)
            return
        if self.isVisible():
            self.view.fit_contents()
            if self.view.transform().m11() > 1.0:
                self.view.reset_zoom()
            else:
                return
        xs = [float(node.get("x", 0.0)) for node in self.current["nodes"]]
        ys = [float(node.get("y", 0.0)) for node in self.current["nodes"]]
        self.view.centerOn(
            (min(xs) + max(xs) + NODE_W) / 2,
            (min(ys) + max(ys) + NODE_H) / 2,
        )

    def _add_node(self, kind: str, scene_pos: QPointF | None = None) -> None:
        if self.current is None:
            self.status.setText(i18n.tr("commands.empty"))
            return
        if scene_pos is not None:
            x = scene_pos.x() - NODE_W / 2
            y = scene_pos.y() - NODE_H / 2
        else:
            center = self.view.mapToScene(self.view.viewport().rect().center())
            offset = (len(self.current["nodes"]) % 6) * 26.0
            x = center.x() - NODE_W / 2 + offset
            y = center.y() - NODE_H / 2 + offset
        item = self.scene.add_node(kind, x, y)
        if item is not None:
            self._populate_inspector(item)
            self._refresh_validation()

    def _delete_selected_nodes(self) -> None:
        self.scene.delete_selected()

    def _auto_layout(self) -> None:
        if self.current is None:
            return
        self.scene.auto_layout()
        self._center_view()
        self._refresh_validation()

    def _run_current(self) -> None:
        if self.current is None:
            return
        self._save_now()
        issues = self._refresh_validation()
        errors = [issue for issue in issues if issue.get("level") == "error"]
        if errors:
            text = "\n".join(f"• {self._issue_text(issue)}" for issue in errors)
            QMessageBox.warning(
                self,
                i18n.tr("commands.run_blocked_title"),
                i18n.tr("commands.run_blocked", errors=text),
            )
            return
        name = self.current["name"]
        self.status.setText(i18n.tr("commands.running", name=name))
        future = self.engine.run_async(self.current["id"])
        if future is None:
            self.status.setText(i18n.tr("commands.busy", name=name))
            return
        if hasattr(future, "done"):
            self._futures.append((future, name))
            self.stop_btn.setEnabled(True)
            self._poll_timer.start()
        else:
            self._show_result(future)

    def _stop_current(self) -> None:
        if self.current is None:
            return
        if self.engine.cancel(self.current["id"]):
            self.status.setText(i18n.tr("commands.stopping", name=self.current["name"]))

    def _poll_runs(self) -> None:
        pending: list[tuple[Any, str]] = []
        for future, name in self._futures:
            if future.done():
                try:
                    result = future.result()
                except Exception as exc:  # noqa: BLE001
                    self.status.setText(f"{name}: {exc}")
                else:
                    self._show_result(result)
            else:
                pending.append((future, name))
        self._futures = pending
        if not self._futures:
            self._poll_timer.stop()
            self.stop_btn.setEnabled(False)

    def _show_result(self, result: Any) -> None:
        text = result.text() if hasattr(result, "text") else str(result)
        duration = getattr(result, "duration", None)
        line = text.replace("\n", "  ·  ")
        if duration is not None:
            line += f"  ·  {float(duration) * 1000:.0f} " + i18n.tr("commands.ms")
        self.status.setText(line)
        if self.parent() is not None and hasattr(self.parent(), "chat"):
            try:
                block = text.replace("\n", " — ")
                self.parent().chat.add_system(f"▶ {block}")
            except Exception:  # noqa: BLE001
                pass

    # -------------------------------------------------------------- проверка
    def _issue_text(self, issue: dict[str, Any]) -> str:
        params = dict(issue.get("params") or {})
        kind = issue.get("kind")
        field = issue.get("field")
        if kind and field:
            params["field"] = _field_label(str(kind), str(field))
        if kind:
            params.setdefault("node", _node_title(str(kind)))
        return i18n.tr(str(issue.get("code") or "commands.err.invalid"), **params)

    def _refresh_validation(self) -> list[dict[str, Any]]:
        if self.current is None:
            self._issues = []
            self.validation_scroll.setVisible(False)
            self.validation_label.setText("")
            return []
        try:
            known = {scenario["name"] for scenario in self.engine.all()}
            known |= {scenario["id"] for scenario in self.engine.all()}
            issues = validate_scenario(self.current, known_scenarios=known)
        except Exception as exc:  # noqa: BLE001
            issues = [{"code": "commands.err.invalid", "level": "error", "params": {"value": str(exc)}}]
        self._issues = issues
        error_nodes = {
            str(issue.get("node_id"))
            for issue in issues
            if issue.get("level") == "error" and issue.get("node_id")
        }
        for node_id, item in self.scene.node_items.items():
            has_error = node_id in error_nodes
            if item.has_error != has_error:
                item.has_error = has_error
                item.update()
        if not issues:
            self.validation_scroll.setVisible(False)
            self.validation_label.setText("")
            return issues
        lines = [f"• {self._issue_text(issue)}" for issue in issues]
        has_error = any(issue.get("level") == "error" for issue in issues)
        self.validation_label.setStyleSheet(
            f"color: {ACCENT_DANGER};" if has_error else f"color: {TEXT_DIM};"
        )
        self.validation_label.setText("\n".join(lines))
        self.validation_scroll.setVisible(True)
        return issues

    # ------------------------------------------------------------ инспектор
    def _clear_inspector(self) -> None:
        while self.inspector_form.count():
            widget = self.inspector_form.takeAt(0).widget()
            if widget is not None:
                widget.hide()  # иначе до удаления виден под новыми полями
                widget.deleteLater()

    def _on_selection_changed(self) -> None:
        if self._loading:
            return
        selected = self.scene.selectedItems()
        nodes = [item for item in selected if isinstance(item, NodeItem)]
        edges = [item for item in selected if isinstance(item, EdgeItem)]
        if len(nodes) == 1 and not edges:
            self._populate_inspector(nodes[0])
            return
        selection_text = None
        if nodes or edges:
            selection_text = i18n.tr(
                "commands.multi_selected", nodes=len(nodes), edges=len(edges)
            )
        self._populate_inspector(None, selection_text=selection_text)

    def _populate_inspector(
        self, node_item: NodeItem | None, selection_text: str | None = None
    ) -> None:
        self._clear_inspector()
        self.node_delete_btn.setVisible(node_item is not None or bool(selection_text))
        self.node_delete_btn.setText(
            i18n.tr("commands.selection_delete")
            if selection_text
            else i18n.tr("commands.node_delete")
        )
        if node_item is None:
            hint = QLabel(selection_text or i18n.tr("commands.select_node"))
            hint.setObjectName("SubLabel")
            hint.setWordWrap(True)
            self.inspector_form.addRow(hint)
            self._populate_scenario_settings()
            return
        node = node_item.node
        kind = node["kind"]
        spec = NODE_SPECS[kind]
        params = node["params"]
        self.inspector_title.setText(i18n.tr("commands.properties"))
        title = QLabel(_node_title(kind))
        title.setStyleSheet(f"color: {ACCENT_PRIMARY}; font-weight: 600;")
        title.setWordWrap(True)
        self.inspector_form.addRow(title)
        about = QLabel(guide.NODE_HELP.get(kind, ""))
        about.setObjectName("SubLabel")
        self.inspector_form.addRow(about)
        hidden = guide.hidden_fields(kind, params)
        for field_spec in spec["fields"]:
            name = field_spec["name"]
            if name in hidden:
                continue
            label = QLabel(_field_label(kind, name))
            label.setObjectName("SubLabel")
            widget = self._make_field_widget(node, field_spec, params.get(name))
            if widget is None:
                self.inspector_form.addRow(label)
                continue
            example = guide.PLACEHOLDERS.get((kind, name))
            if example and isinstance(widget, QLineEdit):
                widget.setPlaceholderText(example)
            self.inspector_form.addRow(label, widget)
        hint = QLabel(i18n.tr("commands.vars_hint"))
        hint.setObjectName("SubLabel")
        hint.setWordWrap(True)
        self.inspector_form.addRow(hint)

    def _make_field_widget(
        self, node: dict[str, Any], field_spec: dict[str, Any], value: Any
    ) -> QWidget | None:
        kind_type = field_spec["type"]
        name = field_spec["name"]
        kind = node["kind"]
        if kind_type == "text":
            edit = QLineEdit(str(value or ""))
            edit.textEdited.connect(
                lambda text, n=node, f=name: self._set_param(n, f, text)
            )
            return edit
        if kind_type == "json":
            edit = QPlainTextEdit(str(value or "{}"))
            edit.setFixedHeight(72)
            edit.setPlaceholderText(i18n.tr("commands.json_placeholder"))
            self._style_json_edit(edit)
            edit.textChanged.connect(
                lambda n=node, f=name, e=edit: self._on_json_changed(n, f, e)
            )
            return edit
        if kind_type == "rules":
            group = {"rules": node["params"][name]}
            return self._rules_editor(node, group, 0)
        if kind_type == "choice":
            combo = QComboBox()
            for option in field_spec.get("options") or []:
                combo.addItem(_option_label(name, option), option)
            index = combo.findData(str(value))
            if index >= 0:
                combo.setCurrentIndex(index)
            combo.currentIndexChanged.connect(
                lambda _i, n=node, f=name, c=combo: self._set_param(n, f, c.currentData())
            )
            return combo
        if kind_type == "number":
            default = field_spec.get("default")
            if isinstance(default, int) and not isinstance(default, bool):
                spin = QSpinBox()
                spin.setRange(
                    int(field_spec.get("min", 0)),
                    int(field_spec.get("max", 10080)),
                )
                spin.setValue(int(value or 0))
                spin.valueChanged.connect(
                    lambda number, n=node, f=name: self._set_param(n, f, int(number))
                )
                return spin
            double = QDoubleSpinBox()
            double.setRange(
                float(field_spec.get("min", 0.0)),
                float(field_spec.get("max", 300.0)),
            )
            double.setDecimals(1)
            double.setSingleStep(float(field_spec.get("step", 0.5)))
            try:
                double.setValue(float(value or 0.0))
            except (TypeError, ValueError):
                double.setValue(0.0)
            double.valueChanged.connect(
                lambda number, n=node, f=name: self._set_param(n, f, float(number))
            )
            return double
        if kind == "note":
            return None
        return None

    # ---------------------------------------------------- настройки команды
    def _populate_scenario_settings(self) -> None:
        if self.current is None:
            return
        head = QLabel(i18n.tr("commands.cmd_settings"))
        head.setStyleSheet(f"color: {ACCENT_PRIMARY}; font-weight: 600;")
        self.inspector_form.addRow(head)
        conc = QComboBox()
        for mode in CONCURRENCY_MODES:
            conc.addItem(_option_label("concurrency", mode), mode)
        idx = conc.findData(str(self.current.get("concurrency") or "skip"))
        conc.setCurrentIndex(max(0, idx))
        conc.currentIndexChanged.connect(
            lambda _i, c=conc: self._set_scenario_field("concurrency", c.currentData())
        )
        self.inspector_form.addRow(i18n.tr("commands.field.concurrency"), conc)
        steps = QSpinBox()
        steps.setRange(1, 256)
        steps.setValue(int(self.current.get("max_steps") or 64))
        steps.valueChanged.connect(
            lambda v: self._set_scenario_field("max_steps", int(v))
        )
        self.inspector_form.addRow(i18n.tr("commands.field.max_steps"), steps)
        timeout = QDoubleSpinBox()
        timeout.setRange(0.0, 3600.0)
        timeout.setDecimals(0)
        timeout.setSingleStep(10.0)
        timeout.setSuffix(" " + i18n.tr("commands.seconds_short"))
        timeout.setValue(float(self.current.get("timeout_sec") or 0.0))
        timeout.valueChanged.connect(
            lambda v: self._set_scenario_field("timeout_sec", float(v))
        )
        self.inspector_form.addRow(i18n.tr("commands.field.timeout_sec"), timeout)
        hint = QLabel(i18n.tr("commands.cmd_settings_hint"))
        hint.setObjectName("SubLabel")
        hint.setWordWrap(True)
        self.inspector_form.addRow(hint)

    def _set_scenario_field(self, key: str, value: Any) -> None:
        if self.current is None or self.current.get(key) == value:
            return
        self._push_undo()
        self.current[key] = value
        self._schedule_persist()

    # ------------------------------------------------ редактор групп условий
    def _rules_changed(self, node: dict[str, Any]) -> None:
        item = self.scene.node_items.get(node["id"])
        if item is not None:
            item.update()
        self._schedule_persist()
        self._refresh_validation()

    def _reload_node_inspector(self, node: dict[str, Any]) -> None:
        item = self.scene.node_items.get(node["id"])
        if item is not None:
            self._populate_inspector(item)
        self._rules_changed(node)

    def _rules_editor(
        self,
        node: dict[str, Any],
        group: dict[str, Any],
        depth: int,
        parent: dict[str, Any] | None = None,
    ) -> QWidget:
        box = QWidget()
        outer = QVBoxLayout(box)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)
        if depth > 0:
            header = QHBoxLayout()
            op_combo = _compact_combo(QComboBox())
            op_combo.addItem(_tr_or("commands.opt.groupop.all", "Все (И)"), "all")
            op_combo.addItem(_tr_or("commands.opt.groupop.any", "Хотя бы одно (ИЛИ)"), "any")
            op_combo.setCurrentIndex(1 if group.get("op") == "any" else 0)
            op_combo.currentIndexChanged.connect(
                lambda _i, g=group, c=op_combo, n=node: self._rule_group_changed(
                    g, "op", c.currentData(), n
                )
            )
            outer.addWidget(op_combo)
            negate = QCheckBox(i18n.tr("commands.rules_not"))
            negate.setChecked(bool(group.get("negate")))
            negate.toggled.connect(
                lambda checked, g=group, n=node: self._rule_group_changed(
                    g, "negate", bool(checked), n
                )
            )
            header.addWidget(negate)
            header.addStretch(1)
            del_btn = QPushButton("×")
            del_btn.setFixedWidth(32)
            del_btn.setStyleSheet("padding: 2px 0;")
            del_btn.setToolTip(i18n.tr("commands.rules_remove_group"))
            del_btn.clicked.connect(
                lambda _=False, g=group, n=node, p=parent: self._remove_rule_item(g, n, p)
            )
            header.addWidget(del_btn)
            outer.addLayout(header)
        for rule in list(group.get("rules") or []):
            if isinstance(rule, dict) and (rule.get("kind") == "group" or "rules" in rule):
                card = QFrame()
                card.setObjectName("Card")
                card_layout = QVBoxLayout(card)
                card_layout.setContentsMargins(6, 6, 6, 6)
                card_layout.addWidget(self._rules_editor(node, rule, depth + 1, group))
                outer.addWidget(card)
            elif isinstance(rule, dict):
                outer.addWidget(self._rule_row(node, group, rule))
        btn_row = QVBoxLayout()
        add_rule = QPushButton(i18n.tr("commands.rules_add"))
        add_rule.setProperty("variant", "ghost")
        add_rule.clicked.connect(
            lambda _=False, g=group, n=node: self._add_rule_item(g, n)
        )
        btn_row.addWidget(add_rule)
        if depth < MAX_RULE_DEPTH - 1:
            add_group = QPushButton(i18n.tr("commands.rules_add_group"))
            add_group.setProperty("variant", "ghost")
            add_group.clicked.connect(
                lambda _=False, g=group, n=node: self._add_rule_group(g, n)
            )
            btn_row.addWidget(add_group)
        outer.addLayout(btn_row)
        return box

    def _rule_row(
        self, node: dict[str, Any], group: dict[str, Any], rule: dict[str, Any]
    ) -> QWidget:
        frame = QFrame()
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(3)
        top = QHBoxLayout()
        combo = _compact_combo(QComboBox())
        for check in RULE_CHECKS:
            combo.addItem(_option_label("check", check), check)
        idx = combo.findData(str(rule.get("check") or "process_running"))
        if idx >= 0:
            combo.setCurrentIndex(idx)
        combo.currentIndexChanged.connect(
            lambda _i, r=rule, c=combo, n=node: self._rule_row_changed(
                r, "check", c.currentData(), n
            )
        )
        layout.addWidget(combo)
        negate = QCheckBox(i18n.tr("commands.rules_not"))
        negate.setChecked(bool(rule.get("negate")))
        negate.toggled.connect(
            lambda checked, r=rule, n=node: self._rule_row_changed(
                r, "negate", bool(checked), n
            )
        )
        top.addWidget(negate)
        top.addStretch(1)
        del_btn = QPushButton("×")
        del_btn.setFixedWidth(32)
        del_btn.setStyleSheet("padding: 2px 0;")
        del_btn.setToolTip(i18n.tr("commands.rules_remove"))
        del_btn.clicked.connect(
            lambda _=False, g=group, r=rule, n=node: self._remove_rule(g, r, n)
        )
        top.addWidget(del_btn)
        layout.addLayout(top)
        check = str(rule.get("check") or "process_running")
        for key in _RULE_FIELDS.get(check, ("value", "expected", "start", "end")):
            edit = QLineEdit(str(rule.get(key) or ""))
            edit.setPlaceholderText(_field_label("condition", key))
            edit.textEdited.connect(
                lambda text, r=rule, k=key, n=node: self._rule_row_changed(r, k, text, n)
            )
            layout.addWidget(edit)
        return frame

    def _rule_row_changed(
        self, rule: dict[str, Any], key: str, value: Any, node: dict[str, Any]
    ) -> None:
        rule[key] = value
        if key == "check":
            self._reload_node_inspector(node)  # у проверки свой набор полей
        else:
            self._rules_changed(node)

    def _rule_group_changed(
        self, group: dict[str, Any], key: str, value: Any, node: dict[str, Any]
    ) -> None:
        group[key] = value
        self._rules_changed(node)

    def _add_rule_item(self, group: dict[str, Any], node: dict[str, Any]) -> None:
        group.setdefault("rules", []).append(
            {
                "kind": "rule",
                "check": "process_running",
                "negate": False,
                "value": "",
                "expected": "",
                "start": "09:00",
                "end": "18:00",
            }
        )
        self._reload_node_inspector(node)

    def _add_rule_group(self, group: dict[str, Any], node: dict[str, Any]) -> None:
        group.setdefault("rules", []).append(
            {
                "kind": "group",
                "op": "all",
                "negate": False,
                "rules": [
                    {
                        "kind": "rule",
                        "check": "process_running",
                        "negate": False,
                        "value": "",
                        "expected": "",
                        "start": "09:00",
                        "end": "18:00",
                    }
                ],
            }
        )
        self._reload_node_inspector(node)

    def _remove_rule(
        self, group: dict[str, Any], rule: dict[str, Any], node: dict[str, Any]
    ) -> None:
        rules = group.get("rules") or []
        if rule in rules:
            rules.remove(rule)
        self._reload_node_inspector(node)

    def _remove_rule_item(
        self,
        group: dict[str, Any],
        node: dict[str, Any],
        parent: dict[str, Any] | None,
    ) -> None:
        if parent is not None:
            rules = parent.get("rules") or []
            if group in rules:
                rules.remove(group)
        self._reload_node_inspector(node)

    def _style_json_edit(self, edit: QPlainTextEdit) -> None:
        try:
            parsed = json.loads(edit.toPlainText() or "{}")
            valid = isinstance(parsed, dict)
        except json.JSONDecodeError:
            valid = False
        if valid:
            edit.setStyleSheet("")
        else:
            edit.setStyleSheet(f"border: 1px solid {ACCENT_DANGER};")

    def _on_json_changed(
        self, node: dict[str, Any], name: str, edit: QPlainTextEdit
    ) -> None:
        self._style_json_edit(edit)
        self._set_param(node, name, edit.toPlainText())

    def _set_param(self, node: dict[str, Any], name: str, value: Any) -> None:
        if node["params"].get(name) == value:
            return
        key = (str(node["id"]), str(name))
        now = time.monotonic()
        if key != self._last_edit_key or now - self._last_edit_time > 1.2:
            self._push_undo()
        self._last_edit_key = key
        self._last_edit_time = now
        node["params"][name] = value
        item = self.scene.node_items.get(node["id"])
        if item is not None:
            if node["kind"] == "switch" and name == "cases":
                item.sync_outputs()
                self.scene.prune_stale_edges(node["id"], node_outputs(node))
            item.update()
            if guide.CONTROL_FIELDS.get(node["kind"]) == name:
                QTimer.singleShot(0, lambda n=node["id"]: self._refresh_fields(n))
        self._schedule_persist()

    def _refresh_fields(self, node_id: str) -> None:
        item = self.scene.node_items.get(node_id)
        if item is not None and item.isSelected():
            self._populate_inspector(item)

    # -------------------------------------------------------------- гайд
    def _show_guide(self) -> None:
        dialog = guide.GuideDialog(self, {kind: _node_title(kind) for kind in NODE_SPECS})
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.example:
            self._create_example(dialog.example)

    def _create_example(self, example: tuple) -> None:
        name, nodes, edges = example
        self._save_now()
        try:
            names = {scenario["name"] for scenario in self.engine.all()}
            unique, number = name, 2
            while unique in names:
                unique, number = f"{name} {number}", number + 1
            created = self.engine.create(unique)
            built = []
            for kind, x, y, params in nodes:
                node = new_node(kind, x, y)
                node["params"].update(params)
                built.append(node)
            created["enabled"] = False
            created["nodes"] = built
            created["edges"] = [
                {"from": built[a]["id"], "to": built[b]["id"], **({"port": port} if port else {})}
                for a, b, port in edges
            ]
            self.engine.update(created)
        except ValueError as exc:
            QMessageBox.warning(self, i18n.tr("commands.window"), str(exc))
            return
        self.search_edit.clear()
        self.current = self.engine.find(created["id"])
        self._reload_list(select_id=created["id"])

    # -------------------------------------------------------------- сохранение
    def _schedule_persist(self) -> None:
        if self.current is None:
            return
        self._pending_save.start()

    def _save_now(self) -> None:
        self._pending_save.stop()
        if self.current is None:
            return
        try:
            self.engine.update(self.current)
        except Exception as exc:  # noqa: BLE001
            self.status.setText(i18n.tr("commands.save_failed", error=str(exc)))
        self._refresh_validation()

    # ---------------------------------------------------- шаги выполнения
    def _emit_node_event(self, payload: dict[str, Any]) -> None:
        try:
            self.node_event.emit(dict(payload))
        except RuntimeError:
            pass

    def _clear_active_node(self) -> None:
        self._highlight_gen += 1
        if self._active_node_id is not None:
            item = self.scene.node_items.get(self._active_node_id)
            if item is not None:
                item.active = False
                item.update()
        self._active_node_id = None

    MIN_HIGHLIGHT_MS = 450

    def _finish_highlight(self, node_id: str, generation: int) -> None:
        if self._active_node_id == node_id and self._highlight_gen == generation:
            self._clear_active_node()

    def _schedule_highlight_end(self, node_id: str) -> None:
        """Держит зелёную обводку хотя бы MIN_HIGHLIGHT_MS — быстрые шаги видно."""
        if self._active_node_id != node_id:
            return
        elapsed_ms = (time.monotonic() - self._active_started) * 1000.0
        remaining = self.MIN_HIGHLIGHT_MS - elapsed_ms
        if remaining <= 0:
            self._clear_active_node()
            return
        generation = self._highlight_gen
        QTimer.singleShot(
            int(remaining),
            lambda nid=node_id, gen=generation: self._finish_highlight(nid, gen),
        )

    def _on_node_event(self, payload: dict[str, Any]) -> None:
        if self.current is None:
            return
        if str(payload.get("scenario_id")) != str(self.current.get("id")):
            return
        node_id = str(payload.get("node_id") or "")
        kind = str(payload.get("kind") or "")
        phase = str(payload.get("phase") or "")
        title = _node_title(kind) if kind in NODE_SPECS else kind
        item = self.scene.node_items.get(node_id)
        elapsed = payload.get("elapsed_ms")
        if phase == "enter":
            self._clear_active_node()
            if item is not None:
                item.active = True
                item.update()
                self._active_node_id = node_id
                self._active_started = time.monotonic()
            self.status.setText(i18n.tr("commands.step_running", node=title))
        elif phase == "exit":
            self._schedule_highlight_end(node_id)
            if elapsed is not None:
                self.status.setText(
                    i18n.tr("commands.step_done", node=title, ms=f"{elapsed:.0f}")
                )
        elif phase == "error":
            self._schedule_highlight_end(node_id)
            error = str(payload.get("error") or "")
            self.status.setText(
                i18n.tr(
                    "commands.step_error",
                    node=title,
                    error=error,
                    ms=f"{elapsed:.0f}" if elapsed is not None else "?",
                )
            )

    # ---------------------------------------------------- импорт / экспорт
    def _export_current(self) -> None:
        if self.current is None:
            return
        self._save_now()
        data = self.engine.export_scenario(self.current["id"])
        if data is None:
            return
        safe_name = "".join(
            ch if ch.isalnum() or ch in "-_ " else "_" for ch in self.current["name"]
        ).strip() or "command"
        path, _selected = QFileDialog.getSaveFileName(
            self,
            i18n.tr("commands.export_title"),
            f"{safe_name}.json",
            "JSON (*.json)",
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=1)
        except OSError as exc:
            QMessageBox.warning(
                self, i18n.tr("commands.export_title"), i18n.tr("commands.export_failed", error=str(exc))
            )
            return
        self.status.setText(i18n.tr("commands.exported", path=path))

    def _import_scenario(self) -> None:
        path, _selected = QFileDialog.getOpenFileName(
            self, i18n.tr("commands.import_title"), "", "JSON (*.json)"
        )
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            QMessageBox.warning(
                self, i18n.tr("commands.import_title"), i18n.tr("commands.import_failed", error=str(exc))
            )
            return
        try:
            imported = self.engine.import_scenario(raw)
        except ScenarioImportError as exc:
            lines = [f"• {self._issue_text(issue)}" for issue in exc.issues]
            for tool, reason in exc.blocked:
                lines.append(
                    "• "
                    + i18n.tr(
                        "commands.import_blocked_tool", tool=tool, reason=reason
                    )
                )
            detail = "\n".join(lines) or str(exc)
            QMessageBox.warning(
                self, i18n.tr("commands.import_title"), i18n.tr("commands.import_blocked", details=detail)
            )
            return
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self, i18n.tr("commands.import_title"), i18n.tr("commands.import_failed", error=str(exc))
            )
            return
        self._reload_list(select_id=imported["id"])
        self.status.setText(
            i18n.tr("commands.imported", name=imported["name"])
        )

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        self._store_layout()
        self._save_now()
        self._poll_timer.stop()
        self._pending_save.stop()
        if self.engine.on_node == self._emit_node_event:
            self.engine.on_node = self._prev_on_node
        super().closeEvent(event)

    def accept(self) -> None:
        self._store_layout()
        self._save_now()
        super().accept()

    def reject(self) -> None:
        self._store_layout()
        self._save_now()
        super().reject()
