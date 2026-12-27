"""Переводчик для игрового режима.

Переводит выделенный текст (или буфер обмена) через бесплатный
Google Translate HTTP-эндпоинт: без ключей и без задержки на LLM.

Чтобы перевод не превращался в кашу, текст режется на строки: обычная речь
переводится, а строки кода, пути к файлам и имена с подчёркиваниями остаются
как есть.
"""

from __future__ import annotations

import platform
import re
import time
from functools import lru_cache
from typing import Any

import requests

_WINDOWS = platform.system() == "Windows"

_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"
_CYRILLIC = re.compile(r"[А-Яа-яЁё]")
_ARMENIAN = re.compile(r"[Ա-ֆև]")
_LATIN = re.compile(r"[A-Za-z]")
_MAX_TEXT = 12000
#: размер одного запроса к Google (большой текст режется на части)
_GOOGLE_CHUNK = 1400
#: сколько знаков перевода показывать в карточке (копируется весь текст)
_MAX_SHOWN = 900

_CODE_START = (
    "def ",
    "class ",
    "import ",
    "return ",
    "const ",
    "let ",
    "var ",
    "function ",
    "public ",
    "private ",
    "async ",
    "await ",
    "SELECT ",
    "CREATE ",
    "DROP ",
    "npm ",
    "pip ",
    "git ",
    "cd ",
    "sudo ",
    "curl ",
    "#include",
    "<?",
    "</",
    "```",
)
_CODE_WORDS = re.compile(
    r"(?<![A-Za-z])(?:def|class|import|return|const|function|async|await|SELECT|npm|pip|sudo|curl|powershell)(?![A-Za-z])"
)
_PATH_LINE = re.compile(
    r"^[\w./\\~-]+\.(?:py|js|ts|tsx|jsx|json|ya?ml|md|txt|html|css|sh|ps1|bat|exe|onnx|log|db|png|jpg|wav)\b"
)
_SNAKE = re.compile(r"\b[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+\b")
_CODE_SYMBOL = re.compile(r"[{}<>`|]|=>|==|!=|&&|\|\||::|[()]\s*[A-Za-z_]+:")
_CODE_TOKEN = re.compile(r"[_/\\{}=<>|`$@#]|=>|==|!=|&&|\|\||::")
_FENCE_LINE = re.compile(r"^\s*```\s*[A-Za-z0-9_+-]*\s*$")
#: одиночные слова кода/команд — их не переводим
_CODE_SINGLE_WORDS = {
    "def",
    "class",
    "import",
    "return",
    "const",
    "function",
    "async",
    "await",
    "select",
    "npm",
    "pip",
    "sudo",
    "curl",
    "powershell",
    "true",
    "false",
    "null",
    "none",
    "this",
    "self",
    "python",
    "pythonw",
    "bash",
    "cmd",
    "exe",
}
_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u2060\ufeff]")
#: вставки, которые переводчик не должен трогать (пути, ссылки, имена файлов)
_PROTECT_RE = re.compile(
    r"https?://[^\s]+"
    r"|(?:[A-Za-z]:[\\/]|~?\.{0,2}/)[^\s,;:!?)\u00bb\"']+"
    r"|\b[A-Za-z0-9_.-]+[/\\][A-Za-z0-9_./\\-]+\b"
    r"|\b[A-Za-z0-9_-]+\.(?:py|js|ts|tsx|jsx|json|ya?ml|md|txt|html|css|sh|ps1|bat|exe|onnx|log|db|png|jpg|wav)\b"
    r"|\b[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+\b"
    r"|%[A-Za-z_][A-Za-z0-9_]*%"
    r"|\$\{[A-Za-z_][A-Za-z0-9_]*\}"
    r"|\$[A-Za-z_][A-Za-z0-9_]*"
    r"|\{\{[^{}\n]+\}\}"
    r"|\{[A-Za-z_][A-Za-z0-9_]*\}"
    r"|--[A-Za-z][A-Za-z0-9_-]+"
)


def _protect(text: str) -> tuple[str, list[str]]:
    """Заменяет пути, ссылки и имена файлов на маркеры __KEEP_n__."""
    tokens: list[str] = []

    def repl(match: re.Match[str]) -> str:
        tokens.append(match.group(0))
        return f" __KEEP_{len(tokens) - 1}__ "

    return re.sub(r"[ \t]{2,}", " ", _PROTECT_RE.sub(repl, text)), tokens


