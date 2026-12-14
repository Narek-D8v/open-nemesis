"""Тёмная тема Немуси: палитра редизайна 2025, галочка чекбокса и QSS."""

from __future__ import annotations

import json
import os
import sys
import tempfile

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap

from nemus.config import PROJECT_ROOT
from nemus.core.state import AssistState

# ===========================================================================
#  1. Палитра
# ===========================================================================

#: ключи, которые тема переопределяет (их же читают виджеты через from-import)
PALETTE_KEYS: tuple[str, ...] = (
    "BG",
    "BG_SECONDARY",
    "BG_PANEL",
    "BG_ELEVATED",
    "BG_HOVER",
    "BG_ACTIVE",
    "BORDER",
    "BORDER_LIGHT",
    "BORDER_STRONG",
    "TEXT",
    "TEXT_DIM",
    "TEXT_DIMMER",
    "ACCENT_PRIMARY",
    "ACCENT_PRIMARY_DIM",
    "ACCENT_PRIMARY_HOVER",
    "ACCENT_SECONDARY",
    "ACCENT_SUCCESS",
    "ACCENT_WARNING",
    "ACCENT_DANGER",
    "ON_ACCENT",
    "USER_BG",
)

#: встроенные темы: имя → цвета и подпись для меню
THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "label": "Немесис · тёмная",
        "BG": "#08090d",
        "BG_SECONDARY": "#0e1016",
        "BG_PANEL": "#0e1016",
        "BG_ELEVATED": "#151821",
        "BG_HOVER": "#1b1f2b",
        "BG_ACTIVE": "#222736",
        "BORDER": "#1c2130",
        "BORDER_LIGHT": "#2a3042",
        "BORDER_STRONG": "#3a4256",
        "TEXT": "#e9edf5",
        "TEXT_DIM": "#8b96aa",
        "TEXT_DIMMER": "#565f73",
        "ACCENT_PRIMARY": "#7cb6ff",
        "ACCENT_PRIMARY_DIM": "#4a8fe0",
        "ACCENT_PRIMARY_HOVER": "#96c4ff",
        "ACCENT_SECONDARY": "#b79cff",
        "ACCENT_SUCCESS": "#5eeaa5",
        "ACCENT_WARNING": "#f5c34a",
        "ACCENT_DANGER": "#ff7575",
        "ON_ACCENT": "#0a0d14",
        "USER_BG": "#101826",
    },
    "light": {
        "label": "Немесис · светлая",
        "BG": "#f2f5fa",
        "BG_SECONDARY": "#ffffff",
        "BG_PANEL": "#ffffff",
        "BG_ELEVATED": "#f7f9fd",
        "BG_HOVER": "#e9eff8",
        "BG_ACTIVE": "#e2e9f4",
        "BORDER": "#d7dfec",
        "BORDER_LIGHT": "#c2cddd",
        "BORDER_STRONG": "#a7b3c6",
        "TEXT": "#18202d",
        "TEXT_DIM": "#47566c",
        "TEXT_DIMMER": "#7b889b",
        "ACCENT_PRIMARY": "#2f6fd0",
        "ACCENT_PRIMARY_DIM": "#2459a8",
        "ACCENT_PRIMARY_HOVER": "#4a86e2",
        "ACCENT_SECONDARY": "#7a4fd0",
        "ACCENT_SUCCESS": "#17805a",
        "ACCENT_WARNING": "#a0680a",
        "ACCENT_DANGER": "#c23b3b",
        "ON_ACCENT": "#ffffff",
        "USER_BG": "#e8f0fb",
    },
    "tokyonight": {
        "label": "Tokyo Night",
        "BG": "#1a1b26",
        "BG_SECONDARY": "#1f2335",
        "BG_PANEL": "#1f2335",
        "BG_ELEVATED": "#24283b",
        "BG_HOVER": "#2a2f45",
        "BG_ACTIVE": "#2f3549",
        "BORDER": "#2a2f45",
        "BORDER_LIGHT": "#3b4261",
        "BORDER_STRONG": "#545c7e",
        "TEXT": "#c0caf5",
        "TEXT_DIM": "#a9b1d6",
        "TEXT_DIMMER": "#565f89",
        "ACCENT_PRIMARY": "#7aa2f7",
        "ACCENT_PRIMARY_DIM": "#5a7fd6",
        "ACCENT_PRIMARY_HOVER": "#8fb3ff",
        "ACCENT_SECONDARY": "#bb9af7",
        "ACCENT_SUCCESS": "#9ece6a",
        "ACCENT_WARNING": "#e0af68",
        "ACCENT_DANGER": "#f7768e",
        "ON_ACCENT": "#15161e",
        "USER_BG": "#1e2436",
    },
}

