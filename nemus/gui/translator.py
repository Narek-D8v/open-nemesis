"""Окно переводчика для игрового режима (PySide6).

Два независимых слоя UI:

* ``_SelectionCard`` — одна карточка выделения, один QWidget на всё время
  работы. При новом тексте содержимое заменяется, старые запросы
  отменяются по номеру запроса. Оригинал свёрнут в 2 строки, перевод — в
  прокручиваемой области с ограничением высоты.
* ``GameOverlayManager`` — пул непрозрачных виджетов поверх текстовых блоков
  окна. На каждом тике делает diff: обновляет существующие, удаляет
  пропавшие, объединяет пересекающиеся прямоугольники.

Режимы разделены: если есть выделенный текст, показывается только карточка;
если выделения нет и включён игровой режим — только оверлей поверх окна.

Запуск отдельным процессом::

    python -m nemus.gui.translator [--live] [--text "..."] [--target auto|ru|en|hy]
"""

from __future__ import annotations

import argparse
import ctypes
import json
import platform
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QRect, Qt, QObject, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFontMetrics,
    QKeySequence,
    QPainter,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from nemus.core import live_translate as tr_live
from nemus.core import translator as tr

_WINDOWS = platform.system() == "Windows"
_MUTEX_NAME = "Local\\NemusTranslatorPopup"
_mutex_handle: int | None = None

_CARD_WIDTH = 380
_TARGET_STATE = Path("data/translate_target.json")

_CYRILLIC = tr._CYRILLIC
_LATIN = tr._LATIN
_ARMENIAN = tr._ARMENIAN

_STYLE = """
QLabel { background: transparent; }
#sel_src { color: #9a9aa5; font-size: 12px; }
#sel_dst { color: #f2f2f5; font-size: 16px; }
#sel_title { color: #d8d8e0; font-size: 12px; font-weight: 700; }
#sel_status { color: #8a8a96; font-size: 11px; }
QPushButton {
  color: #d8d8e0; background-color: rgba(255, 255, 255, 16);
  border: none; border-radius: 6px; padding: 4px 8px; font-size: 11px;
}
QPushButton:hover { background-color: rgba(255, 255, 255, 34); }
QPushButton:checked { background-color: rgba(124, 182, 255, 90); color: #ffffff; }
QPushButton:disabled { color: #6f6f7a; }
QScrollArea { background: transparent; border: none; }
QScrollBar:vertical { width: 8px; background: transparent; }
QScrollBar::handle:vertical {
  background: rgba(255, 255, 255, 45); border-radius: 4px; min-height: 24px;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
"""


def _single_instance() -> bool:
    """True, если это первое окно переводчика. Иначе второе окно не нужно."""
    global _mutex_handle
    if not _WINDOWS:
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        handle = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
        if not handle:
            return True
        _mutex_handle = int(handle)
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return False
        return True
    except Exception:  # noqa: BLE001
        return True


def _mouse_down(vk: int) -> bool:
    try:
        return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)
    except Exception:  # noqa: BLE001
        return False


class _Bridge(QObject):
    """Передаёт результат перевода из фонового потока в UI-поток."""

    done = Signal(str, str, int)  # (перевод, язык, номер запроса)
    refined = Signal(str, int)  # (уточнённый перевод, номер запроса)
    blocks = Signal(list, int, object)  # (блоки, номер обновления, отпечаток)
    unchanged = Signal(int)  # снимок окна не изменился — OCR не нужен


#: не делать десятки запросов перевода/уточнения одновременно
_TRANSLATE_SEM = threading.Semaphore(8)
_REFINE_SEM = threading.Semaphore(3)


def _block_key(text: str) -> str:
    return " ".join((text or "").lower().split())


def _image_signature(img) -> bytes | None:
    from nemus.core import ocr

    return ocr.image_signature(img)


def _signature_changed(old: bytes | None, new: bytes | None) -> bool:
    if not old or not new or len(old) != len(new):
        return True
    changed = sum(1 for a, b in zip(old, new) if abs(a - b) > 25)
    return changed > 25


def _monitor_map() -> list[tuple[int, int, int, int, QRect]]:
    """Сопоставляет физические мониторы Windows с логическими экранами Qt."""
    if not _WINDOWS:
        screens = QApplication.screens()
        return [
            (
                s.geometry().x(),
                s.geometry().y(),
                max(1, int(s.geometry().width() * s.devicePixelRatio())),
                max(1, int(s.geometry().height() * s.devicePixelRatio())),
                s.geometry(),
            )
            for s in screens
        ]
    result: list[tuple[int, int, int, int, QRect]] = []
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        by_name = {s.name(): s for s in QApplication.screens()}

        class _MI(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
                ("szDevice", wintypes.WCHAR * 32),
            ]

        MONITORENUMPROC = ctypes.WINFUNCTYPE(
            wintypes.BOOL,
            wintypes.HMONITOR,
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            wintypes.LPARAM,
        )

        def _cb(hmon, _hdc, _rc, _data):
            mi = _MI()
            mi.cbSize = ctypes.sizeof(_MI)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                screen = by_name.get(mi.szDevice)
                if screen is None:
                    return True
                r = mi.rcMonitor
                result.append(
                    (
                        r.left,
                        r.top,
                        max(1, r.right - r.left),
                        max(1, r.bottom - r.top),
                        screen.geometry(),
                    )
                )
            return True

        user32.EnumDisplayMonitors(0, None, MONITORENUMPROC(_cb), 0)
    except Exception:  # noqa: BLE001
        result = []
    if not result:
        for s in QApplication.screens():
            g = s.geometry()
            result.append((0, 0, max(1, g.width()), max(1, g.height()), g))
    return result


