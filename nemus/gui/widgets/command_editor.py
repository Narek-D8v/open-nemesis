"""Визуальный редактор команд (сценариев): граф узлов «триггер → действие».

Слева — список команд по группам, в центре — холст с карточками-узлами и
связями, справа — свойства выбранного узла. Связь создаётся перетаскиванием
от выходного кружка узла к другому узлу. Всё сохраняется в
``data/scenarios.json`` через :class:`~nemus.core.scenarios.ScenarioEngine`.
"""

from __future__ import annotations

import math
from typing import Any

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QPainter,
    QPainterPath,
    QPainterPathStroker,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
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
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from nemus.core.scenarios import (
    CATEGORIES,
    NODE_SPECS,
    ScenarioEngine,
    new_node,
    node_category_color_key,
    node_summary,
)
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
PORT_R = 6.0
GRID_STEP = 28

_CATEGORY_COLORS = {
    "trigger": ACCENT_PRIMARY,
    "flow": ACCENT_SECONDARY,
    "action": ACCENT_SUCCESS,
}


def _elide(text: str, limit: int = 30) -> str:
    one_line = " ".join(str(text).split())
    return one_line if len(one_line) <= limit else one_line[: limit - 1] + "…"


def _category_color(kind: str) -> str:
    return _CATEGORY_COLORS.get(node_category_color_key(kind), ACCENT_PRIMARY)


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
        else:
            color = BORDER_STRONG
            self.setCursor(Qt.CursorShape.ArrowCursor)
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
        self.input_port = PortItem(self, "", False)
        outputs = NODE_SPECS[node["kind"]].get("outputs") or ["out"]
        self.output_ports: dict[str, PortItem] = {
            name: PortItem(self, name, True) for name in outputs
        }
        self.layout_ports()

    def layout_ports(self) -> None:
        self.input_port.setPos(0, NODE_H / 2)
        outs = list(self.output_ports.values())
        if len(outs) == 1:
            outs[0].setPos(NODE_W, NODE_H / 2)
        else:
            outs[0].setPos(NODE_W, 18)
            outs[1].setPos(NODE_W, 46)

    def boundingRect(self) -> QRectF:  # noqa: N802
        return QRectF(-PORT_R - 1, -1, NODE_W + (PORT_R + 1) * 2, NODE_H + 2)

    def paint(self, painter: QPainter, option: Any, widget: Any = None) -> None:
        kind = self.node["kind"]
        params = self.node.get("params") or {}
        color = _category_color(kind)
        rect = QRectF(0, 0, NODE_W, NODE_H)
        card = QPainterPath()
        card.addRoundedRect(rect, 12, 12)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillPath(card, QColor(BG_ELEVATED))
        # шапка в цвете категории
        painter.save()
        painter.setClipPath(card)
        header_fill = QColor(color)
        header_fill.setAlpha(42)
        painter.fillRect(QRectF(0, 0, NODE_W, HEADER_H), header_fill)
        painter.restore()
        painter.setPen(QPen(QColor(color), 1.4))
        painter.drawLine(QPointF(0, HEADER_H), QPointF(NODE_W, HEADER_H))
        border = QColor(ACCENT_PRIMARY if self.isSelected() else BORDER_LIGHT)
        painter.setPen(QPen(border, 2.0 if self.isSelected() else 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(card)

        font = QFont(painter.font())
        font.setPointSizeF(9.5)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor(TEXT))
        painter.drawText(
            QRectF(12, 0, NODE_W - 24, HEADER_H),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            NODE_SPECS[kind]["title"],
        )
        font.setBold(False)
        font.setPointSizeF(8.5)
        painter.setFont(font)
        painter.setPen(QColor(TEXT_DIM))
        painter.drawText(
            QRectF(12, HEADER_H, NODE_W - 24, NODE_H - HEADER_H),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            _elide(node_summary(kind, params)),
        )
        if kind == "condition":
            painter.setFont(font)
            painter.setPen(QColor(ACCENT_SUCCESS))
            painter.drawText(
                QRectF(NODE_W - 50, 11, 38, 14),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                "да",
            )
            painter.setPen(QColor(ACCENT_DANGER))
            painter.drawText(
                QRectF(NODE_W - 50, 39, 38, 14),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                "нет",
            )

    def itemChange(self, change: QGraphicsItem.GraphicsItemChange, value: Any) -> Any:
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
        self.selectionChanged.connect(self.dialog._on_selection_changed)

    # --------------------------------------------------------------- загрузка
    def load(self, scenario: dict[str, Any] | None) -> None:
        self.clear()
        self.node_items = {}
        self.edge_items = []
        self._connecting = None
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
    def add_node(self, kind: str, x: float, y: float) -> NodeItem | None:
        if self.scenario is None:
            return None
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
        self.edge_items = [
            item
            for item in self.edge_items
            if id(item.edge) not in dead_edges
            and item.edge["from"] not in dead_ids
            and item.edge["to"] not in dead_ids
        ]
        self.refresh_edges()
        self.dialog._schedule_persist()
        self.dialog._on_selection_changed()

    def auto_layout(self) -> None:
        if self.scenario is None:
            return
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
            for row, node in enumerate(items):
                x = float(column * 300 + 40)
                y = float(row * 120 + 40)
                node["x"], node["y"] = x, y
                item = self.node_items.get(node["id"])
                if item is not None:
                    item.setPos(x, y)
        self.refresh_edges()
        self.dialog._schedule_persist()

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
                }
                event.accept()
                return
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
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: Any) -> None:  # noqa: N802
        if self._connecting is not None and event.button() == Qt.MouseButton.LeftButton:
            conn = self._connecting
            target = self._node_at(event.scenePos())
            self._cancel_connection()
            if (
                self.scenario is not None
                and target is not None
                and target.node["id"] != conn["src"]
            ):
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
                    self.scenario["edges"].append(edge)
                    item = EdgeItem(self, edge)
                    self.addItem(item)
                    self.edge_items.append(item)
                    item.update_path()
                    self.dialog._schedule_persist()
            event.accept()
            return
        super().mouseReleaseEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self.dialog._schedule_persist()

    def keyPressEvent(self, event: Any) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.delete_selected()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape and self._connecting is not None:
            self._cancel_connection()
            event.accept()
            return
        super().keyPressEvent(event)


