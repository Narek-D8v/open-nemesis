"""Круговая командная палитра (Ctrl+Alt+K) в стиле колеса GTA.

Одно прозрачное безрамочное окно поверх всего: в центре — поиск и название
выбранного действия, вокруг — секторы. Выбор считается по углу курсора от
центра.

Два режима:
* удержание: зажал Ctrl+Alt+K, подвинул курсор в сектор, отпустил клавиши —
  действие запускается сразу;
* тап: быстро нажал и отпустил (курсор в мёртвой зоне) — колесо остаётся,
  фокус в строке поиска, можно печатать и выбрать Enter.

Также работает как отдельный процесс для headless-демона:
``python -m nemus.gui.radial_palette --remote <файл-результата>``.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import platform
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFont,
    QFontMetrics,
    QKeyEvent,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit

_WINDOWS = platform.system() == "Windows"

#: сколько действий показываем на колесе одновременно (1–8 как в GTA)
MAX_SECTORS = 8
R_IN = 84.0
R_OUT = 196.0
R_ACTIVE_EXTRA = 8.0
DEADZONE = 58.0
#: удержание короче этого считается тапом (колесо остаётся для поиска)
HOLD_MS = 250.0

RESULT_FILE = "data/palette_choice.json"
_MUTEX_NAME = "Local\\NemusRadialPalette"
_mutex_handle: int | None = None

_VK_CONTROL = 0x11
_VK_MENU = 0x12
_VK_K = 0x4B


@dataclass
class RadialAction:
    """Одно действие колеса."""

    title: str
    hint: str = ""
    keywords: str = ""
    run: Callable[[], None] = field(default=lambda: None)
    action_id: str = ""
    arg: str = ""

    def matches(self, needle: str) -> bool:
        if not needle:
            return True
        haystack = f"{self.title} {self.hint} {self.keywords}".lower()
        return all(part in haystack for part in needle.lower().split())


def get_sector_index(
    cx: float,
    cy: float,
    mx: float,
    my: float,
    count: int,
    deadzone: float = DEADZONE,
) -> int:
    """Номер сектора под курсором или -1 (в мёртвой зоне / нет секторов)."""
    if count <= 0:
        return -1
    dx, dy = mx - cx, my - cy
    dist = math.hypot(dx, dy)
    if dist < deadzone:
        return -1
    angle = math.degrees(math.atan2(dy, dx)) + 90.0
    if angle < 0:
        angle += 360.0
    sector_size = 360.0 / count
    shifted = (angle + sector_size / 2.0) % 360.0
    return int(shifted // sector_size) % count


def _keys_down() -> bool:
    """Зажаты ли сейчас Ctrl/Alt/K (для режима удержания)."""
    if not _WINDOWS:
        return False
    try:
        user32 = ctypes.windll.user32
        return any(
            user32.GetAsyncKeyState(vk) & 0x8000
            for vk in (_VK_CONTROL, _VK_MENU, _VK_K)
        )
    except Exception:  # noqa: BLE001
        return False


def _sector_path(
    cx: float, cy: float, r_in: float, r_out: float, start_deg: float, span_deg: float
) -> QPainterPath:
    path = QPainterPath()
    outer = QRectF(cx - r_out, cy - r_out, 2 * r_out, 2 * r_out)
    inner = QRectF(cx - r_in, cy - r_in, 2 * r_in, 2 * r_in)
    path.arcMoveTo(outer, start_deg)
    path.arcTo(outer, start_deg, span_deg)
    path.arcTo(inner, start_deg + span_deg, -span_deg)
    path.closeSubpath()
    return path


def load_macro_actions(
    macros_dir: str | Path | None,
    *,
    action_id: str = "macro",
    run_factory: Callable[[str], Callable[[], None]] | None = None,
) -> list[RadialAction]:
    """Действия для макросов из <workspace>/macros/*.json."""
    if not macros_dir:
        return []
    folder = Path(macros_dir)
    try:
        files = sorted(
            folder.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True
        )
    except OSError:
        files = []
    actions: list[RadialAction] = []
    for path in files[:6]:
        name = path.stem
        runner = run_factory(name) if run_factory is not None else (lambda: None)
        actions.append(
            RadialAction(
                title=f"Макрос: {name}",
                hint="запустить сохранённый макрос",
                keywords=f"макрос macro {name}",
                run=runner,
                action_id=action_id,
                arg=name,
            )
        )
    return actions


class RadialPalette(QDialog):
    """Круговое окно выбора действия поверх всего экрана."""

    def __init__(
        self,
        actions: list[RadialAction],
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setMouseTracking(True)

        self._all = list(actions)
        self._filtered: list[RadialAction] = list(self._all)
        self._offset = 0
        self._selected = 0
        self._active_sector = -1
        self._chosen: RadialAction | None = None
        self._cx = 0.0
        self._cy = 0.0
        self._tap_mode = False
        self._was_down = False
        self._held_ms = 0.0
        self._last_tick = time.monotonic()
        #: плавное увеличение активного сектора 0..1
        self._glow: dict[int, float] = {}

        self.edit = QLineEdit(self)
        self.edit.setPlaceholderText("поиск…")
        self.edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.edit.setStyleSheet(
            "QLineEdit { color: #f2f2f5; background: rgba(255,255,255,14);"
            " border: 1px solid rgba(255,255,255,30); border-radius: 8px;"
            " font-size: 11px; padding: 2px 6px; }"
        )
        self.edit.textChanged.connect(self._on_filter_changed)
        self.edit.returnPressed.connect(self._accept_current)
        self.edit.installEventFilter(self)

        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)

    # ------------------------------------------------------------------ показ
    def _open_at_cursor(self) -> None:
        screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        geo = screen.geometry() if screen is not None else self.rect()
        self.setGeometry(geo)
        local = QPoint(QCursor.pos().x() - geo.x(), QCursor.pos().y() - geo.y())
        margin = R_OUT + R_ACTIVE_EXTRA + 26
        self._cx = float(min(max(local.x(), margin), geo.width() - margin))
        self._cy = float(min(max(local.y(), margin), geo.height() - margin))
        self._position_edit()
        self._was_down = _keys_down()
        self._tap_mode = not self._was_down
        self._held_ms = 0.0
        self._selected = 0
        self._offset = 0
        self._active_sector = -1
        self._glow.clear()
        self._last_tick = time.monotonic()
        self._refresh_filtered()
        if self._tap_mode:
            self.edit.setFocus(Qt.FocusReason.OtherFocusReason)

    def _position_edit(self) -> None:
        w, h = 122, 24
        self.edit.setGeometry(
            int(self._cx - w / 2), int(self._cy + 32), w, h
        )

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._open_at_cursor()
        self._timer.start()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._timer.stop()
        super().closeEvent(event)

    def chosen(self) -> RadialAction | None:
        return self._chosen

    # --------------------------------------------------------------- фильтр
    def _on_filter_changed(self, text: str) -> None:
        self._refresh_filtered()

    def _refresh_filtered(self) -> None:
        needle = self.edit.text().strip()
        self._filtered = [a for a in self._all if a.matches(needle)]
        self._offset = 0
        if self._selected >= len(self._filtered) or self._selected < 0:
            self._selected = 0
        self._glow.clear()
        self.update()

    def _visible(self) -> list[RadialAction]:
        end = self._offset + MAX_SECTORS
        return self._filtered[self._offset : end]

    # ---------------------------------------------------------------- выбор
    def _move_selection(self, delta: int) -> None:
        total = len(self._filtered)
        if total <= 0:
            return
        self._selected = (self._selected + delta) % total
        if self._selected < self._offset:
            self._offset = self._selected
        elif self._selected >= self._offset + MAX_SECTORS:
            self._offset = self._selected - MAX_SECTORS + 1
        self.update()

    def _select_index(self, index: int) -> None:
        if index < 0:
            return
        target = self._offset + index
        if 0 <= target < len(self._filtered):
            self._selected = target
        self.update()

    def _accept_current(self) -> None:
        if not self._filtered:
            return
        self._chosen = self._filtered[self._selected]
        self._finish()

    def _accept_sector(self, sector: int) -> None:
        items = self._visible()
        if 0 <= sector < len(items):
            self._chosen = items[sector]
            self._finish()

    def _finish(self) -> None:
        self._timer.stop()
        self.accept()
        self.close()

    def _cancel(self) -> None:
        self._chosen = None
        self._timer.stop()
        self.reject()
        self.close()

    # ------------------------------------------------------------ таймер/мышь
    def _tick(self) -> None:
        now = time.monotonic()
        dt = min(0.1, now - self._last_tick)
        self._last_tick = now

        local = self.mapFromGlobal(QCursor.pos())
        items = self._visible()
        sector = -1
        if items:
            sector = get_sector_index(
                self._cx, self._cy, local.x(), local.y(), len(items)
            )
            if sector >= 0:
                self._active_sector = sector
                self._select_index(sector)
            else:
                self._active_sector = -1

        down = _keys_down()
        if down:
            self._held_ms += dt * 1000.0
        elif self._was_down and not self._tap_mode:
            # клавиши отпущены: удержание в секторе → запуск; в центре или
            # короткий тап → остаёмся и даём печатать поиск
            if self._held_ms >= HOLD_MS and sector >= 0 and self._filtered:
                self._accept_current()
                return
            self._tap_mode = True
            self.edit.setFocus(Qt.FocusReason.OtherFocusReason)
        self._was_down = down
        # плавное «дыхание» активного сектора
        for i in range(MAX_SECTORS):
            target = 1.0 if i == self._active_sector else 0.0
            cur = self._glow.get(i, 0.0)
            cur += (target - cur) * min(1.0, dt * 14.0)
            self._glow[i] = cur
        self.update()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802, ANN001
        if obj is self.edit and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key in (Qt.Key.Key_Left, Qt.Key.Key_Up):
                self._move_selection(-1)
                return True
            if key in (Qt.Key.Key_Right, Qt.Key.Key_Down):
                self._move_selection(1)
                return True
            if key == Qt.Key.Key_Escape:
                self._cancel()
                return True
            if key == Qt.Key.Key_Enter or key == Qt.Key.Key_Return:
                self._accept_current()
                return True
            if (
                Qt.Key.Key_1 <= key <= Qt.Key.Key_8
                and not self.edit.text().strip()
            ):
                self._accept_sector(key - Qt.Key.Key_1)
                return True
        if obj is self.edit and event.type() == QEvent.Type.Wheel:
            self._move_selection(-1 if event.angleDelta().y() > 0 else 1)
            return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self._cancel()
            return
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Up):
            self._move_selection(-1)
            return
        if key in (Qt.Key.Key_Right, Qt.Key.Key_Down):
            self._move_selection(1)
            return
        if key in (Qt.Key.Key_Enter, Qt.Key.Key_Return):
            self._accept_current()
            return
        if Qt.Key.Key_1 <= key <= Qt.Key.Key_8 and not self.edit.text().strip():
            self._accept_sector(key - Qt.Key.Key_1)
            return
        text = event.text()
        if text and text.isprintable() and not text.isspace():
            self._tap_mode = True
            self.edit.setFocus(Qt.FocusReason.OtherFocusReason)
            self.edit.setText(self.edit.text() + text)
            event.accept()
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802
        self._move_selection(-1 if event.angleDelta().y() > 0 else 1)
        event.accept()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.RightButton:
            self._cancel()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            if self._active_sector >= 0 and self._selected >= 0:
                self._accept_sector(self._active_sector)
            else:
                self._tap_mode = True
                self.edit.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        super().mousePressEvent(event)

    # ------------------------------------------------------------- отрисовка
    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        # затемнение всего экрана
        painter.fillRect(self.rect(), QColor(10, 10, 14, 120))

        cx, cy = self._cx, self._cy
        items = self._visible()
        count = len(items)

        # подложка колеса
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(16, 17, 23, 215))
        painter.drawEllipse(QPointF(cx, cy), R_OUT + 14, R_OUT + 14)
        painter.setBrush(QColor(28, 30, 40, 230))
        painter.drawEllipse(QPointF(cx, cy), R_OUT + 4, R_OUT + 4)

        if count > 0:
            step = 360.0 / count
            mid_r = (R_IN + R_OUT) / 2.0
            text_font = QFont(self.font())
            text_font.setPixelSize(11)
            text_font.setBold(True)
            metrics = QFontMetrics(text_font)
            num_font = QFont(self.font())
            num_font.setPixelSize(9)
            for i, action in enumerate(items):
                center_qt = 90.0 - i * step
                start_qt = center_qt + step / 2.0
                glow = self._glow.get(i, 0.0)
                extra = R_ACTIVE_EXTRA * glow
                path = _sector_path(
                    cx, cy, R_IN, R_OUT + extra, start_qt, -step
                )
                if i == self._active_sector:
                    fill = QColor(124, 182, 255, int(150 + 50 * glow))
                    border = QColor(190, 220, 255, 230)
                else:
                    shade = 40 if i % 2 == 0 else 50
                    fill = QColor(60, 66, 86, shade + int(30 * glow))
                    border = QColor(255, 255, 255, 28)
                painter.setBrush(fill)
                painter.setPen(QPen(border, 1.4 if i == self._active_sector else 1.0))
                painter.drawPath(path)

                # подпись сектора
                rad = math.radians(center_qt)
                tx = cx + mid_r * math.cos(rad)
                ty = cy - mid_r * math.sin(rad)
                max_w = max(54.0, 2 * mid_r * math.sin(math.radians(step / 2.0)) - 14)
                label = metrics.elidedText(
                    action.title, Qt.TextElideMode.ElideRight, int(max_w)
                )
                painter.setFont(text_font)
                painter.setPen(
                    QColor(255, 255, 255) if i == self._active_sector else QColor(225, 228, 238)
                )
                painter.drawText(
                    QRectF(tx - 70, ty - 10, 140, 20),
                    int(Qt.AlignmentFlag.AlignCenter),
                    label,
                )
                # номер сектора
                nx = cx + R_OUT * math.cos(rad)
                ny = cy - R_OUT * math.sin(rad)
                if count > 1:
                    painter.setFont(num_font)
                    painter.setPen(QColor(180, 190, 210, 190))
                    painter.drawText(
                        QRectF(nx - 12, ny - 8, 24, 16),
                        int(Qt.AlignmentFlag.AlignCenter),
                        str(i + 1),
                    )
        else:
            painter.setFont(self.font())
            painter.setPen(QColor(200, 204, 214))
            painter.drawText(
                QRectF(cx - 80, cy - 10, 160, 20),
                int(Qt.AlignmentFlag.AlignCenter),
                "Ничего не найдено",
            )

        # центр: выбранное действие
        painter.setPen(QPen(QColor(255, 255, 255, 36), 1.0))
        painter.setBrush(QColor(20, 21, 28, 240))
        painter.drawEllipse(QPointF(cx, cy), R_IN - 4, R_IN - 4)

        if self._filtered:
            selected = self._filtered[min(self._selected, len(self._filtered) - 1)]
            title_font = QFont(self.font())
            title_font.setPixelSize(12)
            title_font.setBold(True)
            painter.setFont(title_font)
            painter.setPen(QColor(245, 247, 252))
            tm = QFontMetrics(title_font)
            title = tm.elidedText(
                selected.title, Qt.TextElideMode.ElideRight, int(2 * (R_IN - 12))
            )
            painter.drawText(
                QRectF(cx - R_IN + 10, cy - 42, 2 * (R_IN - 10), 18),
                int(Qt.AlignmentFlag.AlignCenter),
                title,
            )
            if selected.hint:
                hint_font = QFont(self.font())
                hint_font.setPixelSize(9)
                painter.setFont(hint_font)
                painter.setPen(QColor(168, 174, 190))
                hm = QFontMetrics(hint_font)
                hint = hm.elidedText(
                    selected.hint,
                    Qt.TextElideMode.ElideRight,
                    int(2 * (R_IN - 16)),
                )
                painter.drawText(
                    QRectF(cx - R_IN + 10, cy - 22, 2 * (R_IN - 10), 16),
                    int(Qt.AlignmentFlag.AlignCenter),
                    hint,
                )

        # подсказка внизу экрана
        help_font = QFont(self.font())
        help_font.setPixelSize(11)
        painter.setFont(help_font)
        painter.setPen(QColor(200, 206, 220, 210))
        painter.drawText(
            QRectF(0, self.height() - 46, self.width(), 22),
            int(Qt.AlignmentFlag.AlignCenter),
            "Двигай мышкой · отпусти клавиши или ЛКМ — запуск · "
            "в центре — поиск · Esc / ПКМ — отмена",
        )
        if len(self._filtered) > MAX_SECTORS:
            painter.setPen(QColor(160, 168, 186, 200))
            painter.drawText(
                QRectF(0, self.height() - 24, self.width(), 18),
                int(Qt.AlignmentFlag.AlignCenter),
                f"{self._selected + 1} из {len(self._filtered)} · "
                "колесо мыши или ← → — листать",
            )
        painter.end()

    # ----------------------------------------------------------------- API
    @classmethod
    def choose(
        cls,
        actions: list[RadialAction],
        parent=None,
    ) -> RadialAction | None:
        """Показывает колесо и возвращает выбранное действие или None."""
        dialog = cls(actions, parent)
        dialog.exec()
        action = dialog.chosen()
        dialog.deleteLater()
        return action


# ----------------------------------------------------------- отдельный процесс
def _remote_actions(macros_dir: str = "") -> list[RadialAction]:
    specs = [
        ("game_mode", "Игровой режим", "включить или выключить", "игра game"),
        ("translate", "Переводчик", "перевести выделенное или окно", "перевод translate"),
        ("anti_afk", "Анти-АФК", "не давать ПК уснуть и шевелить мышь", "анти-афк afk sleep"),
        ("look", "Взгляд", "спросить агента, что на экране", "экран see_screen look"),
        ("stop", "Стоп-кран", "прервать действие и отпустить клавиши", "стоп отмена"),
        ("repeat_macro", "Повтор макроса", "запустить последний макрос", "макрос repeat"),
        ("explain_code", "Объяснить код", "причина бага и правка", "код explain"),
        ("scan_file", "Проверить файл", "Windows Defender", "проверка скан scan"),
        ("copy_clean", "Чистый путь", "скопировать путь или команду", "копировать copy"),
        ("speak_selection", "Озвучить", "прочитать выделенное", "озвучка speak"),
        ("note_selection", "В заметки", "сохранить выделенное", "заметка note"),
    ]
    actions = [
        RadialAction(title=title, hint=hint, keywords=kw, action_id=aid)
        for aid, title, hint, kw in specs
    ]
    actions.extend(load_macro_actions(macros_dir))
    return actions


def _single_instance() -> bool:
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


def spawn_remote(result_file: str | Path, macros_dir: str | Path = "") -> bool:
    """Запускает колесо отдельным процессом (для headless-демона)."""
    try:
        import subprocess

        from nemus.config import PROJECT_ROOT
        from nemus.utils.avatar_state import windowless_python

        python = windowless_python() or sys.executable
        args = [
            python,
            "-m",
            "nemus.gui.radial_palette",
            "--remote",
            str(result_file),
        ]
        if macros_dir:
            args += ["--macros-dir", str(macros_dir)]
        flags = 0
        if _WINDOWS:
            flags = 0x00000008 | 0x08000000  # DETACHED_PROCESS | CREATE_NO_WINDOW
        subprocess.Popen(
            args,
            creationflags=flags,
            close_fds=True,
            cwd=str(PROJECT_ROOT),
        )
        return True
    except Exception:  # noqa: BLE001
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nemus.gui.radial_palette")
    parser.add_argument("--remote", default="")
    parser.add_argument("--macros-dir", default="")
    args = parser.parse_args(argv)
    if not _single_instance():
        return 0
    app = QApplication(sys.argv[:1])
    dialog = RadialPalette(_remote_actions(args.macros_dir))
    dialog.exec()
    action = dialog.chosen()
    if action is not None and args.remote and action.action_id:
        try:
            target = Path(args.remote)
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "seq": time.time_ns(),
                        "action": action.action_id,
                        "arg": action.arg,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            tmp.replace(target)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