def _restore(text: str, tokens: list[str]) -> str:
    """Возвращает защищённые вставки на место после перевода."""
    for index, token in enumerate(tokens):
        pattern = re.compile(
            r"(?<![A-Za-z0-9])(?:_{1,3}\s*)?K\s*E\s*E\s*P\s*_?\s*"
            + str(index)
            + r"\s*_{1,3}(?![A-Za-z0-9])",
            re.IGNORECASE,
        )
        text = pattern.sub(lambda _m, t=token: t, text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def has_cyrillic(text: str) -> bool:
    """Есть ли в тексте русские буквы."""
    return bool(_CYRILLIC.search(text or ""))


def pick_target(text: str, wanted: str = "auto") -> str:
    """Куда переводить: ru/en/hy явно или авто по алфавиту."""
    wanted = (wanted or "auto").strip().lower()
    if wanted in ("ru", "en", "hy", "hye"):
        return "hy" if wanted == "hye" else wanted
    raw = text or ""
    if _ARMENIAN.search(raw):
        return "ru"
    # язык выбираем по большинству букв, а не по одному слову: иначе в
    # смешанном тексте половина остаётся на другом языке
    cyr = len(_CYRILLIC.findall(raw))
    lat = len(_LATIN.findall(raw))
    if cyr and cyr >= lat:
        return "en"
    return "ru"


def is_prose_line(line: str) -> bool:
    """Похожа ли строка на обычную речь, а не на код, путь или имя."""
    s = (line or "").strip()
    if not s:
        return False
    if s.startswith(_CODE_START):
        return False
    # одно слово-заголовок или кнопка: «FAQ», «Настройки», «Settings»
    if re.fullmatch(r"[^\W\d_]{3,}", s, re.UNICODE):
        return s.lower() not in _CODE_SINGLE_WORDS
    letters = re.findall(r"[^\W\d_]", s, re.UNICODE)
    if len(letters) < 4:
        return False
    if _PATH_LINE.match(s):
        return False
    # пути, ссылки и имена файлов внутри строки не мешают переводу:
    # их закроют маркерами и вернут на место после перевода
    masked = _PROTECT_RE.sub(" X ", s)
    letters = re.findall(r"[^\W\d_]", masked, re.UNICODE)
    if len(letters) < 4:
        return False
    if _CODE_SYMBOL.search(masked):
        return False
    # слово-ключ кода считаем кодом только рядом с код-символами:
    # в обычной речи «return the item» или «import photos» — это речь
    if _CODE_WORDS.search(masked) and re.search(r"[_/\\{}()\[\]=<>|`$@#;]", masked):
        return False
    tokens = masked.split()
    word_tokens = [t for t in tokens if re.search(r"[^\W\d_]{2,}", t)]
    if not word_tokens:
        return False
    if len(word_tokens) == 1:
        # одиночное слово-кнопка («Settings», «Настройки») — переводим,
        # но только если это чистое слово без цифр и символов
        token = word_tokens[0]
        if not re.fullmatch(r"[^\W\d_]{3,}", token, re.UNICODE):
            return False
        return token.lower() not in _CODE_SINGLE_WORDS
    codeish = sum(1 for t in tokens if _CODE_TOKEN.search(t))
    return codeish / max(1, len(tokens)) <= 0.45


def prepare_source(text: str) -> str:
    """Готовит текст к переводу: чистит разметку и обрезает длинный хвост."""
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    raw = _ZERO_WIDTH.sub("", raw)
    # инлайн-код в обратных кавычках: кавычки убираем, текст оставляем
    raw = re.sub(r"`([^`\n]+)`", r"\1", raw)
    raw = re.sub(r"\n{3,}", "\n\n", raw).strip()
    if len(raw) > _MAX_TEXT:
        cut = raw[:_MAX_TEXT]
        for sep in ("\n\n", "\n", ". ", "! ", "? "):
            pos = cut.rfind(sep)
            if pos >= _MAX_TEXT // 2:
                cut = cut[: pos + len(sep)]
                break
        raw = cut.rstrip() + "…"
    return raw


def split_for_translation(text: str) -> list[tuple[bool, str]]:
    """Делит текст на куски: (переводить?, текст). Код и пути — без перевода."""
    chunks: list[tuple[bool, str]] = []
    block: list[str] = []
    in_fence = False

    def flush() -> None:
        if block:
            chunks.append((True, "\n".join(block)))
            block.clear()

    for line in text.split("\n"):
        stripped = line.strip()
        if _FENCE_LINE.match(line):
            flush()
            chunks.append((False, line))
            in_fence = not in_fence
            continue
        if in_fence:
            # всё внутри блока ``` — код, не переводим
            flush()
            chunks.append((False, line))
            continue
        if not stripped:
            flush()
            chunks.append((False, line))
            continue
        if is_prose_line(line):
            block.append(line)
        else:
            flush()
            chunks.append((False, line))
    flush()
    # реплики списка: склеиваем подряд идущие непереводимые строки
    merged: list[tuple[bool, str]] = []
    for flag, chunk in chunks:
        if merged and not flag and not merged[-1][0]:
            merged[-1] = (False, merged[-1][1] + "\n" + chunk)
        else:
            merged.append((flag, chunk))
    return merged


@lru_cache(maxsize=128)
def _google(text: str, lang: str, timeout: float = 6.0) -> str:
    """Один запрос к бесплатному Google Translate с повтором при сбое сети."""
    last: Exception | None = None
    for attempt in range(2):
        try:
            response = requests.get(
                _TRANSLATE_URL,
                params={
                    "client": "gtx",
                    "sl": "auto",
                    "tl": lang,
                    "dt": "t",
                    "q": text,
                },
                timeout=timeout,
            )
            response.raise_for_status()
            data: Any = response.json()
            try:
                pieces = [seg[0] for seg in data[0] if seg and seg[0]]
                translated = "".join(pieces).strip()
            except (IndexError, TypeError, KeyError) as exc:
                raise RuntimeError("непонятный ответ переводчика") from exc
            if not translated:
                raise RuntimeError("пустой перевод")
            return translated
        except RuntimeError:
            raise
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt == 0:
                time.sleep(0.25)
    raise RuntimeError(f"переводчик недоступен: {last}")


def _translate_pieces(
    pieces: list[str],
    lang: str,
    timeout: float,
    use_google: list[bool],
) -> list[str]:
    """Переводит куски: Google первым, при сбое — офлайн OPUS-MT."""
    result: list[str] = []
    for piece in pieces:
        translated_piece = ""
        if use_google[0]:
            protected, tokens = _protect(piece)
            try:
                translated_piece = _restore(
                    _google(protected, lang, timeout), tokens
                )
            except Exception:  # noqa: BLE001
                use_google[0] = False
        if translated_piece:
            result.append(translated_piece)
            continue
        local = None
        try:
            from nemus.core import opus_mt

            local = opus_mt.translate_pair(piece, lang)
        except Exception:  # noqa: BLE001
            local = None
        result.append(local or piece)
    return result


def _split_for_google(text: str, limit: int = _GOOGLE_CHUNK) -> list[str]:
    """Делит текст на куски не длиннее limit по строкам и предложениям."""
    if len(text) <= limit:
        return [text]
    pieces: list[str] = []
    current = ""
    for line in text.split("\n"):
        parts = re.split(r"(?<=[.!?…])\s+", line) if len(line) > limit else [line]
        for part in parts:
            if len(part) > limit:
                words = part.split()
                chunk = ""
                for word in words:
                    if chunk and len(chunk) + 1 + len(word) > limit:
                        pieces.append(chunk)
                        chunk = word
                    else:
                        chunk = f"{chunk} {word}".strip()
                if chunk:
                    pieces.append(chunk)
                continue
            if current and len(current) + 1 + len(part) > limit:
                pieces.append(current)
                current = part
            else:
                current = f"{current}\n{part}" if current else part
    if current:
        pieces.append(current)
    return [p for p in pieces if p.strip()] or [text[:limit]]


def translate(text: str, target: str = "auto", timeout: float = 6.0) -> tuple[str, str]:
    """Переводит текст. Возвращает (перевод, язык перевода) или бросает ошибку."""
    raw = prepare_source(text)
    if not raw:
        raise ValueError("нет текста для перевода")
    lang = pick_target(raw, target)
    chunks = split_for_translation(raw)
    if not any(flag for flag, _ in chunks):
        # в тексте нет обычной речи (только код/пути) — не портим его
        return raw, lang
    parts: list[str] = []
    # Сначала Google: он точнее и живее маленькой офлайн-модели. Если сети
    # нет — сразу переключаемся на офлайн OPUS-MT до конца текста.
    use_google = [True]
    for flag, chunk in chunks:
        if not flag:
            parts.append(chunk)
            continue
        pieces = _split_for_google(chunk.strip())
        if len(pieces) <= 1:
            parts.extend(_translate_pieces(pieces, lang, timeout, use_google))
            continue
        # длинный текст: части переводим параллельно, чтобы не ждать каждую
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(4, len(pieces))) as pool:
            parts.extend(
                pool.map(
                    lambda piece: _translate_pieces(
                        [piece], lang, timeout, use_google
                    )[0],
                    pieces,
                )
            )
    translated = "\n".join(parts).strip()
    # склеиваем лишние пустые строки после сборки
    translated = re.sub(r"\n{3,}", "\n\n", translated)
    if not translated:
        raise RuntimeError("пустой перевод")
    return translated, lang


