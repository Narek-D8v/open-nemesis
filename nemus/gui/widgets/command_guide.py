"""Гайд редактора команд: анимированные SVG-сцены, справка по узлам и примеры."""

from __future__ import annotations

import time
from html import escape

from PySide6.QtCore import QByteArray, QRectF, Qt, QTimer
from PySide6.QtGui import QPainter
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QStackedWidget,
    QTextBrowser, QVBoxLayout, QWidget,
)

from nemus.core.scenarios import CATEGORIES, NODE_SPECS
from nemus.gui.theme import (
    ACCENT_DANGER, ACCENT_PRIMARY, ACCENT_SECONDARY, ACCENT_SUCCESS, BG,
    BG_ELEVATED, BORDER_STRONG, TEXT, TEXT_DIM,
)

# ------------------------------------------------------------------ тексты
NODE_HELP = {
    "trigger_phrase": "Запускает команду, когда ты говоришь или пишешь фразу. Сама фраза доступна как {text}.",
    "trigger_hotkey": "Запускает команду по сочетанию клавиш, например Alt+Y.",
    "trigger_schedule": "Запускает команду каждый день в заданное время или через равные промежутки.",
    "trigger_manual": "Запуск только кнопкой «Запустить» или F5. Удобно для проверки.",
    "trigger_startup": "Срабатывает один раз для новой команды при работе Немуси.",
    "trigger_process": "Срабатывает, когда программа запустилась или закрылась.",
    "trigger_file": "Срабатывает, когда файл изменился.",
    "condition": "Одна проверка. Зелёный выход — «да», красный — «нет».",
    "condition_group": "Несколько проверок сразу: должны выполниться все или хотя бы одна.",
    "delay": "Пауза перед следующим шагом.",
    "note": "Подсказка для себя, на действия не влияет.",
    "switch": "Выбирает ветку по значению. Варианты пиши через |.",
    "loop": "body повторяется заданное число раз, done выполняется после повторов.",
    "try_catch": "Если в ветке try случится ошибка, выполнится ветка catch.",
    "wait_for": "Ждёт, пока условие выполнится. Не дождался — идёт по красному выходу.",
    "random_branch": "Идёт по зелёному выходу с заданным шансом, иначе по красному.",
    "action_open_url": "Открывает сайт в браузере.",
    "action_notify": "Показывает уведомление.",
    "action_speak": "Произносит текст голосом.",
    "action_type_text": "Печатает текст в активном окне.",
    "action_run_tool": "Вызывает инструмент Немуси. Аргументы — объект JSON.",
    "action_set_variable": "Запоминает значение. Потом вставляй его как {имя}.",
    "action_press_key": "Нажимает клавиши, например ctrl+c.",
    "action_run_scenario": "Запускает другую команду по названию.",
    "action_open_path": "Открывает файл или папку.",
    "action_stop": "Сразу останавливает команду.",
    "action_append_file": "Дописывает строку в файл в папке сценариев.",
    "action_nemoguard_lock": "Блокирует экран через NemoGuard.",
    "action_minimize_windows": "Сворачивает все окна.",
    "action_math": "Считает A и B и кладёт результат в переменную.",
    "action_random": "Случайный вариант из списка или случайное число.",
    "action_text": "Меняет текст и кладёт результат в переменную.",
    "action_read_file": "Читает файл из папки сценариев в переменную.",
    "action_http_get": "Загружает ответ по адресу в переменную.",
    "action_clipboard_set": "Кладёт текст в буфер обмена.",
    "action_clipboard_get": "Берёт текст из буфера обмена в переменную.",
    "action_media": "Пауза, следующий трек, громкость.",
    "action_screenshot": "Сохраняет снимок экрана в папку сценариев.",
}

OPTION_LABELS = {
    "contains": "содержит фразу", "exact": "точно совпадает", "starts_with": "начинается с",
    "regex": "регулярное выражение", "daily": "каждый день", "interval": "через промежутки",
    "every_day": "все дни", "weekdays": "будни", "weekend": "выходные",
    "process_running": "программа запущена", "file_exists": "файл существует",
    "file_contains": "файл содержит", "time_between": "время в интервале",
    "weekday": "день недели (1–7)", "window_title": "в заголовке окна",
    "variable_equals": "переменная равна", "variable_contains": "переменная содержит",
    "number_greater": "число больше", "number_less": "число меньше",
    "started": "запустилась", "stopped": "закрылась", "trim": "убрать пробелы по краям",
    "upper": "В ВЕРХНИЙ РЕГИСТР", "lower": "в нижний регистр", "length": "посчитать длину",
    "replace": "заменить", "run": "только на этот запуск", "forever": "навсегда",
    "play_pause": "пауза / играть", "next": "следующий трек", "previous": "предыдущий трек",
    "mute": "выключить звук", "volume_up": "громче", "volume_down": "тише",
    "skip": "не запускать повторно", "queue": "поставить в очередь",
}