def _to_logical_rect(rect: list[int]) -> list[int]:
    """Физические пиксели экрана (OCR) → логические пиксели Qt."""
    x1, y1, x2, y2 = [int(v) for v in rect]
    cx = (x1 + x2) / 2.0
    cy = (y1 + y2) / 2.0
    monitors = _monitor_map()
    chosen = None
    for item in monitors:
        px, py, pw, ph, _g = item
        if px <= cx <= px + pw and py <= cy <= py + ph:
            chosen = item
            break
    if chosen is None:
        chosen = monitors[0]
    px, py, pw, ph, geom = chosen
    sx = geom.width() / float(pw)
    sy = geom.height() / float(ph)
    lx1 = round(geom.x() + (x1 - px) * sx)
    ly1 = round(geom.y() + (y1 - py) * sy)
    lx2 = round(geom.x() + (x2 - px) * sx)
    ly2 = round(geom.y() + (y2 - py) * sy)
    return [lx1, ly1, lx2, ly2]


def _exclude_from_capture(widget: QWidget) -> None:
    """Снимок экрана не видит виджет — под ним OCR читает исходный текст."""
    if not _WINDOWS:
        return
    try:
        hwnd = int(widget.winId())
        ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, 0x11)
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------
#  Игровой оверлей: пул виджетов поверх текстовых блоков окна
# --------------------------------------------------------------------------
class _BlockWidget(QWidget):
    """Непрозрачный виджет перевода ровно поверх исходного текста."""

    def __init__(self, rect: list[int]) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._rect = _to_logical_rect(rect)
        self._text = ""
        lay = QVBoxLayout(self)
        lay.setContentsMargins(5, 2, 5, 2)
        self.label = QLabel(self)
        self.label.setWordWrap(True)
        self.label.setStyleSheet("color: #f2f2f5; background: transparent;")
        self.label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        lay.addWidget(self.label)
        _exclude_from_capture(self)
        self.set_block(rect, "Перевожу…")

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#15151b"))
        painter.setPen(QColor("#2f3d55"))
        painter.drawRect(self.rect().adjusted(0, 0, -1, -1))
        painter.end()

    def set_rect(self, rect: list[int]) -> None:
        self._rect = _to_logical_rect(rect)
        self._apply_geometry()
        self._fit_text()

    def set_text(self, text: str) -> None:
        if text == self._text:
            return
        self._text = text
        self.label.setText(text)
        self._fit_text()

    def set_block(self, rect: list[int], text: str) -> None:
        self._rect = _to_logical_rect(rect)
        self._text = text
        self.label.setText(text)
        self._apply_geometry()
        self._fit_text()

    def _apply_geometry(self) -> None:
        x1, y1, x2, y2 = self._rect
        target = QRect(x1, y1, max(20, x2 - x1), max(10, y2 - y1))
        if self.geometry() != target:
            self.setGeometry(target)

    def _fit_text(self) -> None:
        """Подбирает кегль так, чтобы перевод влез ровно в прямоугольник."""
        x1, y1, x2, y2 = self._rect
        avail_w = max(8, (x2 - x1) - 10)
        avail_h = max(6, (y2 - y1) - 4)
        text = self._text
        font = self.label.font()
        font.setBold(True)
        chosen = 6
        for size in range(15, 5, -1):
            font.setPixelSize(size)
            metric = QFontMetrics(font)
            box = metric.boundingRect(
                QRect(0, 0, avail_w, 10000), Qt.TextFlag.TextWordWrap, text
            )
            if box.height() <= avail_h:
                chosen = size
                break
        font.setPixelSize(chosen)
        if self.label.font() != font:
            self.label.setFont(font)
        if self.label.width() != avail_w or self.label.height() != avail_h:
            self.label.setFixedSize(avail_w, avail_h)


def _rect_area(rect: list[int]) -> int:
    return max(0, rect[2] - rect[0]) * max(0, rect[3] - rect[1])


def _overlap_ratio(a: list[int], b: list[int]) -> float:
    """Пересечение / площадь меньшего прямоугольника."""
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    small = min(_rect_area(a), _rect_area(b))
    return inter / small if small > 0 else 0.0


