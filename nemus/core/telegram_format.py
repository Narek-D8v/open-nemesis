"""Форматирование ответов для Telegram: Markdown → HTML.

Telegram понимает ограниченный набор HTML-тегов, поэтому ответ модели
переводится в них: ``**жирный**`` → ``<b>``, ``> цитата`` → ``<blockquote>``,
`` `код` `` → ``<code>``, ``` ```блок``` ``` → ``<pre>``, ``||тайна||`` →
``<tg-spoiler>``, ``[текст](url)`` → ``<a>``. Всё остальное экранируется,
чтобы модель не сломала сообщение случайным ``<`` или ``&``.

Длинный ответ режется на части заранее, до форматирования: так теги не
разрываются между сообщениями.
"""

from __future__ import annotations

import html
import re

#: предел одного сообщения Telegram
TEXT_LIMIT = 4000
#: с запасом под HTML-теги исходный кусок берём короче
CHUNK_LIMIT = 3200

_FENCE = re.compile(r"```([^\n`]*)\n(.*?)```", re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_PLACEHOLDER = re.compile(r"\x00(\d+)\x00")
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_BOLD = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_UNDERLINE = re.compile(r"(?<!_)__(?!_)(.+?)(?<!_)__(?!_)", re.DOTALL)
_STRIKE = re.compile(r"~~(.+?)~~", re.DOTALL)
_SPOILER = re.compile(r"\|\|(.+?)\|\|", re.DOTALL)
_ITALIC_STAR = re.compile(r"(?<!\*)\*(?!\*)([^*\n]+?)(?<!\*)\*(?!\*)")
_ITALIC_UNDER = re.compile(r"(?<![\w_])_([^_\n]+?)_(?![\w_])")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*$", re.MULTILINE)
_TABLE_LINE = re.compile(r"^\s*\|.*\|\s*$")

#: LaTeX-команды, которые в Telegram лучше показать обычным текстом
_LATEX_SYMBOLS = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ",
    "epsilon": "ε", "varepsilon": "ε", "zeta": "ζ", "eta": "η",
    "theta": "θ", "vartheta": "ϑ", "iota": "ι", "kappa": "κ",
    "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ", "pi": "π",
    "rho": "ρ", "sigma": "σ", "tau": "τ", "upsilon": "υ",
    "phi": "φ", "varphi": "φ", "chi": "χ", "psi": "ψ",
    "omega": "ω", "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ",
    "Lambda": "Λ", "Pi": "Π", "Sigma": "Σ", "Phi": "Φ",
    "Psi": "Ψ", "Omega": "Ω",
    "pm": "±", "mp": "∓", "times": "×", "cdot": "·",
    "div": "÷", "le": "≤", "leq": "≤", "ge": "≥", "geq": "≥",
    "ne": "≠", "neq": "≠", "approx": "≈", "equiv": "≡",
    "infty": "∞", "degree": "°", "circ": "°", "to": "→",
    "rightarrow": "→", "leftarrow": "←", "Rightarrow": "⇒",
    "Leftarrow": "⇐", "leftrightarrow": "↔", "sum": "∑",
    "prod": "∏", "int": "∫", "partial": "∂", "nabla": "∇",
    "in": "∈", "notin": "∉", "subset": "⊂", "cup": "∪",
    "cap": "∩", "forall": "∀", "exists": "∃", "emptyset": "∅",
    "angle": "∠", "triangle": "△", "perp": "⊥", "parallel": "∥",
    "ldots": "…", "dots": "…", "quad": " ", "qquad": "  ",
    "sin": "sin", "cos": "cos", "tan": "tan", "tg": "tg",
    "cot": "cot", "ctg": "ctg", "sec": "sec", "csc": "csc",
    "arcsin": "arcsin", "arccos": "arccos", "arctan": "arctan",
    "sinh": "sinh", "cosh": "cosh", "tanh": "tanh",
    "log": "log", "ln": "ln", "lg": "lg", "exp": "exp",
    "lim": "lim", "max": "max", "min": "min", "det": "det",
    "gcd": "gcd",
}
_LATEX_WRAPPERS = {
    "operatorname", "mathrm", "mathbf", "mathit", "mathsf",
    "mathtt", "text", "textnormal", "mathcal", "mathbb", "boldsymbol",
}
_LATEX_SPACES = {",", ";", ":", "!", " "}
_SUPERSCRIPT = str.maketrans(
    "0123456789+-=()n", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿ"
)
_SUBSCRIPT = str.maketrans("0123456789+-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎")


