"""Тексты и inline-кнопки подсказок для Telegram-бота.

Модуль намеренно не знает про Telegram и агента: только чистые строки и
пары «подпись, callback-данные». Так проще тестировать формулировки и
переиспользовать их в разных обработчиках.
"""

from __future__ import annotations

import re

HINT_SHOWN_PREFIX = "telegram_hint_shown:"
HINT_MUTED_PREFIX = "telegram_hints_muted:"


def start_text(full_name: str, aliases: str, hints: bool) -> str:
    """Первый экран: что умеет бот и с чего начать."""
    lines = [
        f"**Привет! Я {full_name}** — можно просто {aliases}. 🚀",
        "",
        "> Живу на твоём компьютере: открою программы, найду файлы, "
        "сделаю видео или соберу отчёт — и пришлю результат прямо сюда.",
        "",
        "**Что можно присылать**",
        "• текст или голосовое с задачей;",
        "• файлы, фото и видео — разберусь по содержимому.",
    ]
    if hints:
        lines += [
            "",
            "**Примеры:**",
            "• «найди файл с отчётом за март и пришли»",
            "• «сделай из этого видео кружок»",
            "• «что на этом фото?»",
            "• «собери краткий отчёт по этому PDF»",
        ]
    lines += [
        "",
        "**Команды:** /skills — скиллы, /panel — настройки, /new — новый диалог, "
        "/status — состояние, /todo — план задачи, /btw — вопрос во время задачи, "
        "/pc — ресурсы ПК, /doctor — диагностика, /read — прочитать сайт, "
        "/jobs — фоновые команды, /auto — автопилот, /heal — инциденты, "
        "/id — мой ID, /help — помощь.",
        "",
        "Не помнишь синтаксис? Нажми «📚 Команды» или открой `/help` — "
        "там всё по категориям и с примерами.",
    ]
    return "\n".join(lines)


def help_text(hints: bool) -> str:
    """Краткая справка; примеры и «фишка» только при включённых подсказках."""
    lines = [
        "**Что я умею**",
        "• открывать программы и искать файлы;",
        "• читать документы и собирать отчёты;",
        "• обрабатывать фото, видео и голосовые;",
        "• присылать результат прямо в этот чат.",
        "",
        "**Команды:** /skills — скиллы, /panel — настройки, /new — новый диалог, "
        "/status — состояние, /todo — план задачи, /btw — вопрос во время задачи, "
        "/pc — ресурсы ПК, /doctor — диагностика, /read — прочитать сайт, "
        "/jobs — фоновые команды, /auto — автопилот, /heal — инциденты, "
        "/id — мой ID, /help — помощь.",
        "",
        "**Долгие команды:** `/run команда` запустит её в фоне и пришлёт "
        "уведомление. `/log ID` — вывод, `/kill ID` — остановить. "
        "Команды выполняются на этом компьютере.",
        "",
        "Не помнишь синтаксис? Открой `/help` — там категории, описания и примеры.",
    ]
    if hints:
        lines += [
            "",
            "**Примеры:**",
            "• «найди файл с отчётом за март и пришли»",
            "• «сделай из этого видео кружок»",
            "• «что на этом фото?»",
            "• «собери краткий отчёт по этому PDF»",
            "",
            "**Фишка:** пришли видео или файл без подписи — покажу кнопки, "
            "что с ним можно сделать.",
        ]
    return "\n".join(lines)


def examples_text() -> str:
    """Примеры задач для кнопки «Примеры задач»."""
    return (
        "**Примеры задач**\n\n"
        "• «найди файл с отчётом за март и пришли»\n"
        "• «сделай из этого видео кружок»\n"
        "• «что на этом фото?»\n"
        "• «собери краткий отчёт по этому PDF»\n"
        "• «распознай речь из голосового и пришли текстом»\n"
        "• «покажи, какие файлы я менял сегодня»\n\n"
        "Можно писать обычным текстом или присылать файлы — я разберусь."
    )


def main_menu_rows(hints: bool) -> list[list[tuple[str, str]]]:
    """Inline-кнопки под первым экраном и помощью."""
    if not hints:
        return []
    return [
        [
            ("📋 Примеры задач", "ux:examples"),
            ("🧰 Что я умею", "ux:help"),
        ],
        [
            ("📚 Команды", "ux:h"),
            ("🧩 Скиллы", "ux:skills"),
            ("🆕 Новый диалог", "ux:new"),
            ("ℹ️ Статус", "ux:status"),
        ],
        [("🧹 Очистить старые файлы", "ux:cleanup")],
    ]


