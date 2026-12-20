"""Централизованное логирование на базе loguru.

Все сообщения (включая трейсбеки) проходят через ``redact_secrets``: тексты
ошибок сетевых библиотек содержат заголовки запросов с API-ключами, и в лог
они не должны попадать. loguru подставляет трейсбек в ``{exception}`` уже
после фильтров, поэтому исключение рендерится в фильтре, маскируется и
подкладывается в сообщение — иначе маскировать было бы нечего.
"""

from __future__ import annotations

import logging
import re
import sys
import traceback
from pathlib import Path
from typing import Any

from loguru import logger

from nemus.utils.redact import redact_secrets

_configured = False

#: стандартная строка python-telegram-bot при сбое опроса Telegram
_POLLING_ERROR_MESSAGE = "Exception happened while polling for updates."
#: временные сетевые сбои: DNS/таймаут/обрыв; лечить патчем нечего
_TRANSIENT_NETWORK_RE = re.compile(
    r"getaddrinfo failed|temporary failure in name resolution|"
    r"name or service not known|all connection attempts failed|"
    r"\b(?:ConnectError|NetworkError|ReadTimeout|WriteTimeout|"
    r"ConnectTimeout|TimedOut|ServerDisconnectedError|RemoteProtocolError)"
    r"\b|connection (?:reset|refused)|timed out",
    re.IGNORECASE,
)


def is_transient_network_error(text: str) -> bool:
    """True для временных сетевых ошибок, которые проходят сами."""
    return bool(_TRANSIENT_NETWORK_RE.search(str(text or "")))


def is_polling_noise(text: str) -> bool:
    """True для строки о сбое polling Telegram (транзиентный шум)."""
    raw = str(text or "")
    return _POLLING_ERROR_MESSAGE in raw or is_transient_network_error(raw)


class _InterceptHandler(logging.Handler):
    """Переводит логи сторонних библиотек (telegram, httpx) в loguru.

    Без этого в ``pythonw`` у python-telegram-bot нет консоли, и ошибки
    polling'а/обработчиков уходили в никуда: в файл попадали только наши
    сообщения.
    """

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        try:
            message = record.getMessage()
            # Сбой polling из-за DNS/таймаута — не ERROR и не повод для
            # self-healing/автопилота: пишем короткий WARNING без трейсбека.
            if (
                record.levelno >= logging.ERROR
                and message.strip() == _POLLING_ERROR_MESSAGE
            ):
                cause = ""
                if record.exc_info and record.exc_info[1] is not None:
                    cause = (
                        f"{type(record.exc_info[1]).__name__}: "
                        f"{record.exc_info[1]}"
                    )
                if not cause or is_transient_network_error(cause):
                    first = cause.splitlines()[0][:240] if cause else message
                    logger.warning(f"Telegram polling: временный сетевой сбой — {first}")
                    return
            # Без depth: неверная глубина стека уронила бы сам обработчик,
            # и сообщение снова потерялось бы — важнее доставить его.
            logger.opt(exception=record.exc_info).log(level, message)
        except Exception:  # noqa: BLE001
            pass


def _bridge_stdlib(level: str) -> None:
    handler = _InterceptHandler()
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level.upper())
    # HTTP-клиенты на INFO пишут каждый запрос (в URL Telegram — токен),
    # поэтому им достаточно предупреждений и ошибок.
    levels = {
        "telegram": level.upper(),
        "httpx": "WARNING",
        "httpcore": "WARNING",
        "urllib3": "WARNING",
        "asyncio": "WARNING",
    }
    for name, lib_level in levels.items():
        lib = logging.getLogger(name)
        lib.handlers = [handler]
        lib.propagate = False
        lib.setLevel(lib_level)


_CONSOLE_FORMAT = (
    "<green>{time:HH:mm:ss}</green> | <level>{level: <7}</level> | "
    "<cyan>{name}</cyan> — <level>{message}</level>"
)


def _redact_record(record: Any) -> bool:
    """Маскирует секреты в сообщении и в трейсбеке исключения.

    Фильтр вызывается до форматирования, а трейсбек логурю рендерит из
    ``record['exception']`` позже, поэтому исключение раскрывается здесь
    заранее: рендерим, маскируем, кладём в сообщение и гасим ``exception``,
    чтобы второй синк не напечатал его без маскировки.
    """
    try:
        record["message"] = redact_secrets(str(record["message"]))
        exc = record.get("exception")
        if exc:
            exc_type, exc_value, exc_tb = exc
            text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
            record["message"] = f"{record['message']}\n{redact_secrets(text)}"
            record["exception"] = None
    except Exception:  # noqa: BLE001
        # логирование не должно падать ни при каких раскладах
        pass
    return True


def setup_logging(level: str = "INFO", log_file: str | None = None) -> None:
    """Настраивает вывод логов в консоль и (опционально) в файл."""
    global _configured
    if _configured:
        return

    logger.remove()
    if sys.stderr is not None:
        logger.add(
            sys.stderr,
            level=level.upper(),
            colorize=True,
            filter=_redact_record,
            format=_CONSOLE_FORMAT,
            backtrace=False,
            diagnose=False,
        )

    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        logger.add(
            str(path),
            level=level.upper(),
            rotation="5 MB",
            retention=5,
            encoding="utf-8",
            enqueue=True,
            filter=_redact_record,
            backtrace=True,
            diagnose=False,
        )

    _bridge_stdlib(level)
    _configured = True


# Пока setup_logging не вызван (скрипты, импорт модуля), loguru пишет в stderr
# своим обработчиком с diagnose=True — он печатает локальные переменные
# фреймов, то есть заголовки запросов с API-ключами. Ставим свой обработчик
# вместо него, чтобы маскирование действовало всегда.
if sys.stderr is not None:
    logger.remove()
    logger.add(
        sys.stderr,
        level="DEBUG",
        colorize=True,
        filter=_redact_record,
        format=_CONSOLE_FORMAT,
        backtrace=True,
        diagnose=False,
    )


__all__ = ["logger", "setup_logging"]