def _line_key(text: str) -> str:
    """Строка без регистра и пунктуации — для сравнения «перевели или нет»."""
    return " ".join(re.findall(r"[^\W_]+", (text or "").lower(), re.UNICODE))


def _line_untranslated(source_line: str, refined_line: str) -> bool:
    """Похоже ли, что строка осталась на языке оригинала."""
    src = (source_line or "").strip()
    ref = (refined_line or "").strip()
    if not src:
        return False
    if not ref:
        return True
    letters = re.findall(r"[^\W\d_]", src, re.UNICODE)
    if len(letters) < 3:
        return False
    return _line_key(src) == _line_key(ref)


def _clean_model_reply(text: str) -> str:
    """Убирает пояснения и обёртки, которые модель любит добавлять."""
    out = (text or "").strip()
    if out.startswith("```"):
        out = re.sub(r"^```[A-Za-z0-9_+-]*\s*|\s*```$", "", out).strip()
    lines = out.split("\n")
    if lines and re.match(
        r"^\s*(?:перевод|translation|translated text)\s*:\s*", lines[0], re.IGNORECASE
    ):
        lines[0] = re.sub(
            r"^\s*(?:перевод|translation|translated text)\s*:\s*",
            "",
            lines[0],
            flags=re.IGNORECASE,
        )
        out = "\n".join(lines).strip()
    if len(out) >= 2 and out[0] == out[-1] and out[0] in "\"«»“”'”“":
        out = out[1:-1].strip()
    return out


