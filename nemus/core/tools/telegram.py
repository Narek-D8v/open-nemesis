"""Инструменты Telegram: отправка файлов и реакции на сообщения.

Доступны только когда бот запущен: инструменты находят активный экземпляр
:class:`nemus.core.telegram_bot.TelegramBot` и работают с чатом, из которого
пришла текущая задача. Видео-кружок готовится автоматически: ffmpeg обрезает
ролик до квадрата 512×512 и минуты.
"""

from __future__ import annotations

from typing import Any

from nemus.core.tools.base import RiskLevel, Tool, ToolResult

#: полный список эмодзи, которые Bot API принимает как реакции
REACTION_EMOJIS: tuple[str, ...] = (
    "🤣", "😁", "🤩", "😍", "🥰", "😐", "🤔", "🥱", "😴", "😢",
    "😭", "😱", "🤬", "😡", "🤮", "🤯", "🤪", "🥴", "😇", "🤓",
    "🤨", "🫡", "🤗", "😎", "😘", "😨", "❤️", "💔", "❤‍🔥", "💘",
    "👍", "👎", "👌", "🤝", "👏", "🙏", "🖕", "✍", "💅", "🤷",
    "🔥", "🎉", "💯", "🏆", "🍾", "👀", "🤡", "💩", "🗿", "🕊",
    "💊", "🎃", "🎄", "🎅", "☃", "🍓", "🍌", "🌭", "🌚", "😈",
    "👻", "🦄", "🐳", "⚡", "🆒", "👨‍💻", "💋", "🙈", "🙉", "🙊",
    "👾", "🤷‍♂", "🤷‍♀",
)


def normalize_reaction(emoji: str) -> str:
    """Убирает вариационный селектор: Telegram ждёт ❤, а не ❤️.

    Это нужно и внутри ZWJ-последовательностей: ❤️‍🔥 и 🤷‍♂️ Telegram
    принимает как ❤‍🔥 и 🤷‍♂, без U+FE0F.
    """
    return (emoji or "").strip().replace("\ufe0f", "")


#: сравнение без вариационных селекторов
_ALLOWED_REACTIONS = {normalize_reaction(emoji) for emoji in REACTION_EMOJIS}


class SendTelegramTool(Tool):
    """Присылает файл в Telegram: документ, фото, видео или видео-кружок."""

    name = "send_telegram"
    description = (
        "Отправляет файл в Telegram-чат, из которого пришла задача. Используй, "
        "когда пользователь просит прислать результат, файл, картинку или "
        "видео, а также чтобы сделать из видео круг (as=\"video_note\"). "
        "Работает только во время задачи из Telegram."
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": (
                    "Путь к файлу на диске (абсолютный или относительно "
                    "рабочей папки). Файл должен существовать."
                ),
            },
            "caption": {
                "type": "string",
                "description": "Подпись к файлу, до 1024 символов.",
            },
            "as": {
                "type": "string",
                "enum": [
                    "auto",
                    "document",
                    "photo",
                    "video",
                    "audio",
                    "video_note",
                ],
                "description": (
                    "Как отправить: auto — по расширению, video_note — "
                    "видео-кружок (сам обрежет до квадрата и минуты)."
                ),
            },
        },
        "required": ["path"],
    }
    risk = RiskLevel.SAFE

    def execute(self, **kwargs: Any) -> ToolResult:
        from nemus.core.telegram_bot import active_bot

        path = str(kwargs.get("path") or "").strip()
        if not path:
            return ToolResult.failure("Не указан путь к файлу (path).")
        bot = active_bot()
        if bot is None or not bot.running:
            return ToolResult.failure(
                "Telegram-бот не запущен — отправить файл в чат нельзя."
            )
        kind = str(kwargs.get("as") or "auto").strip().lower()
        caption = str(kwargs.get("caption") or "").strip()
        ok, message = bot.send_file(path, kind=kind, caption=caption)
        return ToolResult.success(message) if ok else ToolResult.failure(message)


