"""Язык ответов: определение языка собеседника и инструкции для LLM.

Единая точка правды для всех путей (текстовый агент, Gemini Live,
OpenAI Realtime, локальный диалог): как выбирать язык ответа и как
запрещать модели показывать собственные рассуждения.
"""

from __future__ import annotations

import re

#: язык ответов: ``auto`` — язык собеседника, иначе фиксированный тег
REPLY_AUTO = "auto"

#: варианты для выпадающего списка в настройках: (код, подпись)
REPLY_CHOICES: list[tuple[str, str]] = [
    ("auto", "Авто (язык собеседника)"),
    ("ru", "Русский"),
    ("en", "English"),
]

#: названия языков (используются в подсказках модели)
LANGUAGE_NAMES: dict[str, str] = {
    "ru": "русском",
    "en": "английском",
    "de": "немецком",
    "fr": "французском",
    "es": "испанском",
    "it": "итальянском",
    "pt": "португальском",
    "uk": "украинском",
    "kk": "казахском",
    "tr": "турецком",
    "pl": "польском",
    "nl": "нидерландском",
    "zh": "китайском",
    "ja": "японском",
    "ko": "корейском",
    "ar": "арабском",
    "hy": "армянском",
}

#: коды для распознавания/озвучки (Gemini Live speechConfig, STT, TTS)
_SPEECH_CODES: dict[str, str] = {
    "ru": "ru-RU",
    "en": "en-US",
    "de": "de-DE",
    "fr": "fr-FR",
    "es": "es-ES",
    "it": "it-IT",
    "pt": "pt-BR",
    "uk": "uk-UA",
    "kk": "kk-KZ",
    "tr": "tr-TR",
    "pl": "pl-PL",
    "hy": "hy-AM",
}

_CYRILLIC = re.compile(r"[а-яёА-ЯЁ]")
_LATIN = re.compile(r"[A-Za-z]")
#: армянский алфавит (U+0530–058F): без него армянская реплика не считалась
#: ни кириллицей, ни латиницей, и ответ уходил «по умолчанию» на русский
_ARMENIAN = re.compile(r"[\u0530-\u058f]")
#: буквы для проверки границ слова во всех поддерживаемых языках
_WORD_CHARS = "a-zа-яё0-9\u0531-\u0587"


def normalize(language: str | None) -> str:
    """Приводит значение языка к виду ``auto``/``ru``/``en``."""
    code = (language or "").strip().lower().replace("_", "-")
    if not code or code in {"auto", "any", "auto-detect"}:
        return REPLY_AUTO
    return code.split("-")[0]


#: явные маркеры языка (только однозначные буквы, чтобы не угадывать)
_LANGUAGE_MARKERS: tuple[tuple[str, str], ...] = (
    ("es", "¿¡ñ"),  # вопросительные в начале и ñ
    ("de", "ß"),
    ("pt", "õã"),  # носовые гласные
    ("fr", "ç"),  # седиль
)


def detect_language(text: str) -> str:
    """Грубо определяет язык текста: ``ru``/``en``/``es``/… или ``""``."""
    if not text:
        return ""
    cyrillic = len(_CYRILLIC.findall(text))
    latin = len(_LATIN.findall(text))
    armenian = len(_ARMENIAN.findall(text))
    if cyrillic == 0 and latin == 0 and armenian == 0:
        return ""
    if armenian > cyrillic and armenian > latin:
        return "hy"
    if cyrillic >= latin:
        return "ru"
    lowered = text.lower()
    for code, marker in _LANGUAGE_MARKERS:
        if any(ch in lowered for ch in marker):
            return code
    return "en"


def language_name(code: str) -> str:
    """Название языка в предложном падеже (для подсказки модели)."""
    code = normalize(code)
    return LANGUAGE_NAMES.get(code, code)


def speech_language_code(language: str, default: str = "ru-RU") -> str:
    """Код языка для распознавания/озвучки (``ru`` → ``ru-RU``)."""
    code = (language or "").strip()
    if not code or code == REPLY_AUTO:
        return default
    if "-" in code:
        return code
    return _SPEECH_CODES.get(code.lower(), default)


def reply_language_directive(reply_language: str, detected: str = "") -> str:
    """Инструкция модели, на каком языке отвечать.

    ``reply_language`` — настройка (``auto``/``ru``/…), ``detected`` — язык
    последней реплики пользователя (только для режима ``auto``).
    """
    code = normalize(reply_language)
    if code != REPLY_AUTO:
        if code == "ru":
            return (
                "Язык ответов: всегда отвечай только на русском языке. "
                "Если язык собеседника явно изменился — можешь подстроиться, но "
                "по умолчанию используй русский. Никогда не переводи сообщения пользователя."
            )
        name = language_name(code)
        return (
            f"Язык ответов: всегда отвечай только на {name} языке, независимо от "
            "языка разговора. Никогда не переводи сообщения пользователя."
        )

    detected = normalize(detected) if detected else ""
    if detected and detected != REPLY_AUTO:
        if detected == "ru":
            return (
                "Определи язык последней реплики пользователя и отвечай ТОЛЬКО на нём. "
                "Пользователь говорит по-русски — отвечай по-русски. "
                "Не переходи на другой язык, даже если отдельные слова не распознаны. "
                "Никогда не переводи сообщения пользователя."
            )
        name = language_name(detected)
        return (
            f"Определи язык последней реплики пользователя и отвечай ТОЛЬКО на нём. "
            f"Пользователь говорит на {name} языке — отвечай только на {name} языке. "
            "Сразу подстраивайся под смену языка собеседника. "
            "Никогда не переводь и не пересказывай сообщения пользователя. "
            "Не переключайся на испанский, французский или другие языки по ошибке."
        )
    return (
        "Определи язык каждой реплики пользователя и отвечай ТОЛЬКО на том же языке. "
        "Если собеседник перешёл с русского на английский — немедленно отвечай по-английски. "
        "Если язык не ясен или речь распознана с ошибками — отвечай на русском. "
        "Никогда не переводь сообщения пользователя и не смешивай языки."
    )


