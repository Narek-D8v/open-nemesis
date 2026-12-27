"""Wake word детектор на базе Vosk (русская модель, офлайн)."""

from __future__ import annotations

import functools
import itertools
import json
import re
import zipfile
from pathlib import Path
from urllib.request import urlopen

from nemus.utils.logger import logger
from nemus.voice.params import SAMPLE_RATE

DEFAULT_MODEL = "vosk-model-small-ru-0.22"
MODEL_URL = f"https://alphacephei.com/vosk/models/{DEFAULT_MODEL}.zip"
#: Слова по умолчанию: используются, если в конфиге пусто или битая кодировка.
DEFAULT_WAKE_WORDS = ("немуся", "немесис", "немо")
#: если первое слово грамматики начинается позже этой секунды от начала
#: речи во фразе — это слово активации в середине («Я сказал Немуся…»).
#: Большой запас нужен для паузы или вздоха перед именем.
WAKE_START_MAX_S = 2.0

#: Латиница → кириллица. Русская модель Vosk понимает только кириллицу,
#: поэтому введённое латиницей имя переводим в кириллицу ещё до грамматики.
_LATIN_TO_CYRILLIC: tuple[tuple[str, str], ...] = (
    ("shch", "щ"),
    ("sch", "щ"),
    ("tch", "ч"),
    ("zh", "ж"),
    ("kh", "х"),
    ("ts", "ц"),
    ("ch", "ч"),
    ("sh", "ш"),
    ("yu", "ю"),
    ("ya", "я"),
    ("ye", "е"),
    ("yo", "е"),
    ("yi", "йи"),
    ("iy", "ий"),
    ("oy", "ой"),
    ("ay", "ай"),
    ("ey", "ей"),
    ("a", "а"),
    ("b", "б"),
    ("c", "к"),
    ("d", "д"),
    ("e", "е"),
    ("f", "ф"),
    ("g", "г"),
    ("h", "х"),
    ("i", "и"),
    ("j", "й"),
    ("k", "к"),
    ("l", "л"),
    ("m", "м"),
    ("n", "н"),
    ("o", "о"),
    ("p", "п"),
    ("q", "к"),
    ("r", "р"),
    ("s", "с"),
    ("t", "т"),
    ("u", "у"),
    ("v", "в"),
    ("w", "в"),
    ("x", "кс"),
    ("y", "и"),
    ("z", "з"),
)

#: Короткие служебные слова, из которых Vosk строит фразу (`не муся`).
#: Остальные куски короче трёх букв в грамматику не пускаем: иначе `немуся`
#: распадается на `не му ся`, а такие обрывки ловят постороннюю речь.
_SHORT_PIECES = frozenset(
    {"не", "ни", "ну", "эй", "хей", "ок", "ты", "вы", "он", "мы", "я"}
)

_FRONT_VOWELS = frozenset("еиыэёюя")
_BACK_VOWELS = frozenset("аоу")

#: Похожие гласные: имя может прозвучать чуть иначе, а словарь — знать
#: только один из вариантов (`немесис` → `не мисис`).
_VOWEL_VARIANTS: dict[str, tuple[str, ...]] = {
    "а": ("а", "о", "я"),
    "о": ("о", "а"),
    "у": ("у", "ю"),
    "ы": ("ы", "и"),
    "и": ("и", "е", "ы"),
    "е": ("е", "и", "э", "я"),
    "э": ("э", "е"),
    "ю": ("ю", "у"),
    "я": ("я", "а", "е"),
}


def transliterate_to_cyrillic(text: str) -> str:
    """Переводит латиницу в кириллицу, не трогая уже кириллические буквы.

    Латиница нужна не для Vosk (он ждёт кириллицу), а как удобный ввод:
    ``nemusya`` → ``немуся``. Понимает частые сочетания ``sh/ch/zh/ya``.
    """
    lowered = (text or "").lower().replace("ё", "е")
    result: list[str] = []
    index = 0
    while index < len(lowered):
        char = lowered[index]
        if "а" <= char <= "я" or char in " -":
            result.append(char)
            index += 1
            continue
        for latin, cyrillic in _LATIN_TO_CYRILLIC:
            if lowered.startswith(latin, index):
                result.append(cyrillic)
                index += len(latin)
                break
        else:
            result.append(char)
            index += 1
    return "".join(result)


