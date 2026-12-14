"""Стикеры Немуси: один набор, одна внешность.

Внешность берётся из референса (по умолчанию ``Nemo.jpg``): генератор получает
картинку как image-to-image референс, поэтому стикеры не превращаются в разных
персонажей. Все они складываются в один Telegram-набор; имя набора обязано
заканчиваться на ``_by_<bot_username>`` — это требование Bot API.

Генерация изображений переиспользует ``generate_image``: бесплатный
Pollinations работает без ключей, но с референсом сохраняет сходство
приблизительно; Gemini/OpenAI/OpenRouter дают точное лицо при наличии кредитов.
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from io import BytesIO
from pathlib import Path
from typing import Any, Iterable

from nemus.config import PROJECT_ROOT, Config
from nemus.core.tools.images import GenerateImageTool
from nemus.utils.logger import logger

#: сторона стикера по требованиям Telegram
STICKER_SIZE = 512
#: Telegram принимает статический стикер до 512 КБ
STICKER_MAX_BYTES = 512 * 1024
#: сколько ждём генерацию картинки, сек
GENERATE_TIMEOUT = 300.0
#: сколько даём ИИ на стикер, прежде чем собрать его самим, сек
AI_LEASH = 90.0

#: стиль, который держит все стикеры похожими
PACK_STYLE = (
    "Одиночный стикер для Telegram: персонаж Немуся, та же внешность, что на "
    "референсе (лицо, волосы, цвет глаз, одежда и характерные детали). "
    "Крупный план по пояс, выразительная поза и мимика, чистый прозрачный "
    "фон, без рамки, без подписи и без текста. Мягкий чиби-стиль, аккуратные "
    "контуры, тёплые цвета, читаемо в маленьком размере."
)

_NAME_RE = re.compile(r"[^a-zA-Z0-9_]")
#: ссылка на набор: https://t.me/addstickers/Name или t.me/addstickers/Name
_PACK_REF = re.compile(r"(?:https?://)?(?:t|telegram)\.me/addstickers/([A-Za-z0-9_]+)", re.I)
#: служебные символы выбора эмодзи, которые Telegram добавляет к базовому
_EMOJI_VS = re.compile("[\ufe0e\ufe0f\u200d]")
#: допустимое имя набора в Bot API
_PACK_NAME_RE = re.compile(r"[A-Za-z0-9_]+")


def _api(bot: Any) -> Any:
    """Настоящий ``telegram.Bot`` за обёрткой :class:`TelegramBot`.

    У обёртки нет методов Bot API (``get_sticker_set`` и т.п.), они живут в
    ``bot._app.bot``. Раньше отсюда и бралась ошибка attribute error.
    """
    app = getattr(bot, "_app", None)
    api = getattr(app, "bot", None)
    return api if api is not None else bot


def normalize_emoji(emoji: str) -> str:
    """Эмодзи без вариационных селекторов — так их удобно сопоставлять."""
    return _EMOJI_VS.sub("", (emoji or "").strip())


def parse_pack_refs(raw: Iterable[str]) -> list[str]:
    """Ссылки/имена наборов → имена без повторов, в порядке ввода."""
    names: list[str] = []
    for item in raw or []:
        text = str(item or "").strip()
        if not text:
            continue
        match = _PACK_REF.search(text)
        name = match.group(1) if match else text.strip().lstrip("@")
        # Bot API разрешает в имени набора только латиницу, цифры и _
        if name and _PACK_NAME_RE.fullmatch(name) and name not in names:
            names.append(name)
    return names


def pack_name_for(base: str, bot_username: str) -> str:
    """Собирает допустимое имя набора, оканчивающееся на ``_by_<bot>``.

    Bot API разрешает только латиницу, цифры и подчёркивания, а имя должно
    заканчиваться на ``_by_<username>``. Длинный префикс обрезаем, чтобы
    уложиться в 64 символа.
    """
    user = _NAME_RE.sub("_", (bot_username or "bot").lstrip("@")).strip("_") or "bot"
    suffix = f"_by_{user}"
    clean = _NAME_RE.sub("_", (base or "nemus").strip().lower()).strip("_") or "nemus"
    room = max(1, 64 - len(suffix))
    return clean[:room] + suffix


def build_sticker_prompt(description: str) -> str:
    """Промпт стикера: описание сцены + общий стиль набора."""
    body = " ".join((description or "").split()).strip()
    return f"{body}. {PACK_STYLE}" if body else PACK_STYLE


def _png_bytes(image: Any) -> bytes:
    """PIL-картинка → PNG-байты (мост между локальной сборкой и нормализацией)."""
    out = BytesIO()
    image.save(out, "PNG", optimize=True)
    return out.getvalue()


def normalize_sticker(data: bytes) -> bytes:
    """Приводит картинку к PNG 512×512 с прозрачным фоном.

    Telegram требует ровно 512 px по одной стороне и меньше 512 КБ. Если
    картинка не влезла, уменьшаем качество/размер, а не отправляем как есть.
    """
    from PIL import Image

    with Image.open(BytesIO(data)) as source:
        image = source.convert("RGBA")
        side = max(image.size)
        canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        canvas.paste(image, ((side - image.width) // 2, (side - image.height) // 2))
        canvas = canvas.resize((STICKER_SIZE, STICKER_SIZE), Image.LANCZOS)
        out = BytesIO()
        canvas.save(out, "PNG", optimize=True)
        png = out.getvalue()
    if len(png) <= STICKER_MAX_BYTES:
        return png
    # слишком тяжёлый PNG: ужимаем через палитру с прозрачностью
    with Image.open(BytesIO(png)) as heavy:
        reduced = heavy.convert("RGBA").quantize(colors=128, method=Image.FASTOCTREE)
        out = BytesIO()
        reduced.save(out, "PNG", optimize=True)
        png = out.getvalue()
    if len(png) > STICKER_MAX_BYTES:
        raise ValueError("Стикер получился больше 512 КБ — попробуй другое описание.")
    return png


class StickerMaker:
    """Создаёт стикеры по референсу и складывает их в один набор."""

    def __init__(self, config: Config, bot: Any, image_tool: Any | None = None) -> None:
        self.config = config
        self.bot = bot
        self.api = _api(bot)
        self.cfg = config.stickers
        self.reference = Path(self.cfg.reference).expanduser()
        if not self.reference.is_absolute():
            self.reference = PROJECT_ROOT / self.reference
        self.image_tool = image_tool or self._image_tool()
        self._existing = False

    def _image_tool(self) -> GenerateImageTool:
        tool = GenerateImageTool()
        providers = self.config.llm.providers
        openai = providers.get("openai")
        gemini = providers.get("gemini")
        openrouter = providers.get("openrouter")
        tool.openai_api_key = (openai.api_key if openai else "") or ""
        tool.openai_api_base = (openai.api_base if openai else "") or ""
        tool.gemini_api_key = (gemini.api_key if gemini else "") or ""
        tool.openrouter_api_key = (openrouter.api_key if openrouter else "") or ""
        tool.openrouter_api_base = (
            (openrouter.api_base if openrouter else "")
            or "https://openrouter.ai/api/v1"
        )
        images = getattr(self.config, "images", None)
        if images is not None:
            tool.provider = images.provider
            tool.openai_model = images.openai_model
            tool.gemini_model = images.gemini_model
            tool.openrouter_model = images.openrouter_model
            tool.pollinations_model = images.pollinations_model
        tool.workspace = self.config.tools.workspace
        return tool

    @property
    def pack_name(self) -> str:
        username = getattr(self.bot, "username", "") or "bot"
        return pack_name_for(self.cfg.pack_name, username)

    def _owner_id(self) -> int | None:
        users = getattr(self.config.telegram, "allowed_users", []) or []
        return int(users[0]) if users else None

    # ------------------------------------------------------------- генерация
    def render(self, description: str) -> Path:
        """Генерирует картинку по референсу и возвращает путь к готовому PNG."""
        if not self.reference.is_file():
            raise FileNotFoundError(
                f"Референс внешности не найден: {self.reference}"
            )
        prompt = build_sticker_prompt(description)
        output = Path(self.config.tools.workspace) / "stickers" / "raw.png"
        result = self.image_tool.execute(
            prompt=prompt,
            reference=[str(self.reference)],
            size="1024x1024",
            quality="high",
            background="transparent",
            path=str(output),
        )
        if not result.ok:
            raise RuntimeError(result.content or "генератор не вернул картинку")
        raw = output.read_bytes()
        png = normalize_sticker(raw)
        target = output.with_name("sticker.png")
        target.write_bytes(png)
        return target

    # ---------------------------------------------------------- без квот
    def render_local(self, description: str, emoji: str = "") -> Path:
        """Стикер без ИИ: портрет с референса в стикерной рамке.

        Когда у провайдеров картинок кончилась квота, лучше собрать стикер
        из самого референса, чем вернуть ошибку: он всё равно узнаваемый
        и в наборе живёт рядом с остальными.
        """
        from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

        if not self.reference.is_file():
            raise FileNotFoundError(f"Референс внешности не найден: {self.reference}")
        side = STICKER_SIZE * 2
        with Image.open(self.reference) as source:
            image = source.convert("RGB")
            # разный масштаб делает стикеры не однотипными: от портрета до
            # полуроста, выбор зависит от описания сцены
            zoom = 0.72 + (hash(description) % 3) * 0.09
            box_side = int(min(image.size) * min(1.0, zoom))
            left = (image.width - box_side) // 2
            top = int((image.height - box_side) * 0.35)
            top = max(0, min(image.height - box_side, top))
            image = image.crop((left, top, left + box_side, top + box_side))
            image = image.resize((side, side), Image.LANCZOS)
            image = ImageEnhance.Color(image).enhance(1.12)
            image = ImageEnhance.Contrast(image).enhance(1.06)
            image = image.filter(ImageFilter.UnsharpMask(radius=2, percent=110, threshold=3))

        mask = Image.new("L", (side, side), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, side - 1, side - 1), fill=255)
        mask = mask.filter(ImageFilter.GaussianBlur(1))

        canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        shadow = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        ImageDraw.Draw(shadow).ellipse((0, 0, side - 1, side - 1), fill=(0, 0, 0, 90))
        shadow = shadow.filter(ImageFilter.GaussianBlur(18))
        canvas.alpha_composite(shadow, (0, 10))

        portrait = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        portrait.paste(image, (0, 0))
        portrait.putalpha(mask)
        canvas.alpha_composite(portrait)

        # белое кольцо: без него круг на тёмной теме не читается как стикер
        ring = STICKER_SIZE // 24
        ImageDraw.Draw(canvas).ellipse(
            (ring // 2, ring // 2, side - 1 - ring // 2, side - 1 - ring // 2),
            outline=(255, 255, 255, 235),
            width=ring,
        )
        canvas = canvas.resize((STICKER_SIZE, STICKER_SIZE), Image.LANCZOS)
        target = Path(self.config.tools.workspace) / "stickers" / "sticker.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(normalize_sticker(_png_bytes(canvas)))
        return target

    # --------------------------------------------------------------- набор
    async def _ensure_pack(self) -> tuple[bool, str]:
        name = self.pack_name
        try:
            sticker_set = await self.api.get_sticker_set(name=name)
            count = len(getattr(sticker_set, "stickers", []) or [])
            if count >= int(self.cfg.max_per_pack):
                return False, (
                    f"В наборе уже {count} стикеров — предел "
                    f"{self.cfg.max_per_pack}. Сделай новый набор."
                )
            self._existing = True
            return True, ""
        except Exception as exc:  # noqa: BLE001
            text = str(exc).lower()
            if "not found" not in text and "invalid" not in text:
                return False, f"Не удалось открыть набор: {exc}"
        owner = self._owner_id()
        if owner is None:
            return False, "Не задан ID владельца в telegram.allowed_users."
        # createNewStickerSet требует хотя бы один стикер — создаём с первым,
        # поэтому сюда попадаем уже с готовым PNG.
        return True, ""

    async def _upload_sticker(self, sticker: bytes, owner: int) -> str:
        """Загружает PNG в Telegram и возвращает file_id.

        PTB 22.x не умеет вкладывать InputFile внутрь InputSticker: Telegram
        отвечает «field sticker must be of type string». Сначала отдельно
        вызываем uploadStickerFile, потом используем file_id в наборе.
        """
        from telegram import InputFile

        uploaded = await self.api.upload_sticker_file(
            user_id=owner,
            sticker=InputFile(BytesIO(sticker), filename="sticker.png"),
            sticker_format="static",
        )
        file_id = str(getattr(uploaded, "file_id", "") or "")
        if not file_id:
            raise RuntimeError("Telegram не вернул file_id стикера.")
        return file_id

    async def _create_with(
        self, sticker: Any, emoji: str
    ) -> tuple[bool, str]:
        from telegram import InputSticker

        owner = self._owner_id()
        if owner is None:
            return False, "Не задан ID владельца в telegram.allowed_users."
        try:
            file_id = await self._upload_sticker(sticker, owner)
            await self.api.create_new_sticker_set(
                user_id=owner,
                name=self.pack_name,
                title=self.cfg.pack_title or "Немуся",
                stickers=[
                    InputSticker(
                        sticker=file_id,
                        format="static",
                        emoji_list=[emoji or self.cfg.emoji],
                    )
                ],
                sticker_type="regular",
            )
            return True, f"Создан набор «{self.cfg.pack_title}»."
        except Exception as exc:  # noqa: BLE001
            return False, f"Не удалось создать набор: {exc}"

    async def _add_to_pack(self, sticker: bytes, emoji: str) -> tuple[bool, str]:
        from telegram import InputSticker

        owner = self._owner_id()
        if owner is None:
            return False, "Не задан ID владельца в telegram.allowed_users."
        try:
            file_id = await self._upload_sticker(sticker, owner)
            await self.api.add_sticker_to_set(
                user_id=owner,
                name=self.pack_name,
                sticker=InputSticker(
                    sticker=file_id,
                    format="static",
                    emoji_list=[emoji or self.cfg.emoji],
                ),
            )
            return True, "Стикер добавлен в набор."
        except Exception as exc:  # noqa: BLE001
            return False, f"Не удалось добавить стикер: {exc}"

    async def add_async(
        self, description: str, emoji: str = "", chat_id: int | None = None
    ) -> tuple[bool, str]:
        note = ""
        try:
            path = await asyncio.wait_for(
                asyncio.to_thread(self.render, description), timeout=AI_LEASH
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Стикеры: ИИ недоступен ({exc})")
            if not getattr(self.cfg, "local_fallback", False):
                # круглая заглушка из референса — не стикер; лучше честно
                # сказать, что провайдеры картинок недоступны
                return False, (
                    "Не удалось создать стикер: провайдеры изображений "
                    f"недоступны ({str(exc)[:300]}). Заглушку не отправляю; "
                    "попробуй позже или включи stickers.local_fallback."
                )
            path = await asyncio.to_thread(self.render_local, description, emoji)
            note = " (ИИ-провайдеры не ответили — стикер собран из референса)"
        data = path.read_bytes()
        ok, message = await self._ensure_pack()
        if not ok:
            return False, message
        if getattr(self, "_existing", False):
            ok, message = await self._add_to_pack(data, emoji)
            if not ok:
                return False, message
            from telegram import InputFile

            with path.open("rb") as handle:
                sent = await self.api.send_sticker(
                    chat_id=chat_id,
                    sticker=InputFile(handle, filename="sticker.png"),
                )
            return True, (
                f"{message} {getattr(sent, 'file_id', '')}{note}"
            ).strip()
        ok, message = await self._create_with(data, emoji)
        if not ok:
            return False, message
        self._existing = True
        from telegram import InputFile

        with path.open("rb") as handle:
            await self.api.send_sticker(
                chat_id=chat_id, sticker=InputFile(handle, filename="sticker.png")
            )
        return True, (message + note).strip()

    def add(
        self, description: str, emoji: str = "", chat_id: int | None = None
    ) -> tuple[bool, str]:
        """Синхронная обёртка для инструмента из агентского потока."""
        loop = getattr(self.bot, "_loop", None)
        if loop is None:
            return False, "Telegram-бот не запущен."
        try:
            future = asyncio.run_coroutine_threadsafe(
                self.add_async(description, emoji, chat_id), loop
            )
            return future.result(timeout=GENERATE_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Стикеры: не удалось сделать стикер: {exc}")
            return False, f"Не удалось сделать стикер: {exc}"


class StickerCatalog:
    """Готовые стикеры из наборов, которые указал владелец.

    Наборы задаются ссылками ``t.me/addstickers/...`` (или именами) в
    ``stickers.packs``. Каталог смотрит эмодзи каждого стикера и отдаёт
    подходящий под ситуацию — в личке и в группе одинаково. Список наборов
    читается заново, только если он изменился или устарел кэш.
    """

    #: как долго доверяем загруженному каталогу, сек
    TTL = 600.0
    #: почти без паузы: стикеры — часть её речи, а не редкий жест
    COOLDOWN = 3.0

    def __init__(self, config: Config, bot: Any) -> None:
        self.config = config
        self.bot = bot
        self.api = _api(bot)
        self.cfg = config.stickers
        self._signature: tuple[str, ...] = ()
        self._stamp = 0.0
        #: набор → эмодзи → стикеры; настроение и набор выбираются случайно
        self._pack_emojis: dict[str, dict[str, list[str]]] = {}
        self._pack_all: dict[str, list[str]] = {}
        self._missing: list[str] = []
        self._last_sent: dict[int, float] = {}

    def _sources(self) -> list[str]:
        names = parse_pack_refs(getattr(self.cfg, "packs", []) or [])
        sources: list[str] = []
        if getattr(self.cfg, "use_own", True):
            own = pack_name_for(
                self.cfg.pack_name, getattr(self.bot, "username", "") or "bot"
            )
            sources.append(own)
            names = [name for name in names if name != own]
        return sources + names

    async def _refresh(self) -> None:
        sources = self._sources()
        pack_emojis: dict[str, dict[str, list[str]]] = {}
        pack_all: dict[str, list[str]] = {}
        missing: list[str] = []
        for name in sources:
            try:
                sticker_set = await self.api.get_sticker_set(name=name)
            except Exception as exc:  # noqa: BLE001
                missing.append(name)
                logger.info(f"Стикеры: набор {name} не открылся: {exc}")
                continue
            emojis: dict[str, list[str]] = {}
            ids: list[str] = []
            for sticker in getattr(sticker_set, "stickers", []) or []:
                file_id = str(getattr(sticker, "file_id", "") or "")
                if not file_id:
                    continue
                ids.append(file_id)
                emoji = normalize_emoji(getattr(sticker, "emoji", "") or "")
                if emoji:
                    emojis.setdefault(emoji, []).append(file_id)
            if ids:
                pack_emojis[name] = emojis
                pack_all[name] = ids
        self._signature = tuple(sources)
        self._stamp = time.monotonic()
        self._pack_emojis = pack_emojis
        self._pack_all = pack_all
        self._missing = missing

    async def _ensure(self) -> None:
        fresh = (
            self._signature == tuple(self._sources())
            and time.monotonic() - self._stamp < self.TTL
        )
        if not fresh:
            await self._refresh()

    def available(self) -> list[str]:
        """Эмодзи, которые есть в подключённых наборах."""
        seen: dict[str, None] = {}
        for emojis in self._pack_emojis.values():
            for emoji in emojis:
                seen.setdefault(emoji, None)
        return sorted(seen)

    def _choose(self, emoji: str) -> tuple[str, str] | None:
        """Набор + стикер под настроение; набор выбирается случайно."""
        wanted = normalize_emoji(emoji)
        names = list(self._pack_all)
        if not names:
            return None
        if wanted:
            matching = [
                name for name in names if wanted in self._pack_emojis.get(name, {})
            ]
            if matching:
                name = random.choice(matching)
                return name, random.choice(self._pack_emojis[name][wanted])
        name = random.choice(names)
        # эмодзи нет — отправляем любой стикер из выбранного набора
        return name, random.choice(self._pack_all[name])

    async def send(self, chat_id: int, emoji: str = "") -> tuple[bool, str]:
        await self._ensure()
        if not self._pack_all:
            names = ", ".join(self._signature) or "не заданы"
            return False, (
                f"Не нашла ни одного стикера в наборах ({names}). "
                "Добавь ссылки вида t.me/addstickers/... в настройках стикеров."
            )
        if emoji.strip() in ("?", "list", "список"):
            hint = " ".join(self.available()[:40])
            return False, "Доступные эмодзи: " + hint
        now = time.monotonic()
        last = self._last_sent.get(chat_id, 0.0)
        if now - last < self.COOLDOWN:
            return False, "Только что уже был стикер — не части."
        picked = self._choose(emoji)
        if picked is None:
            return False, "В наборах нет стикеров — нечего отправлять."
        pack, file_id = picked
        try:
            await self.api.send_sticker(chat_id=chat_id, sticker=file_id)
        except Exception as exc:  # noqa: BLE001
            return False, f"Не удалось отправить стикер: {exc}"
        self._last_sent[chat_id] = now
        own_note = "в группе" if chat_id and str(chat_id).startswith("-") else "в личке"
        return True, f"Стикер из набора {pack} — {own_note}."


__all__ = [
    "PACK_STYLE",
    "STICKER_MAX_BYTES",
    "STICKER_SIZE",
    "StickerCatalog",
    "StickerMaker",
    "build_sticker_prompt",
    "normalize_emoji",
    "normalize_sticker",
    "pack_name_for",
    "parse_pack_refs",
]