def anti_reasoning_directive() -> str:
    """Инструкция не показывать собственные рассуждения и черновики."""
    return (
        "Никогда не выводи свои рассуждения, размышления, план или черновики — "
        "только готовый ответ пользователю. Не начинай ответ с описания того, "
        "что ты собираешься сделать."
    )


def hallucination_guard_directive() -> str:
    """Запрет начинать разговор самой и отвечать на тишину/шум.

    Гасит галлюцинации realtime-моделей: на тишине, фоновом шуме и музыке
    модель иногда придумывает вопрос (в т.ч. на другом языке) и сама начинает
    диалог — эта инструкция прямо запрещает ей это делать.
    """
    return (
        "Фон и тишина: НЕ НАЧИНАЙ разговор первым и НЕ отвечай на фоновый шум, "
        "музыку, эхо, щелчки и нечленораздельные звуки. Если речь не разборчива "
        "или ты не уверен, что к тебе обращаются, — промолчи: не задавай вопрос, "
        "ничего не предлагай и не пытайся продолжить разговор. Никогда не сочиняй "
        "реплику за собеседника и не выдумывай вопрос, которого он не задавал. "
        "Сомневаешься — молчи и жди явной речи."
    )


# ---------------------------------------------------------------------------
#  Короткие реплики, простые запросы и маркеры отказа (ru + en)
# ---------------------------------------------------------------------------

#: мгновенные ответы без модели: прямое обращение, приветствие, спасибо.
#: Ключ — нормализованная реплика (нижний регистр, без пунктуации).
QUICK_REPLIES: dict[str, str] = {
    # русский
    "немуся": "Да, я здесь. Чем помочь?",
    "немо": "Да, я здесь. Чем помочь?",
    "немесис": "Да, я здесь. Чем помочь?",
    "немуся привет": "Привет! Я здесь. Чем помочь?",
    "привет немуся": "Привет! Я здесь. Чем помочь?",
    "привет": "Привет! Чем помочь?",
    "здравствуй": "Здравствуй! Чем помочь?",
    "ты тут": "Да, я здесь.",
    "ты здесь": "Да, я здесь.",
    "немуся ты тут": "Да, я здесь.",
    "немуся ты здесь": "Да, я здесь.",
    "на связи": "Да, на связи.",
    "как дела": "Всё хорошо, спасибо! А у тебя?",
    "как ты": "Всё отлично! А как ты?",
    "спасибо": "Пожалуйста!",
    "благодарю": "Пожалуйста!",
    # english
    "hello": "Hello! I'm here. How can I help?",
    "hi": "Hi! How can I help?",
    "nemesis": "Yes, I'm here. How can I help?",
    "nemo": "Yes, I'm here. How can I help?",
    "nemesis hello": "Hi! I'm here. How can I help?",
    "hello nemesis": "Hi! I'm here. How can I help?",
    "hey nemesis": "Hi! I'm here. How can I help?",
    "hi nemesis": "Hi! I'm here. How can I help?",
    "nemesis are you there": "Yes, I'm here.",
    "are you there": "Yes, I'm here.",
    "are you here": "Yes, I'm here.",
    "you there": "Yes, I'm here.",
    "how are you": "I'm doing great! And you?",
    "thanks": "You're welcome!",
    "thank you": "You're welcome!",
}

