"""Тёмная тема Немуси: палитра редизайна 2025, галочка чекбокса и QSS."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from string import Template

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
        "TEXT_DIMMER": "#7b8293",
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
        "TEXT_DIMMER": "#647081",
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
        "TEXT_DIMMER": "#868fb9",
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
    "nord": {
        "label": "Nord",
        "BG": "#2e3440",
        "BG_SECONDARY": "#3b4252",
        "BG_PANEL": "#3b4252",
        "BG_ELEVATED": "#434c5e",
        "BG_HOVER": "#4c566a",
        "BG_ACTIVE": "#4c566a",
        "BORDER": "#434c5e",
        "BORDER_LIGHT": "#4c566a",
        "BORDER_STRONG": "#616e88",
        "TEXT": "#eceff4",
        "TEXT_DIM": "#d8dee9",
        "TEXT_DIMMER": "#b6becc",
        "ACCENT_PRIMARY": "#88c0d0",
        "ACCENT_PRIMARY_DIM": "#5e94a5",
        "ACCENT_PRIMARY_HOVER": "#9fd4e0",
        "ACCENT_SECONDARY": "#b48ead",
        "ACCENT_SUCCESS": "#a3be8c",
        "ACCENT_WARNING": "#ebcb8b",
        "ACCENT_DANGER": "#bf616a",
        "ON_ACCENT": "#2e3440",
        "USER_BG": "#333b4b",
    },
    "dracula": {
        "label": "Dracula",
        "BG": "#282a36",
        "BG_SECONDARY": "#21222c",
        "BG_PANEL": "#21222c",
        "BG_ELEVATED": "#343746",
        "BG_HOVER": "#3c3f52",
        "BG_ACTIVE": "#44475a",
        "BORDER": "#373a4a",
        "BORDER_LIGHT": "#4b4f63",
        "BORDER_STRONG": "#6272a4",
        "TEXT": "#f8f8f2",
        "TEXT_DIM": "#bdc0d0",
        "TEXT_DIMMER": "#a0a1af",
        "ACCENT_PRIMARY": "#bd93f9",
        "ACCENT_PRIMARY_DIM": "#9a74d6",
        "ACCENT_PRIMARY_HOVER": "#caa4ff",
        "ACCENT_SECONDARY": "#ff79c6",
        "ACCENT_SUCCESS": "#50fa7b",
        "ACCENT_WARNING": "#f1fa8c",
        "ACCENT_DANGER": "#ff5555",
        "ON_ACCENT": "#1b1c25",
        "USER_BG": "#2f3242",
    },
    "gruvbox": {
        "label": "Gruvbox",
        "BG": "#1d2021",
        "BG_SECONDARY": "#282828",
        "BG_PANEL": "#282828",
        "BG_ELEVATED": "#32302f",
        "BG_HOVER": "#3c3836",
        "BG_ACTIVE": "#45403d",
        "BORDER": "#3c3836",
        "BORDER_LIGHT": "#504945",
        "BORDER_STRONG": "#665c54",
        "TEXT": "#ebdbb2",
        "TEXT_DIM": "#bdae93",
        "TEXT_DIMMER": "#a69781",
        "ACCENT_PRIMARY": "#fabd2f",
        "ACCENT_PRIMARY_DIM": "#d79921",
        "ACCENT_PRIMARY_HOVER": "#ffd46b",
        "ACCENT_SECONDARY": "#d3869b",
        "ACCENT_SUCCESS": "#b8bb26",
        "ACCENT_WARNING": "#fe8019",
        "ACCENT_DANGER": "#fb4934",
        "ON_ACCENT": "#1d2021",
        "USER_BG": "#2c2a27",
    },
    "catppuccin": {
        "label": "Catppuccin Mocha",
        "BG": "#1e1e2e",
        "BG_SECONDARY": "#181825",
        "BG_PANEL": "#181825",
        "BG_ELEVATED": "#313244",
        "BG_HOVER": "#3a3d52",
        "BG_ACTIVE": "#45475a",
        "BORDER": "#313244",
        "BORDER_LIGHT": "#45475a",
        "BORDER_STRONG": "#585b70",
        "TEXT": "#cdd6f4",
        "TEXT_DIM": "#a6adc8",
        "TEXT_DIMMER": "#959cb5",
        "ACCENT_PRIMARY": "#89b4fa",
        "ACCENT_PRIMARY_DIM": "#6c95e0",
        "ACCENT_PRIMARY_HOVER": "#a4c4ff",
        "ACCENT_SECONDARY": "#cba6f7",
        "ACCENT_SUCCESS": "#a6e3a1",
        "ACCENT_WARNING": "#f9e2af",
        "ACCENT_DANGER": "#f38ba8",
        "ON_ACCENT": "#11111b",
        "USER_BG": "#24273a",
    },
    "solarized-light": {
        "label": "Solarized Light",
        "BG": "#fdf6e3",
        "BG_SECONDARY": "#eee8d5",
        "BG_PANEL": "#eee8d5",
        "BG_ELEVATED": "#f4eddb",
        "BG_HOVER": "#e9e2ce",
        "BG_ACTIVE": "#e0d9c4",
        "BORDER": "#d9d2be",
        "BORDER_LIGHT": "#c9c2ae",
        "BORDER_STRONG": "#93a1a1",
        "TEXT": "#073642",
        "TEXT_DIM": "#586e75",
        "TEXT_DIMMER": "#4e6c72",
        "ACCENT_PRIMARY": "#268bd2",
        "ACCENT_PRIMARY_DIM": "#1f6fa8",
        "ACCENT_PRIMARY_HOVER": "#3a9de0",
        "ACCENT_SECONDARY": "#6c71c4",
        "ACCENT_SUCCESS": "#2aa198",
        "ACCENT_WARNING": "#b58900",
        "ACCENT_DANGER": "#dc322f",
        "ON_ACCENT": "#fdf6e3",
        "USER_BG": "#e4ecf2",
    },
    "github-light": {
        "label": "GitHub Light",
        "BG": "#f6f8fa",
        "BG_SECONDARY": "#ffffff",
        "BG_PANEL": "#ffffff",
        "BG_ELEVATED": "#f3f4f6",
        "BG_HOVER": "#eaeef2",
        "BG_ACTIVE": "#e4e8ed",
        "BORDER": "#d0d7de",
        "BORDER_LIGHT": "#bcc4cd",
        "BORDER_STRONG": "#8c959f",
        "TEXT": "#1f2328",
        "TEXT_DIM": "#57606a",
        "TEXT_DIMMER": "#686f78",
        "ACCENT_PRIMARY": "#0969da",
        "ACCENT_PRIMARY_DIM": "#0550ae",
        "ACCENT_PRIMARY_HOVER": "#218bff",
        "ACCENT_SECONDARY": "#8250df",
        "ACCENT_SUCCESS": "#1a7f37",
        "ACCENT_WARNING": "#9a6700",
        "ACCENT_DANGER": "#cf222e",
        "ON_ACCENT": "#ffffff",
        "USER_BG": "#e7f0fb",
    },
    # «Акрил»: тёмное стекло. На Windows включается размытие фона окна
    # (см. nemus/gui/acrylic.py), без него — обычная тёмно-синяя палитра.
    "acrylic": {
        "label": "Акрил",
        "acrylic": "true",
        "BG": "#202020",
        "BG_SECONDARY": "#141414",
        "BG_PANEL": "#1c1c1c",
        "BG_ELEVATED": "#2c2c2c",
        "BG_HOVER": "#303030",
        "BG_ACTIVE": "#383838",
        "BORDER": "#333333",
        "BORDER_LIGHT": "#3d3d3d",
        "BORDER_STRONG": "#5a5a5a",
        "TEXT": "#f2f2f2",
        "TEXT_DIM": "#b3b3b3",
        "TEXT_DIMMER": "#999999",
        "ACCENT_PRIMARY": "#60cdff",
        "ACCENT_PRIMARY_DIM": "#3aa4d8",
        "ACCENT_PRIMARY_HOVER": "#8adcff",
        "ACCENT_SECONDARY": "#b9a4ff",
        "ACCENT_SUCCESS": "#6ccb5f",
        "ACCENT_WARNING": "#fce100",
        "ACCENT_DANGER": "#ff99a4",
        "ON_ACCENT": "#0a0a0a",
        "USER_BG": "#2b2b2b",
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
TEXT_DIMMER = "#7b8293"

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


def set_acrylic_transparency(percent: int) -> None:
    """Задаёт прозрачность фона темы «Акрил» (0..95 %)."""
    global ACRYLIC_TRANSPARENCY
    ACRYLIC_TRANSPARENCY = max(0, min(95, int(percent)))

FONT_FAMILY = "Inter, SF Pro Display, Segoe UI, -apple-system, sans-serif"
FONT_FAMILY_MONO = "JetBrains Mono, SF Mono, Fira Code, Consolas, monospace"

# ===========================================================================
#  Токены размеров: отступы, радиусы, шрифты (единый масштаб для QSS)
# ===========================================================================

SPACE_XS = 4
SPACE_SM = 6
SPACE_MD = 8
SPACE_LG = 10
SPACE_XL = 12
SPACE_2XL = 14
SPACE_3XL = 16
SPACE_4XL = 18
SPACE_5XL = 20
SPACE_6XL = 24

RADIUS_XS = 4
RADIUS_SM = 6
RADIUS_MD = 8
RADIUS_LG = 10
RADIUS_XL = 12
RADIUS_2XL = 14
RADIUS_3XL = 16
RADIUS_4XL = 18
RADIUS_5XL = 24

FONT_XS = 10
FONT_SM = 11
FONT_MD = 12
FONT_BASE = 13
FONT_LG = 14
FONT_XL = 16
FONT_2XL = 17
FONT_3XL = 18
FONT_4XL = 19

_TOKEN_VALUES: dict[str, int] = {
    "SPACE_XS": SPACE_XS, "SPACE_SM": SPACE_SM, "SPACE_MD": SPACE_MD,
    "SPACE_LG": SPACE_LG, "SPACE_XL": SPACE_XL, "SPACE_2XL": SPACE_2XL,
    "SPACE_3XL": SPACE_3XL, "SPACE_4XL": SPACE_4XL, "SPACE_5XL": SPACE_5XL,
    "SPACE_6XL": SPACE_6XL,
    "RADIUS_XS": RADIUS_XS, "RADIUS_SM": RADIUS_SM, "RADIUS_MD": RADIUS_MD,
    "RADIUS_LG": RADIUS_LG, "RADIUS_XL": RADIUS_XL, "RADIUS_2XL": RADIUS_2XL,
    "RADIUS_3XL": RADIUS_3XL, "RADIUS_4XL": RADIUS_4XL, "RADIUS_5XL": RADIUS_5XL,
    "FONT_XS": FONT_XS, "FONT_SM": FONT_SM, "FONT_MD": FONT_MD,
    "FONT_BASE": FONT_BASE, "FONT_LG": FONT_LG, "FONT_XL": FONT_XL,
    "FONT_2XL": FONT_2XL, "FONT_3XL": FONT_3XL, "FONT_4XL": FONT_4XL,
}

#: шаблон QSS лежит отдельным файлом рядом с пакетом
_STYLE_PATH = Path(__file__).resolve().parent / "styles" / "base.qss"
_STYLE_TEMPLATE: str | None = None

#: включено ли нативное размытие фона (ставит MainWindow после проверки ОС)
ACRYLIC_BLUR = False

#: прозрачность фона в теме «Акрил», % (0 — плотный фон, 95 — почти прозрачный)
ACRYLIC_TRANSPARENCY = 60

#: показать обои под панелями: тема не закрашивает их сплошным фоном
WALLPAPER_ACTIVE = False


def set_wallpaper_active(active: bool) -> None:
    """Включает/выключает полупрозрачные панели под обои."""
    global WALLPAPER_ACTIVE
    WALLPAPER_ACTIVE = bool(active)

#: слои поверх подложки окна: (цвет, альфа). Панели затемняют стекло,
#: поля и кнопки чуть светлее панелей, границы заметные
_ACRYLIC_ALPHA: dict[str, tuple[str, float]] = {
    "BG_SECONDARY": ("#000000", 0.18),
    "BG_PANEL": ("#000000", 0.18),
    "BG_ELEVATED": ("#ffffff", 0.07),
    "BG_HOVER": ("#ffffff", 0.12),
    "BG_ACTIVE": ("#ffffff", 0.16),
    "BORDER": ("#ffffff", 0.12),
    "BORDER_LIGHT": ("#ffffff", 0.20),
    "BORDER_STRONG": ("#ffffff", 0.42),
    "USER_BG": ("#ffffff", 0.10),
}


def acrylic_bg_alpha() -> float:
    """Плотность фона в акриле по ползунку: 0 % — 0.90, 95 % — почти 0."""
    return max(0.0, 0.90 * (1.0 - ACRYLIC_TRANSPARENCY / 100.0))


def is_acrylic(name: str | None = None) -> bool:
    """True, если тема помечена как акриловая."""
    key = name or CURRENT_THEME
    return str(THEMES.get(key, {}).get("acrylic", "")) == "true"


def _rgba(color: str, alpha: float) -> str:
    """`#rrggbb` -> `rgba(r, g, b, a)` для полупрозрачных фонов QSS."""
    c = QColor(color)
    if not c.isValid():
        return color
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {alpha:.2f})"


def _families(family_list: str) -> str:
    """`Inter, Segoe UI` -> `"Inter", "Segoe UI"` (корректный CSS-список)."""
    return ", ".join(f'"{f.strip()}"' for f in family_list.split(",") if f.strip())


# ===========================================================================
#  2. Чекбокс — генерируем галочку в pixmap
# ===========================================================================

_CHECK_PATH: str | None = None
_ICON_PATHS: dict[str, str] = {}


def _paint_icon(key: str, color: str, width: int, height: int, draw) -> str:
    """Рисует маленькую иконку в цвете темы и отдаёт путь для QSS."""
    safe = color.lstrip("#") or "current"
    cache_key = f"{key}_{safe}"
    cached = _ICON_PATHS.get(cache_key)
    if cached and os.path.exists(cached):
        return cached
    path = os.path.join(tempfile.gettempdir(), f"nemus_{cache_key}.png")
    try:
        pm = QPixmap(width, height)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(color), 2.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        draw(p)
        p.end()
        pm.save(path, "PNG")
    except Exception:  # noqa: BLE001 — без QApplication картинка не создастся
        pass
    _ICON_PATHS[cache_key] = path
    return path


def _check_icon_path() -> str:
    """Галочка в цвете текста на акценте (для QSS и любой темы)."""
    global _CHECK_PATH
    path = _paint_icon(
        "check",
        ON_ACCENT,
        28,
        28,
        lambda p: (
            p.drawLine(QPointF(7, 14), QPointF(12, 19)),
            p.drawLine(QPointF(12, 19), QPointF(21, 9)),
        ),
    )
    if os.path.exists(path):
        _CHECK_PATH = path
        return path
    return _CHECK_PATH or ""


def _chevron_icon_path(color: str, *, up: bool = False) -> str:
    """Стрелка для выпадающих списков и полей с числом."""
    points = (
        ((8, 16), (14, 10), (20, 16))
        if up
        else ((8, 12), (14, 18), (20, 12))
    )

    def draw(p: QPainter) -> None:
        p.drawLine(QPointF(*points[0]), QPointF(*points[1]))
        p.drawLine(QPointF(*points[1]), QPointF(*points[2]))

    return _paint_icon("up" if up else "down", color, 28, 28, draw)


# ===========================================================================
#  3. QSS
# ===========================================================================


def qss() -> str:
    """Собирает таблицу стилей из ``styles/base.qss`` и цветов текущей темы."""
    global _STYLE_TEMPLATE
    check = _check_icon_path().replace("\\", "/")
    arrow_down = _chevron_icon_path(TEXT_DIM).replace("\\", "/")
    arrow_up = _chevron_icon_path(TEXT_DIM, up=True).replace("\\", "/")
    families = _families(FONT_FAMILY)
    # полупрозрачные подложки считаем от палитры, чтобы светлая и
    # пользовательские темы не тащили синий оттенок тёмной
    accent_tint = _blend(ACCENT_PRIMARY, BG, 0.17)
    accent_soft = _blend(ACCENT_PRIMARY, BG, 0.07)
    accent_border = _blend(ACCENT_PRIMARY, BG, 0.44)
    danger_tint = _blend(ACCENT_DANGER, BG, 0.17)
    danger_soft = _blend(ACCENT_DANGER, BG, 0.10)
    danger_border = _blend(ACCENT_DANGER, BG, 0.50)
    success_tint = _blend(ACCENT_SUCCESS, BG, 0.14)
    success_border = _blend(ACCENT_SUCCESS, BG, 0.40)

    if _STYLE_TEMPLATE is None:
        _STYLE_TEMPLATE = _STYLE_PATH.read_text(encoding="utf-8")
    acrylic_on = ACRYLIC_BLUR and is_acrylic()
    wallpaper_on = WALLPAPER_ACTIVE
    context: dict[str, object] = {key: globals()[key] for key in PALETTE_KEYS}
    # в акриле и с обоями обычные QWidget не красят фон: подложку дают окно и картинка
    context["WIDGET_BG"] = "transparent" if (acrylic_on or wallpaper_on) else BG
    acrylic_extra = ""
    # без размытия под окном ничего нет, поэтому тема остаётся непрозрачной
    if acrylic_on:
        for key, (color, alpha) in _ACRYLIC_ALPHA.items():
            context[key] = _rgba(color, alpha)
        # как в macOS: боковая панель стеклянная, область чтения почти плотная
        window_bg = _rgba("#1e1e1e", acrylic_bg_alpha())
        content_bg = _rgba("#1e1e1e", 0.80)
        # диалоги и всплывающие окна непрозрачные: у них нет своего размытия
        acrylic_extra = f"""
            QMainWindow {{ background: {window_bg}; }}
            #Sidebar {{ background: transparent; }}
            #ChatView {{ background: {content_bg}; }}
            QDialog {{ background: {BG}; }}
            QComboBox QAbstractItemView, QToolTip, QMenu {{
                background: {BG_ELEVATED};
                border: 1px solid {BORDER_LIGHT};
            }}
        """
        if wallpaper_on:
            # обои чёткие и видны сквозь акриловые панели; затемнение читаемости
            # даёт слой поверх обоев в окне, здесь — только полупрозрачное стекло
            acrylic_extra += f"""
                QMainWindow {{ background: transparent; }}
                #RootHost {{ background: transparent; }}
                #Sidebar {{ background: {_rgba(BG_SECONDARY, 0.35)}; }}
                #ChatView {{ background: {_rgba(BG, 0.50)}; }}
            """
    elif wallpaper_on:
        # обычные темы: панели полупрозрачные, сквозь них видны обои
        panel_bg = _rgba(BG_SECONDARY, 0.80)
        acrylic_extra = f"""
            QMainWindow {{ background: transparent; }}
            #RootHost {{ background: transparent; }}
            #Sidebar {{ background: {panel_bg}; }}
            #ChatView {{ background: {panel_bg}; }}
            QDialog {{ background: {BG}; }}
            QComboBox QAbstractItemView, QToolTip, QMenu {{
                background: {BG_ELEVATED};
                border: 1px solid {BORDER_LIGHT};
            }}
        """
    context.update(
        acrylic_extra=acrylic_extra,
        check=check,
        arrow_down=arrow_down,
        arrow_up=arrow_up,
        families=families,
        accent_tint=accent_tint,
        accent_soft=accent_soft,
        accent_border=accent_border,
        danger_tint=danger_tint,
        danger_soft=danger_soft,
        danger_border=danger_border,
        success_tint=success_tint,
        success_border=success_border,
    )
    for token, value in _TOKEN_VALUES.items():
        context[token] = f"{value}px"
    return Template(_STYLE_TEMPLATE).safe_substitute(context)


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
    "SPACE_XS", "SPACE_SM", "SPACE_MD", "SPACE_LG", "SPACE_XL",
    "SPACE_2XL", "SPACE_3XL", "SPACE_4XL", "SPACE_5XL", "SPACE_6XL",
    "RADIUS_XS", "RADIUS_SM", "RADIUS_MD", "RADIUS_LG", "RADIUS_XL",
    "RADIUS_2XL", "RADIUS_3XL", "RADIUS_4XL", "RADIUS_5XL",
    "FONT_XS", "FONT_SM", "FONT_MD", "FONT_BASE", "FONT_LG",
    "FONT_XL", "FONT_2XL", "FONT_3XL", "FONT_4XL",
    "_STYLE_PATH",
    "THEMES",
    "THEMES_DIR",
    "PALETTE_KEYS",
    "available_themes",
    "external_themes",
    "apply_theme",
    "current_theme",
    "set_acrylic_transparency",
    "set_wallpaper_active",
    "qss",
    "ACRYLIC_BLUR",
    "WALLPAPER_ACTIVE",
    "is_acrylic",
    "_families",
    "_check_icon_path",
]