def normalize_words(words: list[str]) -> list[str]:
    """Чистит слова активации и подставляет дефолтные при пустом/битом списке.

    Принимает кириллицу и латиницу (``nemusya`` → ``немуся``), убирает
    пунктуацию и следы битой кодировки. Внутри одного элемента можно писать
    фразу через пробел — она попадёт в грамматику как есть, если Vosk знает
    все её слова.
    """
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in words:
        word = (raw or "").strip().lower().replace("ё", "е")
        if not word:
            continue
        # U+FFFD — следы битой кодировки: такое слово не произнести.
        if "\ufffd" in word:
            continue
        word = transliterate_to_cyrillic(word)
        word = re.sub(r"[^а-я\s-]", " ", word)
        word = re.sub(r"[\s-]+", " ", word).strip()
        if not word or not any("а" <= char <= "я" for char in word):
            continue
        if word in seen:
            continue
        seen.add(word)
        cleaned.append(word)
    return cleaned or list(DEFAULT_WAKE_WORDS)


def phonetic_key(text: str) -> str:
    """Фонетический ключ для сравнения кириллицы и латиницы.

    Гласные сводятся к двум классам, ``й/ь/ъ`` и двойные буквы убираются:
    ``Немуся`` и распознанное «не муся» дают один ключ. Согласные не
    склеиваются, поэтому «небо» не превращается в «немо».
    """
    lowered = transliterate_to_cyrillic((text or "").lower().replace("ё", "е"))
    letters = re.sub(r"[^а-я]", "", lowered)
    letters = letters.replace("й", "и").replace("ъ", "").replace("ь", "")
    folded: list[str] = []
    for char in letters:
        if char in _FRONT_VOWELS:
            folded.append("и")
        elif char in _BACK_VOWELS:
            folded.append("а")
        else:
            folded.append(char)
    key = "".join(folded)
    return re.sub(r"(.)\1+", r"\1", key)


def phonetic_distance(left: str, right: str) -> int:
    """Расстояние Левенштейна между фонетическими ключами."""
    if left == right:
        return 0
    if not left:
        return len(right)
    if not right:
        return len(left)
    prev = list(range(len(right) + 1))
    for i, ch_l in enumerate(left, 1):
        cur = [i]
        for j, ch_r in enumerate(right, 1):
            cur.append(
                min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ch_l != ch_r))
            )
        prev = cur
    return prev[-1]


#: варианты гласных в имени, которые часто выдаёт STT
_SPELLING_VOWELS: dict[str, tuple[str, ...]] = {
    "е": ("е", "и"),
    "и": ("и", "е", "ы"),
    "я": ("я", "а", "е"),
    "ю": ("ю", "у"),
    "о": ("о", "а"),
    "а": ("а", "о"),
    "э": ("э", "е"),
}
#: частые ослышки имени, который трудно получить перебором гласных
_EXTRA_SPELLINGS: dict[str, tuple[str, ...]] = {
    "немуся": (
        "немуся",
        "нимуся",
        "немеся",
        "немуси",
        "немусь",
        "немусс",
        "не муся",
        "не гуся",
        "не муси",
        "нэмуся",
    ),
    "немесис": (
        "немесис",
        "нимесис",
        "немезис",
        "немесиз",
        "немесист",
        "не месис",
    ),
    "немо": ("немо", "нэмо", "нема"),
}