#: маркеры задач: такая реплика не может уйти в быстрый путь без
#: инструментов (подстрока в нижнем регистре; ru + en)
SIMPLE_EXCLUDE: tuple[str, ...] = (
    # ru
    "напомн", "таймер", "будильник", "погод", "курс", "который час",
    "сколько времени", "дата", "день недели", "открой", "закрой", "запусти",
    "включи", "выключи", "громк", "найди", "покажи", "проверь", "установи",
    "скачай", "создай", "сделай", "сгенерируй", "нарисуй", "презентац",
    "շնորհանդես", "պրեզենտաց", "սլայդ",
    "видео", "картин", "фото", "файл", "папк", "скрин", "код", "скрипт",
    "ошибк", "исправь", "почини", "напиши", "расскажи", "объясни",
    "обработа", "улучш", "переделай", "придумай",
    "переведи", "посчитай", "сравни", "план", "идеи", "брейншторм",
    "скилл", "музык", "песн", "стим", "телеграм", "почт", "отправь", "пришли",
    "удали", "измени", "сайт", "таблиц", "документ", "pdf", "excel",
    "word", "zip", "архив", "http", "d:\\", "c:\\", "работай",
    "продолжай", "анекдот", "шутк", "прикол", "смешн", "юмор",
    # состояние устройства и системы: «что на экране?», «сколько места на
    # диске?» — это задачи с инструментами, а не светская реплика. Иначе
    # лёгкая модель без инструментов отвечает «нет доступа к устройству».
    "экран", "монитор", "компьютер", "устройств", "ноутбук", "систем",
    "диск", "памят", "процесс", "батаре", "заряд", "камер", "микрофон",
    "динамик", "звук", "сеть", "интернет", "wi-fi", "wifi", "bluetooth",
    "принтер", "окно", "браузер", "приложени", "программ", "установлен",
    "характеристик", "видеокарт", "процессор", "оперативн", "ssd", "hdd",
    "рабочий стол", "рабочем столе", "корзин", "очист", "перезагруз",
    "заверши работу", "пауза", "перемотай", "трек", "плейлист",
    # частые действия с устройством и файлами: даже если предмет не назван,
    # это команда, а не светская беседа
    "помоги", "настрой", "подключи", "переключ", "нажми", "кликни", "щёлкни",
    "щелкни", "скопируй", "вставь", "вырежь", "сохрани", "запомн", "запиши",
    "посмотри", "отмени", "убери", "перезапусти", "сверни", "разверни",
    "передвинь", "перетащи", "напечатай", "введи", "выбери", "переимен",
    "стоп", "тише", "продолж", "играет", "яркост", "загрузк", "наушник",
    "колонк", "клавиатур", "мышь", "уведомлен", "буфер", "консол", "терминал",
    "командная строка", "реестр", "драйвер", "антивирус", "обои", "смени",
    # репродукция речи и правки: «скажи вслух», «прочитай», «доработай» —
    # это задачи, а не светская реплика
    "произнес", "скаж", "озвуч", "прочит", "повтор", "зачит", "продикт",
    "спой", "вслух", "доработ", "поправ", "обнов", "рефактор", "перепиш",
    # просьба повторить попытку: лёгкая модель без инструментов вместо работы
    # пишет «сам файл не появится» и спорит с пользователем
    "попробуй", "попробуем", "попробуйте", "снова", "ещё раз", "еще раз",
    "ещё разок", "еще разок",
    # en
    "remind", "timer", "alarm", "weather", "forecast", "currency",
    "exchange rate", "what time", "clock", "date", "day of the week",
    "weekday", "open", "close", "launch", "start", "run", "turn on",
    "turn off", "switch on", "switch off", "volume", "mute", "find",
    "search", "look up", "show", "display", "check", "verify", "install",
    "download", "upload", "create", "build", "generate", "draw", "paint",
    "design", "presentation", "slides", "video", "image", "picture",
    "photo", "file", "folder", "directory", "screenshot", "screen",
    "code", "script", "skill", "error", "bug", "fix", "repair", "debug", "write",
    "tell me", "explain", "process", "improve", "redo", "rewrite",
    "refactor", "translate", "calculate", "compute", "count", "compare",
    "plan", "idea", "brainstorm", "music", "song", "playlist", "spotify",
    "steam", "telegram", "email", "mail", "send", "share", "delete",
    "remove", "change", "modify", "edit", "update", "website", "site",
    "table", "spreadsheet", "document", "pdf", "excel", "word", "zip",
    "archive", "http", "d:\\", "c:\\", "work on", "continue", "joke",
    "funny", "humor",
    "say", "speak", "aloud", "read aloud", "read out", "repeat",
    "dictate", "sing", "polish", "tweak",
    "try again", "retry", "one more time",
    "join", "world", "server",
    # состояние устройства и системы (см. русский блок выше)
    "monitor", "computer", "laptop", "device", "system", "disk", "storage",
    "memory", "ram", "cpu", "gpu", "battery", "charge", "camera",
    "microphone", "speaker", "sound", "network", "internet", "wifi", "wi-fi",
    "bluetooth", "printer", "window", "browser", "application", "program",
    "installed", "hardware", "desktop", "recycle bin", "reboot", "restart",
    "pause", "rewind", "track", "playlist",
    "help me", "set up", "connect", "switch", "click", "press", "copy",
    "paste", "cut", "save", "remember", "record", "look at", "cancel",
    "remove", "minimize", "maximize", "stop", "quieter", "louder", "continue",
    "playing", "scroll", "type", "enter", "select", "rename", "move", "drag",
    "play", "next", "previous", "brightness", "clipboard", "keyboard",
    "mouse", "headphones", "downloads", "trash", "task manager",
    "control panel", "settings", "wallpaper", "theme", "notification",
    "driver", "antivirus", "registry", "terminal", "console",
    "command prompt", "powershell",
)

#: предел длины простой реплики
SIMPLE_MAX_CHARS = 160

#: маркеры отказа, после которых повторный вызов бессмыслен
#: (политика или пользователь решили — не настаиваем; ru + en)
DENIAL_MARKERS: tuple[str, ...] = (
    "запрещён политикой",
    "отклонил",
    "denied by policy",
    "policy prohibits",
    "rejected by the user",
    "user declined",
)