def merge_blocks(blocks: list, overlap: float = 0.30) -> list[dict]:
    """Мержит блоки, чьи прямоугольники пересекаются больше чем на 30%."""
    clean: list[dict] = []
    for block in blocks or []:
        text = str(block.get("text") or "").strip()
        rect = [int(v) for v in (block.get("rect") or [])][:4]
        if not text or len(rect) < 4 or rect[2] - rect[0] < 10:
            continue
        clean.append({"text": text, "rect": rect})
    merged: list[dict] = []
    for cur in clean:
        placed = False
        for item in merged:
            if _overlap_ratio(cur["rect"], item["rect"]) > overlap:
                r = item["rect"]
                c = cur["rect"]
                item["rect"] = [
                    min(r[0], c[0]),
                    min(r[1], c[1]),
                    max(r[2], c[2]),
                    max(r[3], c[3]),
                ]
                if cur["text"] not in item["text"]:
                    item["text"] += "\n" + cur["text"]
                placed = True
                break
        if not placed:
            merged.append({"text": cur["text"], "rect": cur["rect"]})
    return merged


class GameOverlayManager(QObject):
    """Пул виджетов оверлея: dict[block_id, ...], diff, удаление пропавших."""

    needTranslate = Signal(str, str)  # (ключ текста, исходный текст)

    def __init__(self) -> None:
        super().__init__()
        self._items: dict[str, dict] = {}

    def __len__(self) -> int:
        return len(self._items)

    def items(self) -> list[dict]:
        return list(self._items.values())

    def sync(self, blocks: list) -> None:
        merged = merge_blocks(blocks)
        unused = list(self._items.items())
        fresh: dict[str, dict] = {}
        for index, block in enumerate(merged):
            text = block["text"]
            rect = block["rect"]
            key = _block_key(text)
            best_id = ""
            best_item: dict | None = None
            best_dist = 80
            for item_id, item in unused:
                if item["key"] != key:
                    continue
                dist = max(
                    abs(item["rect"][0] - rect[0]),
                    abs(item["rect"][1] - rect[1]),
                )
                if dist < best_dist:
                    best_dist = dist
                    best_id = item_id
                    best_item = item
            if best_item is not None:
                unused = [(i, it) for i, it in unused if i != best_id]
                if best_item["rect"] != rect or best_item["text"] != text:
                    best_item["rect"] = rect
                    best_item["text"] = text
                    best_item["widget"].set_rect(rect)
                fresh[f"{key}:{index}"] = best_item
            else:
                widget = _BlockWidget(rect)
                item = {"key": key, "text": text, "rect": rect, "widget": widget}
                widget.show()
                widget.raise_()
                fresh[f"{key}:{index}"] = item
                self.needTranslate.emit(key, text)
        for _item_id, item in unused:
            item["widget"].close()
            item["widget"].deleteLater()
        self._items = fresh

    def update_translation(self, key: str, text: str) -> None:
        for item in self._items.values():
            if item["key"] == key:
                item["widget"].set_text(tr.short_preview(text, 1500))

    def clear(self) -> None:
        for item in self._items.values():
            item["widget"].close()
            item["widget"].deleteLater()
        self._items.clear()