def skills_list_text(
    entries: list[tuple[str, str, str]], mcp_servers: list[str]
) -> str:
    """Компактный список установленных скиллов и MCP-серверов.

    ``entries`` — ``(имя, плагин, kind)``; пустой плагин попадает в группу
    «Без плагина». Команды плагинов приходят уже с именем ``плагин:команда``.
    """
    groups: dict[str, list[str]] = {}
    for name, plugin, _kind in entries:
        group = (plugin or "").strip() or "Без плагина"
        groups.setdefault(group, []).append(name)

    lines = [f"**Установлено скиллов: {len(entries)}**", ""]
    if not entries:
        lines.append("Скиллы не установлены")
    else:
        ordered = sorted(
            (group for group in groups if group != "Без плагина"),
            key=str.lower,
        )
        if "Без плагина" in groups:
            ordered.append("Без плагина")
        for group in ordered:
            names = sorted(groups[group], key=str.lower)
            lines.append(f"**{group}**")
            lines.append(", ".join(f"/{name}" for name in names))
            lines.append("")
        lines.append("Подробнее: /skills <имя>")

    lines += [
        "",
        "**MCP-серверы**",
        ", ".join(mcp_servers) or "не подключены",
    ]
    return "\n".join(lines)


def skill_details_text(
    name: str, description: str, plugin: str, kind: str
) -> str:
    """Короткая справка по одному скиллу или команде плагина."""
    plugin_text = (plugin or "").strip() or "нет"
    description_text = (description or "").strip()[:300] or "Без описания."
    kind_text = "команда плагина" if kind == "command" else "скилл"
    return (
        f"**/{name}**\n\n"
        f"Плагин: {plugin_text}\n"
        f"Тип: {kind_text}\n\n"
        f"{description_text}\n\n"
        f"Как запустить: `/{name}`"
    )


def skill_not_found_text() -> str:
    """Ответ на `/skills <неизвестное имя>`."""
    return "Не нашёл такой скилл. Список: /skills"


def first_hint_text() -> str:
    """Короткая подсказка после первой успешной задачи."""
    return "💡 Я умею ещё работать с файлами и медиа. Показать примеры?"


def first_hint_rows() -> list[list[tuple[str, str]]]:
    """Кнопки под первой подсказкой."""
    return [
        [
            ("Показать примеры", "ux:examples"),
            ("Больше не показывать", "ux:mute"),
        ]
    ]


#: тип исключения → короткая причина без внутренностей Python/Telegram
_ERROR_REASONS = {
    "FileNotFoundError": "Файл не найден",
    "PermissionError": "Нет доступа к файлу",
    "IsADirectoryError": "Ожидался файл, а не папка",
    "TimeoutError": "Превышено время ожидания",
    "ConnectionError": "Нет соединения",
    "NetworkError": "Нет соединения с Telegram",
    "BadRequest": "Telegram не принял запрос",
    "OSError": "Ошибка доступа к файлу",
}

_ERROR_PREFIX = re.compile(
    r"^(?:[A-Za-z_]\w*\.)*([A-Za-z_]\w*):\s*(.*)$"
)
#: строка вида ``gemini/gemini-3.5-flash: ...`` — имя модели в сводке провайдеров
_MODEL_PREFIX = re.compile(r"^([a-z_][\w-]*/[\w./:-]+):\s*(.*)$", re.IGNORECASE)
_ATTEMPT_SUFFIX = re.compile(r"\s*\(попытка\s+\d+/\d+\)\s*$", re.IGNORECASE)
_PROVIDER_SUMMARY = "Все провайдеры"
#: в сокращённых причинах эти слова значат: речь о лимите, а не о поломке
_LIMIT_REASON_MARKERS = ("лимит", "квота", "429", "перегружен")
_RETRY_DELAY_RE = re.compile(r'["\']?retrydelay["\']?\s*:\s*["\']?(\d+)s', re.I)
_PAUSE_SECONDS_RE = re.compile(r"пауза после лимита ещё\s+(\d+)\s*с", re.I)
_RETRY_SECONDS_RE = re.compile(r"повторить через\s+(\d+)\s*с", re.I)
_RESET_HOURS_RE = re.compile(r"сброс через\s*~\s*(\d+)\s*ч", re.I)