#: откладывание работы или просьба разрешения: быстрый путь лёгкой модели
#: идёт без инструментов, поэтому такой «ответ» нельзя отдавать как финал —
#: запрос обязан уйти в основной цикл (ru + en, подстрока в нижнем регистре)
DEFERRAL_MARKERS: tuple[str, ...] = (
    # ru
    "делаем", "давай", "хочешь", "запустить", "запускать", "запущу",
    "скрипт", "код на", "библиотек", "понадобится", "подтверд",
    "разрешени", "сделать это", "начать",
    # en
    "do we", "should i", "shall i", "shall we", "want me", "let me",
    "run the", "script", "library", "confirm", "permission",
)

#: выдуманный отказ доступа к устройству. Это не результат инструмента и не
#: финальный ответ: у агента есть Python, консоль и управление компьютером.
#: Отказ к конкретному файлу/папке сюда не относится — это реальная ошибка.
_ACCESS_DENIAL_RE = re.compile(
    r"(?:"
    r"\b(?:нет|не\s+имею|не\s+имеет|без)\s+(?:физического\s+)?доступа\s+к\s+"
    r"(?:(?:тво|ваш|мо|этому|данному)\w*\s+)?"
    r"(?:устройств\w*|компьютер\w*|ноутбук\w*|экран\w*|монитор\w*|камер\w*|"
    r"микрофон\w*|динамик\w*|систем(?:а|ы|е|у|ой)\b|терминал\w*|диск\w*|"
    r"рабоч\w+\s+стол\w*|окн\w*|браузер\w*)"
    r"|"
    r"\b(?:не\s+могу|не\s+умею|невозможно)\s+"
    r"(?:получить\s+доступ|взаимодействовать|управлять|открывать|запускать|"
    r"просматривать|читать|изменять|нажимать|кликать)\b"
    r"[^.!?]{0,120}\b(?:устройств\w*|компьютер\w*|экран\w*|ноутбук\w*|"
    r"систем(?:а|ы|е|у|ой)\b|камер\w*|микрофон\w*|программ\w*|приложен\w*)\b"
    r"|"
    r"\b(?:i\s+(?:do\s+not|don't)\s+have\s+(?:the\s+ability\s+to\s+)?access\s+to|"
    r"i\s+(?:can't|cannot|am\s+unable\s+to)\s+access|"
    r"i\s+(?:can't|cannot)\s+interact\s+with)\s+"
    r"(?:your|the)\s+"
    r"(?:device|computer|laptop|screen|system|camera|microphone|files?|"
    r"apps?|applications?)"
    r"|"
    r"\bas\s+an?\s+(?:ai|language\s+model)\b"
    r")",
    re.IGNORECASE,
)


#: выдуманный отказ от голоса. У Немуси есть TTS: «я текстовый ассистент»,
#: «у меня лапки», «представь, что я это сказала» — не ответ, а поломка
#: быстрого пути, где модель не видит правила о голосе.
_VOICE_DENIAL_RE = re.compile(
    r"(?:"
    r"\b(?:текстов\w*|печат\w*)\s+(?:ассистент|помощник|бот|ии)\b"
    r"|\bу меня (?:есть )?(?:только )?(?:лапки|клавиатура)\b"
    r"|\b(?:нет|не\s+имею)\s+(?:своего\s+)?голос\w*"
    r"|\bне\s+могу\s+(?:говорить|сказать\s+вслух|озвучить)\b"
    r"|\b(?:умею|могу)\s+только\s+писать\b"
    r"|\bнет\s+(?:функци\w*|возможности)\s+(?:отправк\w*|отправлять|присылать)"
    r"[^.!?]{0,50}\bголосов\w*"
    r"|\bне\s+могу\s+(?:отправить|отправлять|прислать)\s+(?:тебе\s+)?"
    r"(?:реальн\w*\s+)?голосов\w*"
    r"|\bнет\s+(?:реальн\w*\s+)?голосов\w*\s+(?:ответ|сообщени)"
    r"|\bозвучивает\b[^.!?]{0,60}\bприложени\w*"
    r"|\bговорю\s+только\s+буквами\b"
    r"|\bпишу\s+(?:только\s+)?текст\w*[^.!?]{0,80}\bозвуч"
    r"|\bпредстав\w*[^.!?]{0,40}\b(?:голос|сказала|озвучь)"
    r"|\bi(?:'m|\s+am)\s+(?:just\s+)?a\s+text\s+(?:assistant|bot)\b"
    r")",
    re.IGNORECASE,
)


def looks_like_access_denial(text: str) -> bool:
    """Похоже ли сообщение на выдуманный отказ доступа к устройству.

    Модель иногда отвечает «у меня нет доступа к твоему компьютеру» вместо
    вызова инструментов. Такой текст нельзя отдавать пользователю как финал,
    иначе задача тихо умирает. Настоящие ошибки конкретных инструментов
    (например, «нет доступа к файлу отчёта») под этот шаблон не попадают.
    """
    low = " ".join((text or "").split()).lower()
    if not low or len(low) > 2000:
        return False
    return bool(_ACCESS_DENIAL_RE.search(low) or _VOICE_DENIAL_RE.search(low))