PLACEHOLDERS = {
    ("trigger_phrase", "text"): "доброе утро",
    ("trigger_process", "process"): "chrome.exe",
    ("trigger_file", "path"): r"C:\Users\me\file.txt",
    ("condition", "value"): "chrome.exe, путь или имя переменной",
    ("condition", "expected"): "с чем сравнить",
    ("wait_for", "value"): "chrome.exe, путь или заголовок окна",
    ("switch", "cases"): "да | нет | потом",
    ("action_notify", "text"): "Пора сделать перерыв",
    ("action_random", "choices"): "орёл | решка",
}

#: поле, от которого зависит набор остальных
CONTROL_FIELDS = {"condition": "check", "trigger_schedule": "schedule", "action_text": "op"}


def hidden_fields(kind: str, params: dict) -> set[str]:
    """Поля, которые при текущем выборе ни на что не влияют."""
    if kind == "condition":
        used = {
            "time_between": {"start", "end"},
            "process_running": {"value"}, "file_exists": {"value"},
            "window_title": {"value"}, "weekday": {"value"},
        }.get(params.get("check"), {"value", "expected"})
        return {"value", "expected", "start", "end"} - used
    if kind == "trigger_schedule":
        return {"at"} if params.get("schedule") == "interval" else {"every_minutes"}
    if kind == "action_text":
        used = {"replace": {"find", "replace"}, "regex": {"find"}}.get(params.get("op"), set())
        return {"find", "replace"} - used
    return set()


# ------------------------------------------------------------------ SVG
def _text(x, y, value, color=TEXT, size=14, anchor="middle") -> str:
    return (f'<text x="{x}" y="{y}" fill="{color}" font-size="{size}" '
            f'font-family="Segoe UI, sans-serif" text-anchor="{anchor}">{escape(value)}</text>')


def _box(x, y, title, color, lit=False, w=130) -> str:
    stroke = ACCENT_SUCCESS if lit else BORDER_STRONG
    return (f'<rect x="{x}" y="{y}" width="{w}" height="54" rx="10" fill="{BG_ELEVATED}" '
            f'stroke="{stroke}" stroke-width="{3 if lit else 1}"/>'
            f'<rect x="{x + 10}" y="{y + 8}" width="{w - 20}" height="4" rx="2" fill="{color}"/>'
            + _text(x + w / 2, y + 36, title))


def _line(x1, y1, x2, y2, color=TEXT_DIM) -> str:
    return f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="2"/>'


def _dot(x, y, color=ACCENT_SUCCESS, r=6) -> str:
    return f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" fill="{color}"/>'


def _cursor(x, y) -> str:
    return (f'<path d="M{x:.1f},{y:.1f} l0,20 l5,-5 l4,9 l4,-2 l-4,-8 l7,0 z" '
            f'fill="{TEXT}" stroke="{BG}" stroke-width="1.5"/>')


def _mix(a, b, t):
    t = max(0.0, min(1.0, t))
    return a + (b - a) * t


def scene_parts(t):
    out = _box(70, 90, "Триггер", ACCENT_PRIMARY, t < 0.3) + _box(360, 90, "Действие", ACCENT_SUCCESS, t > 0.7)
    out += _line(200, 117, 360, 117) + _dot(_mix(200, 360, (t - 0.25) / 0.5), 117)
    out += _text(135, 175, "когда запускать", TEXT_DIM) + _text(425, 175, "что сделать", TEXT_DIM)
    return out


def scene_add(t):
    out = ""
    if t < 0.4:
        for start in (0.1, 0.22):
            if start < t < start + 0.1:
                out += f'<circle cx="280" cy="90" r="{(t - start) * 250:.0f}" fill="none" stroke="{ACCENT_PRIMARY}" stroke-width="2"/>'
        out += _text(280, 200, "двойной клик по пустому месту", TEXT_DIM)
    elif t < 0.75:
        out += f'<rect x="200" y="40" width="160" height="150" rx="10" fill="{BG_ELEVATED}" stroke="{ACCENT_PRIMARY}"/>'
        out += _text(212, 65, "увед…"[: int((t - 0.4) * 20) + 1], TEXT, 14, "start")
        out += f'<rect x="208" y="80" width="144" height="28" rx="6" fill="{BORDER_STRONG}"/>' + _text(280, 99, "Уведомление")
        out += _text(280, 215, "напиши часть названия и нажми Enter", TEXT_DIM)
    else:
        out += _box(215, 70, "Уведомление", ACCENT_SUCCESS, True) + _text(280, 200, "узел готов", TEXT_DIM)
    return out + _cursor(280, 90)