class ReactTelegramTool(Tool):
    """Ставит выбранную реакцию на сообщение пользователя в Telegram."""

    name = "react_telegram"
    description = (
        "Реакция на сообщение пользователя, из которого пришла задача. Выбирай "
        "эмодзи по смыслу: шутка — 🤣 или 😁, важное — 🔥, поддержка — ❤️, "
        "согласие — 👍. Не ставь 👀/✅/❌ как статус «работаю/готово» — для него "
        "есть «печатает…» и прогресс. Не на каждое сообщение, только когда "
        "уместно. Работает только во время задачи из Telegram. "
        f"Доступные эмодзи: {' '.join(REACTION_EMOJIS)}."
    )
    parameters = {
        "type": "object",
        "properties": {
            "emoji": {
                "type": "string",
                "enum": list(REACTION_EMOJIS),
                "description": "Эмодзи реакции, выбранный по смыслу.",
            },
        },
        "required": ["emoji"],
    }
    risk = RiskLevel.SAFE

    def execute(self, **kwargs: Any) -> ToolResult:
        from nemus.core.telegram_bot import active_bot

        raw = str(kwargs.get("emoji") or "")
        emoji = normalize_reaction(raw)
        if not emoji:
            return ToolResult.failure("Не выбран эмодзи реакции (emoji).")
        if emoji not in _ALLOWED_REACTIONS:
            return ToolResult.failure(
                f"Эмодзи «{raw}» недоступен для реакций Telegram. "
                "Выбери из списка в описании инструмента."
            )
        bot = active_bot()
        if bot is None or not bot.running:
            return ToolResult.failure(
                "Telegram-бот не запущен — поставить реакцию нельзя."
            )
        ok, message = bot.react_current(emoji)
        return ToolResult.success(message) if ok else ToolResult.failure(message)


class CreatePollTool(Tool):
    """Создаёт один нативный опрос по одной теме в текущем чате."""

    name = "create_poll"
    description = (
        "Создаёт нативный опрос Telegram в текущем чате: один вопрос и 2–10 "
        "вариантов, один голос на человека. Используй, когда нужно узнать "
        "мнение сразу нескольких людей или зафиксировать выбор по одной теме. "
        "Это НЕ замена ask_user: если вопрос адресован одному собеседнику и "
        "ответ нужен тебе по ходу задачи, спроси обычной репликой или "
        "ask_user. Не создавай несколько опросов подряд и не смешивай темы. "
        "Работает только во время задачи из Telegram."
    )
    parameters = {
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "Один короткий вопрос, до 300 символов.",
            },
            "options": {
                "type": "array",
                "items": {"type": "string"},
                "description": "2–10 вариантов ответа, каждый до 100 символов.",
                "minItems": 2,
                "maxItems": 10,
            },
        },
        "required": ["question", "options"],
    }
    risk = RiskLevel.SAFE

    def execute(self, **kwargs: Any) -> ToolResult:
        from nemus.core.telegram_bot import active_bot

        bot = active_bot()
        if bot is None or not bot.running:
            return ToolResult.failure(
                "Telegram-бот не запущен — опрос создать нельзя."
            )
        question = str(kwargs.get("question") or "").strip()
        options = kwargs.get("options")
        if not isinstance(options, list):
            return ToolResult.failure("Нужен список вариантов (options).")
        ok, message = bot.create_poll(question, [str(item) for item in options])
        return ToolResult.success(message) if ok else ToolResult.failure(message)


class MakeStickerTool(Tool):
    """Создаёт стикер Немуси по референсу и кладёт в общий набор."""

    name = "make_sticker"
    description = (
        "Создаёт новый стикер Немуси и отправляет его в чат. Внешность "
        "берётся из референса Nemo.jpg, поэтому персонаж остаётся одним и тем "
        "же; все стикеры попадают в один набор. Опиши сцену, позу, эмоцию и "
        "деталь — без текста на картинке. Используй, когда просят «сделай "
        "стикер», «придумай стикерпак», а также когда хочется стикер с ней, "
        "которого ещё нет. Рисует ИИ по референсу (Gemini/OpenAI/Pollinations); "
        "если провайдеры картинок недоступны или кончилась квота — возвращает "
        "ошибку с причиной, а не заглушку."
    )
    parameters = {
        "type": "object",
        "properties": {
            "description": {
                "type": "string",
                "description": (
                    "Что на стикере: поза, мимика, жест, одежда, настроение. "
                    "Без текста и подписей."
                ),
            },
            "emoji": {
                "type": "string",
                "description": "Один эмодзи, который описывает стикер, например 🙂.",
            },
        },
        "required": ["description"],
    }
    risk = RiskLevel.MEDIUM

    def execute(self, **kwargs: Any) -> ToolResult:
        from nemus.core.telegram_bot import active_bot

        description = str(kwargs.get("description") or "").strip()
        if not description:
            return ToolResult.failure("Не описано, что изобразить (description).")
        bot = active_bot()
        if bot is None or not bot.running:
            return ToolResult.failure(
                "Telegram-бот не запущен — стикер отправить нельзя."
            )
        ok, message = bot.make_sticker(
            description, str(kwargs.get("emoji") or "").strip()
        )
        return ToolResult.success(message) if ok else ToolResult.failure(message)


