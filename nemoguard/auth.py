"""Пароль NemoGuard и код восстановления.

Пароль не хранится: только соль + PBKDF2-HMAC-SHA256 (600 000 итераций).
Запись целиком шифруется DPAPI (см. :mod:`nemoguard.store`).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from typing import Any

from . import store, totp

PBKDF2_ITERATIONS = 600_000
MIN_PASSWORD_LEN = 4

#: алфавит кода восстановления без похожих символов (0/O, 1/I/L)
_RECOVERY_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
_RECOVERY_GROUPS = 4
_RECOVERY_GROUP_LEN = 4


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _hash(value: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", value.encode("utf-8"), salt, iterations)


def _hash_record(value: str, salt: bytes, iterations: int = PBKDF2_ITERATIONS) -> dict[str, Any]:
    return {
        "salt": _b64(salt),
        "hash": _b64(_hash(value, salt, iterations)),
        "iterations": iterations,
    }


def _verify_record(value: str, record: dict[str, Any]) -> bool:
    try:
        salt = base64.b64decode(record["salt"])
        expected = base64.b64decode(record["hash"])
        iterations = int(record["iterations"])
    except (KeyError, TypeError, ValueError):
        return False
    got = _hash(value, salt, iterations)
    return hmac.compare_digest(got, expected)


def make_recovery_code() -> str:
    groups = []
    for _ in range(_RECOVERY_GROUPS):
        groups.append(
            "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(_RECOVERY_GROUP_LEN))
        )
    return "-".join(groups)


def normalize_recovery(code: str) -> str:
    """Код можно вводить с пробелами, дефисами и в нижнем регистре."""
    return "".join(ch for ch in (code or "").upper() if ch.isalnum())


#: незавершённая настройка (между показом QR и подтверждением кода)
_PENDING: dict[str, Any] = {}


def is_configured() -> bool:
    """Настроен ли NemoGuard: нужны и пароль, и ключ Google Authenticator."""
    record = store.load_secret()
    if not record or not record.get("password", {}).get("hash"):
        return False
    block = record.get("totp") or {}
    return bool(str(block.get("secret") or "").strip())


def prepare_setup(password: str) -> dict[str, str]:
    """Готовит пароль и ключ Google Authenticator, но ещё не сохраняет их.

    Возвращает ``{"recovery": ..., "totp_secret": ...}``. Пароль
    сохранится только после :func:`confirm_setup` с верным кодом из
    приложения — без Google Authenticator настройка не завершится.
    """
    password = (password or "").strip()
    if len(password) < MIN_PASSWORD_LEN:
        raise ValueError(f"Пароль слишком короткий: нужно минимум {MIN_PASSWORD_LEN} символа.")
    recovery = make_recovery_code()
    totp_secret = totp.generate_secret()
    _PENDING.clear()
    _PENDING.update(
        {
            "password": password,
            "recovery": recovery,
            "totp_secret": totp_secret,
        }
    )
    return {"recovery": recovery, "totp_secret": totp_secret}


def pending_setup() -> bool:
    """Есть ли незавершённая настройка, ждущая код из приложения."""
    return bool(_PENDING.get("password"))


def cancel_setup() -> None:
    """Забывает незавершённую настройку."""
    _PENDING.clear()


def confirm_setup(code: str) -> dict[str, str]:
    """Проверяет код из Google Authenticator и сохраняет пароль.

    Без верного кода ничего не сохраняется. Возвращает ``{"recovery": ...,
    "totp_secret": ...}`` — показать один раз.
    """
    secret = str(_PENDING.get("totp_secret") or "")
    password = str(_PENDING.get("password") or "")
    recovery = str(_PENDING.get("recovery") or "")
    if not secret or not password:
        raise ValueError("Сначала начни настройку пароля.")
    if not totp.verify(secret, code):
        # код мог прийти из уже добавленного в приложение ключа: если он
        # подходит к сохранённому ключу, оставляем этот ключ, а не новый
        saved = totp_secret()
        if saved and totp.verify(saved, code):
            secret = saved
        else:
            raise ValueError(
                "Код из Google Authenticator не подошёл. Добавь в приложение "
                "ключ с экрана и проверь время на телефоне."
            )
    record = {
        "version": 2,
        "password": _hash_record(password, os.urandom(16)),
        "recovery": _hash_record(normalize_recovery(recovery), os.urandom(16)),
        "totp": {"secret": secret},
    }
    store.save_secret(record)
    _PENDING.clear()
    store.audit("password_set")
    return {"recovery": recovery, "totp_secret": secret}


def configure(password: str, totp_code: str) -> dict[str, str]:
    """Одним вызовом: начать настройку и сразу подтвердить код."""
    prepare_setup(password)
    return confirm_setup(totp_code)


def verify_password(password: str) -> bool:
    record = store.load_secret()
    if not record:
        return False
    return _verify_record(password or "", record.get("password") or {})


def verify_recovery(code: str) -> bool:
    record = store.load_secret()
    if not record:
        return False
    normalized = normalize_recovery(code)
    if not normalized:
        return False
    return _verify_record(normalized, record.get("recovery") or {})


def totp_secret() -> str:
    """Секрет Google Authenticator из хранилища или пустая строка."""
    record = store.load_secret()
    if not record:
        return ""
    block = record.get("totp") or {}
    return str(block.get("secret") or "")


def verify_totp(code: str) -> bool:
    secret = totp_secret()
    if not secret:
        return False
    return totp.verify(secret, code)


def check_unlock(password: str, code: str = "") -> str:
    """Проверяет ввод на экране блокировки.

    Google Authenticator обязателен: нужен пароль и 6-значный код из
    приложения. Код восстановления в поле пароля остаётся запасным путём.
    Возвращает ``"password+totp"``, ``"recovery"`` или ``""``.
    """
    if not password:
        return ""
    if verify_recovery(password):
        return "recovery"
    if verify_password(password) and verify_totp(code):
        return "password+totp"
    return ""


__all__ = [
    "MIN_PASSWORD_LEN",
    "cancel_setup",
    "check_unlock",
    "confirm_setup",
    "configure",
    "is_configured",
    "make_recovery_code",
    "normalize_recovery",
    "pending_setup",
    "prepare_setup",
    "totp_secret",
    "verify_password",
    "verify_recovery",
    "verify_totp",
]