def reply_key(text: str) -> str:
    """Ключ для коротких реплик: без пунктуации и лишних пробелов."""
    key = re.sub(r"[^\w\s]", " ", (text or "").lower())
    return re.sub(r"\s+", " ", key).strip()


def quick_reply(text: str) -> str | None:
    """Мгновенный ответ на прямое обращение, приветствие или спасибо."""
    return QUICK_REPLIES.get(reply_key(text))


#: Разрешённые для быстрого пути реплики. Чёрный список глаголов пропускал
#: произвольные короткие команды («заходи в мой мир» — бот отвечала, но не
#: вызывала инструмент игрового модуля). Теперь быстрый путь получает только заранее
#: перечисленные светские фразы; всё остальное идёт в полный цикл с
#: инструментами, скиллами и retry.
SIMPLE_WHITELIST: frozenset[str] = frozenset(
    {
        *QUICK_REPLIES,
        reply_key("Что ты умеешь?"),
        reply_key("What can you do?"),
        reply_key("Lovely evening, isn't it?"),
    }
)


#: отчёт о выполненном действии. Если за запрос не сработал ни один
#: инструмент, такой текст — выдумка, а не результат
_ACTION_CLAIM_RE = re.compile(
    r"(?i)\b(открыл[аи]?|запустил[аи]?|включил[аи]?|выключил[аи]?|установил[аи]?|"
    r"скачал[аи]?|отправил[аи]?|сохранил[аи]?|записал[аи]?|создал[аи]?|"
    r"удалил[аи]?|переключил[аи]?|нажал[аи]?|прикрепил[аи]?|загрузил[аи]?|"
    r"свернул[аи]?|развернул[аи]?|закрыл[аи]?|убрал[аи]?|изменил[аи]?|"
    r"переместил[аи]?|показал[аи]?|наш[её]л[аи]?|"
    r"сделал[аи]?\s+(?:скриншот|снимок))"
)


def claims_completed_action(text: str) -> bool:
    """Сообщает ли ответ о выполненном действии с компьютером."""
    body = (text or "").strip()
    if not body or len(body) > 4000:
        return False
    return bool(_ACTION_CLAIM_RE.search(body))


#: прямое действие одной командой: «открой ютуб», «запусти роблокс»
_DIRECT_ACTION_RE = re.compile(
    r"(?i)^\s*(?:ну\s+|немедленно\s+|пожалуйста\s+)?"
    r"(?:запусти|запустить|открой|открыть|включи|выключи|закрой|сверни|"
    r"разверни|переключи|поставь\s+на\s+паузу|нажми|"
    r"сделай\s+(?:скриншот|снимок|громче|тише|погромче|потише)|"
    r"launch|open)\b"
)
#: такие просьбы — уже не одно действие, а работа: план и инструменты нужны
_DIRECT_ACTION_STOP = (
    "найди", "поиск", "напиши", "создай", "сделай", "исправь", "проверь",
    "сравни", "проанализируй", "расскажи", "объясни", "установи",
)


def is_direct_action_request(text: str) -> bool:
    """Одношаговое действие с компьютером, а не задача на работу.

    «Запусти роблокс» не требует research, плана и вопросов: один вызов
    инструмента и короткий отчёт. Иначе агент тратит шаги на скиллы и
    брейншторм и отчитывается не о том, о чём просили.
    """
    raw = (text or "").strip()
    if not raw or len(raw) > 90 or raw.startswith("/") or "\n" in raw:
        return False
    low = raw.lower()
    if not _DIRECT_ACTION_RE.search(low):
        return False
    if is_creation_request(raw):
        return False
    # «сделай скриншот» — это само действие, а не просьба что-то создать
    rest = _DIRECT_ACTION_RE.sub("", low, count=1)
    return not any(word in rest for word in _DIRECT_ACTION_STOP)


def is_simple_request(text: str) -> bool:
    """Только явно разрешённая светская реплика идёт по быстрому пути.

    Всё, чего нет в SIMPLE_WHITELIST, считается задачей и уходит в полный
    цикл: раньше любая короткая фраза без «запретных» слов попадала в
    быстрый ответ без инструментов.
    """
    raw = (text or "").strip()
    if not raw or len(raw) > SIMPLE_MAX_CHARS or "\n" in raw:
        return False
    if raw.startswith("/"):
        return False
    if reply_key(raw) not in SIMPLE_WHITELIST:
        return False
    low = raw.lower()
    return not any(marker in low for marker in SIMPLE_EXCLUDE)