def scene_link(t):
    k = (t - 0.15) / 0.55
    x, y = _mix(190, 370, k), _mix(77, 157, k)
    out = _box(60, 50, "Фраза", ACCENT_PRIMARY) + _box(370, 130, "Открыть URL", ACCENT_SUCCESS, k >= 1)
    out += _line(190, 77, x, y, ACCENT_PRIMARY) + _dot(190, 77, ACCENT_PRIMARY) + _dot(370, 157, BORDER_STRONG)
    return out + _cursor(x, y) + _text(280, 225, "тяни от кружка справа к другому узлу", TEXT_DIM)


def scene_branch(t):
    yes = t < 0.5
    k = (t % 0.5) / 0.4
    end = 67 if yes else 177
    out = _box(70, 95, "Chrome открыт?", ACCENT_SECONDARY, k < 0.2, 150)
    out += _line(220, 112, 370, 67, ACCENT_SUCCESS) + _line(220, 132, 370, 177, ACCENT_DANGER)
    out += _box(370, 40, "Сказать «да»", ACCENT_SUCCESS, yes and k > 1)
    out += _box(370, 150, "Открыть его", ACCENT_SUCCESS, not yes and k > 1)
    out += _dot(_mix(220, 370, k), _mix(112 if yes else 132, end, k), ACCENT_SUCCESS if yes else ACCENT_DANGER)
    return out + _text(150, 180, "да — зелёный, нет — красный", TEXT_DIM)


def scene_loop(t):
    step = min(int(t * 4), 3)
    out = _box(70, 90, "Цикл × 3", ACCENT_SECONDARY, step < 3)
    out += _box(360, 30, "body: напомнить", ACCENT_SUCCESS, step < 3 and (t * 4) % 1 > 0.5, 150)
    out += _box(360, 150, "done: готово", ACCENT_SUCCESS, step == 3, 150)
    out += _line(200, 105, 360, 57) + _line(200, 130, 360, 177)
    k = (t * 4) % 1 * 2
    if step < 3:
        out += _dot(_mix(200, 360, k), _mix(105, 57, k)) + _text(135, 175, f"повтор {step + 1} из 3", TEXT)
    else:
        out += _dot(_mix(200, 360, k), _mix(130, 177, k)) + _text(135, 175, "повторы кончились", TEXT)
    return out


def scene_vars(t):
    out = _box(40, 90, "Посчитать 2 + 3", ACCENT_SUCCESS, t < 0.25, 150)
    out += _box(370, 90, "Уведомление", ACCENT_SUCCESS, t > 0.65, 150) + _line(190, 117, 370, 117)
    out += _dot(_mix(190, 370, (t - 0.25) / 0.4), 117) if t < 0.65 else ""
    if t > 0.2:
        out += _text(280, 90, "result = 5", ACCENT_PRIMARY, 16)
    out += _text(445, 175, "«Итого 5»" if t > 0.7 else "«Итого {result}»", TEXT, 16)
    return out + _text(280, 225, "имя в фигурных скобках заменяется значением", TEXT_DIM)


def scene_run(t):
    step = int(t * 4)
    out = _line(150, 117, 210, 117) + _line(340, 117, 400, 117)
    for i, (x, name) in enumerate(((20, "Вручную"), (210, "Пауза"), (400, "Уведомление"))):
        out += _box(x, 90, name, ACCENT_SUCCESS, step == i)
    out += f'<rect x="200" y="20" width="160" height="34" rx="8" fill="{ACCENT_PRIMARY}"/>' + _text(280, 42, "Запустить · F5", BG)
    return out + _text(280, 200, "зелёная рамка показывает текущий шаг", TEXT_DIM)


PAGES = (
    ("Из чего состоит команда", "Слева триггер, дальше действия. Связи задают порядок.", scene_parts),
    ("Как добавить узел", "Двойной клик по холсту или Ctrl+K.", scene_add),
    ("Как соединить", "Если отпустить связь в пустом месте, появится поиск узла.", scene_link),
    ("Условия", "Подключи по одному действию к каждому выходу.", scene_branch),
    ("Повторы", "К выходу body — то, что повторять. К done — то, что после.", scene_loop),
    ("Переменные", "{last} — прошлый результат, {time} и {date} — время и дата.", scene_vars),
    ("Запуск и проверка", "Ошибки подсвечиваются красным и перечислены под холстом.", scene_run),
)