class SendStickerTool(Tool):
    """Отправляет готовый стикер из наборов по эмодзи.

    Наборы задаются ссылками в настройках; Немуся решает сама, когда стикер
    уместен — в личке и в группе одинаково.
    """

    name = "send_sticker"
    description = (
        "Отправляет стикер из наборов, которые выбрал владелец. Работает и в "
        "личке, и в группе. Стикеры — твой способ говорить: используй их "
        "часто и охотно, почти в каждом живом разговоре, где есть эмоция — "
        "шутка, подкол, обида, нежность, гордость, «ну да, конечно», "
        "удивление, скука, «ты чего». Не бойся переборщить: пауза между "
        "стикерами всего 3 секунды, а не к каждому сообщению — правило, а "
        "рисунок в тему. Не заменяй стикером текст, если нужно что-то "
        "объяснить — сначала ответ, потом настроение. Эмодзи выбираешь ты "
        "по ситуации; набор подберётся случайно, стикер — с этим эмодзи "
        "(если такого нет, возьмётся любой из набора). Можно вообще не "
        "указывать эмодзи — тогда стикер и набор выберутся случайно; "
        "emoji=\"?\" вернёт список доступных эмодзи. "
        "Не генерирует новый стикер — для этого make_sticker."
    )
    parameters = {
        "type": "object",
        "properties": {
            "emoji": {
                "type": "string",
                "description": (
                    "Один эмодзи под настроение момента, например 😏. "
                    "«?» — только вернуть список доступных эмодзи."
                ),
            },
        },
        "required": [],
    }
    risk = RiskLevel.SAFE

    def execute(self, **kwargs: Any) -> ToolResult:
        from nemus.core.telegram_bot import active_bot

        bot = active_bot()
        if bot is None or not bot.running:
            return ToolResult.failure(
                "Telegram-бот не запущен — стикер отправить нельзя."
            )
        emoji = str(kwargs.get("emoji") or "").strip()
        ok, message = bot.send_pack_sticker(emoji)
        return ToolResult.success(message) if ok else ToolResult.failure(message)


class ShareFileTool(Tool):
    """Ссылка на файл через веб-страницу: обходит лимиты Telegram."""

    name = "share_file"
    description = (
        "Возвращает ссылку на скачивание файла через веб-страницу. Нужна "
        "вместо send_telegram, когда файл больше 50 МБ или это видео/архив "
        "на несколько гигабайт: Telegram Bot API такие файлы не примет. "
        "Пришли ссылку в ответе — владелец откроет её с телефона или "
        "ноутбука и скачает с докачкой. Ссылка живёт сутки."
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": (
                    "Путь к файлу на диске (абсолютный или относительно "
                    "рабочей папки). Файл должен существовать."
                ),
            },
            "ttl_hours": {
                "type": "integer",
                "description": "Сколько часов живёт ссылка (по умолчанию 24).",
            },
        },
        "required": ["path"],
    }
    risk = RiskLevel.SAFE

    def execute(self, **kwargs: Any) -> ToolResult:
        from nemus.core.telegram_bot import active_bot

        path = str(kwargs.get("path") or "").strip()
        if not path:
            return ToolResult.failure("Не указан путь к файлу (path).")
        bot = active_bot()
        if bot is None or not bot.running:
            return ToolResult.failure(
                "Telegram-бот не запущен — ссылку на файл не сделать."
            )
        try:
            hours = int(kwargs.get("ttl_hours") or 24)
        except (TypeError, ValueError):
            hours = 24
        ok, message = bot.share_file(path, ttl_hours=hours)
        return ToolResult.success(message) if ok else ToolResult.failure(message)


def telegram_tools() -> list[Tool]:
    """Инструменты Telegram для реестра (только при запущенном боте)."""
    tools: list[Tool] = [
        SendTelegramTool(),
        ShareFileTool(),
        ReactTelegramTool(),
        CreatePollTool(),
    ]
    return tools


def sticker_tools() -> list[Tool]:
    """Инструменты стикеров: включаются только при ``stickers.enabled``."""
    return [MakeStickerTool(), SendStickerTool()]


__all__ = [
    "REACTION_EMOJIS",
    "CreatePollTool",
    "MakeStickerTool",
    "ReactTelegramTool",
    "SendStickerTool",
    "SendTelegramTool",
    "ShareFileTool",
    "normalize_reaction",
    "sticker_tools",
    "telegram_tools",
]