def spelling_variants(word: str) -> list[str]:
    """Варианты написания имени, которые STT может выдать на слух."""
    base = (word or "").strip().lower().replace("ё", "е")
    if not base:
        return []
    results: list[str] = [base]
    results.extend(_EXTRA_SPELLINGS.get(base, ()))
    # перебор гласных + мягкий знак в конце (длина <= 64 вариантов)
    variants = [""]
    for char in base:
        if char == " ":
            options = (" ",)
        elif char == "ь":
            options = ("", "ь")
        elif char == "й":
            options = ("й", "")
        else:
            options = _SPELLING_VOWELS.get(char, (char,))
        variants = [prefix + option for prefix in variants for option in options]
        if len(variants) > 64:
            variants = variants[:64]
    results.extend(variants)
    # убираем дубли и пустые строки, длинные — первыми
    uniq = {v.strip() for v in results if v and len(v.strip()) >= 3}
    return sorted(uniq, key=len, reverse=True)


@functools.lru_cache(maxsize=16)
def _spelling_pattern(words: tuple[str, ...]) -> re.Pattern[str]:
    """Регулярка «фраза начинается с варианта имени активации»."""
    variants: set[str] = set()
    for word in words:
        variants.update(spelling_variants(word))
    if not variants:
        return re.compile(r"(?!)")
    body = "|".join(re.escape(v) for v in sorted(variants, key=len, reverse=True))
    return re.compile(r"^\s*(?:" + body + r")(?![а-яa-z])", re.IGNORECASE)


def strip_wake_prefix(text: str, words: list[str] | tuple[str, ...]) -> str:
    """Убирает слово активации в начале распознанной фразы.

    STT часто пишет «Нимус, открой Google» или «Немуся открой ютуб» —
    префикс мешает быстрым командам и агенту. Сравнение фонетическое,
    поэтому «Нимус» тоже снимается как «Немуся».
    """
    raw = (text or "").strip()
    if not raw or not words:
        return raw
    # сначала быстрая проверка по списку вариантов написания
    match = _spelling_pattern(tuple(words)).match(raw)
    if match:
        return raw[match.end() :].lstrip(" \t,.;:!?—–-")
    keys = {key for word in words if (key := phonetic_key(word))}
    if not keys:
        return raw
    tokens = list(re.finditer(r"\S+", raw))
    for count in range(1, min(3, len(tokens)) + 1):
        end = tokens[count - 1].end()
        lead = raw[:end]
        key = phonetic_key(lead)
        if not key:
            continue
        if any(
            wake_key and (key.startswith(wake_key) or phonetic_distance(key, wake_key) <= 1)
            for wake_key in keys
        ):
            rest = raw[end:].lstrip(" \t,.;:!?—–-")
            return rest
    return raw


def _lookup_word(lookup, word: str) -> bool:
    """Есть ли слово в словаре Vosk (у тестового lookup может не быть метода)."""
    try:
        return int(lookup(word)) >= 0
    except Exception:  # noqa: BLE001
        return False


def _piece_ok(piece: str) -> bool:
    return len(piece) >= 3 or piece in _SHORT_PIECES


def _segments(word: str, lookup, relaxed: bool = False) -> list[list[str]]:
    """Все разбиения слова на 1–3 слова из словаря Vosk.

    ``relaxed`` разрешает очень короткие куски (``гпт`` → ``г п т``): так
    можно разобрать аббревиатуру или редкое имя, если обычное разбиение
    не нашлось.
    """
    if " " in word:
        parts = word.split()
        if 1 <= len(parts) <= 3 and all(
            (relaxed or _piece_ok(part)) and _lookup_word(lookup, part)
            for part in parts
        ):
            return [parts]
        return []

    length = len(word)
    found: list[list[str]] = []
    for parts_count in range(1, min(3, length) + 1):
        for cuts in itertools.combinations(range(1, length), parts_count - 1):
            pieces: list[str] = []
            start = 0
            for cut in cuts:
                pieces.append(word[start:cut])
                start = cut
            pieces.append(word[start:])
            if all(
                (relaxed or _piece_ok(piece)) and _lookup_word(lookup, piece)
                for piece in pieces
            ):
                found.append(pieces)
    return found


def _segment_score(pieces: list[str]) -> tuple[int, int, int, int]:
    """Лучше длинный хвост и длинные куски: `не муся`, а не `нем уся`."""
    return (
        len(pieces[-1]),
        min(len(piece) for piece in pieces),
        -len(pieces),
        len(pieces[0]),
    )