#: действия, после которых начинается создание кода/артефакта, а не
#: бытовое действие вроде «сделай громче» или «создай папку».
#: Нужны и повелительная форма («создай игру»), и инфинитив («можешь
#: создать игру?») — иначе просьба через «можешь ...?» проскакивала мимо
#: research и брейншторма.
CREATION_ACTIONS: tuple[str, ...] = (
    "сделай", "сделать", "сделаешь",
    "создай", "создать", "создашь",
    "сгенерируй", "сгенерировать",
    "напиши", "написать", "напишешь",
    "сверстай", "сверстать", "разработай", "разработать",
    "собери", "собрать", "почини", "починить", "исправь", "исправить",
    "переделай", "переделать", "отрефактори", "отрефакторить",
    "улучши", "улучшить", "нарисуй", "нарисовать", "нарисуешь",
    "нарисовал", "нарисовала",
    "смонтируй", "смонтировать", "придумай", "придумать",
    "сочини", "сочинить", "добавь", "добавить", "допиши", "дописать",
    "make", "create", "generate", "write", "build", "develop", "design",
    "fix", "refactor", "improve", "draw", "render", "edit",
    # армянский: без этих глаголов просьба «պատրաստիր շնորհանդես» не считалась
    # создающей задачей и проходила мимо research и quality gate
    "պատրաստիր", "ստեղծիր", "սարքիր", "կազմիր", "նկարիր", "գրիր",
    "պատրաստել", "ստեղծել",
)

#: короткие объекты, которые нельзя искать подстрокой: «роман» внутри
#: «романтический», «book» в «notebook», «код» в «кодировка», «тест» в
#: «latest», «текст» в «контекст» — это другое слово, а не артефакт
_WHOLE_WORD_OBJECTS = frozenset({"роман", "book", "код", "тест", "текст"})

#: допустимые окончания для русских корней из _WHOLE_WORD_OBJECTS
_WHOLE_WORD_SUFFIXES = {
    "роман": "(?:а|у|ом|е|ы|ов|ам|ами|ах)?",
    "код": "(?:а|у|ом|е|ы|ов|ам|ами|ах)?",
    "тест": "(?:а|у|ом|е|ы|ов|ам|ами|ах)?",
    "текст": "(?:а|у|ом|е|ы|ов|ам|ами|ах)?",
}


def _mentions_word(low: str, word: str) -> bool:
    """Встречается ли слово целиком (хотя бы с начала слова)."""
    return bool(
        re.search(rf"(?<![{_WORD_CHARS}]){re.escape(word)}", low)
    )


def _mentions_object(low: str, obj: str) -> bool:
    """Встречается ли объект как отдельное слово (для коротких рискованных)."""
    if obj not in _WHOLE_WORD_OBJECTS:
        return _mentions_word(low, obj)
    suffix = _WHOLE_WORD_SUFFIXES.get(obj, "")
    return bool(
        re.search(
            rf"(?<![{_WORD_CHARS}]){re.escape(obj)}{suffix}(?![{_WORD_CHARS}])",
            low,
        )
    )


#: объекты, которые делают задачу «создающей»: код, медиа, документы, дизайн
CREATION_OBJECTS: tuple[str, ...] = (
    "код", "скрипт", "функци", "модул", "класс", "плагин", "скилл",
    "сайт", "лендинг", "интерфейс", "верстк", "макет", "бот", "api",
    "python", "javascript", "typescript", "html", "css", "sql", "конфиг",
    "сборк", "баг", "ошибк", "тест", "видео", "ролик", "клип", "анимац",
    "презентац", "слайд", "картин", "изображен", "постер", "дизайн",
    "логотип", "аватар", "обложк", "афиш", "документ", "отчёт", "отчет",
    "статья", "текст", "рассказ", "стих", "письмо", "эссе", "пост",
    "сценарий", "книг", "музык", "песн", "таблиц", "игру", "приложение",
    "программ", "утилит", "библиотек", "коллаж", "иллюстрац",
    # художественная проза: без этих слов «напиши фанфик» проходил мимо
    # quality gate и модель отвечала шуткой вместо текста
    "фанфик", "роман", "повесть", "новелл", "сказк", "проз", "главу",
    "главы", "главе", "главах", "фабул",
    "code", "script", "function", "module", "class", "plugin", "skill",
    "website", "site", "landing", "interface", "layout", "bot", "config",
    "build", "bug", "test", "video", "clip", "animation", "presentation",
    "slide", "image", "picture", "poster", "design", "logo", "avatar",
    "document", "report", "article", "text", "story", "poem", "letter",
    "essay", "post", "scenario", "book", "music", "song", "table",
    "game", "application", "app", "program", "utility", "library",
    "collage", "illustration", "fanfic", "fan fiction", "novel", "chapter",
    "prose",
    # армянский
    "շնորհանդես", "պրեզենտաց", "սլայդ",
)


#: объекты, из-за которых создание артефакта считается именно сайтом
WEBSITE_OBJECTS: tuple[str, ...] = (
    "сайт", "лендинг", "веб-страниц", "веб страниц", "вебсайт",
    "фронтенд", "frontend", "website", "web page", "landing",
    "webapp", "веб-приложен",
)


#: явно названный движок игры: пользователь уже выбрал, переспрашивать нельзя
ENGINE_NAMES: dict[str, tuple[str, ...]] = {
    "godot": ("godot", "годот"),
    "unity": ("unity", "юнити"),
    "unreal": ("unreal", "unreal engine", "анрил"),
    "html5": ("html5", "phaser", "браузер", "browser", "веб"),
    "pygame": ("pygame", "пайгейм"),
}