#: примеры: (название, узлы (тип, x, y, параметры), связи (откуда, куда, выход))
EXAMPLES = (
    ("Пример: утреннее приветствие",
     (("trigger_schedule", 0, 0, {"at": "09:00"}), ("action_speak", 300, 0, {"text": "Доброе утро! Сейчас {time}"})),
     ((0, 1, ""),)),
    ("Пример: проверить браузер",
     (("trigger_manual", 0, 80, {}), ("condition", 280, 80, {"value": "chrome.exe"}),
      ("action_notify", 580, 0, {"text": "Браузер открыт"}), ("action_notify", 580, 180, {"text": "Браузер закрыт"})),
     ((0, 1, ""), (1, 2, "true"), (1, 3, "false"))),
    ("Пример: три напоминания",
     (("trigger_manual", 0, 80, {}), ("loop", 280, 80, {"times": 3, "interval": 5.0}),
      ("action_notify", 580, 0, {"text": "Разомнись"}), ("action_notify", 580, 180, {"text": "Готово"})),
     ((0, 1, ""), (1, 2, "body"), (1, 3, "done"))),
)


class _Canvas(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.scene = scene_parts
        self.started = time.monotonic()
        self.setMinimumSize(560, 250)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update)
        self.timer.start(33)

    def show_scene(self, scene) -> None:
        self.scene = scene
        self.started = time.monotonic()
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        t = ((time.monotonic() - self.started) / 4.0) % 1.0
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 560 250">'
               f'<rect width="560" height="250" rx="12" fill="{BG}"/>{self.scene(t)}</svg>')
        renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
        renderer.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter, QRectF(self.rect()))


class GuideDialog(QDialog):
    """Три раздела: анимированный гайд, справочник узлов, примеры."""

    def __init__(self, parent: QWidget | None, titles: dict[str, str]) -> None:
        super().__init__(parent)
        self.titles = titles
        self.page = 0
        self.example: tuple | None = None
        self.setWindowTitle("Гайд по командам")
        self.resize(680, 500)
        root = QVBoxLayout(self)
        tabs = QHBoxLayout()
        self.stack = QStackedWidget()
        for index, name in enumerate(("Как это работает", "Все узлы", "Примеры")):
            button = QPushButton(name)
            button.clicked.connect(lambda _=False, i=index: self.stack.setCurrentIndex(i))
            tabs.addWidget(button)
        root.addLayout(tabs)
        root.addWidget(self.stack, 1)

        guide = QWidget()
        box = QVBoxLayout(guide)
        self.title = QLabel()
        self.title.setObjectName("HeaderLabel")
        self.canvas = _Canvas()
        self.caption = QLabel()
        self.caption.setWordWrap(True)
        box.addWidget(self.title)
        box.addWidget(self.canvas, 1)
        box.addWidget(self.caption)
        nav = QHBoxLayout()
        self.back = QPushButton("← Назад")
        self.back.clicked.connect(lambda: self.go(self.page - 1))
        self.counter = QLabel()
        self.forward = QPushButton("Дальше →")
        self.forward.clicked.connect(lambda: self.go(self.page + 1))
        nav.addWidget(self.back)
        nav.addStretch(1)
        nav.addWidget(self.counter)
        nav.addStretch(1)
        nav.addWidget(self.forward)
        box.addLayout(nav)
        self.stack.addWidget(guide)

        reference = QWidget()
        box = QVBoxLayout(reference)
        search = QLineEdit()
        search.setPlaceholderText("Что нужно сделать? Например: звук, файл, ждать")
        self.browser = QTextBrowser()
        search.textChanged.connect(self.fill_reference)
        box.addWidget(search)
        box.addWidget(self.browser)
        self.stack.addWidget(reference)

        examples = QWidget()
        box = QVBoxLayout(examples)
        note = QLabel("Пример создаётся новой выключенной командой: можно смотреть и менять.")
        note.setWordWrap(True)
        box.addWidget(note)
        for example in EXAMPLES:
            button = QPushButton(example[0])
            button.clicked.connect(lambda _=False, e=example: self.pick(e))
            box.addWidget(button)
        box.addStretch(1)
        self.stack.addWidget(examples)
        self.fill_reference("")
        self.go(0)

    def go(self, page: int) -> None:
        self.page = max(0, min(page, len(PAGES) - 1))
        title, caption, scene = PAGES[self.page]
        self.title.setText(title)
        self.caption.setText(caption)
        self.canvas.show_scene(scene)
        self.counter.setText(f"{self.page + 1} / {len(PAGES)}")
        self.back.setEnabled(self.page > 0)
        self.forward.setEnabled(self.page < len(PAGES) - 1)

    def fill_reference(self, query: str) -> None:
        query = query.strip().casefold()
        html = ""
        for category, name in CATEGORIES:
            rows = ""
            for kind, spec in NODE_SPECS.items():
                title, text = self.titles.get(kind, kind), NODE_HELP.get(kind, "")
                if spec["category"] == category and query in f"{title} {text}".casefold():
                    rows += f"<p><b>{escape(title)}</b><br>{escape(text)}</p>"
            if rows:
                html += f"<h3>{escape(name)}</h3>{rows}"
        self.browser.setHtml(html or "<p>Ничего не нашлось.</p>")

    def pick(self, example: tuple) -> None:
        self.example = example
        self.accept()