# --------------------------------------------------------------------------
#  Карточка выделения: строго один переиспользуемый QWidget
# --------------------------------------------------------------------------
class SelectionCardOverlay(QWidget):
    """Одна карточка перевода выделенного текста."""

    translateRequested = Signal(str, str, int)  # (текст, язык, request_id)
    refineRequested = Signal(str, str, str, str, int)  # source, draft, lang, style, req
    dismissed = Signal()

    def __init__(
        self, max_height_ratio: float = 0.45, default_lang: str = "ru"
    ) -> None:
        super().__init__(None)
        self.setObjectName("sel_card")
        self._default_lang = (
            default_lang if default_lang in ("ru", "en", "hy") else "ru"
        )
        self.setWindowTitle("Перевод")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setStyleSheet(_STYLE)
        self._ratio = max(0.2, min(0.9, float(max_height_ratio or 0.45)))
        self._gen = 0
        self._source = ""
        self._target = "auto"
        self._draft = ""
        self._final = ""
        self._lang = ""
        self._style = "normal"
        self._done = False
        self._refined = False
        self._anchor = QCursor.pos()
        self._source_full = ""
        self._source_expanded = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 10)
        outer.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(6)
        title = QLabel("Перевод", self)
        title.setObjectName("sel_title")
        head.addWidget(title)
        self.status_label = QLabel("", self)
        self.status_label.setObjectName("sel_status")
        head.addWidget(self.status_label)
        head.addStretch(1)
        self.lang_buttons: dict[str, QPushButton] = {}
        for code, label in (("ru", "RU"), ("en", "EN"), ("hy", "HY")):
            btn = QPushButton(label, self)
            btn.setCheckable(True)
            btn.setToolTip(f"Перевести на {label}")
            btn.setFixedHeight(24)
            btn.clicked.connect(lambda _=False, c=code: self._choose_lang(c))
            self.lang_buttons[code] = btn
            head.addWidget(btn)
        self.close_btn = QPushButton("×", self)
        self.close_btn.setToolTip("Закрыть")
        self.close_btn.setFixedWidth(26)
        self.close_btn.clicked.connect(self.dismiss)
        head.addWidget(self.close_btn)
        outer.addLayout(head)

        src_row = QHBoxLayout()
        src_row.setSpacing(6)
        self.src_label = QLabel("", self)
        self.src_label.setObjectName("sel_src")
        self.src_label.setWordWrap(True)
        self.src_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        src_row.addWidget(self.src_label, 1)
        self.toggle_src_btn = QPushButton("Оригинал", self)
        self.toggle_src_btn.setToolTip("Показать или свернуть оригинал")
        self.toggle_src_btn.clicked.connect(self._toggle_source)
        self.toggle_src_btn.setVisible(False)
        src_row.addWidget(self.toggle_src_btn, 0, Qt.AlignmentFlag.AlignTop)
        outer.addLayout(src_row)

        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.dst_label = QLabel("", self)
        self.dst_label.setObjectName("sel_dst")
        self.dst_label.setWordWrap(True)
        self.dst_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        )
        self.dst_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.dst_label.setStyleSheet("padding: 2px;")
        self.scroll.setWidget(self.dst_label)
        outer.addWidget(self.scroll)

        foot = QHBoxLayout()
        foot.setSpacing(6)
        self.copy_btn = QPushButton("Копировать", self)
        self.copy_btn.setEnabled(False)
        self.copy_btn.clicked.connect(self._copy)
        foot.addWidget(self.copy_btn)
        foot.addStretch(1)
        self.style_buttons: dict[str, QPushButton] = {}
        for code, label in (
            ("normal", "Обычно"),
            ("short", "Кратко"),
            ("slang", "Сленг"),
        ):
            btn = QPushButton(label, self)
            btn.setCheckable(True)
            btn.clicked.connect(lambda _=False, c=code: self._choose_style(c))
            self.style_buttons[code] = btn
            foot.addWidget(btn)
        self.style_buttons["normal"].setChecked(True)
        outer.addLayout(foot)

        self.setFixedWidth(_CARD_WIDTH)
        QShortcut(QKeySequence("Escape"), self, activated=self.dismiss)
        self._apply_limits()
        self._update_pills()

    # ------------------------------------------------------------ внешний вид
    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect().adjusted(1, 1, -1, -1)
        painter.setBrush(QColor(20, 20, 24, 241))
        painter.setPen(QColor(255, 255, 255, 34))
        painter.drawRoundedRect(rect, 12, 12)
        painter.end()

    def _apply_limits(self) -> None:
        screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        if screen is None:
            return
        max_h = max(160, int(screen.availableGeometry().height() * self._ratio))
        self.setMaximumHeight(max_h)
        scroll_h = max(60, max_h - 150)
        self.scroll.setMaximumHeight(scroll_h)
        fm = QFontMetrics(self.src_label.font())
        if not self._source_expanded:
            self.src_label.setMaximumHeight(fm.lineSpacing() * 2 + 2)
        else:
            self.src_label.setMaximumHeight(16777215)

    def _update_pills(self) -> None:
        for code, btn in self.lang_buttons.items():
            btn.setChecked(code == self._target)
        for code, btn in self.style_buttons.items():
            btn.setChecked(code == self._style)

    def _source_preview(self) -> str:
        clean = " ".join((self._source or "").split())
        if len(clean) <= 110:
            return clean
        return clean[:109].rstrip() + "…"

    def _toggle_source(self) -> None:
        self._source_expanded = not self._source_expanded
        self.src_label.setText(
            self._source_full if self._source_expanded else self._source_preview()
        )
        self.src_label.setToolTip(self._source_full)
        self.toggle_src_btn.setText("Свернуть" if self._source_expanded else "Оригинал")
        self._apply_limits()
        self.adjustSize()
        self.reposition()

    # ------------------------------------------------------------- запросы
    def next_request(self) -> int:
        self._gen += 1
        return self._gen

    def current_request(self) -> int:
        return self._gen

    def is_current(self, req: int) -> bool:
        return req == self._gen and bool(self._source)

    def current_style(self) -> str:
        return self._style

    def show_text(self, source: str, target: str = "auto") -> None:
        """Переиспользует то же окно для нового выделенного текста."""
        clean = (source or "").strip()
        self._source = clean
        self._source_full = clean
        self._source_expanded = False
        self._draft = ""
        self._final = ""
        self._lang = ""
        self._done = False
        self._refined = False
        self._style = "normal"
        self._anchor = QCursor.pos()
        self.status_label.setText("")
        self.src_label.setText(self._source_preview())
        self.src_label.setToolTip(clean)
        self.toggle_src_btn.setVisible(bool(clean) and len(clean) > 110)
        self.toggle_src_btn.setText("Оригинал")
        self.copy_btn.setEnabled(False)
        self.copy_btn.setText("Копировать")
        self.scroll.verticalScrollBar().setValue(0)
        self._update_pills()
        req = self.next_request()
        if not clean:
            self._target = "auto"
            self.dst_label.setText("Выделите текст мышкой.")
            self._update_pills()
            self._apply_limits()
            self.adjustSize()
            self.reveal()
            return
        resolved = self._resolve_target(clean, target)
        self._target = resolved
        self._update_pills()
        self.dst_label.setText("Перевожу…")
        self.status_label.setText("⚡ черновик")
        self._apply_limits()
        self.adjustSize()
        self.reveal()
        self.translateRequested.emit(clean, resolved, req)

    def _resolve_target(self, text: str, forced: str) -> str:
        forced = (forced or "").strip().lower()
        if forced in ("ru", "en", "hy", "hye"):
            return "hy" if forced == "hye" else forced
        return _auto_target(text, self._default_lang)

    def _choose_lang(self, code: str) -> None:
        if code not in self.lang_buttons:
            return
        self._target = code
        self._update_pills()
        _save_target(code)
        if not self._source:
            return
        self._draft = ""
        self._final = ""
        self._lang = ""
        self._done = False
        self._refined = False
        self.copy_btn.setEnabled(False)
        self.copy_btn.setText("Копировать")
        self.scroll.verticalScrollBar().setValue(0)
        self.dst_label.setText("Перевожу…")
        self.status_label.setText("⚡ черновик")
        req = self.next_request()
        self._apply_limits()
        self.adjustSize()
        self.reposition()
        self.translateRequested.emit(self._source, code, req)

    def _choose_style(self, style: str) -> None:
        if style not in self.style_buttons:
            return
        self._style = style
        self._update_pills()
        if not self._source or not self._done:
            return
        self.status_label.setText("⚡ черновик")
        req = self.next_request()
        self.refineRequested.emit(
            self._source, self._draft, self._lang, style, req
        )

    def apply_draft(self, translated: str, lang: str, req: int) -> None:
        if not self.is_current(req):
            return
        self._draft = translated or ""
        self._final = self._draft
        self._lang = lang or ""
        self._done = True
        self._refined = False
        self.status_label.setText("⚡ черновик")
        self._set_dst(self._draft or "Не удалось перевести")
        self.copy_btn.setEnabled(bool(self._draft))
        self._apply_limits()
        self.adjustSize()
        self.reposition()

    def apply_refined(self, refined: str, req: int) -> None:
        if not self.is_current(req) or not refined:
            return
        self._final = refined
        self._refined = True
        self.status_label.setText("✨ Немуся")
        self._set_dst(refined)
        self._apply_limits()
        self.adjustSize()
        self.reposition()

    def apply_error(self, req: int, message: str) -> None:
        if not self.is_current(req):
            return
        self._done = True
        self.status_label.setText("")
        self._set_dst(message)

    def _set_dst(self, text: str) -> None:
        """Меняет текст в том же виджете, сохраняя позицию скролла."""
        bar = self.scroll.verticalScrollBar()
        pos = bar.value()
        self.dst_label.setText(text)
        self.dst_label.adjustSize()
        QTimer.singleShot(0, lambda: bar.setValue(min(pos, bar.maximum())))

    def _copy(self) -> None:
        value = self._final or self._draft
        if not value:
            return
        try:
            QApplication.clipboard().setText(value)
        except Exception:  # noqa: BLE001
            pass
        self.copy_btn.setText("Скопировано ✓")
        QTimer.singleShot(
            1000,
            lambda: self.copy_btn.setText("Копировать"),
        )

    # --------------------------------------------------------- показ и место
    def reveal(self) -> None:
        if not self.isVisible():
            self.show()
        self.raise_()
        self.reposition()

    def reposition(self) -> None:
        """Ставит карточку рядом с курсором, не вылезая за экран."""
        if not self.isVisible():
            return
        pos = self._anchor
        screen = QApplication.screenAt(pos) or QApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        w = self.width()
        h = min(self.height(), area.height() - 16)
        gap = 14
        x = pos.x() + gap
        if x + w > area.right() - 8:
            x = pos.x() - w - gap
        x = min(max(area.left() + 8, x), area.right() - w - 8)
        y = pos.y() + gap
        if y + h > area.bottom() - 8:
            y = pos.y() - h - gap
        y = min(max(area.top() + 8, y), area.bottom() - h - 8)
        if self.x() != int(x) or self.y() != int(y):
            self.move(int(x), int(y))

    def dismiss(self) -> None:
        """Спрятать карточку и отменить незавершённые запросы."""
        self._gen += 1
        self._source = ""
        self._draft = ""
        self._final = ""
        self._done = False
        self.hide()
        self.dismissed.emit()