class NodeView(QGraphicsView):
    """Представление холста: сетка, масштаб по Ctrl+колесо."""

    def __init__(self, scene: NodeScene, parent: QWidget | None = None) -> None:
        super().__init__(scene, parent)
        self.setRenderHints(
            QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing
        )
        self.setDragMode(QGraphicsView.DragMode.RubberBandDrag)
        self.setTransformationAnchor(
            QGraphicsView.ViewportAnchor.AnchorUnderMouse
        )
        self.setViewportUpdateMode(
            QGraphicsView.ViewportUpdateMode.FullViewportUpdate
        )
        self.setBackgroundBrush(QColor(BG))
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMinimumSize(460, 400)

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
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            factor = 1.15 if event.angleDelta().y() > 0 else 1 / 1.15
            current = self.transform().m11()
            if 0.35 <= current * factor <= 2.5:
                self.scale(factor, factor)
            event.accept()
            return
        super().wheelEvent(event)


class CommandEditorDialog(QDialog):
    """Окно редактирования команд (сценариев Немуси)."""

    def __init__(
        self, engine: ScenarioEngine, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.engine = engine
        self.current: dict[str, Any] | None = None
        self._loading = False
        self._futures: list[tuple[Any, str]] = []
        self._pending_save = QTimer(self)
        self._pending_save.setSingleShot(True)
        self._pending_save.setInterval(350)
        self._pending_save.timeout.connect(self._save_now)
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(120)
        self._poll_timer.timeout.connect(self._poll_runs)

        self.setWindowTitle(i18n.tr("commands.window"))
        self.resize(1240, 760)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        top = QHBoxLayout()
        title = QLabel(i18n.tr("commands.title"))
        title.setObjectName("HeaderLabel")
        top.addWidget(title)
        top.addStretch(1)

        self.add_btn = QPushButton(i18n.tr("commands.add_node"))
        self.add_btn.setProperty("variant", "ghost")
        self.add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._add_menu = QMenu(self)
        for category, label in CATEGORIES:
            section = self._add_menu.addMenu(label)
            for kind, spec in NODE_SPECS.items():
                if spec["category"] != category:
                    continue
                section.addAction(
                    spec["title"], lambda checked=False, k=kind: self._add_node(k)
                )
        self.add_btn.setMenu(self._add_menu)
        top.addWidget(self.add_btn)

        self.layout_btn = QPushButton(i18n.tr("commands.auto_layout"))
        self.layout_btn.setProperty("variant", "ghost")
        self.layout_btn.clicked.connect(self._auto_layout)
        top.addWidget(self.layout_btn)

        self.run_btn = QPushButton(i18n.tr("commands.run"))
        self.run_btn.setProperty("variant", "primary")
        self.run_btn.clicked.connect(self._run_current)
        top.addWidget(self.run_btn)
        root.addLayout(top)

        body = QHBoxLayout()
        body.setSpacing(12)

        # --- левая панель: список команд
        left = QWidget()
        left.setFixedWidth(250)
        left_box = QVBoxLayout(left)
        left_box.setContentsMargins(0, 0, 0, 0)
        left_box.setSpacing(8)
        self.list = QListWidget()
        self.list.setObjectName("CommandList")
        self.list.currentItemChanged.connect(self._on_item_changed)
        self.list.itemChanged.connect(self._on_item_check)
        left_box.addWidget(self.list, 1)
        list_buttons = QHBoxLayout()
        new_btn = QPushButton(i18n.tr("commands.new"))
        new_btn.setProperty("variant", "ghost")
        new_btn.clicked.connect(self._new_scenario)
        self.delete_btn = QPushButton(i18n.tr("commands.delete"))
        self.delete_btn.setProperty("variant", "ghost")
        self.delete_btn.clicked.connect(self._delete_scenario)
        list_buttons.addWidget(new_btn, 1)
        list_buttons.addWidget(self.delete_btn, 1)
        left_box.addLayout(list_buttons)
        body.addWidget(left)

        # --- центр: холст
        self.scene = NodeScene(self)
        self.view = NodeView(self.scene, self)
        body.addWidget(self.view, 1)

        # --- правая панель: свойства узла
        right = QFrame()
        right.setFixedWidth(280)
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
        self.inspector_form = QFormLayout(self.inspector_body)
        self.inspector_form.setContentsMargins(0, 0, 0, 0)
        self.inspector_form.setSpacing(8)
        scroll.setWidget(self.inspector_body)
        right_box.addWidget(scroll, 1)
        self.node_delete_btn = QPushButton(i18n.tr("commands.node_delete"))
        self.node_delete_btn.setProperty("variant", "ghost")
        self.node_delete_btn.clicked.connect(self._delete_selected_nodes)
        self.node_delete_btn.setVisible(False)
        right_box.addWidget(self.node_delete_btn)
        body.addWidget(right)

        root.addLayout(body, 1)
        self.status = QLabel("")
        self.status.setObjectName("SubLabel")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        self._reload_list()
        self._populate_inspector(None)

    # ------------------------------------------------------------------ список
    def _reload_list(self, select_id: str | None = None) -> None:
        self._loading = True
        self.list.blockSignals(True)
        self.list.clear()
        scenarios = self.engine.all()
        groups: dict[str, list[dict[str, Any]]] = {}
        for scenario in scenarios:
            groups.setdefault(scenario.get("group") or "", []).append(scenario)
        selected_item: QListWidgetItem | None = None
        for index, (group, items) in enumerate(groups.items()):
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
            self._open_scenario(selected_item.data(Qt.ItemDataRole.UserRole))
        elif self.current is None and scenarios:
            self.list.setCurrentRow(1 if self.list.count() > 1 and self.list.item(0).flags() == Qt.ItemFlag.NoItemFlags else 0)
        elif not scenarios:
            self.current = None
            self._loading = True
            self.scene.load(None)
            self._loading = False
            self._populate_inspector(None)
            self.status.setText(i18n.tr("commands.empty"))

    def _on_item_changed(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        if self._loading or current is None:
            return
        scenario_id = current.data(Qt.ItemDataRole.UserRole)
        if not isinstance(scenario_id, str):
            return
        self._save_now()
        self._open_scenario(scenario_id)

    def _open_scenario(self, scenario_id: str) -> None:
        scenario = self.engine.find(scenario_id)
        if scenario is None:
            return
        self.current = scenario
        self._loading = True
        self.scene.load(scenario)
        self._loading = False
        self._populate_inspector(None)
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
        self.engine.delete(scenario_id)
        remaining = self.engine.all()
        self.current = remaining[0] if remaining else None
        self._reload_list()
        if self.current is None:
            self._loading = True
            self.scene.load(None)
            self._loading = False
            self._populate_inspector(None)

    # ---------------------------------------------------------------- холст
    def _center_view(self) -> None:
        if self.current is None or not self.current["nodes"]:
            self.view.centerOn(0, 0)
            return
        xs = [float(node.get("x", 0.0)) for node in self.current["nodes"]]
        ys = [float(node.get("y", 0.0)) for node in self.current["nodes"]]
        self.view.centerOn(
            (min(xs) + max(xs) + NODE_W) / 2,
            (min(ys) + max(ys) + NODE_H) / 2,
        )

    def _add_node(self, kind: str) -> None:
        if self.current is None:
            self.status.setText(i18n.tr("commands.empty"))
            return
        center = self.view.mapToScene(self.view.viewport().rect().center())
        offset = (len(self.current["nodes"]) % 6) * 26.0
        item = self.scene.add_node(
            kind, center.x() - NODE_W / 2 + offset, center.y() - NODE_H / 2 + offset
        )
        if item is not None:
            self._populate_inspector(item)

    def _delete_selected_nodes(self) -> None:
        self.scene.delete_selected()

    def _auto_layout(self) -> None:
        if self.current is None:
            return
        self.scene.auto_layout()
        self._center_view()

    def _run_current(self) -> None:
        if self.current is None:
            return
        self._save_now()
        name = self.current["name"]
        self.status.setText(i18n.tr("commands.running", name=name))
        future = self.engine.run_async(self.current["id"])
        if future is None:
            self.status.setText(i18n.tr("commands.busy", name=name))
            return
        if hasattr(future, "done"):
            self._futures.append((future, name))
            self._poll_timer.start()
        else:
            self._show_result(future)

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

    def _show_result(self, result: Any) -> None:
        text = result.text() if hasattr(result, "text") else str(result)
        self.status.setText(text.replace("\n", "  ·  "))
        if self.parent() is not None and hasattr(self.parent(), "chat"):
            try:
                block = text.replace("\n", " — ")
                self.parent().chat.add_system(f"▶ {block}")
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ инспектор
    def _clear_inspector(self) -> None:
        while self.inspector_form.rowCount():
            row = self.inspector_form.takeRow(0)
            for layout_item in (row.labelItem, row.fieldItem):
                widget = layout_item.widget() if layout_item is not None else None
                if widget is not None:
                    widget.deleteLater()

    def _on_selection_changed(self) -> None:
        if self._loading:
            return
        nodes = [
            item for item in self.scene.selectedItems() if isinstance(item, NodeItem)
        ]
        self._populate_inspector(nodes[0] if len(nodes) == 1 else None)

    def _populate_inspector(self, node_item: NodeItem | None) -> None:
        self._clear_inspector()
        self.node_delete_btn.setVisible(node_item is not None)
        if node_item is None:
            hint = QLabel(i18n.tr("commands.select_node"))
            hint.setObjectName("SubLabel")
            hint.setWordWrap(True)
            self.inspector_form.addRow(hint)
            return
        node = node_item.node
        kind = node["kind"]
        spec = NODE_SPECS[kind]
        params = node["params"]
        for field_spec in spec["fields"]:
            name = field_spec["name"]
            label = QLabel(field_spec["label"])
            label.setObjectName("SubLabel")
            widget = self._make_field_widget(node, field_spec, params.get(name))
            if widget is None:
                self.inspector_form.addRow(label)
                continue
            self.inspector_form.addRow(label, widget)

    def _make_field_widget(
        self, node: dict[str, Any], field_spec: dict[str, Any], value: Any
    ) -> QWidget | None:
        kind_type = field_spec["type"]
        name = field_spec["name"]
        if kind_type == "text":
            edit = QLineEdit(str(value or ""))
            edit.textEdited.connect(
                lambda text, n=node, f=name: self._set_param(n, f, text)
            )
            return edit
        if kind_type == "json":
            edit = QPlainTextEdit(str(value or "{}"))
            edit.setFixedHeight(72)
            edit.textChanged.connect(
                lambda n=node, f=name, e=edit: self._set_param(n, f, e.toPlainText())
            )
            return edit
        if kind_type == "choice":
            combo = QComboBox()
            combo.addItems(list(field_spec.get("options") or []))
            if value in (field_spec.get("options") or []):
                combo.setCurrentText(str(value))
            combo.currentTextChanged.connect(
                lambda text, n=node, f=name: self._set_param(n, f, text)
            )
            return combo
        if kind_type == "number":
            default = field_spec.get("default")
            if isinstance(default, int) and not isinstance(default, bool):
                spin = QSpinBox()
                spin.setRange(0, 10080)
                spin.setValue(int(value or 0))
                spin.valueChanged.connect(
                    lambda number, n=node, f=name: self._set_param(n, f, int(number))
                )
                return spin
            double = QDoubleSpinBox()
            double.setRange(0.0, 300.0)
            double.setDecimals(1)
            double.setSingleStep(0.5)
            try:
                double.setValue(float(value or 0.0))
            except (TypeError, ValueError):
                double.setValue(0.0)
            double.valueChanged.connect(
                lambda number, n=node, f=name: self._set_param(n, f, float(number))
            )
            return double
        return None

    def _set_param(self, node: dict[str, Any], name: str, value: Any) -> None:
        node["params"][name] = value
        item = self.scene.node_items.get(node["id"])
        if item is not None:
            item.update()
        self._schedule_persist()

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

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        self._save_now()
        self._poll_timer.stop()
        self._pending_save.stop()
        super().closeEvent(event)

    def accept(self) -> None:
        self._save_now()
        super().accept()

    def reject(self) -> None:
        self._save_now()
        super().reject()