def can_refine(text: str) -> bool:
    """Стоит ли уточнять перевод моделью (только текст с обычной речью)."""
    try:
        raw = prepare_source(text)
    except Exception:  # noqa: BLE001
        return False
    if not raw or len(raw) > 3000:
        return False
    return any(flag for flag, _ in split_for_translation(raw))


def refine_translation(
    source: str,
    draft: str,
    lang: str,
    budget: float = 12.0,
    style: str = "normal",
) -> str:
    """Уточняет перевод быстрой моделью Немуси. Пусто — если не получилось.

    Модель видит оригинал и черновик Google Translate, исправляет смысл
    и термины. Вызывать только из фонового потока: запрос занимает секунды.
    """
    raw = prepare_source(source)
    if not raw:
        return ""
    lang_name = {"ru": "русский", "en": "английский", "hy": "армянский"}.get(
        lang, lang
    )
    style_note = {
        "short": " Ответ дай кратко: только суть, по возможности короче оригинала.",
        "slang": " Переведи живым разговорным сленгом, как в чате.",
    }.get((style or "normal").lower(), "")
    system = (
        f"Ты — профессиональный переводчик и литературный редактор. "
        f"Переведи текст на {lang_name} язык естественно и точно, как говорит "
        "носитель языка, а не дословно.\n"
        "Правила:\n"
        "1. Переведи КАЖДУЮ строку и каждое предложение. Не оставляй слова, "
        "фразы и целые предложения на языке оригинала.\n"
        "2. Переводи и подписи интерфейса (кнопки, пункты меню, заголовки), "
        "если это обычные слова, а не имена собственные.\n"
        "3. Не трогай только код, пути, команды, ссылки, имена файлов, "
        "переменные и аббревиатуры.\n"
        "4. Сохрани число строк, абзацы, списки, нумерацию и пунктуацию.\n"
        "5. Плейсхолдеры вида __KEEP_N__ сохрани без изменений.\n"
        "6. Если дан черновик перевода — бери его за основу, исправь ошибки, "
        "кальки и неестественные обороты.\n"
        "7. Обращение — на «вы», если в тексте нет явного неформального тона.\n"
        "Не добавляй символы, которых нет в оригинале. Верни только перевод: "
        "без markdown-обёрток, пояснений и кавычек вокруг всего текста."
        + style_note
    )
    protected_raw, tokens = _protect(raw)
    protected_draft = draft.strip()
    for index, token in enumerate(tokens):
        placeholder = f"__KEEP_{index}__"
        if token:
            protected_draft = protected_draft.replace(token, placeholder)
    user = f"Текст:\n{protected_raw}"
    if protected_draft:
        user += (
            "\n\nЧерновой перевод (поправь ошибки и неточности):\n"
            + protected_draft
        )
    try:
        from nemus.config import load_config
        from nemus.core.llm import LLMClient
        from nemus.core.providers import Message

        cfg = load_config()
        model = getattr(cfg.llm, "fast_model", "") or None
        auto_free = bool(getattr(cfg.llm, "auto_free_fallback", True))
        client = LLMClient(cfg)
        cap = min(2600, max(256, len(raw) * 2))
        response = client.complete(
            [
                Message(role="system", content=system),
                Message(role="user", content=user),
            ],
            model=model,
            budget=budget,
            attempts=1,
            fallback=auto_free,
            max_tokens=cap,
            temperature=0.2,
        )
        out = _clean_model_reply(str(response.content or ""))
    except Exception:  # noqa: BLE001
        return ""
    if not out:
        return ""
    # отсекаем болтовню модели: ответ должен быть соизмерим с черновиком
    limit = max(200, int(len(max(draft, raw, key=len)) * 3.5))
    if len(out) > limit:
        return ""
    if lang == "ru" and not has_cyrillic(out):
        return ""
    if lang == "en" and not re.search(r"[A-Za-z]", out):
        return ""
    for index in range(len(tokens)):
        if not re.search(
            r"(?<![A-Za-z0-9])(?:_{1,3}\s*)?K\s*E\s*E\s*P\s*_?\s*"
            + str(index)
            + r"\s*_{1,3}(?![A-Za-z0-9])",
            out,
            re.IGNORECASE,
        ):
            return ""
    restored = _restore(out, tokens)
    if re.search(r"__?\s*KEEP_\d+\s*__?", restored, re.IGNORECASE):
        return ""
    if restored.strip() == raw.strip():
        return ""
    # Модель иногда забывает перевести строку и оставляет её как в оригинале:
    # такую строку берём из черновика, а не показываем сырой оригинал.
    src_lines = raw.split("\n")
    src_ne = [line for line in src_lines if line.strip()]
    ref_ne = [line for line in restored.split("\n") if line.strip()]
    draft_ne = [line for line in (draft or "").split("\n") if line.strip()]
    if len(ref_ne) == len(src_ne):
        merged_ne: list[str] = []
        for index, (src_line, ref_line) in enumerate(zip(src_ne, ref_ne)):
            if _line_untranslated(src_line, ref_line) and len(draft_ne) == len(
                src_ne
            ):
                merged_ne.append(draft_ne[index])
            else:
                merged_ne.append(ref_line)
        merged = []
        pos = 0
        for line in src_lines:
            if line.strip():
                merged.append(merged_ne[pos])
                pos += 1
            else:
                merged.append("")
        restored = "\n".join(merged)
    elif len(draft_ne) == len(src_ne):
        # модель склеила или потеряла строки — не теряем текст, отдаём черновик
        return ""
    if restored.strip() == raw.strip():
        return ""
    if len(restored) < int(len(draft or raw) * 0.35):
        return ""
    return restored