def _load_target_pref() -> str:
    try:
        data = json.loads(
            (Path(tr_live.PROJECT_ROOT) / _TARGET_STATE).read_text(
                encoding="utf-8"
            )
        )
        lang = str(data.get("lang") or "").strip().lower()
        if lang in ("ru", "en", "hy"):
            return lang
    except Exception:  # noqa: BLE001
        pass
    return ""


def _save_target(lang: str) -> None:
    try:
        path = Path(tr_live.PROJECT_ROOT) / _TARGET_STATE
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"lang": lang}), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001
        pass


def _auto_target(text: str, default_lang: str = "ru") -> str:
    """Авто по большинству букв: кириллица → EN (или сохранённый), иначе дефолт."""
    raw = text or ""
    default = default_lang if default_lang in ("ru", "en", "hy") else "ru"
    cyr = len(_CYRILLIC.findall(raw))
    lat = len(_LATIN.findall(raw))
    if _ARMENIAN.search(raw) or lat >= cyr:
        return default
    pref = _load_target_pref()
    if pref in ("en", "hy"):
        return pref
    return default if default in ("en", "hy") else "en"


class _Popup(QObject):
    """Контроллер: один экземпляр карточки + менеджер игрового оверлея."""

    def __init__(self, text: str, target: str, live: bool = False) -> None:
        super().__init__()
        self._live = live
        self._target = (target or "auto").strip().lower() or "auto"
        self._req = 0
        self._state_seq = 0
        self._block_cache: dict[str, dict] = {}
        self._block_req: dict[int, str] = {}
        self._refine_req: dict[int, str] = {}
        self._block_hwnd = 0
        self._blocks_active = False
        self._blocks_target = self._target
        self._refresh_gen = 0
        self._refresh_busy = False
        self._last_sig: bytes | None = None

        # настройки секции translate
        self._poll_ms = 1200
        self._refine_enabled = True
        self._max_ratio = 0.45
        self._ocr_langs: list[str] = ["rus", "eng", "hye"]
        default_lang = "ru"
        try:
            from nemus.config import load_config

            cfg = load_config()
            tcfg = getattr(cfg, "translate", None)
            if tcfg is not None:
                self._poll_ms = max(300, int(float(tcfg.poll_interval_sec) * 1000))
                self._max_ratio = float(tcfg.max_card_height_ratio)
                self._ocr_langs = list(tcfg.ocr_langs or self._ocr_langs)
                self._refine_enabled = bool(tcfg.refine_with_llm)
                if self._target == "auto" and str(tcfg.target_lang) in (
                    "ru",
                    "en",
                    "hy",
                    "auto",
                ):
                    self._target = str(tcfg.target_lang)
                if str(tcfg.target_lang) in ("ru", "en", "hy"):
                    default_lang = str(tcfg.target_lang)
                else:
                    reply = str(
                        getattr(cfg.assistant, "reply_language", "auto") or ""
                    ).lower()
                    gui_lang = str(
                        getattr(cfg.gui, "language", "") or ""
                    ).lower()
                    if reply in ("ru", "en", "hy"):
                        default_lang = reply
                    elif gui_lang in ("ru", "en", "hy"):
                        default_lang = gui_lang
            gm = getattr(cfg, "game_mode", None)
            if gm is not None:
                self._refine_enabled = self._refine_enabled and bool(
                    getattr(gm, "ai_refine", True)
                )
        except Exception:  # noqa: BLE001
            pass

        self.card = SelectionCardOverlay(
            max_height_ratio=self._max_ratio, default_lang=default_lang
        )
        self.card.translateRequested.connect(self._on_card_translate)
        self.card.refineRequested.connect(self._on_card_refine)
        self.card.dismissed.connect(self._on_card_dismissed)

        self.overlay = GameOverlayManager()
        self.overlay.needTranslate.connect(self._ensure_block_translation)

        self._bridge = _Bridge()
        self._bridge.done.connect(self._on_done)
        self._bridge.refined.connect(self._on_refined)
        self._bridge.blocks.connect(self._on_blocks_ready)
        self._bridge.unchanged.connect(self._on_unchanged)

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(self._poll_ms)
        self._refresh_timer.timeout.connect(self._refresh_tick)

        self._live_timer = QTimer(self)
        self._live_timer.setInterval(120)
        self._live_timer.timeout.connect(self._poll_live)
        if live:
            self._live_timer.start()

        self._btn_was_down = False
        self._outside_timer = QTimer(self)
        self._outside_timer.setInterval(50)
        self._outside_timer.timeout.connect(self._check_outside_click)
        self._outside_timer.start()

        if not live and text:
            self.card.show_text(text, self._target)

    # ------------------------------------------------------------- карточка
    def _on_card_dismissed(self) -> None:
        if not self._live:
            QApplication.quit()

    def _on_card_translate(self, source: str, target: str, req: int) -> None:
        threading.Thread(
            target=self._translate,
            args=(req, source, target),
            daemon=True,
            name="translate-selection",
        ).start()

    def _on_card_refine(
        self, source: str, draft: str, lang: str, style: str, req: int
    ) -> None:
        if not self._refine_enabled or not tr.can_refine(source):
            return
        threading.Thread(
            target=self._refine,
            args=(req, source, draft, lang, style),
            daemon=True,
            name="translate-card-refine",
        ).start()

    # -------------------------------------------------------- блоки окна
    def _stop_blocks(self) -> None:
        self._blocks_active = False
        self._refresh_timer.stop()
        self._refresh_gen += 1
        self._refresh_busy = False
        self._last_sig = None
        self.overlay.clear()

    def _show_blocks(
        self, blocks: list, hwnd: int = 0, sig: bytes | None = None
    ) -> None:
        """Показывает только игровой оверлей; карточка выделения закрывается."""
        self.card.dismiss()
        self._blocks_active = True
        # язык перевода один на всё окно, иначе блоки уходят в разные языки
        combined = "\n".join(str(b.get("text") or "") for b in (blocks or []))
        if self._target == "auto":
            self._blocks_target = self.card._resolve_target(
                combined, self._target
            )
        else:
            self._blocks_target = self._target
        self._block_hwnd = int(hwnd or 0)
        self._last_sig = sig if isinstance(sig, bytes) and sig else None
        self.overlay.sync(blocks)
        if self._block_hwnd:
            self._refresh_timer.start()
        else:
            self._refresh_timer.stop()

    def _apply_text_for_key(self, key: str) -> str:
        entry = self._block_cache.get(key)
        if not entry:
            return "Перевожу…"
        if entry.get("refined") or entry.get("final"):
            return str(entry.get("final") or entry.get("draft") or "Перевожу…")
        if entry.get("status") == "failed":
            return str(entry.get("draft") or "Не переведено")
        return "Перевожу…"

    def _refresh_block_widgets(self, key: str) -> None:
        self.overlay.update_translation(key, self._apply_text_for_key(key))

    def _ensure_block_translation(self, key: str, text: str) -> None:
        entry = self._block_cache.get(key)
        if entry and entry.get("status") in ("pending", "done"):
            # уже переведено — сразу подставить текст в новый виджет
            self._refresh_block_widgets(key)
            return
        self._req += 1
        req = self._req
        self._block_cache[key] = {
            "status": "pending",
            "source": text,
            "draft": "",
            "final": "",
            "lang": "",
            "refined": False,
            "req": req,
        }
        self._block_req[req] = key
        threading.Thread(
            target=self._translate,
            args=(req, text, self._blocks_target),
            daemon=True,
            name="translate-block",
        ).start()

    def _refresh_tick(self) -> None:
        if not self._blocks_active or not self._block_hwnd or self._refresh_busy:
            return
        self._refresh_busy = True
        self._refresh_gen += 1
        gen = self._refresh_gen
        threading.Thread(
            target=self._refresh_worker,
            args=(gen, self._block_hwnd),
            daemon=True,
            name="translate-refresh",
        ).start()

    def _refresh_worker(self, gen: int, hwnd: int) -> None:
        from nemus.core import ocr

        grabbed = ocr.grab_window_image(hwnd)
        if grabbed is None:
            self._bridge.blocks.emit([], gen, None)
            return
        img, origin = grabbed
        sig = _image_signature(img)
        if sig is not None and not _signature_changed(self._last_sig, sig):
            self._bridge.unchanged.emit(gen)
            return
        blocks = ocr.blocks_from_window_image(
            img, origin, langs=self._ocr_langs
        )
        self._bridge.blocks.emit(blocks, gen, sig)

    def _on_unchanged(self, gen: int) -> None:
        if gen == self._refresh_gen:
            self._refresh_busy = False

    def _on_blocks_ready(self, blocks: list, gen: int, sig: object = None) -> None:
        if gen != self._refresh_gen or not self._blocks_active:
            self._refresh_busy = False
            return
        if isinstance(sig, bytes):
            self._last_sig = sig
        self.overlay.sync(blocks)
        self._refresh_busy = False

    # -------------------------------------------------------------- события
    def _check_outside_click(self) -> None:
        card_visible = self.card.isVisible()
        active = card_visible or self._blocks_active
        if not active:
            self._btn_was_down = False
            return
        if _mouse_down(0x1B):  # Esc
            self._dismiss()
            return
        left = _mouse_down(0x01)
        right = _mouse_down(0x02)
        pressed = (left or right) and not self._btn_was_down
        self._btn_was_down = bool(left or right)
        if not pressed:
            return
        if right:
            self._dismiss()
            return
        pos = QCursor.pos()
        inside = False
        if card_visible and self.card.frameGeometry().contains(pos):
            inside = True
        if not inside and self._blocks_active:
            inside = any(
                item["widget"].frameGeometry().contains(pos)
                for item in self.overlay.items()
            )
        if not inside:
            self._dismiss()

    def _dismiss(self) -> None:
        """Спрятать оба слоя и отменить незавершённые запросы."""
        self.card.dismiss()
        self._stop_blocks()

    def _poll_live(self) -> None:
        try:
            data = json.loads(tr_live.state_path().read_text(encoding="utf-8"))
            seq = int(data.get("seq", 0))
            text = str(data.get("text", "")).strip()
        except (OSError, ValueError, TypeError):
            return
        if seq <= self._state_seq:
            return
        self._state_seq = seq
        self._target = str(data.get("target", self._target) or "auto")
        if data.get("mode") == "blocks" or "blocks" in data:
            blocks = data.get("blocks") or []
            hwnd = int(data.get("hwnd") or 0)
            sig = None
            try:
                raw_sig = str(data.get("sig") or "")
                sig = bytes.fromhex(raw_sig) if raw_sig else None
            except ValueError:
                sig = None
            if blocks:
                self._show_blocks(blocks, hwnd, sig)
            else:
                self._stop_blocks()
            return
        # обычный текст: только карточка выделения, игровой оверлей выключен
        self._stop_blocks()
        self.card.show_text(text, self._target)

    # ------------------------------------------------------------- перевод
    def _translate(self, req: int, text: str, target: str) -> None:
        try:
            with _TRANSLATE_SEM:
                translated, lang = tr.translate(text, target)
            self._bridge.done.emit(translated, lang, req)
        except Exception as exc:  # noqa: BLE001
            self._bridge.done.emit(f"Не удалось перевести: {exc}", "", req)

    def _refine(
        self,
        req: int,
        source: str,
        draft: str,
        lang: str,
        style: str = "normal",
    ) -> None:
        try:
            with _REFINE_SEM:
                refined = tr.refine_translation(
                    source, draft, lang, style=style
                )
        except Exception:  # noqa: BLE001
            refined = ""
        if refined:
            self._bridge.refined.emit(refined, req)

    def _on_done(self, translated: str, lang: str, seq: int = 0) -> None:
        key = self._block_req.pop(seq, None)
        if key is not None:
            entry = self._block_cache.get(key)
            if entry is not None:
                if lang:
                    entry.update(
                        status="done",
                        draft=translated,
                        final=translated,
                        lang=lang,
                    )
                    source_text = entry.get("source") or ""
                    # короткие подписи кнопок уточнять не нужно — быстрее
                    if (
                        self._refine_enabled
                        and len(source_text.strip()) >= 25
                        and tr.can_refine(source_text)
                    ):
                        self._refine_req[seq] = key
                        threading.Thread(
                            target=self._refine,
                            args=(
                                seq,
                                entry.get("source") or "",
                                translated,
                                lang,
                                "normal",
                            ),
                            daemon=True,
                            name="translate-refine-block",
                        ).start()
                else:
                    entry.update(status="failed", draft=translated, lang="")
                self._refresh_block_widgets(key)
            return
        # ответ карточки выделения: применяем только если запрос актуален
        if not self.card.is_current(seq):
            return
        if lang:
            self.card.apply_draft(translated, lang, seq)
            if self._refine_enabled and tr.can_refine(self.card._source):
                threading.Thread(
                    target=self._refine,
                    args=(
                        seq,
                        self.card._source,
                        translated,
                        lang,
                        self.card.current_style(),
                    ),
                    daemon=True,
                    name="translate-refine",
                ).start()
        else:
            self.card.apply_error(seq, translated)

    def _on_refined(self, refined: str, seq: int = 0) -> None:
        key = self._refine_req.pop(seq, None)
        if key is not None:
            entry = self._block_cache.get(key)
            if (
                entry is not None
                and refined
                and entry.get("final") == entry.get("draft")
            ):
                entry["final"] = refined
                entry["refined"] = True
                self._refresh_block_widgets(key)
            return
        self.card.apply_refined(refined, seq)

    def shutdown(self) -> None:
        self._live_timer.stop()
        self._outside_timer.stop()
        self._refresh_timer.stop()
        self.card.dismiss()
        self.card.close()
        self.overlay.clear()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nemus.gui.translator")
    parser.add_argument("--text", default="")
    parser.add_argument("--target", default="auto")
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args(argv)
    if not _single_instance():
        return 0
    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(not args.live)
    popup = _Popup(args.text or "", args.target or "auto", live=args.live)
    if args.live:
        # Import LiteLLM takes ~8 s on Windows. Warm it in the background so
        # the first refinement does not wait for it.
        def _warm_llm() -> None:
            try:
                from nemus.core.llm import warm_up

                warm_up()
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(
            target=_warm_llm, daemon=True, name="translate-warmup"
        ).start()
    if not args.live:
        popup.card.reveal()
    code = app.exec()
    popup.shutdown()
    return code


if __name__ == "__main__":
    raise SystemExit(main())