def _redact_paths(text: str) -> str:
    """Убирает абсолютные пути из причины ошибки."""
    text = re.sub(r"[A-Za-z]:\\[^\s'\"]+", "…", text)
    text = re.sub(r"(?<![\w:])/(?:[^\s/'\"]+/)+[^\s/'\"]+", "…", text)
    return text


def _format_wait(seconds: int) -> str:
    """Одна строка с короткой паузой или долгим лимитом одного маршрута."""
    if seconds >= 3600:
        return f"квота исчерпана, сброс через ~{seconds // 3600} ч"
    return f"лимит 429, повторить через {seconds} с"


def _short_reason(detail: str) -> str:
    """Сжать причину до одной строки, сохранив пользовательский смысл."""
    low = detail.lower()
    if "upstream_provider_shared_pool" in low:
        return "429: общий пул провайдера перегружен, нужен свой ключ"
    if (
        "ratelimit" in low
        or "429" in detail
        or "quota" in low
        or "resource_exhausted" in low
        or "лимит" in low
        or "квота" in low
    ):
        for pattern in (
            _RETRY_DELAY_RE,
            _PAUSE_SECONDS_RE,
            _RETRY_SECONDS_RE,
        ):
            hint = pattern.search(detail)
            if hint:
                return _format_wait(int(hint.group(1)))
        hours = _RESET_HOURS_RE.search(detail)
        if hours:
            return f"квота исчерпана, сброс через ~{hours.group(1)} ч"
        return "лимит 429 провайдера"
    match = _ERROR_PREFIX.match(detail)
    if match:
        kind, rest = match.group(1), match.group(2).strip()
        if kind in _ERROR_REASONS:
            return _ERROR_REASONS[kind]
        detail = rest or "Ошибка выполнения"
    return re.sub(r"\s+", " ", detail).strip()


def _join_seconds(values: list[str]) -> str:
    """Перечислить секунды через запятую и «и» перед последним значением."""
    if len(values) == 1:
        return values[0]
    if len(values) == 2:
        return f"{values[0]} и {values[1]}"
    return ", ".join(values[:-1]) + f" и {values[-1]}"


def error_text(error: str) -> str:
    """Короткая причина без стектрейса и путей, со всеми провайдерами.

    Раньше бралась только последняя строка ``ProviderError``. Из-за этого
    пользователь видел gemma (последний фолбэк), а не исчерпанную квоту
    Gemini — настоящую причину сбоя.
    """
    lines = [
        line.strip()
        for line in (error or "").splitlines()
        if line.strip()
    ]
    lines = [
        line
        for line in lines
        if not line.startswith("Traceback")
        and not re.match(r'^File ".*", line \d+', line)
    ]
    if len(lines) > 1 and lines[0].startswith(_PROVIDER_SUMMARY):
        lines = lines[1:]

    reasons: list[str] = []
    seen: set[str] = set()
    for line in lines:
        clean = _ATTEMPT_SUFFIX.sub("", line).strip()
        model = ""
        match = _MODEL_PREFIX.match(clean)
        if match:
            model, clean = match.group(1), match.group(2).strip()
        short = _redact_paths(_short_reason(clean))
        short = re.sub(r"\s+", " ", short).strip()[:160]
        reason = f"{model}: {short}" if model else short
        if reason and reason not in seen:
            seen.add(reason)
            reasons.append(reason)

    text = "\n".join(reasons[:3])[:500] or "Неизвестная ошибка"

    short_waits: list[str] = []
    long_waits: list[tuple[str, int]] = []
    shared_pool = False
    for reason in reasons:
        low = reason.lower()
        seconds = _RETRY_SECONDS_RE.search(reason)
        if seconds:
            value = f"{int(seconds.group(1))} с"
            if value not in short_waits:
                short_waits.append(value)
        hours = _RESET_HOURS_RE.search(reason)
        if hours:
            model = _MODEL_PREFIX.match(reason)
            long_waits.append(
                (model.group(1) if model else "", int(hours.group(1)))
            )
        if "общий пул" in low:
            shared_pool = True

    limited = bool(
        short_waits
        or long_waits
        or shared_pool
        or any(
            marker in reason.lower()
            for reason in reasons
            for marker in _LIMIT_REASON_MARKERS
        )
    )
    if not limited:
        advice = "Попробуй повторить или сформулируй проще."
    else:
        parts = []
        if short_waits:
            parts.append(
                f"Короткие паузы: {_join_seconds(short_waits)} — "
                "повтор после них имеет смысл."
            )
        if long_waits:
            model, hours = long_waits[0]
            where = f"У маршрута {model}" if model else "У одного из маршрутов"
            parts.append(f"{where} дневной лимит, сброс ~{hours} ч.")
        # Быстрый путь тоже может упереться в тот же бесплатный лимит
        # (у Gemini это 20 запросов в день на модель), поэтому обещать его
        # работоспособность нельзя — иначе сообщение вводит в заблуждение.
        parts.append(
            "Это лимит отдельных моделей, а не поломка Немуси: "
            "бесплатные квоты маленькие, а одна задача — это много запросов."
        )
        if shared_pool:
            parts.append("Для общего пула добавь свой ключ или выбери другую модель.")
        elif short_waits:
            parts.append(
                "Повтори после коротких пауз или добавь свой ключ / выбери "
                "другую модель."
            )
        else:
            parts.append("Добавь свой ключ или выбери другую модель.")
        advice = " ".join(parts)

    return (
        "Не получилось выполнить задачу.\n\n"
        f"{text}\n\n"
        f"{advice}"
    )


