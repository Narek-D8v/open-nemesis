"""Удаление секретов из текста (сообщений об ошибках, логов, GUI).

Ошибки сетевых библиотек (``websockets``, ``httpx``) иногда содержат URL и
заголовки целиком, включая ``?key=...`` или ``Bearer ...``. Такие строки
не должны попадать ни в лог, ни в интерфейс.

``redact_outgoing`` дополнительно вычищает из исходящего текста ключи
провайдеров, OTP-коды, пароли и номера банковских карт — это применяется к
тому, что уходит в облачную LLM.
"""

from __future__ import annotations

import os
import re
from typing import Any

#: значения query-параметров с ключами/токенами
_QUERY_SECRET = re.compile(
    r"([?&](?:key|api_key|apikey|access_token|token|client_secret)=)([^&\s'\"<>]+)",
    re.IGNORECASE,
)
#: заголовки вида ``Authorization: Bearer <token>`` / ``x-goog-api-key: <key>``,
#: а также запись в словаре ``'x-goog-api-key': '<key>'`` (так их печатает
#: traceback Python 3.13 / loguru в локальных переменных фреймов)
_HEADER_SECRET = re.compile(
    r"((?:authorization|x-goog-api-key|api-key|x-api-key)['\"]?\s*[:=]\s*['\"]?)"
    r"(?:bearer\s+)?([^\s'\"<>,;}]+)",
    re.IGNORECASE,
)
#: известные форматы ключей провайдеров
_PROVIDER_KEY = re.compile(
    r"(AIza[0-9A-Za-z_\-]{10,}|sk-[A-Za-z0-9_\-]{10,}|"
    r"ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{12,})"
)

#: Telegram Bot API передаёт токен прямо в пути URL: /bot<id>:<secret>/...
_TELEGRAM_TOKEN = re.compile(r"\b(bot)?\d{5,}:[A-Za-z0-9_-]{20,}\b")

_MASK = "***"

# --- вычистка исходящих данных перед отправкой в облачную модель -----------
#: ключи провайдеров разных сервисов (дополняет _PROVIDER_KEY)
_CLOUD_KEY = re.compile(
    r"(?:nvapi-[A-Za-z0-9_\-]{10,}|sk-or-v1-[A-Za-z0-9_\-]{10,}|"
    r"sk-ant-[A-Za-z0-9_\-]{10,}|gsk_[A-Za-z0-9]{10,}|hf_[A-Za-z0-9]{10,}|"
    r"xai-[A-Za-z0-9]{10,}|r8_[A-Za-z0-9]{10,}|pplx-[A-Za-z0-9]{10,}|"
    r"rm-[A-Za-z0-9_\-]{16,}|rk_[A-Za-z0-9_\-]{10,}|pk_[A-Za-z0-9_\-]{10,}|"
    r"xox[abprs]-[A-Za-z0-9\-]{10,}|gh[opush]_[A-Za-z0-9_]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16})"
)
#: приватный ключ (PEM): строки от BEGIN до END
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|$)",
    re.S,
)
#: JWT-токен: три base64-сегмента через точку
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
#: переменные окружения с секретами: их точные значения тоже скрываем
_SECRET_ENV_WORDS = ("KEY", "TOKEN", "PASSWORD", "SECRET", "CREDENTIAL")
#: текстовое значение похоже на пароль/PIN/CVV рядом со словом-подсказкой
_SECRET_LABELS = (
    r"пароль|password|passwd|pwd|passcode|секрет\w*|secret|"
    r"токен|token|api[ _-]?key|ключ|pin|пин|cvv|cvc"
)
#: номер банковской карты: 13-19 цифр, можно с пробелами/дефисами
_CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
#: код подтверждения рядом со словом-подсказкой
_OTP_RE = re.compile(
    r"(?i)\b(код\w*|code|otp|пароль|пин|pin|подтвержд\w*|verification)\b"
    r"(?:\s+\w+){0,2}"
    r"(?:\s*[:=—-]\s*|\s+)(\d{3}[ -]?\d{3}|\d{4,8})(?!\d)"
)
#: пароль/токен после слова-подсказки и разделителя
_PASSWORD_RE = re.compile(
    r"(?i)\b" + _SECRET_LABELS +
    r"(\s*[:=—-]\s*|\s+)([^\s,;\"'<>]{4,})"
)


def _luhn_ok(digits: str) -> bool:
    total = 0
    parity = len(digits) % 2
    for i, ch in enumerate(digits):
        d = ord(ch) - 48
        if i % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _env_secret_values() -> list[str]:
    """Точные значения секретных переменных окружения (длинные — первыми)."""
    try:
        values = {
            value.strip()
            for name, value in os.environ.items()
            if any(word in name.upper() for word in _SECRET_ENV_WORDS)
            and len(value.strip()) >= 8
        }
        return sorted(values, key=len, reverse=True)
    except Exception:  # noqa: BLE001
        return []


def _mask_otp(match: re.Match[str]) -> str:
    whole = match.group(0)
    return whole[: whole.rfind(match.group(2))] + "[код скрыт]"


def _mask_password(match: re.Match[str]) -> str:
    return f"{match.group(1)}{match.group(2)}[скрыто]"


def _mask_card(match: re.Match[str]) -> str:
    digits = re.sub(r"\D", "", match.group(0))
    if 13 <= len(digits) <= 19 and _luhn_ok(digits):
        return "[номер карты скрыт]"
    return match.group(0)


def redact_secrets(text: str) -> str:
    """Возвращает текст, в котором секреты заменены на ``***``."""
    if not text:
        return text
    text = _QUERY_SECRET.sub(r"\1" + _MASK, text)
    text = _HEADER_SECRET.sub(r"\1" + _MASK, text)
    text = _PROVIDER_KEY.sub(_MASK, text)
    text = _TELEGRAM_TOKEN.sub(
        lambda match: ("bot" if match.group(1) else "") + _MASK, text
    )
    return text


def redact_outgoing(text: str) -> str:
    """Вычищает из текста ключи, OTP, пароли и номера карт.

    Вызывается для того, что уходит в облачную LLM: модель не должна
    получать секреты, даже если они попали в историю, заметки или файл.
    """
    if not text:
        return text
    for value in _env_secret_values():
        text = text.replace(value, _MASK)
    text = redact_secrets(text)
    text = _PRIVATE_KEY_RE.sub(_MASK, text)
    text = _JWT_RE.sub(_MASK, text)
    text = _CLOUD_KEY.sub(_MASK, text)
    text = _CARD_RE.sub(_mask_card, text)
    text = _PASSWORD_RE.sub(_mask_password, text)
    text = _OTP_RE.sub(_mask_otp, text)
    return text


def looks_like_card_number(text: str) -> bool:
    """True, если строка похожа на номер банковской карты (Луна)."""
    raw = (text or "").strip()
    if not raw or len(raw) > 32:
        return False
    if re.sub(r"[\d\s\-]", "", raw):
        return False
    digits = re.sub(r"\D", "", raw)
    return 13 <= len(digits) <= 19 and _luhn_ok(digits)


def redact_payload(value: Any) -> Any:
    """Рекурсивно вычищает все строки в структуре (payload для LLM)."""
    if isinstance(value, str):
        return redact_outgoing(value)
    if isinstance(value, list):
        return [redact_payload(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_payload(item) for item in value)
    if isinstance(value, dict):
        return {key: redact_payload(item) for key, item in value.items()}
    return value


__all__ = [
    "redact_secrets",
    "redact_outgoing",
    "redact_payload",
    "looks_like_card_number",
]