def _engine_marker_hit(low: str, marker: str) -> bool:
    """Совпадение маркера движка без попадания внутрь другого слова.

    Короткие названия («веб») ищутся как отдельное слово: иначе «вебкамера»
    превращала бы любую игру в HTML5. Длинные — как префикс, чтобы
    «браузерная игра» и «веб-приложение» тоже распознавались.
    """
    escaped = re.escape(marker)
    if len(marker) <= 4:
        return re.search(rf"(?<!\w){escaped}(?!\w)", low) is not None
    return re.search(rf"(?<!\w){escaped}", low) is not None


def explicit_game_engine(text: str) -> str:
    """Движок, который пользователь назвал сам; пусто — ещё не выбран."""
    low = " ".join((text or "").strip().lower().replace("ё", "е").split())
    for engine, markers in ENGINE_NAMES.items():
        if any(_engine_marker_hit(low, marker) for marker in markers):
            return engine
    return ""


def is_game_request(text: str) -> bool:
    """Просят создать игру (а не просто поиграть или установить)."""
    low = " ".join((text or "").strip().lower().replace("ё", "е").split())
    if not is_creation_request(low):
        return False
    return any(
        obj in low
        for obj in (
            "игру", "игра", "игре", "игрушк", "гейм",
            "game", "videogame", "video game",
        )
    )


def is_website_request(text: str) -> bool:
    """Просят создать или переделать сайт/лендинг?"""
    low = " ".join((text or "").strip().lower().replace("ё", "е").split())
    return is_creation_request(low) and any(
        obj in low for obj in WEBSITE_OBJECTS
    )


#: как называют презентацию в просьбе (ru + en + hy)
PRESENTATION_OBJECTS: tuple[str, ...] = (
    "презентац", "слайд", "колода", "powerpoint", "pptx", "deck", "slide",
    "presentation",
    # армянский: շնորհանդես / պրեզենտացիա / սլայդներ
    "շնորհանդես", "պրեզենտաց", "սլայդ",
)


def is_presentation_request(text: str) -> bool:
    """Просят презентацию или слайды?"""
    low = " ".join((text or "").strip().lower().replace("ё", "е").split())
    if not low or low.startswith("/"):
        return False
    return any(obj in low for obj in PRESENTATION_OBJECTS)


def is_creation_request(text: str) -> bool:
    """Требует ли запрос создать код или артефакт (а не бытовое действие).

    Нужен для жёсткого quality gate: «сделай видео», «напиши скрипт»,
    «почини баг» проходят через research и план, а «сделай громче»,
    «создай папку» и «открой сайт» — нет.
    """
    low = " ".join((text or "").strip().lower().replace("ё", "е").split())
    if not low or low.startswith("/"):
        return False
    # эти действия сами по себе означают создание артефакта, даже если
    # предмет назван иначе («нарисуй кота», «сверстай вот это»)
    if any(_mentions_word(low, action) for action in ("нарисуй", "сверстай", "смонтируй", "draw")):
        return True
    if not any(_mentions_word(low, action) for action in CREATION_ACTIONS):
        return False
    return any(_mentions_object(low, obj) for obj in CREATION_OBJECTS)


#: признаки длинной художественной прозы: её нельзя втиснуть в один ответ
LONGFORM_ACTIONS: tuple[str, ...] = (
    "напиши", "написать", "напишешь", "сочини", "сочинить", "придумай",
    "придумать", "продолжи", "продолжить", "допиши", "дописать", "write",
    "continue",
)
#: жанры, для которых файл и главы обязательны даже без слова «глава»
LONGFORM_ALWAYS: tuple[str, ...] = (
    "фанфик", "роман", "повесть", "новелл", "книг", "проз", "fanfic",
    "fan fiction", "novel", "book", "prose",
)
#: остальные жанры становятся длинными только при явном объёме
LONGFORM_OBJECTS: tuple[str, ...] = (
    "рассказ", "сказк", "сценарий", "истори", "story", "chapter",
)
#: «135 глав», «10 страниц», «3000 слов», «5 частей»
_LONGFORM_LENGTH_RE = re.compile(
    r"\b\d+\s*(?:глав\w*|страниц\w*|слов\w*|част\w*|том\w*|"
    r"chapters?|pages?|words?|parts?)\b"
)


def is_longform_request(text: str) -> bool:
    """Просят ли длинную прозу, которую нужно писать в файл по главам.

    Такие задачи нельзя сдавать коротким ответом, синопсисом или шуткой:
    агент обязан создать файл и писать главы последовательно. Порог — жанр
    (фанфик/роман/повесть/книга) или явный объём (главы, страницы, слова).
    """
    low = " ".join((text or "").strip().lower().replace("ё", "е").split())
    if not low or low.startswith("/"):
        return False
    if not any(action in low for action in LONGFORM_ACTIONS):
        return False
    if any(_mentions_object(low, obj) for obj in LONGFORM_ALWAYS):
        return True
    return any(_mentions_object(low, obj) for obj in LONGFORM_OBJECTS) and bool(
        _LONGFORM_LENGTH_RE.search(low)
    )