def short_preview(text: str, limit: int = _MAX_SHOWN) -> str:
    """Обрезает длинный перевод для показа в карточке."""
    clean = (text or "").strip()
    if len(clean) <= limit:
        return clean
    return clean[:limit].rstrip() + "…"


_PATHLIKE = re.compile(r'^\s*(?:[A-Za-z]:[\\/]|\\\\|/)[^\n]*$')


def looks_like_path(text: str) -> bool:
    """Похоже ли на путь к файлу/папке (например, «D:\\Магнита»)."""
    return bool(_PATHLIKE.match(text or ""))


def _clipboard_text() -> str:
    try:
        import pyperclip

        return pyperclip.paste() or ""
    except Exception:  # noqa: BLE001
        return ""


def _clipboard_set(text: str) -> None:
    try:
        import pyperclip

        pyperclip.copy(text)
    except Exception:  # noqa: BLE001
        pass


def _copy_selection(backup: str) -> str:
    """Копирует выделение через Ctrl+C. Пусто, если ничего не выделено."""
    if not _WINDOWS:
        return ""
    try:
        import ctypes

        import pyautogui
        import win32clipboard
    except Exception:  # noqa: BLE001
        return ""
    user32 = ctypes.windll.user32
    # ждём, пока отпустят Ctrl/Alt/Shift хоткея, иначе уйдёт не Ctrl+C
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if not any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in (0x11, 0x12, 0x10)):
            break
        time.sleep(0.02)
    try:
        before = win32clipboard.GetClipboardSequenceNumber()
    except Exception:  # noqa: BLE001
        return ""
    _mark_self_clipboard()
    try:
        pyautogui.hotkey("ctrl", "c")
    except Exception:  # noqa: BLE001
        return ""
    deadline = time.monotonic() + 0.45
    changed = False
    while time.monotonic() < deadline:
        try:
            if win32clipboard.GetClipboardSequenceNumber() != before:
                changed = True
                break
        except Exception:  # noqa: BLE001
            return ""
        time.sleep(0.02)
    selected = ""
    if changed:
        # данные приложения могут появиться в буфере чуть позже номера
        deadline = time.monotonic() + 0.35
        while time.monotonic() < deadline:
            selected = _clipboard_text().strip()
            if selected and selected != backup.strip():
                break
            time.sleep(0.04)
    if backup:
        _mark_self_clipboard()
        _clipboard_set(backup)
    return selected if selected and selected != backup.strip() else ""