def _word_variants(word: str, limit: int = 24) -> list[str]:
    """Варианты имени с похожими гласными (для слов вне словаря Vosk)."""
    variants = [word]
    for index, char in enumerate(word):
        options = _VOWEL_VARIANTS.get(char)
        if not options:
            continue
        expanded: list[str] = []
        for current in variants:
            for option in options:
                candidate = f"{current[:index]}{option}{current[index + 1:]}"
                if candidate not in expanded:
                    expanded.append(candidate)
        variants = expanded[:limit]
    return variants


def build_wake_phrases(word: str, lookup) -> list[str]:
    """Фразы для грамматики Vosk или пустой список, если слово не разобрать.

    ``немуся`` → ``["не муся"]``, ``немесис`` → ``["не мисис"]``,
    ``немо`` → ``["немо"]``. Фразы, а не отдельные слова, важны: иначе
    грамматика ловила бы «муся» в любой посторонней фразе. Редкие имена и
    аббревиатуры (``гпт``) тоже разбираются на слова из словаря, чтобы не
    уходить в медленное распознавание всей речи.
    """
    word = word.strip()
    if " " in word:
        parts = word.split()
        if 1 <= len(parts) <= 3 and all(
            _piece_ok(part) and _lookup_word(lookup, part) for part in parts
        ):
            return [" ".join(parts)]
        # фраза из нескольких слов: разбираем каждое слово отдельно
        options: list[list[str]] = []
        for part in parts:
            found = build_wake_phrases(part, lookup)
            if not found:
                options = []
                break
            options.append(found[:3])
        if options:
            combos = [" ".join(combo) for combo in itertools.product(*options)]
            return combos[:4]
        return []

    if _lookup_word(lookup, word) and _piece_ok(word):
        return [word]

    exact_variants = [
        candidate
        for candidate in _word_variants(word)
        if candidate != word
        and _piece_ok(candidate)
        and _lookup_word(lookup, candidate)
    ]
    if exact_variants:
        return list(dict.fromkeys(exact_variants))[:3]

    # сначала обычные куски, затем — короткие (аббревиатуры вроде «гпт»)
    for relaxed in (False, True):
        best_phrase = ""
        best_score: tuple[int, int, int, int] | None = None
        for candidate in _word_variants(word):
            variants = _segments(candidate, lookup, relaxed=relaxed)
            if not variants:
                continue
            best = max(variants, key=_segment_score)
            score = _segment_score(best)
            if best_score is None or score > best_score:
                best_score = score
                best_phrase = " ".join(best)
        if best_phrase:
            return [best_phrase]
    return []