def _read_group(text: str, pos: int) -> tuple[str | None, int]:
    """Читает ``{...}`` с вложенными скобками; возвращает содержимое и позицию."""
    index = pos
    while index < len(text) and text[index].isspace():
        index += 1
    if index >= len(text) or text[index] != "{":
        return None, pos
    depth = 0
    for end in range(index, len(text)):
        char = text[end]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[index + 1 : end], end + 1
    return None, pos


def _read_arg(text: str, pos: int) -> tuple[str, int]:
    """Аргумент после ``^``/``_``: группа, команда или один символ."""
    index = pos
    while index < len(text) and text[index].isspace():
        index += 1
    if index >= len(text):
        return "", index
    if text[index] == "{":
        body, end = _read_group(text, index)
        if body is not None:
            return body, end
    if text[index] == "\\":
        match = re.match(r"\\([A-Za-z]+)", text[index:])
        if match:
            name = match.group(1)
            return _LATEX_SYMBOLS.get(name, name), index + len(match.group(0))
    return text[index], index + 1


def _is_wrapped(body: str) -> bool:
    """Вся строка уже в одной паре скобок: ``(a + b)``."""
    if len(body) < 2 or not (body.startswith("(") and body.endswith(")")):
        return False
    depth = 0
    for index, char in enumerate(body):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0 and index != len(body) - 1:
                return False
    return depth == 0


def _wrap_math(expr: str) -> str:
    body = expr.strip()
    if not body or _is_wrapped(body) or body.startswith("√("):
        return body
    if re.search(r"[+−-]|\s", body):
        return f"({body})"
    return body


def _latex_plain(text: str) -> str:
    """Переводит математику LaTeX в читаемый Unicode-текст."""
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\":
            match = re.match(r"\\([A-Za-z]+)", text[index:])
            if match:
                name = match.group(1)
                index += len(match.group(0))
                if name in ("frac", "dfrac", "tfrac"):
                    numerator, end = _read_group(text, index)
                    denominator, end2 = _read_group(text, end)
                    if numerator is not None and denominator is not None:
                        out.append(
                            f"({_wrap_math(_latex_plain(numerator))}/"
                            f"{_wrap_math(_latex_plain(denominator))})"
                        )
                        index = end2
                        continue
                elif name == "sqrt":
                    root = "√"
                    if index < len(text) and text[index] == "[":
                        close = text.find("]", index)
                        if close > index:
                            degree = text[index + 1 : close].strip()
                            index = close + 1
                            if degree == "3":
                                root = "∛"
                            elif degree == "4":
                                root = "∜"
                    body, end = _read_group(text, index)
                    if body is not None:
                        inner = _latex_plain(body)
                        out.append(
                            f"{root}{inner}" if _is_wrapped(inner) else f"{root}({inner})"
                        )
                        index = end
                        continue
                elif name in _LATEX_WRAPPERS:
                    body, end = _read_group(text, index)
                    if body is not None:
                        out.append(_latex_plain(body))
                        index = end
                        continue
                elif name in ("left", "right", "big", "Big", "bigl", "bigr"):
                    continue
                elif name in ("begin", "end"):
                    _body, end = _read_group(text, index)
                    index = end if _body is not None else index
                    continue
                elif name in _LATEX_SYMBOLS:
                    out.append(_LATEX_SYMBOLS[name])
                    continue
                else:
                    out.append(name)
                    continue
            if index + 1 < len(text):
                escaped = text[index + 1]
                out.append("\n" if escaped == "\\" else escaped)
                index += 2
                continue
        if char in "^_":
            body, end = _read_arg(text, index + 1)
            body = body.strip()
            if char == "^" and body in ("circ", "°"):
                out.append("°")
            elif char == "^":
                converted = body.translate(_SUPERSCRIPT)
                out.append(converted if converted != body else f"^({body})")
            else:
                converted = body.translate(_SUBSCRIPT)
                out.append(converted if converted != body else f"_({body})")
            index = end
            continue
        if char in "{}":
            index += 1
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _mathy(body: str) -> bool:
    """Похоже ли содержимое ``$...$`` на формулу, а не на цену."""
    return bool(re.search(r"\\[A-Za-z]|[\^_{}=]", body))


def _tidy_math(text: str) -> str:
    """Схлопывает лишние парные скобки: ``sin((x))`` → ``sin(x)``."""
    previous = None
    result = text
    while previous != result:
        previous = result
        result = re.sub(r"\(\(([^()]*)\)\)", r"(\1)", result)
    return result