#: папка пользовательских JSON-тем: ``data/themes/*.json``
THEMES_DIR = PROJECT_ROOT / "data" / "themes"

CURRENT_THEME = "dark"

# Значения по умолчанию — до первого apply_theme(). Совпадают с тёмной темой.
BG = "#08090d"
BG_SECONDARY = "#0e1016"
BG_PANEL = "#0e1016"
BG_ELEVATED = "#151821"
BG_HOVER = "#1b1f2b"
BG_ACTIVE = "#222736"

BORDER = "#1c2130"
BORDER_LIGHT = "#2a3042"
BORDER_STRONG = "#3a4256"

TEXT = "#e9edf5"
TEXT_DIM = "#8b96aa"
TEXT_DIMMER = "#565f73"

ACCENT_PRIMARY = "#7cb6ff"
ACCENT_PRIMARY_DIM = "#4a8fe0"
ACCENT_PRIMARY_HOVER = "#96c4ff"
ACCENT_SECONDARY = "#b79cff"
ACCENT_SUCCESS = "#5eeaa5"
ACCENT_WARNING = "#f5c34a"
ACCENT_DANGER = "#ff7575"
ON_ACCENT = "#0a0d14"
USER_BG = "#101826"

# Совместимость со старыми именами
ACCENT = ACCENT_PRIMARY
ACCENT_DIM = ACCENT_PRIMARY_DIM

STATE_COLORS: dict[AssistState, tuple[str, str]] = {}

_STATE_ACCENTS: dict[AssistState, str] = {}


def _blend(color: str, base: str, share: float) -> str:
    """Смешивает акцент с фоном для мягкой подложки состояния."""
    try:
        fg = QColor(color)
        bg = QColor(base)
        mix = QColor(
            round(fg.red() * share + bg.red() * (1 - share)),
            round(fg.green() * share + bg.green() * (1 - share)),
            round(fg.blue() * share + bg.blue() * (1 - share)),
        )
        return mix.name()
    except Exception:  # noqa: BLE001 — некорректный цвет из JSON-темы
        return base


def _rebuild_state_colors() -> None:
    """Пересобирает цвета состояний под текущую палитру (dict — на месте)."""
    share = 0.18 if CURRENT_THEME != "light" else 0.10
    mapping = {
        AssistState.IDLE: ACCENT_PRIMARY,
        AssistState.LISTENING: ACCENT_SUCCESS,
        AssistState.THINKING: ACCENT_WARNING,
        AssistState.SPEAKING: ACCENT_SECONDARY,
        AssistState.ERROR: ACCENT_DANGER,
    }
    for state, accent in mapping.items():
        _STATE_ACCENTS[state] = accent
        STATE_COLORS[state] = (_blend(accent, BG, share), accent)


_rebuild_state_colors()


def _propagate() -> None:
    """Обновляет уже импортированные имена в виджетах (from-import)."""
    values = {key: globals()[key] for key in PALETTE_KEYS}
    values["ACCENT"] = values["ACCENT_PRIMARY"]
    values["ACCENT_DIM"] = values["ACCENT_PRIMARY_DIM"]
    for name, module in list(sys.modules.items()):
        if module is None or not name.startswith("nemus.gui"):
            continue
        if name == __name__:
            continue
        for key, value in values.items():
            if hasattr(module, key):
                setattr(module, key, value)
        if hasattr(module, "_CODE_BG"):
            module._CODE_BG = values["BG_ELEVATED"]