def _mark_self_clipboard() -> None:
    try:
        from nemus.core import live_translate

        live_translate.mark_self_clipboard()
    except Exception:  # noqa: BLE001
        pass


def selected_or_clipboard_text() -> str:
    """Выделенный текст для перевода (буфер обмена не берётся).

    Порядок: выделенный текст (UIA) → синее выделение (OCR) → Ctrl+C.
    Сам буфер не переводится: если выделения нет, текст не берётся.
    OCR всего окна здесь не берётся: для перевода окна есть отдельный путь
    блоками с координатами (``translate_selection_or_window``).
    """
    if _WINDOWS:
        # выделенный текст из активного окна (точный, без OCR)
        try:
            from nemus.core import uia

            text = uia.selected_text()
            if text:
                return text
        except Exception:  # noqa: BLE001
            pass
        text = _screen_ocr("selected_text")
        if text:
            return text
    backup = _clipboard_text()
    selected = _copy_selection(backup)
    if selected:
        return selected
    return ""


def translate_selection_or_window(target: str = "auto") -> bool:
    """Что переводить по горячей клавише: выделение или окно.

    Если есть выделенный текст — показывает его карточкой (буфер обмена не
    берётся). Если выделения нет и включён игровой режим — читает окно под
    курсором блоками и ставит перевод поверх каждого блока.
    """
    from nemus.core import live_translate

    text = selected_or_clipboard_text()
    if text:
        live_translate.publish(text, target, force=True)
        return True
    in_game = False
    try:
        from nemus.core import game_mode

        in_game = game_mode.is_active()
    except Exception:  # noqa: BLE001
        pass
    if not in_game or not _WINDOWS:
        return False
    try:
        from nemus.core import ocr

        ocr_langs = None
        try:
            from nemus.config import load_config

            cfg_tr = load_config().translate
            if not getattr(cfg_tr, "game_mode", True):
                return False
            ocr_langs = list(cfg_tr.ocr_langs or [])
        except Exception:  # noqa: BLE001
            pass
        hwnd = ocr.hwnd_at_cursor()
        blocks, sig = ocr.window_blocks_and_sig(hwnd, langs=ocr_langs)
    except Exception:  # noqa: BLE001
        return False
    if not blocks:
        return False
    live_translate.publish_blocks(blocks, target, hwnd, sig)
    return True


def _screen_ocr(func_name: str) -> str:
    try:
        from nemus.core import ocr

        return getattr(ocr, func_name)() or ""
    except Exception:  # noqa: BLE001
        return ""


def open_translator_popup(text: str = "", target: str = "auto") -> bool:
    """Показывает текст в единственном окне переводчика."""
    try:
        from nemus.core import live_translate

        live_translate.publish(text, target, force=True)
        return True
    except Exception:  # noqa: BLE001
        return False


__all__ = [
    "can_refine",
    "has_cyrillic",
    "is_prose_line",
    "looks_like_path",
    "open_translator_popup",
    "pick_target",
    "prepare_source",
    "refine_translation",
    "selected_or_clipboard_text",
    "short_preview",
    "split_for_translation",
    "translate",
    "translate_selection_or_window",
]