def latex_to_text(text: str) -> str:
    """Убирает LaTeX-разметку из ответа, оставляя формулы читаемыми."""
    if not text or ("$" not in text and "\\(" not in text and "\\[" not in text):
        return text or ""
    result = re.sub(
        r"\$\$(.+?)\$\$",
        lambda match: _latex_plain(match.group(1)),
        text,
        flags=re.DOTALL,
    )
    result = re.sub(
        r"\\\[(.+?)\\\]",
        lambda match: _latex_plain(match.group(1)),
        result,
        flags=re.DOTALL,
    )
    result = re.sub(
        r"\\\((.+?)\\\)",
        lambda match: _latex_plain(match.group(1)),
        result,
        flags=re.DOTALL,
    )
    result = re.sub(
        r"(?<!\\)\$([^$\n]+?)\$",
        lambda match: (
            _latex_plain(match.group(1))
            if _mathy(match.group(1))
            else match.group(0)
        ),
        result,
    )
    return _tidy_math(result)


#: мусор, который модели иногда подмешивают в русский текст: иероглифическая
#: запятая посреди слова («зай、мёмся»), полноширинные знаки, невидимки
_STRAY_CHARS = {
    "\u3000": " ",
    "\u3001": "",
    "\u3002": "",
    "\u30fb": "",
    "\uff0c": "",
    "\uff01": "",
    "\uff1f": "",
    "\u200b": "",
    "\u200c": "",
    "\u200d": "",
    "\ufeff": "",
}


def clean_reply(text: str) -> str:
    """Убирает из ответа чужие знаки и лишние пробелы.

    Было: «На месте, Нар! Чем зай、мёмся?» — иероглифическая запятая внутри
    слова. Такие знаки не бывают осмысленными в русском ответе.
    """
    if not text:
        return text
    # str.translate ждёт коды символов, а не сами символы
    cleaned = text.translate({ord(ch): repl for ch, repl in _STRAY_CHARS.items()})
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    return cleaned.strip()


def utf16_len(text: str) -> int:
    """Длина в единицах UTF-16, как считает лимиты Telegram."""
    return len((text or "").encode("utf-16-le")) // 2


def _prefix_index(text: str, limit: int) -> int:
    """Индекс, до которого UTF-16-длина не превышает ``limit``."""
    total = 0
    for index, char in enumerate(text):
        total += 2 if ord(char) > 0xFFFF else 1
        if total > limit:
            return index
    return len(text)


def clip_utf16(text: str, limit: int) -> str:
    """Обрезает строку по UTF-16, не разрывая суррогатную пару."""
    raw = text or ""
    if utf16_len(raw) <= limit:
        return raw
    if limit <= 1:
        return ""
    return raw[: _prefix_index(raw, limit - 1)] + "…"


def split_message(text: str, limit: int = TEXT_LIMIT) -> list[str]:
    """Режет длинный текст на сообщения, не разрывая слова и строки."""
    text = (text or "").strip()
    if not text:
        return []
    if utf16_len(text) <= limit:
        return [text]
    chunks: list[str] = []
    rest = text
    while utf16_len(rest) > limit:
        cut_limit = max(1, _prefix_index(rest, limit))
        cut = rest.rfind("\n", 0, cut_limit)
        if cut < cut_limit // 2:
            cut = rest.rfind(" ", 0, cut_limit)
        if cut < cut_limit // 2:
            cut = cut_limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest:
        chunks.append(rest)
    return chunks


def _href(url: str) -> str:
    """URL для атрибута href: кавычки не должны закрыть тег.

    Текст к этому моменту уже экранирован, поэтому ``&`` повторно не трогаем.
    """
    return url.replace('"', "%22")


def _fence_html(match: re.Match[str]) -> str:
    lang = (match.group(1) or "").strip()
    # перевод строки перед закрывающими ``` — часть разметки, а не кода
    code = html.escape(match.group(2).rstrip("\n"), quote=False)
    cls = f' class="language-{html.escape(lang, quote=True)}"' if lang else ""
    return f"<pre><code{cls}>{code}</code></pre>"


def _blockquotes(text: str) -> str:
    """Строки ``&gt; …`` собирает в один Telegram-цитатный блок.

    Длинные цитаты свёрнуты: Bot API 10.3 показывает у них кнопку
    «развернуть», иначе лог или чужой текст занимают весь экран.
    """
    lines = text.split("\n")
    out: list[str] = []
    quoted: list[str] = []

    def flush() -> None:
        if quoted:
            content = "\n".join(quoted)
            tag = "blockquote expandable" if (
                len(quoted) >= 4 or len(content) >= 240
            ) else "blockquote"
            out.append(f"<{tag}>{content}</{tag.split()[0]}>")
            quoted.clear()

    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("&gt;"):
            content = stripped[len("&gt;") :]
            if content.startswith(" "):
                content = content[1:]
            quoted.append(content)
            continue
        flush()
        out.append(line)
    flush()
    return "\n".join(out)