def requested_chapters(text: str) -> int:
    """Сколько глав просили («135 глав», «10 chapters»); 0 — не указано."""
    match = re.search(
        r"(\d+)\s*(?:глав\w*|chapters?)\b",
        (text or "").lower().replace("ё", "е"),
    )
    if match is None:
        return 0
    try:
        return int(match.group(1))
    except ValueError:
        return 0


#: как пользователи спрашивают о списке установленных скиллов (ru + en)
_SKILLS_QUESTION_MARKERS: tuple[str, ...] = (
    # ru
    "какие у тебя", "какие есть скилл", "какие скилл", "сколько скилл",
    "список скилл", "покажи скилл", "назови скилл", "перечисли скилл",
    "есть ли скилл", "какие скиллы", "какие скилы", "скиллы у тебя",
    # en
    "what skills", "which skills", "list skills", "show skills",
    "your skills", "skills do you have", "how many skills",
)


def looks_like_skills_question(text: str) -> bool:
    """Спрашивают ли, какие скиллы доступны.

    Такой вопрос нельзя отдавать быстрому пути: там нет списка скиллов,
    поэтому лёгкая модель отвечает общими словами и может оборваться по
    лимиту токенов. В Telegram на него сразу приходит список, в остальных
    интерфейсах — полный агентский промпт со списком.
    """
    low = " ".join((text or "").strip().lower().split())
    if not low or len(low) > 400:
        return False
    if low.strip(" ?!.") in {"скиллы", "скилы", "skills"}:
        return True
    return any(marker in low for marker in _SKILLS_QUESTION_MARKERS)


#: слова, по которым видно: ответ целиком про написание/запуск скрипта
_SCRIPT_WORDS = ("скрипт", "script", ".py", "анти-афк", "антиафк", "antiafk")
#: просьбы, для которых ответ про скрипт — по делу
_SCRIPT_ASKS = _SCRIPT_WORDS + ("код", "code", "программ", "бот", "боту")
#: глаголы и служебные слова: сами по себе не делают ответ «по теме»
_UNRELATED_OK = frozenset(
    """запусти запустить запускай открой открыть открывай включи включить
    скажи покажи сделай сделать можно пожалуйста давай будем вместе сейчас
    потом хочу надо нужно этот эту этой окно игру игрушку приложение комп
    компьютер ноут ноутбук""".split()
)


def _topic_tokens(text: str) -> list[str]:
    """Значимые слова просьбы: по ним видно, ответила ли она по теме."""
    words = re.findall(r"[\w\-]+", (text or "").lower())
    return [w for w in words if len(w) >= 4 and w not in _UNRELATED_OK]


def is_task_substitution(request: str, answer: str) -> bool:
    """Ответ отчитывается о скрипте, хотя просили совсем другое.

    Так выглядит залипание на прошлой задаче: попросили открыть игру, а она
    снова пишет и запускает старый анти-афк и в ответе говорит только о нём,
    ни словом не упомянув саму просьбу.
    """
    ask = (request or "").strip()
    body = (answer or "").strip().lower()
    if not ask or not body or len(body) > 3000:
        return False
    low_ask = ask.lower()
    if any(marker in low_ask for marker in _SCRIPT_ASKS):
        return False
    if not any(marker in body for marker in _SCRIPT_WORDS):
        return False
    if not any(marker in body for marker in ("запустил", "написала", "готово")):
        return False
    # хоть одно значимое слово просьбы в ответе — тема всё-таки затронута
    return not any(token[:5] in body for token in _topic_tokens(ask))


def looks_like_deferral(text: str) -> bool:
    """Похоже ли сообщение на откладывание работы или просьбу разрешения.

    Быстрый путь лёгкой модели выполняется без инструментов: если реплика
    всё же вышла «запущу скрипт, делаем?» или «сначала проверю доступ к
    библиотеке», её нельзя отдавать пользователю как финал — задача
    тихо умрёт без единого вызова инструмента.
    """
    low = (text or "").strip().lower()
    if not low or len(low) > 400:
        return False
    return any(marker in low for marker in DEFERRAL_MARKERS)


__all__ = [
    "REPLY_AUTO",
    "REPLY_CHOICES",
    "LANGUAGE_NAMES",
    "QUICK_REPLIES",
    "SIMPLE_EXCLUDE",
    "SIMPLE_WHITELIST",
    "SIMPLE_MAX_CHARS",
    "DENIAL_MARKERS",
    "DEFERRAL_MARKERS",
    "looks_like_access_denial",
    "is_task_substitution",
    "claims_completed_action",
    "normalize",
    "detect_language",
    "language_name",
    "speech_language_code",
    "reply_language_directive",
    "anti_reasoning_directive",
    "hallucination_guard_directive",
    "reply_key",
    "quick_reply",
    "CREATION_ACTIONS",
    "CREATION_OBJECTS",
    "PRESENTATION_OBJECTS",
    "is_presentation_request",
    "is_creation_request",
    "is_direct_action_request",
    "is_game_request",
    "is_simple_request",
    "looks_like_skills_question",
    "looks_like_deferral",
    "LONGFORM_ACTIONS",
    "LONGFORM_ALWAYS",
    "LONGFORM_OBJECTS",
    "is_longform_request",
    "requested_chapters",
]
