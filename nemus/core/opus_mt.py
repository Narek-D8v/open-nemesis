"""Локальный офлайн-переводчик OPUS-MT (CTranslate2 + int8) для пары en ↔ ru.

Модели лежат в ``data/models/opus-mt/<en-ru|ru-en>``. Загрузка ленивая:
первый запрос поднимает модель за ~0.5 с, дальше перевод строки занимает
десятки миллисекунд без сети. Для остальных языков и сложных случаев
переводчик продолжает использовать Google (gtx).

Перед переводом пути, ссылки, имена файлов, переменные и код заменяются
на маркеры ``__KEEP_n__`` и возвращаются на место после перевода.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2] / "data" / "models" / "opus-mt"

_CYRILLIC = re.compile(r"[А-Яа-яЁё]")
_LATIN = re.compile(r"[A-Za-z]")
#: армянский, иврит, арабский, CJK и корейский — их OPUS-MT не берёт, идём в gtx
_OTHER_SCRIPT = re.compile(
    r"[\u0530-\u058F\u0590-\u05FF\u0600-\u06FF\u4E00-\u9FFF\u3040-\u30FF\uAC00-\uD7AF]"
)

_CODE_RE = re.compile(
    r"https?://[^\s]+"
    r"|(?:[A-Za-z]:[\\/]|\\\\|~?\.{0,2}/)[^\s,;:!?)\u00bb\"']+"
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

_models: dict[str, tuple[Any, Any]] = {}
_lock = threading.Lock()


def _pair_for(text: str, target: str) -> str:
    """Пара перевода для текста: en-ru, ru-en или пусто (не наш случай)."""
    target = (target or "").strip().lower()
    raw = text or ""
    if _OTHER_SCRIPT.search(raw):
        return ""
    has_cyr = bool(_CYRILLIC.search(raw))
    if target == "ru" and not has_cyr and _LATIN.search(raw):
        return "en-ru"
    if target == "en" and has_cyr:
        return "ru-en"
    return ""


def _protect(text: str) -> tuple[str, list[str]]:
    tokens: list[str] = []

    def repl(match: re.Match[str]) -> str:
        tokens.append(match.group(0))
        return f" __KEEP_{len(tokens) - 1}__ "

    return _CODE_RE.sub(repl, text), tokens


def _restore(text: str, tokens: list[str]) -> str | None:
    """Возвращает вставки. None — если хотя бы один маркер потерялся."""
    for index, token in enumerate(tokens):
        pattern = re.compile(
            r"(?<![A-Za-z0-9])(?:_{1,3}\s*)?K\s*E\s*E\s*P\s*_?\s*"
            + str(index)
            + r"\s*_{1,3}(?![A-Za-z0-9])",
            re.IGNORECASE,
        )
        text, count = pattern.subn(lambda _m, t=token: t, text)
        if count == 0:
            return None
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"[ \t]+([,.!?;:])", r"\1", text)
    return text


def _load(pair: str) -> tuple[Any, Any, Any]:
    """Загружает SentencePiece и CTranslate2 без тяжёлого transformers."""
    with _lock:
        cached = _models.get(pair)
        if cached is not None:
            return cached
        model_dir = _ROOT / pair
        if not (model_dir / "model.bin").is_file():
            raise FileNotFoundError(f"нет модели OPUS-MT: {model_dir}")
        import sentencepiece as spm
        from ctranslate2 import Translator

        source_spm = spm.SentencePieceProcessor(
            model_file=str(model_dir / "source.spm")
        )
        target_spm = spm.SentencePieceProcessor(
            model_file=str(model_dir / "target.spm")
        )
        translator = Translator(
            str(model_dir),
            device="cpu",
            compute_type="int8",
            inter_threads=2,
            intra_threads=4,
        )
        _models[pair] = (source_spm, target_spm, translator)
        return source_spm, target_spm, translator


#: граница предложения: знак конца + пробел + заглавная буква/кавычка/скобка
_SENT_SPLIT = re.compile(
    r"(?<=[.!?…])\s+(?=[A-ZА-ЯЁ\u0531-\u0556\"«“('\[])"
)


def _split_words(text: str, limit: int) -> list[str]:
    """Режет длинное предложение по словам на куски не длиннее limit."""
    if len(text) <= limit:
        return [text]
    result: list[str] = []
    current = ""
    for word in text.split():
        if current and len(current) + 1 + len(word) > limit:
            result.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    if current:
        result.append(current)
    return result or [text[:limit]]


def _split_line(line: str, limit: int = 400) -> list[str]:
    """Делит строку на предложения: OPUS-MT теряет хвост длинной строки."""
    result: list[str] = []
    for sentence in _SENT_SPLIT.split(line):
        sentence = sentence.strip()
        if not sentence:
            continue
        result.extend(_split_words(sentence, limit))
    return result or [line[:limit]]


def translate_pair(text: str, target: str) -> str | None:
    """Переводит текст локально, если это пара en↔ru. None — не смог."""
    raw = (text or "").strip()
    if not raw:
        return None
    pair = _pair_for(raw, target)
    if not pair:
        return None
    try:
        source_spm, target_spm, translator = _load(pair)
    except Exception:  # noqa: BLE001
        return None
    lines = raw.split("\n")
    jobs: list[tuple[int, int, str, list[str]]] = []
    pieces: list[list[str]] = []
    for line_no, line in enumerate(lines):
        if not line.strip():
            continue
        for part_no, part in enumerate(_split_line(line.strip())):
            protected, tokens = _protect(part)
            pieces.append([line_no, part_no, protected, tokens])
            jobs.append(protected)
        # маркер границы строки не нужен: строки собираются по line_no
    if not jobs:
        return raw
    try:
        token_ids = [
            source_spm.encode(job, out_type=str) + ["</s>"] for job in jobs
        ]
        results = translator.translate_batch(
            token_ids,
            beam_size=2,
            max_batch_size=16,
            max_decoding_length=512,
            max_input_length=512,
        )
    except Exception:  # noqa: BLE001
        return None
    out_lines: dict[int, list[str]] = {}
    for info, result in zip(pieces, results):
        line_no, _part_no, _protected, tokens = info
        try:
            hypothesis = result.hypotheses[0]
            translated = target_spm.decode_pieces(hypothesis)
        except Exception:  # noqa: BLE001
            return None
        if not translated.strip():
            return None
        restored = _restore(translated.strip(), tokens)
        if restored is None:
            return None
        out_lines.setdefault(line_no, []).append(restored)
    rebuilt: list[str] = []
    for line_no, line in enumerate(lines):
        if line_no in out_lines:
            rebuilt.append(" ".join(out_lines[line_no]))
        else:
            rebuilt.append(line)
    return "\n".join(rebuilt)


__all__ = ["translate_pair"]
