"""TOTP (RFC 6238) для Google Authenticator — без внешних библиотек.

Секрет — случайные 20 байт в base32. Вид кода: 6 цифр, шаг 30 с, SHA1
(стандарт Google Authenticator). Проверка принимает соседние шаги ±1,
чтобы небольшая рассинхронизация часов не мешала войти.

Честное ограничение: секрет хранится на этом же ноутбуке в DPAPI-хранилище
рядом с паролем. Тот, у кого есть полный доступ к твоей учётной записи
Windows, может его достать. Но случайный человек за ноутом — нет.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
from urllib.parse import quote

PERIOD = 30
DIGITS = 6
SKEW = 1


def generate_secret() -> str:
    """Новый секрет в base32 без «=» на конце."""
    return base64.b32encode(os.urandom(20)).decode("ascii").rstrip("=")


def _decode_secret(secret: str) -> bytes:
    clean = "".join(ch for ch in (secret or "").upper() if ch.isalnum())
    clean += "=" * (-len(clean) % 8)
    return base64.b32decode(clean, casefold=True)


def code_at(secret: str, counter: int, *, period: int = PERIOD, digits: int = DIGITS) -> str:
    """Код для номера шага (``int(time.time() // period)``)."""
    digest = hmac.new(
        _decode_secret(secret), int(counter).to_bytes(8, "big"), hashlib.sha1
    ).digest()
    offset = digest[-1] & 0x0F
    value = int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF
    return str(value % (10**digits)).zfill(digits)


def verify(
    secret: str,
    code: str,
    *,
    now: float | None = None,
    period: int = PERIOD,
    digits: int = DIGITS,
    skew: int = SKEW,
) -> bool:
    """Проверяет 6-значный код. Пробелы и дефисы в коде допустимы."""
    if not secret:
        return False
    clean = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(clean) != digits:
        return False
    stamp = time.time() if now is None else float(now)
    step = int(stamp // period)
    try:
        for delta in range(-skew, skew + 1):
            if hmac.compare_digest(code_at(secret, step + delta, period=period, digits=digits), clean):
                return True
    except (ValueError, TypeError):
        return False
    return False


def format_code(code: str) -> str:
    """Код как в Google Authenticator: ``123-456``. Лишние символы отбрасывает."""
    digits = "".join(ch for ch in str(code or "") if ch.isdigit())[:DIGITS]
    if len(digits) > 3:
        return digits[:3] + "-" + digits[3:]
    return digits


def pretty_secret(secret: str) -> str:
    """Ключ группами по 4 символа — удобно вводить в приложении вручную."""
    groups = [secret[i : i + 4] for i in range(0, len(secret), 4)]
    return " ".join(groups)


def provisioning_uri(secret: str, account: str = "laptop", issuer: str = "NemoGuard") -> str:
    """Ссылка ``otpauth://`` для ручного добавления или QR-генератора."""
    label = quote(f"{issuer}:{account}")
    return (
        f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}"
        f"&algorithm=SHA1&digits={DIGITS}&period={PERIOD}"
    )


__all__ = [
    "DIGITS",
    "PERIOD",
    "SKEW",
    "code_at",
    "format_code",
    "generate_secret",
    "pretty_secret",
    "provisioning_uri",
    "verify",
]