def external_themes() -> dict[str, dict[str, str]]:
    """Пользовательские темы из ``data/themes/*.json``.

    Формат: ``{"label": "…", "colors": {"BG": "#…", …}}`` либо сразу
    набор цветов в корне файла. Недостающие ключи берутся из тёмной темы.
    """
    themes: dict[str, dict[str, str]] = {}
    try:
        files = sorted(THEMES_DIR.glob("*.json"))
    except OSError:
        return themes
    for path in files:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        colors = raw.get("colors") if isinstance(raw.get("colors"), dict) else raw
        palette = dict(THEMES["dark"])
        for key in PALETTE_KEYS:
            value = colors.get(key)
            if isinstance(value, str) and value.strip():
                palette[key] = value.strip()
        palette["label"] = str(raw.get("label") or path.stem)
        themes[path.stem] = palette
    return themes


def available_themes() -> list[tuple[str, str]]:
    """Список тем: (имя для конфига, подпись для меню)."""
    items = [(name, data.get("label", name)) for name, data in THEMES.items()]
    items.extend(
        (name, data.get("label", name))
        for name, data in external_themes().items()
        if name not in THEMES
    )
    return items


def apply_theme(name: str) -> str:
    """Переключает палитру и раздаёт новые цвета уже созданным виджетам."""
    global CURRENT_THEME
    global ACCENT, ACCENT_DIM

    requested = (name or "dark").strip()
    palette = THEMES.get(requested)
    if palette is None:
        palette = external_themes().get(requested)
    if palette is None:
        requested = "dark"
        palette = THEMES["dark"]

    for key in PALETTE_KEYS:
        globals()[key] = palette[key]
    ACCENT = ACCENT_PRIMARY
    ACCENT_DIM = ACCENT_PRIMARY_DIM
    CURRENT_THEME = requested
    _rebuild_state_colors()
    _propagate()
    return requested


def current_theme() -> str:
    return CURRENT_THEME

FONT_FAMILY = "Inter, SF Pro Display, Segoe UI, -apple-system, sans-serif"
FONT_FAMILY_MONO = "JetBrains Mono, SF Mono, Fira Code, Consolas, monospace"


def _families(family_list: str) -> str:
    """`Inter, Segoe UI` -> `"Inter", "Segoe UI"` (корректный CSS-список)."""
    return ", ".join(f'"{f.strip()}"' for f in family_list.split(",") if f.strip())


# ===========================================================================
#  2. Чекбокс — генерируем галочку в pixmap
# ===========================================================================

_CHECK_PATH: str | None = None


def _check_icon_path() -> str:
    """Рисует галочку один раз и кладёт во временный файл (для QSS)."""
    global _CHECK_PATH
    if _CHECK_PATH and os.path.exists(_CHECK_PATH):
        return _CHECK_PATH

    path = os.path.join(tempfile.gettempdir(), "nemus_check.png")
    try:
        pm = QPixmap(28, 28)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor("#0a0d14"), 3)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.drawLine(QPointF(7, 14), QPointF(12, 19))
        p.drawLine(QPointF(12, 19), QPointF(21, 9))
        p.end()
        pm.save(path, "PNG")
    except Exception:  # noqa: BLE001 — без QApplication картинка не создастся
        pass
    _CHECK_PATH = path
    return path


# ===========================================================================
#  3. QSS
# ===========================================================================