def error_rows(can_retry: bool) -> list[list[tuple[str, str]]]:
    """Кнопки восстановления после ошибки."""
    row: list[tuple[str, str]] = []
    if can_retry:
        row.append(("🔁 Повторить", "ux:retry"))
    row.extend(
        [
            ("🆕 Новый диалог", "ux:new"),
            ("❓ Помощь", "ux:help"),
        ]
    )
    return [row]


#: действие → (подпись кнопки, промпт для агента)
_ATTACHMENT_ACTIONS: dict[str, tuple[str, str]] = {
    "photo_describe": ("📝 Описать", "Опиши, что на этом изображении."),
    "photo_ocr": (
        "🔎 Распознать текст",
        "Распознай текст на изображении и пришли его текстом.",
    ),
    "photo_what": ("❓ Что на фото?", "Что на этом фото? Опиши главное."),
    "video_note": ("⭕ Сделать кружок", "Сделай из этого видео кружок."),
    "video_audio": (
        "🔊 Извлечь звук",
        "Извлеки звук из этого видео и пришли аудиофайлом.",
    ),
    "video_trim": ("✂️ Обрезать", "Обрежь это видео до 30 секунд."),
    "audio_transcribe": (
        "📝 Распознать речь",
        "Распознай речь в этом аудио и пришли текст.",
    ),
    "audio_what": (
        "❓ Что здесь?",
        "Кратко опиши, что это за аудио, и распознай речь, если можешь.",
    ),
    "document_read": ("📖 Прочитать", "Прочитай этот файл и кратко перескажи."),
    "document_report": ("📄 Сделать отчёт", "Сделай краткий отчёт по этому файлу."),
    "document_send": (
        "📤 Отправить обратно",
        "Обработай этот файл и отправь результат обратно.",
    ),
}

_ATTACHMENT_ROWS: dict[str, list[list[str]]] = {
    "photo": [["photo_describe", "photo_ocr"], ["photo_what"]],
    "video": [["video_note", "video_audio"], ["video_trim"]],
    "audio": [["audio_transcribe", "audio_what"]],
    "document": [["document_read", "document_report"], ["document_send"]],
}


def attachment_action_rows(kind: str) -> list[list[tuple[str, str]]]:
    """Кнопки быстрых действий для одного вложения."""
    rows: list[list[tuple[str, str]]] = []
    for row in _ATTACHMENT_ROWS.get((kind or "").lower(), []):
        rows.append(
            [
                (_ATTACHMENT_ACTIONS[key][0], f"ux:attach:{key}")
                for key in row
            ]
        )
    return rows


def attachment_prompt(action: str) -> str | None:
    """Промпт для действия или None, если действие неизвестно."""
    item = _ATTACHMENT_ACTIONS.get(action)
    return item[1] if item else None