class VoskWakeWord:
    """Детектор ключевого слова на русском (Vosk KWS).

    Если слово есть в словаре модели (или раскладывается на слова из него),
    используется быстрая грамматика. Для незнакомого имени включается
    open-vocabulary распознавание только для него — точность выше, но CPU
    заметно дороже. Смешанный список поддерживается: два распознавателя
    получают один и тот же аудиоблок.
    """

    def __init__(
        self, model_path: str | Path, words: list[str], sample_rate: int = SAMPLE_RATE
    ) -> None:
        import vosk  # noqa: PLC0415 — локальный импорт для скорости старта

        self.model_path = Path(model_path)
        if not self.model_path.exists():
            raise FileNotFoundError(
                f"Модель Vosk не найдена: {self.model_path}. "
                f"Скачайте {DEFAULT_MODEL} или вызовите download_model()."
            )
        self.model = vosk.Model(str(self.model_path))
        self.words = [w.lower().strip() for w in words if w.strip()]
        self.sample_rate = sample_rate

        lookup = getattr(self.model, "vosk_model_find_word", lambda _word: -1)
        grammar_entries: list[str] = []
        resolved_words: list[str] = []
        open_words: list[str] = []
        for word in self.words:
            phrases = build_wake_phrases(word, lookup)
            if phrases:
                grammar_entries.extend(phrases)
                resolved_words.append(word)
            else:
                open_words.append(word)

        self.grammar_entries = list(dict.fromkeys(grammar_entries))
        self.open_words = list(dict.fromkeys(open_words))
        self._grammar_keys = {key for word in resolved_words if (key := phonetic_key(word))}
        self._open_keys = {key for word in open_words if (key := phonetic_key(word))}

        self.rec = None
        self.open_rec = None
        self._verifier = None
        self._utterance = bytearray()
        #: текст команды, сказанной в одной фразе со словом активации
        #: («Немуся, открой гугл» → «открой гугл»); пусто, если фраза
        #: была только из слова активации
        self.last_command = ""
        #: True — прозвучало только слово активации, без команды
        self.last_wake_only = False
        self._last_confirm_text = ""
        #: звук фразы, где грамматика услышала имя, а полная расшифровка
        #: Vosk его не подтвердила (типично для шёпота). Менеджер может
        #: подтвердить такой звук облачным STT.
        self._weak_utterance = b""
        #: имя могло прийти в другой огласовке («нимуся», «немеся») —
        #: быстрая проверка регуляркой уже сработала
        self._fast_confirmed = False
        #: звук фразы, в которой прозвучало слово активации (для точного
        #: распознавания команды облачным STT)
        self.last_utterance = b""
        # текущая фраза целиком: по ней проверяем, что слово активации
        # действительно стоит в начале, а не прозвучало в середине предложения
        self._utterance_limit = sample_rate * 2 * 10
        # время прослушки (сек) — по нему считаем, где во фразе прозвучало слово
        self._stream_sec = 0.0
        if self.grammar_entries:
            grammar = json.dumps(self.grammar_entries, ensure_ascii=False)
            self.rec = vosk.KaldiRecognizer(self.model, sample_rate, grammar)
            try:
                # время слов: по нему видно, что слово активации стоит в начале
                self.rec.SetWords(True)
            except Exception:  # noqa: BLE001
                pass
        if self.open_words:
            self.open_rec = vosk.KaldiRecognizer(self.model, sample_rate)
            logger.info(
                "Wake word «"
                f"{', '.join(self.open_words)}» — нестандартное имя, "
                "слушаю через свободное распознавание речи."
            )
        if self.rec is None and self.open_rec is None:
            raise ValueError("Не удалось построить wake-word распознаватель")

        open_note = (
            f"; open-vocabulary: {', '.join(self.open_words)}"
            if self.open_words
            else ""
        )
        logger.info(
            f"Wake word грамматика: {', '.join(self.grammar_entries) or '—'}{open_note}"
        )

    @property
    def mode(self) -> str:
        """Режим детектора: grammar, open или mixed (для логов и тестов)."""
        if self.rec is not None and self.open_rec is not None:
            return "mixed"
        return "grammar" if self.rec is not None else "open"

    @staticmethod
    def _result_text(result: str) -> str:
        try:
            return json.loads(result).get("text", "").lower()
        except (json.JSONDecodeError, AttributeError):
            return ""

    @staticmethod
    def _matches(text: str, keys: set[str]) -> bool:
        """Срабатывает только если фраза начинается со слова активации.

        Допускает укороченный остаток имени («муся» вместо «не муся»):
        так Vosk часто слышит имя в шёпоте, когда первый слог теряется.
        """
        key = phonetic_key(text)
        if not key:
            return False
        for wake_key in keys:
            if not wake_key:
                continue
            if key.startswith(wake_key):
                return True
            if len(wake_key) >= 6 and key == wake_key[2:]:
                return True
        return False

    def _transcribe(self, pcm: bytes) -> str:
        """Полная расшифровка фразы (без грамматики) для проверки начала."""
        try:
            if self._verifier is None:
                import vosk  # noqa: PLC0415

                self._verifier = vosk.KaldiRecognizer(self.model, self.sample_rate)
            self._verifier.Reset()
            # последние 0.5 с — хвост тишины, чтобы сработал endpoint
            self._verifier.AcceptWaveform(pcm + b"\x00\x00" * int(self.sample_rate * 0.5))
            return self._result_text(self._verifier.FinalResult())
        except Exception:  # noqa: BLE001
            logger.warning("Wake word: не удалось проверить фразу", exc_info=True)
            return ""

    @staticmethod
    def _key_distance(left: str, right: str) -> int:
        return phonetic_distance(left, right)

    def _contains_wake(self, text: str, keys: set[str]) -> bool:
        """Есть ли во фразе хоть одно слово, похожее на слово активации."""
        words = text.split()
        for index in range(len(words)):
            for count in (1, 2):
                if index + count > len(words):
                    continue
                key = phonetic_key(" ".join(words[index : index + count]))
                if key and any(
                    wake_key and self._key_distance(key, wake_key) <= 1
                    for wake_key in keys
                ):
                    return True
        return False

    def _starts_with_wake(self, text: str, keys: set[str]) -> bool:
        """Начинается ли фраза со слова активации.

        Сначала — быстрая проверка регуляркой по вариантам написания имени
        («нимуся», «немеся», «немезис»). Затем — фонетическое сравнение:
        допуск одна буква, для длинных имён две, если фраза из 1–3 первых
        слов достаточно длинная (≥7 букв). Короткие ключи «немо»/«неми» идут
        только с допуском в одну букву, иначе ловят «ни мы», «на рек».
        """
        raw = (text or "").strip()
        if not raw:
            return False
        try:
            if _spelling_pattern(tuple(self.words)).match(raw):
                return True
        except Exception:  # noqa: BLE001
            pass
        words = raw.split()
        for count in range(1, min(3, len(words)) + 1):
            key = phonetic_key(" ".join(words[:count]))
            if not key:
                continue
            for wake_key in keys:
                if not wake_key:
                    continue
                distance = self._key_distance(key, wake_key)
                if distance <= 1:
                    return True
                if distance <= 2 and len(key) >= 7 and len(wake_key) >= 6:
                    return True
                # полная расшифровка иногда теряет первый слог («Немуся» →
                # «муся», «Немесис» → «мисис»): принимаем и такой остаток
                if len(wake_key) >= 6 and key == wake_key[2:]:
                    return True
        return False

    def _has_command_after_wake(self, text: str) -> bool:
        """Есть ли во фразе слова после слова активации."""
        try:
            rest = strip_wake_prefix(text or "", self.words).strip()
        except Exception:  # noqa: BLE001
            rest = (text or "").strip()
        return len(re.findall(r"[а-яёa-z]", rest, re.IGNORECASE)) >= 2

    def _confirm_start(self, pcm: bytes, grammar_hit: bool = False) -> bool:
        """Проверяет по полной расшифровке, что слово активации в начале фразы.

        Грамматика Vosk подгоняет любую речь под слова активации, поэтому
        без этой проверки срабатывают «Нарек», «немного», «я не мог» и т.п.
        Фраза принимается только если полная расшифровка начинается со слова
        активации (допуск — одна буква, проверяем первые 1–3 слова).

        Свободная модель Vosk иногда не распознаёт короткое имя («Немуся»)
        и возвращает пустую строку, хотя грамматика его поймала. Тогда,
        если в звуке была речь, доверяем грамматике (``grammar_hit=True``).
        """
        if not pcm:
            return False
        self._fast_confirmed = False
        keys = self._grammar_keys | self._open_keys
        # ступень 1: быстрая проверка первых ~1.2 с без ожидания конца фразы.
        # Если имя уже прозвучало в начале, не тратим время на полную
        # расшифровку — команду всё равно распознает облачный STT по звуку.
        head_len = int(self.sample_rate * 2 * 1.2)
        if len(pcm) > head_len + int(self.sample_rate * 2 * 0.3):
            head_text = self._transcribe(pcm[:head_len])
            if self._starts_with_wake(head_text, keys):
                self._last_confirm_text = head_text
                self._fast_confirmed = True
                logger.info(
                    f"Wake word: быстрая проверка сработала («{head_text[:60]}»)."
                )
                return True
        # для проверки начала хватает первых секунд фразы
        limit = self.sample_rate * 2 * 4
        chunk = pcm[:limit]
        text = self._transcribe(chunk)
        self._last_confirm_text = text
        if self._starts_with_wake(text, keys):
            return True
        if not text:
            onset = self._first_voice_sec(chunk)
            if grammar_hit and onset is not None:
                logger.info(
                    "Wake word: полная расшифровка пустая, но грамматика "
                    f"поймала слово и в звуке есть речь ({onset:.2f} с) — принимаю."
                )
                return True
            logger.info(
                "Wake word: ложное срабатывание, полная расшифровка пустая — пропускаю."
            )
            return False
        if self._contains_wake(text, keys):
            logger.info(
                f"Wake word: услышал фразу «{text}», но слово активации не в начале — пропускаю."
            )
            return False
        logger.info(
            f"Wake word: ложное срабатывание, в речи «{text}» нет слова активации — пропускаю."
        )
        return False

    @staticmethod
    def _result_wake_start(result: str) -> float | None:
        """Начало первого слова фразы по времени прослушки (сек)."""
        try:
            words = json.loads(result).get("result") or []
        except (json.JSONDecodeError, AttributeError):
            return None
        if not words:
            return None
        try:
            return float(words[0].get("start"))
        except (TypeError, ValueError, AttributeError):
            return None

    def _first_voice_sec(self, pcm: bytes) -> float | None:
        """Время (с) от начала фразы до первой устойчивой речи.

        Один громкий кадр (щелчок, вдох, стук) не считается началом речи:
        нужно 3 кадра подряд по 20 мс. Иначе щелчок в начале записи
        сдвигает начало речи и детектор отбрасывает верное «Немуся».
        """
        if not pcm:
            return None
        import numpy as np  # noqa: PLC0415

        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        frame = max(1, int(self.sample_rate * 0.02))
        count = len(samples) // frame
        if count == 0:
            return None
        levels = np.sqrt(
            np.mean(samples[: count * frame].reshape(count, frame) ** 2, axis=1)
        )
        active = levels >= 500.0
        run = 0
        for index, flag in enumerate(active):
            run = run + 1 if flag else 0
            if run >= 3:
                return float((index - 2) * frame) / self.sample_rate
        return None

    def _has_voice_after(self, pcm: bytes, head_bytes: int) -> bool:
        """Есть ли речь в хвосте фразы после первых секунд.

        Порог ниже, чем в _first_voice_sec (400 вместо 600), чтобы тихая
        команда после имени не считалась тишиной. Нужно хотя бы 2 кадра
        по 20 мс, чтобы щелчок не приняли за речь.
        """
        if len(pcm) <= head_bytes:
            return False
        import numpy as np

        samples = np.frombuffer(pcm[head_bytes:], dtype=np.int16).astype(np.float32)
        frame = max(1, int(self.sample_rate * 0.02))
        count = len(samples) // frame
        if count == 0:
            return False
        levels = np.sqrt(
            np.mean(samples[: count * frame].reshape(count, frame) ** 2, axis=1)
        )
        return int(np.count_nonzero(levels >= 400.0)) >= 2

    def feed(self, block: bytes) -> bool:
        """Прогоняет блок PCM (int16). True — если обнаружено слово."""
        self._stream_sec += len(block) / (self.sample_rate * 2)
        self._utterance.extend(block)
        if len(self._utterance) > self._utterance_limit:
            del self._utterance[: len(self._utterance) - self._utterance_limit]
        self.last_command = ""
        self.last_wake_only = False
        self._weak_utterance = b""
        hit = False
        if self.rec is not None and self.rec.AcceptWaveform(block):
            raw = self.rec.Result()
            text = self._result_text(raw)
            if self._matches(text, self._grammar_keys):
                # грамматика ловит слово в любом месте фразы — проверяем,
                # что оно прозвучало в самом начале речи (а не после
                # других слов) и что это не чужой язык
                pcm = bytes(self._utterance)
                self._utterance.clear()
                start = self._result_wake_start(raw)
                onset = self._first_voice_sec(pcm)
                if start is not None and onset is not None:
                    buf_start = self._stream_sec - len(pcm) / (self.sample_rate * 2)
                    delay = start - (buf_start + onset)
                    at_start = delay <= WAKE_START_MAX_S
                else:
                    delay = None
                    at_start = True
                # всегда проверяем полной расшифровкой: грамматика ловит
                # обычные слова («немного», «не мог», «Нарек»)
                if at_start and self._confirm_start(pcm, grammar_hit=True):
                    # команду распознает облачный STT по этому звуку
                    self.last_utterance = pcm
                    # считаем по тексту, а не по _fast_confirmed: быстрая
                    # проверка говорит только «имя в начале», но не «есть команда»
                    self.last_wake_only = not self._has_command_after_wake(
                        self._last_confirm_text
                    )
                    if self._fast_confirmed and self.last_wake_only:
                        # быстрая проверка смотрела только первые ~1.2 с:
                        # если после них во фразе ещё есть голос, команда
                        # могла прозвучать в хвосте — отдаём звук в STT
                        head_bytes = int(self.sample_rate * 2 * 1.2)
                        if self._has_voice_after(pcm, head_bytes):
                            self.last_wake_only = False
                    hit = True
                elif at_start:
                    # грамматика услышала имя в начале, но полная
                    # расшифровка Vosk не подтвердила (шёпот). Отдаём звук
                    # менеджеру: он проверит облачным STT.
                    self._weak_utterance = pcm
                else:
                    logger.info(
                        "Wake word: слово активации прозвучало не в начале "
                        f"речи (через {delay if delay is not None else '?'} с) — пропускаю."
                    )
            else:
                self._utterance.clear()
        if self.open_rec is not None and self.open_rec.AcceptWaveform(block):
            open_text = self._result_text(self.open_rec.Result())
            pcm = bytes(self._utterance)
            self._utterance.clear()
            if self._matches(open_text, self._open_keys) and self._confirm_start(pcm):
                self.last_command = strip_wake_prefix(open_text, self.words).strip()
                self.last_utterance = pcm
                self.last_wake_only = not self.last_command and not self._has_command_after_wake(
                    self._last_confirm_text
                )
                if self._fast_confirmed and self.last_wake_only:
                    head_bytes = int(self.sample_rate * 2 * 1.2)
                    if self._has_voice_after(pcm, head_bytes):
                        self.last_wake_only = False
                hit = True
        return hit

    def take_utterance(self) -> bytes:
        """Забирает звук фразы со словом активации (после этого он пустой)."""
        pcm = bytes(self.last_utterance)
        self.last_utterance = b""
        return pcm

    def take_weak_utterance(self) -> bytes:
        """Забирает звук слабого совпадения для проверки облачным STT."""
        pcm = bytes(self._weak_utterance)
        self._weak_utterance = b""
        return pcm

    def reset(self) -> None:
        self._utterance.clear()
        self.last_command = ""
        self.last_wake_only = False
        self._last_confirm_text = ""
        self.last_utterance = b""
        self._weak_utterance = b""
        for recognizer in (self.rec, self.open_rec):
            if recognizer is None:
                continue
            try:
                recognizer.Reset()
            except Exception:  # noqa: BLE001
                pass


def model_available(model_path: str | Path) -> bool:
    path = Path(model_path)
    if not path.exists():
        return False
    return (path / "am" / "final.mdl").exists() or any(path.iterdir())


def download_model(dest_dir: str | Path, model_name: str = DEFAULT_MODEL) -> Path:
    """Скачивает и распаковывает модель Vosk в dest_dir/model_name."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / model_name
    if model_available(target):
        return target

    url = f"https://alphacephei.com/vosk/models/{model_name}.zip"
    zip_path = dest_dir / f"{model_name}.zip"
    logger.info(f"Скачиваю модель Vosk: {url}")
    with urlopen(url) as resp, zip_path.open("wb") as out:  # noqa: S310
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
    logger.info("Распаковываю…")
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(dest_dir)
    zip_path.unlink(missing_ok=True)
    logger.info(f"Модель готова: {target}")
    return target