def qss() -> str:
    """Возвращает таблицу стилей приложения (редизайн 2025)."""
    check = _check_icon_path().replace("\\", "/")
    families = _families(FONT_FAMILY)
    return f"""
    * {{ margin: 0; padding: 0; outline: 0; }}

    QWidget {{
        background: {BG};
        color: {TEXT};
        font-family: {families};
        font-size: 13px;
    }}

    QLabel {{ background: transparent; color: {TEXT}; }}

    /* Заголовки */
    #HeaderLabel {{
        font-size: 19px;
        font-weight: 700;
        letter-spacing: -0.2px;
        color: {TEXT};
        background: transparent;
    }}
    #SubLabel {{
        font-size: 11px;
        color: {TEXT_DIMMER};
        background: transparent;
        letter-spacing: 0.3px;
    }}
    #SectionLabel {{
        font-size: 10px;
        font-weight: 700;
        letter-spacing: 1.8px;
        color: {TEXT_DIMMER};
        background: transparent;
    }}
    #StateLabel {{
        font-size: 12px;
        font-weight: 600;
        letter-spacing: 0.4px;
        background: transparent;
    }}
    #ModelLabel {{
        font-size: 11px;
        color: {TEXT_DIMMER};
        background: transparent;
    }}
    #StatusLine {{
        font-size: 11px;
        color: {TEXT_DIM};
        background: transparent;
        line-height: 1.5;
    }}
    #AttachLabel {{
        background: {BG_ACTIVE};
        border: 1px solid {BORDER};
        border-radius: 9px;
        padding: 5px 10px;
        color: {TEXT_DIM};
        font-size: 11px;
    }}
    QListWidget#PaletteList {{
        background: {BG_ELEVATED};
        border: 1px solid {BORDER};
        border-radius: 10px;
        padding: 4px;
        outline: 0;
    }}

    /* Карточки / панели */
    #Sidebar {{
        background: {BG_SECONDARY};
        border: 1px solid {BORDER};
        border-radius: 18px;
    }}
    #Card {{
        background: {BG_SECONDARY};
        border: 1px solid {BORDER};
        border-radius: 16px;
    }}
    #ChatView {{
        background: {BG_SECONDARY};
        border: 1px solid {BORDER};
        border-radius: 18px;
        padding: 6px 10px;
    }}
    #Divider {{
        background: {BORDER};
        border: none;
        max-height: 1px;
        min-height: 1px;
    }}

    /* Диалоги в отдельном окне: тёмный фон окна, карточка со списком
       и отдельная панель действий — чтобы строки не сливались с кнопками */
    #SessionsDialog {{
        background: {BG_SECONDARY};
        border: none;
    }}
    #SessionCard {{
        background: {BG};
        border: 1px solid {BORDER};
        border-radius: 12px;
    }}
    QListWidget#SessionList {{
        background: transparent;
        border: none;
        outline: 0;
        padding: 3px;
    }}
    QListWidget#HFList {{
        background: {BG_ELEVATED};
        border: 1px solid {BORDER};
        border-radius: 10px;
        padding: 4px;
        outline: 0;
        font-size: 12px;
    }}
    QListWidget#HFList::item {{
        padding: 6px 8px;
        border-radius: 7px;
    }}
    QListWidget#HFList::item:selected {{
        background: rgba(124, 182, 255, 0.16);
        color: {TEXT};
    }}
    QListWidget::item {{
        padding: 7px 8px;
        border-radius: 8px;
        color: {TEXT_DIM};
        background: transparent;
    }}
    QListWidget::item:hover {{
        background: {BG_ACTIVE};
        color: {TEXT};
    }}
    QListWidget::item:selected {{
        background: rgba(124, 182, 255, 0.16);
        color: {TEXT};
    }}
    #SessionBar {{
        background: {BG_ACTIVE};
        border: 1px solid {BORDER};
        border-radius: 12px;
        padding: 4px;
    }}

    /* Ввод */
    QLineEdit, QSpinBox, QComboBox, QTextEdit {{
        background: {BG_ELEVATED};
        color: {TEXT};
        border: 1px solid {BORDER};
        border-radius: 10px;
        padding: 9px 12px;
        selection-background-color: {ACCENT_PRIMARY_DIM};
        selection-color: #ffffff;
        font-size: 13px;
    }}
    QLineEdit:hover, QSpinBox:hover, QComboBox:hover, QTextEdit:hover {{
        border-color: {BORDER_LIGHT};
    }}
    QLineEdit:focus, QSpinBox:focus, QComboBox:focus, QTextEdit:focus {{
        border: 1px solid {ACCENT_PRIMARY};
    }}

    /* Пилюля ввода */
    #InputPill {{
        background: {BG_ELEVATED};
        border: 1px solid {BORDER};
        border-radius: 24px;
    }}
    #InputPill[active="true"] {{
        border: 1px solid {ACCENT_PRIMARY};
    }}
    QLineEdit#PillInput {{
        background: transparent;
        border: none;
        padding: 12px 4px 12px 18px;
        font-size: 14px;
        color: {TEXT};
    }}
    QPushButton#SendButton {{
        background: {ACCENT_PRIMARY};
        color: {ON_ACCENT};
        border: none;
        border-radius: 18px;
        font-size: 16px;
        font-weight: 800;
        padding: 0;
        min-height: 0;
    }}
    QPushButton#SendButton:hover {{ background: {ACCENT_PRIMARY_HOVER}; }}
    QPushButton#SendButton:pressed {{ background: {ACCENT_PRIMARY_DIM}; }}
    QPushButton#SendButton:disabled {{
        background: {BG_ACTIVE};
        color: {TEXT_DIMMER};
    }}

    /* QComboBox */
    QComboBox::drop-down {{ border: none; width: 26px; background: transparent; }}
    QComboBox::down-arrow {{ image: none; }}
    QComboBox QAbstractItemView {{
        background: {BG_ELEVATED};
        border: 1px solid {BORDER_LIGHT};
        border-radius: 10px;
        padding: 6px;
        color: {TEXT};
        outline: 0;
    }}
    QComboBox QAbstractItemView::item {{
        padding: 8px 10px;
        border-radius: 6px;
        min-height: 22px;
    }}
    QComboBox QAbstractItemView::item:selected {{
        background: {ACCENT_PRIMARY_DIM};
        color: #ffffff;
    }}

    /* Кнопки */
    QPushButton {{
        background: {BG_ELEVATED};
        color: {TEXT};
        border: 1px solid {BORDER};
        border-radius: 11px;
        padding: 9px 16px;
        min-height: 20px;
        font-size: 13px;
        font-weight: 500;
    }}
    QPushButton:hover {{ background: {BG_HOVER}; border-color: {BORDER_LIGHT}; }}
    QPushButton:pressed {{ background: {BG_ACTIVE}; }}
    QPushButton:disabled {{
        color: {TEXT_DIMMER};
        background: {BG_SECONDARY};
        border-color: {BORDER};
    }}

    QPushButton#Primary {{
        background: {ACCENT_PRIMARY};
        color: {ON_ACCENT};
        border: none;
        border-radius: 12px;
        padding: 12px 20px;
        font-size: 13px;
        font-weight: 700;
    }}
    QPushButton#Primary:hover {{ background: {ACCENT_PRIMARY_HOVER}; }}
    QPushButton#Primary:pressed {{ background: {ACCENT_PRIMARY_DIM}; }}
    QPushButton#Primary:disabled {{ background: {BG_ACTIVE}; color: {TEXT_DIMMER}; }}
    QPushButton#Primary:checked {{ background: {ACCENT_PRIMARY_DIM}; color: #ffffff; }}

    QPushButton#Ghost {{
        background: transparent;
        border: 1px solid {BORDER};
        color: {TEXT_DIM};
        font-weight: 500;
    }}
    QPushButton#Ghost:hover {{
        border-color: {ACCENT_PRIMARY};
        color: {ACCENT_PRIMARY};
        background: rgba(124, 182, 255, 0.06);
    }}
    QPushButton#Ghost:checked {{
        border-color: {ACCENT_PRIMARY};
        color: {ACCENT_PRIMARY};
        background: rgba(124, 182, 255, 0.14);
    }}

    QPushButton#Danger {{
        background: rgba(255, 117, 117, 0.10);
        border: 1px solid rgba(255, 117, 117, 0.55);
        color: {ACCENT_DANGER};
    }}
    QPushButton#Danger:hover {{ background: rgba(255, 117, 117, 0.20); }}

    /* GroupBox */
    QGroupBox {{
        background: {BG_SECONDARY};
        border: 1px solid {BORDER};
        border-radius: 14px;
        margin-top: 18px;
        padding: 18px 16px 16px 16px;
        font-weight: 600;
    }}
    QGroupBox::title {{
        subcontrol-origin: margin;
        subcontrol-position: top left;
        left: 16px;
        padding: 0 8px;
        color: {TEXT_DIM};
        font-size: 10px;
        font-weight: 700;
        letter-spacing: 1.6px;
        text-transform: uppercase;
    }}

    /* Вкладки: компактные пилюли в цветах темы вместо светлых системных */
    QTabWidget::pane {{
        border: 1px solid {BORDER};
        border-radius: 14px;
        top: -1px;
    }}
    QTabBar::tab {{
        background: transparent;
        color: {TEXT_DIM};
        border: 1px solid transparent;
        border-radius: 9px;
        padding: 6px 11px;
        margin: 0 4px 6px 0;
        font-size: 12px;
        font-weight: 600;
    }}
    QTabBar::tab:hover {{ color: {TEXT}; background: {BG_ELEVATED}; }}
    QTabBar::tab:selected {{
        color: {TEXT};
        background: {BG_SECONDARY};
        border-color: {BORDER_LIGHT};
    }}
    QTabBar::scroller {{ width: 32px; }}

    /* CheckBox */
    QCheckBox {{ spacing: 10px; background: transparent; color: {TEXT}; font-size: 13px; }}
    QCheckBox::indicator {{
        width: 18px;
        height: 18px;
        border: 1.5px solid {BORDER_LIGHT};
        border-radius: 5px;
        background: {BG_ELEVATED};
    }}
    QCheckBox::indicator:hover {{ border-color: {ACCENT_PRIMARY}; }}
    QCheckBox::indicator:checked {{
        background: {ACCENT_PRIMARY};
        border-color: {ACCENT_PRIMARY};
        image: url({check});
    }}

    /* Ползунок: ручка больше дорожки, иначе её срезает по высоте */
    QSlider {{ min-height: 24px; }}
    QSlider::groove:horizontal {{
        height: 6px;
        background: {BG_ACTIVE};
        border-radius: 3px;
    }}
    QSlider::sub-page:horizontal {{
        background: {ACCENT_PRIMARY_DIM};
        border-radius: 3px;
    }}
    QSlider::add-page:horizontal {{
        background: {BG_ELEVATED};
        border: 1px solid {BORDER};
        border-radius: 3px;
    }}
    QSlider::handle:horizontal {{
        width: 18px;
        height: 18px;
        margin: -6px 0;
        border-radius: 9px;
        background: {TEXT};
        border: 1px solid {BG};
    }}
    QSlider::handle:horizontal:hover {{ background: {ACCENT_PRIMARY}; }}
    QSlider::handle:horizontal:pressed {{
        background: {ACCENT_PRIMARY};
        border-color: {ACCENT_PRIMARY};
    }}
    QSlider:disabled::groove:horizontal {{ background: {BG_SECONDARY}; }}
    QSlider:disabled::handle:horizontal {{ background: {TEXT_DIMMER}; }}

    /* Строка скилла в настройках */
    #SkillRow {{
        background: {BG_SECONDARY};
        border: 1px solid {BORDER};
        border-radius: 12px;
    }}
    #SkillRow:hover {{ border-color: {BORDER_LIGHT}; }}
    #SkillRow[state="off"] {{ background: {BG}; }}

    /* Магазин скиллов: карточки и кнопка установки */
    QDialog#SkillStore {{ background: {BG}; }}
    #StoreTitle {{ font-size: 18px; font-weight: 700; }}
    /* «Скиллы»/«Плагины» — разделы магазина; у вложенных вкладок нет второй рамки */
    #StoreSections::pane {{ border: 1px solid {BORDER}; border-radius: 14px; }}
    #StoreSections QTabWidget::pane {{ border: none; border-radius: 0; top: 0; }}
    #StoreHint, #StoreStatus {{ color: {TEXT_DIM}; font-size: 12px; }}
    /* заголовки групп в «Скачанных»: самостоятельные скиллы и скиллы плагинов */
    #StoreGroup {{
        color: {TEXT_DIM};
        font-size: 12px;
        font-weight: 600;
        padding: 8px 2px 0 2px;
    }}
    #StoreCard {{
        background: {BG_SECONDARY};
        border: 1px solid {BORDER};
        border-radius: 14px;
    }}
    #StoreCard:hover {{ border-color: {BORDER_LIGHT}; background: {BG_ELEVATED}; }}
    #StoreCardTitle {{ font-size: 14px; font-weight: 600; }}
    #StoreCardMeta {{ color: {TEXT_DIM}; font-size: 11px; }}
    #StoreCardDesc {{ color: {TEXT}; font-size: 12px; }}
    #StoreCardFiles {{ color: {TEXT_DIMMER}; font-size: 11px; }}
    #StoreCardBadge {{
        color: {ACCENT_SUCCESS};
        font-size: 11px;
        border: 1px solid rgba(94, 234, 165, 0.35);
        border-radius: 8px;
        padding: 1px 7px;
    }}
    #StoreInstalledMark {{ color: {ACCENT_SUCCESS}; font-size: 18px; font-weight: 700; }}
    /* «⟳» на карточке скачанного скилла: тихая, синеет при наведении */
    QPushButton#StoreUpdate {{
        background: transparent;
        color: {TEXT_DIM};
        border: 1px solid transparent;
        border-radius: 17px;
        font-size: 16px;
        padding: 0;
    }}
    QPushButton#StoreUpdate:hover {{
        background: rgba(124, 182, 255, 0.14);
        color: {ACCENT_PRIMARY};
        border-color: rgba(124, 182, 255, 0.45);
    }}

    /* «×» на карточке скачанного скилла: тихая, краснеет при наведении */
    QPushButton#StoreRemove {{
        background: transparent;
        color: {TEXT_DIM};
        border: 1px solid transparent;
        border-radius: 17px;
        font-size: 17px;
        font-weight: 600;
        padding: 0;
    }}
    QPushButton#StoreRemove:hover {{
        background: rgba(255, 117, 117, 0.14);
        color: {ACCENT_DANGER};
        border-color: rgba(255, 117, 117, 0.45);
    }}
    QPushButton#StoreInstall {{
        background: {BG_ELEVATED};
        color: {ACCENT_PRIMARY};
        border: 1px solid {BORDER_LIGHT};
        border-radius: 17px;
        font-size: 18px;
        font-weight: 600;
        padding: 0;
    }}
    QPushButton#StoreInstall:hover {{
        background: {ACCENT_PRIMARY};
        color: #0a0d14;
        border-color: {ACCENT_PRIMARY};
    }}
    /* фильтр по репозиторию и порядок витрины */
    QComboBox#StoreFilter {{
        background: {BG_ELEVATED};
        border: 1px solid {BORDER};
        border-radius: 10px;
        padding: 7px 10px;
        font-size: 13px;
        min-height: 20px;
    }}
    QComboBox#StoreFilter:hover {{ border-color: {BORDER_LIGHT}; }}
    QComboBox#StoreFilter:focus {{ border-color: {ACCENT_PRIMARY}; }}
    QPushButton#StoreInstall:disabled {{ color: {TEXT_DIMMER}; background: {BG_ELEVATED}; }}
    /* галочка важнее серого «выключено»: установленный скилл зелёный */
    QPushButton#StoreInstall[installed="true"],
    QPushButton#StoreInstall[installed="true"]:disabled {{
        color: {ACCENT_SUCCESS};
        border-color: rgba(94, 234, 165, 0.45);
    }}

    /* Подробности скилла: раскрываются по клику на описание, в ширину строки */
    #SkillDetail {{
        background: {BG};
        border: 1px solid {BORDER};
        border-left: 2px solid {ACCENT_SECONDARY};
        border-radius: 8px;
    }}

    /* Карточка MCP-сервера */
    #MCPCard {{
        background: {BG_SECONDARY};
        border: 1px solid {BORDER};
        border-radius: 14px;
    }}
    #MCPCard:hover {{
        border-color: {BORDER_LIGHT};
    }}
    #MCPCard[probe="ok"] {{
        border-color: rgba(94, 234, 165, 0.45);
    }}
    #MCPCard[probe="fail"] {{
        border-color: rgba(255, 117, 117, 0.45);
    }}
    #MCPCard #MCPCardForm {{
        background: transparent;
        border: none;
    }}
    #MCPCard QLabel#DotLabel {{
        font-size: 13px;
        background: transparent;
    }}

    /* Сворачиваемые темы настроек модуля */
    QPushButton#SectionHeader {{
        text-align: left;
        background: transparent;
        border: none;
        border-radius: 8px;
        padding: 8px 6px;
        font-size: 13px;
        font-weight: 600;
        color: {TEXT_DIM};
    }}
    QPushButton#SectionHeader:hover {{
        background: rgba(124, 182, 255, 0.06);
        color: {TEXT};
    }}
    QPushButton#SectionHeader:checked {{ color: {TEXT}; }}

    /* Карточки выбранных файлов в настройках модуля */
    #FileCard {{
        background: {BG_SECONDARY};
        border: 1px solid {BORDER};
        border-radius: 12px;
    }}
    #FileCard:hover {{ border-color: {BORDER_LIGHT}; }}
    #FileCardTitle {{
        font-size: 13px;
        font-weight: 600;
        background: transparent;
    }}
    #FileCardPath {{
        color: {TEXT_DIMMER};
        font-size: 11px;
        background: transparent;
    }}
    #FileCardEmpty {{
        color: {TEXT_DIMMER};
        font-size: 12px;
        border: 1px dashed {BORDER};
        border-radius: 12px;
        padding: 14px;
    }}
    QPushButton#FileCardRemove {{
        background: transparent;
        color: {TEXT_DIM};
        border: 1px solid transparent;
        border-radius: 13px;
        font-size: 14px;
        font-weight: 600;
        padding: 0;
    }}
    QPushButton#FileCardRemove:hover {{
        background: rgba(255, 117, 117, 0.16);
        border-color: rgba(255, 117, 117, 0.5);
        color: {ACCENT_DANGER};
    }}

    /* Скроллбары */
    QScrollBar:vertical {{
        background: transparent;
        width: 12px;
        margin: 6px 2px 6px 0;
    }}
    QScrollBar::handle:vertical {{
        background: {BORDER_STRONG};
        border-radius: 5px;
        min-height: 40px;
    }}
    QScrollBar::handle:vertical:hover {{ background: {TEXT_DIM}; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
        background: transparent;
    }}

    QScrollBar:horizontal {{
        background: transparent;
        height: 12px;
        margin: 0 6px 3px 6px;
    }}
    QScrollBar::handle:horizontal {{
        background: {BORDER_STRONG};
        border-radius: 5px;
        min-width: 40px;
    }}
    QScrollBar::handle:horizontal:hover {{ background: {TEXT_DIM}; }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}

    /* Диалоги */
    QDialog {{ background: {BG}; }}

    /* ToolTip */
    QToolTip {{
        background: {BG_ELEVATED};
        color: {TEXT};
        border: 1px solid {BORDER_LIGHT};
        border-radius: 6px;
        padding: 6px 8px;
        font-size: 12px;
    }}
    """


__all__ = [
    "BG",
    "BG_SECONDARY",
    "BG_ELEVATED",
    "BG_PANEL",
    "BG_HOVER",
    "BG_ACTIVE",
    "BORDER",
    "BORDER_LIGHT",
    "BORDER_STRONG",
    "TEXT",
    "TEXT_DIM",
    "TEXT_DIMMER",
    "ACCENT_PRIMARY",
    "ACCENT_PRIMARY_DIM",
    "ACCENT_PRIMARY_HOVER",
    "ACCENT_SECONDARY",
    "ACCENT_SUCCESS",
    "ACCENT_WARNING",
    "ACCENT_DANGER",
    "ON_ACCENT",
    "ACCENT",
    "ACCENT_DIM",
    "STATE_COLORS",
    "FONT_FAMILY",
    "FONT_FAMILY_MONO",
    "THEMES",
    "THEMES_DIR",
    "PALETTE_KEYS",
    "available_themes",
    "external_themes",
    "apply_theme",
    "current_theme",
    "qss",
    "_families",
    "_check_icon_path",
]