def _tables(text: str) -> str:
    """Подряд идущие строки таблицы — моноширинным блоком (ровные столбцы)."""
    lines = text.split("\n")
    out: list[str] = []
    table: list[str] = []

    def flush() -> None:
        if len(table) >= 2:
            out.append("<pre>" + "\n".join(table) + "</pre>")
        else:
            out.extend(table)
        table.clear()

    for line in lines:
        if _TABLE_LINE.match(line):
            table.append(line)
            continue
        flush()
        out.append(line)
    flush()
    return "\n".join(out)


def to_html(text: str) -> str:
    """Переводит Markdown-ответ в HTML, который понимает Telegram."""
    if not text:
        return ""
    stash: list[str] = []

    def keep(fragment: str) -> str:
        stash.append(fragment)
        return f"\x00{len(stash) - 1}\x00"

    # код вынимаем до экранирования: внутри него разметка не работает
    prepared = _FENCE.sub(lambda m: keep(_fence_html(m)), text)
    prepared = _INLINE_CODE.sub(
        lambda m: keep(f"<code>{html.escape(m.group(1), quote=False)}</code>"),
        prepared,
    )
    # Telegram не понимает LaTeX: формулы переводим в обычный текст.
    prepared = latex_to_text(prepared)

    out = html.escape(prepared, quote=False)
    out = _LINK.sub(
        lambda m: f'<a href="{_href(m.group(2))}">{m.group(1)}</a>', out
    )
    out = _BOLD.sub(r"<b>\1</b>", out)
    out = _UNDERLINE.sub(r"<u>\1</u>", out)
    out = _STRIKE.sub(r"<s>\1</s>", out)
    out = _SPOILER.sub(r"<tg-spoiler>\1</tg-spoiler>", out)
    out = _ITALIC_STAR.sub(r"<i>\1</i>", out)
    out = _ITALIC_UNDER.sub(r"<i>\1</i>", out)
    out = _HEADING.sub(r"<b>\1</b>", out)
    out = _blockquotes(out)
    out = _tables(out)
    return _PLACEHOLDER.sub(lambda m: stash[int(m.group(1))], out)


def quote_excerpt(text: str, limit: int = 200) -> str:
    """Короткая цитата длинного запроса для reply_parameters.quote.

    Telegram сам показывает длинное сообщение заглушкой «Длинный запрос»;
    явная цитата (точная подстрока) возвращает в превью настоящий текст.
    Для коротких сообщений пустая строка: там цитата не нужна.
    """
    raw = text or ""
    if len(raw.strip()) <= 240:
        return ""
    cut = min(len(raw), max(1, limit))
    space = raw.rfind(" ", 0, cut)
    if space >= cut // 2:
        cut = space
    return raw[:cut]


def strip_html(text: str) -> str:
    """Убирает теги — запасной вариант, если Telegram не принял разметку."""
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def _escape_chunks(text: str, limit: int) -> list[str]:
    """Экранирует текст и режет его, не разрывая HTML-сущности.

    Нужен, когда после разметки кусок превышает лимит Telegram: отправить
    его можно только обычным текстом, но и тогда ``<`` и ``&`` должны
    остаться экранированными, иначе Telegram отвергнет HTML.
    """
    escaped = html.escape(latex_to_text(text), quote=False)
    chunks: list[str] = []
    rest = escaped
    while utf16_len(rest) > limit:
        cut = max(1, _prefix_index(rest, limit))
        # граница не должна попасть внутрь «&amp;»
        amp = rest.rfind("&", 0, cut)
        if amp > 0 and ";" not in rest[amp:cut]:
            cut = amp
        newline = rest.rfind("\n", 0, cut)
        if newline >= cut // 2:
            cut = newline
        chunks.append(rest[:cut])
        rest = rest[cut:].lstrip("\n")
    if rest:
        chunks.append(rest)
    return chunks


def html_chunks(text: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """Готовые HTML-сообщения: режем исходник, потом форматируем каждый кусок.

    Если после разметки кусок всё же длиннее лимита Telegram, отдаём его
    обычным текстом — лучше без форматирования, чем с оборванным тегом.
    Такой кусок всё равно экранируется: он уходит с ``parse_mode=HTML``.
    """
    chunks: list[str] = []
    for raw in split_message(text, limit=limit):
        formatted = to_html(raw)
        if utf16_len(formatted) <= TEXT_LIMIT:
            chunks.append(formatted)
        else:
            chunks.extend(_escape_chunks(raw, TEXT_LIMIT))
    return chunks


__all__ = [
    "CHUNK_LIMIT",
    "TEXT_LIMIT",
    "clip_utf16",
    "html_chunks",
    "latex_to_text",
    "quote_excerpt",
    "split_message",
    "strip_html",
    "to_html",
    "utf16_len",
]
