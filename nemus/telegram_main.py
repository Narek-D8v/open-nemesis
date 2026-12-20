"""Headless-режим: только Telegram-бот, без окна и без PySide6.

Нужен, чтобы Немуся жила не на ноутбуке, а на постоянном хосте (VPS,
Raspberry Pi, старый мини-ПК, Termux). Запуск::

    python -m nemus --telegram [--config путь/к/config.yaml]

Бот поднимается long polling'ом, работает с тем же ядром инструментов, что и
GUI, и остаётся на связи, пока живёт процесс. В отличие от GUI-версии здесь
нет голосового ввода/экрана — только текстовые команды, файлы и то, что
умеют инструменты на этой машине.

Проверка перед запуском: ``telegram.enabled``, токен и хотя бы один ID в
``telegram.allowed_users``. Иначе бот не стартует — это защита от того,
чтобы команды на сервере принимал любой желающий.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

from nemus.config import Config, get_config, load_config
from nemus.core.factory import Core, build_core
from nemus.core.llm import warm_up
from nemus.core.telegram_bot import TelegramBot
from nemus.utils.avatar_state import ensure_process, stop_process, write_state
from nemus.utils.instance_lock import (
    acquire_headless_lock,
    gui_running,
    headless_running,
    release_headless_lock,
)
from nemus.utils.logger import logger, setup_logging

#: heartbeat для Docker healthcheck: обновляется, пока жив polling
HEALTH_FILE = "telegram.health"
HEALTH_MAX_AGE = 90.0

#: паузы между попытками запуска: 10, 20, 30, 60, 120, дальше каждые 300 с
RETRY_DELAYS = (10.0, 20.0, 30.0, 60.0, 120.0, 300.0)
#: сколько секунд Telegram может быть недоступен до полного перезапуска бота
RESTART_AFTER = 180.0
#: как часто пробовать поднять polling на месте, пока идёт простой
RECOVER_EVERY = 15.0
#: как часто проверять, отвечает ли Bot API (не только жив ли поток)
PING_EVERY = 60.0
#: как часто напоминать в логе о продолжающемся простое
NOTICE_EVERY = 30.0


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m nemus --telegram",
        description="Запуск Telegram-бота Немуси без графического интерфейса.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="путь к config.yaml (по умолчанию config/config.yaml)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="проверить конфигурацию и выйти",
    )
    parser.add_argument(
        "--health",
        action="store_true",
        help="проверить heartbeat работающего бота (для Docker healthcheck)",
    )
    parser.add_argument(
        "--no-voice",
        action="store_true",
        help="не слушать микрофон и слово активации в headless-режиме",
    )
    parser.add_argument(
        "--no-avatar",
        action="store_true",
        help="не показывать окно аватара в headless-режиме",
    )
    return parser.parse_args(argv)


def _health_path(config: Config) -> Path:
    """Файл рядом с базой: один том — один heartbeat."""
    return Path(config.memory.database).parent / HEALTH_FILE


def _write_health(path: Path) -> None:
    """Пишет метку времени атомарно, чтобы healthcheck не прочитал половину."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(str(time.time()), encoding="utf-8")
    os.replace(tmp, path)


def _health_ok(path: Path, max_age: float = HEALTH_MAX_AGE) -> bool:
    try:
        stamp = float(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    return 0 <= time.time() - stamp <= max_age


def _load(argv: list[str] | None) -> tuple[Config, argparse.Namespace]:
    args = _parse_args(argv)
    if args.config is None:
        from nemus.core.bootstrap import ensure_layout

        ensure_layout()
    config = load_config(args.config) if args.config else get_config()
    setup_logging(config.logging.level, config.logging.file)
    from nemus.core.diagnostics import log_startup_warnings

    log_startup_warnings(config)
    return config, args


def _validate(config: Config) -> str:
    """Возвращает текст ошибки конфигурации или пустую строку."""
    tg = config.telegram
    if not tg.enabled:
        return (
            "Telegram-бот выключен: включи telegram.enabled (в config.yaml "
            "или NEMUS_TELEGRAM__ENABLED=true)."
        )
    if not (tg.token or "").strip():
        return (
            "Не задан токен бота: telegram.token или "
            "NEMUS_TELEGRAM__TOKEN=... (токен от @BotFather)."
        )
    if not tg.allowed_users:
        return (
            "Не задан ни один ID пользователя: telegram.allowed_users или "
            "NEMUS_TELEGRAM__ALLOWED_USERS=123456789 (иначе бот не запустится)."
        )
    return ""


def _install_signals(stop: threading.Event) -> None:
    """Останавливает бота по Ctrl+C / SIGTERM (Docker stop, systemd)."""

    def _handler(signum: int, _frame: object) -> None:
        logger.info(f"Получен сигнал {signum} — останавливаю Telegram-бота.")
        stop.set()

    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError):
            # не главный поток или платформа без сигнала — не критично
            pass


def _retry_delay(attempt: int) -> float:
    """Пауза перед следующей попыткой: растёт до 5 минут и не бесконечна."""
    index = min(max(attempt, 1), len(RETRY_DELAYS)) - 1
    return RETRY_DELAYS[index]


def _start_bot_with_retry(bot: TelegramBot, stop: threading.Event) -> bool:
    """Запускает бота, повторяя попытки, пока Telegram не ответит.

    Telegram/DNS иногда отвечают дольше минуты, а сеть может пропасть на
    несколько минут. Раньше после трёх неудач процесс завершался, и демон
    оставался лежать до следующего входа в систему. Теперь пауза между
    попытками растёт до 5 минут, но попытки не заканчиваются, пока процесс
    не остановят вручную. ``False`` возвращается только при остановке.
    """
    attempt = 0
    while not stop.is_set():
        attempt += 1
        if bot.start(wait=True):
            if attempt > 1:
                logger.info(
                    f"Telegram: бот поднялся с попытки {attempt} после простоя."
                )
            return True
        if stop.is_set():
            return False
        delay = _retry_delay(attempt)
        logger.warning(
            f"Telegram: запуск не удался (попытка {attempt}) — "
            f"повтор через {int(delay)} с. Процесс не завершаю."
        )
        if stop.wait(delay):
            return False
        # После таймаута поток мог остаться в сетевом вызове. stop()
        # дожидается его и освобождает замок перед новой попыткой.
        try:
            bot.stop()
        except Exception:  # noqa: BLE001
            logger.exception(
                "Telegram: не удалось очистить состояние после неудачного старта"
            )
    return False


def _forward_module_event(bot: TelegramBot, event: Any) -> None:
    """Событие модуля → Telegram. Вызывается из потока шины модулей.

    В чат попадают только события, которые модуль явно перечислил в
    ``telegram_events``. Игровой чат/лог (``chat_events``) остаётся в файле
    модуля и в GUI, а не спамит в Telegram. Служебные события вроде
    ``memory_indexed`` тоже остаются в логе.
    """
    manager = getattr(getattr(bot, "core", None), "modules", None)
    if manager is None:
        return
    try:
        manifest = manager.manifest(str(getattr(event, "module_id", "")))
    except Exception:  # noqa: BLE001
        manifest = None
    if manifest is None or not manifest.agent.enabled:
        return
    if str(getattr(event, "name", "")) not in set(manifest.agent.telegram_events):
        return
    data = getattr(event, "data", {}) or {}
    text = str(data.get("text") or data.get("message") or "").strip()
    head = f"🔌 {event.module_id}: {event.name}"
    body = f"{head}\n{text[:500]}" if text else head
    if not bot.send_text(body, owner=True):
        logger.debug(
            f"Событие модуля {event.module_id} не отправлено в Telegram"
        )


def _avatar_allowed(config: Config, args: argparse.Namespace) -> bool:
    """Можно ли показывать окно аватара на этой машине."""
    if not config.avatar.enabled or args.no_avatar:
        return False
    if sys.platform != "win32" and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        logger.info("Аватар включён, но графического дисплея нет — пропускаю.")
        return False
    if importlib.util.find_spec("PySide6") is None:
        logger.warning("Аватар включён, но PySide6 не установлен.")
        return False
    return True


def _ensure_avatar(config: Config, args: argparse.Namespace) -> bool:
    """Поднимает отдельный процесс окна аватара (если ещё не запущен)."""
    if not _avatar_allowed(config, args):
        return False
    config_arg = str(args.config.resolve()) if args.config is not None else None
    try:
        ok = ensure_process(config_arg)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Аватар не запущен: {exc}")
        return False
    if not ok:
        logger.warning("Аватар не запущен.")
    return ok


def main(argv: list[str] | None = None) -> int:
    """Точка входа headless-бота. Возвращает код выхода процесса."""
    config, args = _load(argv)
    problem = _validate(config)
    if problem:
        logger.error(problem)
        return 2
    if args.check:
        logger.info(
            "Конфигурация бота в порядке: токен и {} ID пользователей заданы.",
            len(config.telegram.allowed_users),
        )
        return 0
    if args.health:
        path = _health_path(config)
        if _health_ok(path):
            logger.info("Heartbeat бота свежий — polling жив.")
            return 0
        logger.error(f"Нет свежего heartbeat ({path}) — бот не работает.")
        return 1

    # Аватар — отдельный процесс: поднимаем его сразу, даже если сам бот
    # уже запущен в другом экземпляре или открыт GUI.
    early_avatar = _ensure_avatar(config, args)
    if early_avatar:
        logger.info("Аватар запущен отдельным окном (демон).")

    # Если открыт GUI, headless не нужен: два ядра поднимают два экземпляра
    # игрового бота с одним ником, и они выкидывают друг друга из мира.
    gui_pid = gui_running()
    if gui_pid:
        logger.info(
            f"Открыт GUI (pid {gui_pid}) — headless-бот не запускается."
        )
        return 0
    other = headless_running()
    if other and other != os.getpid():
        logger.info(
            f"Headless-бот уже работает (pid {other}) — второй не нужен."
        )
        return 0

    logger.info("Запуск Telegram-бота без GUI…")
    core: Core | None = None
    bot: TelegramBot | None = None
    voice: Any = None
    avatar_on = False
    avatar_last_state = "idle"
    stop = threading.Event()

    def _avatar_send(state: str) -> None:
        """Пишет состояние персонажа в общий файл — его читает окно аватара."""
        nonlocal avatar_last_state
        avatar_last_state = str(state or "idle")
        if avatar_on:
            write_state(avatar_last_state)

    def _start_avatar() -> None:
        """Окно персонажа без GUI: если avatar.enabled в настройках."""
        nonlocal avatar_on
        if not _ensure_avatar(config, args):
            return
        avatar_on = True
        write_state(avatar_last_state)

        def _heartbeat() -> None:
            while not stop.wait(2.5):
                if avatar_on:
                    write_state(avatar_last_state)

        threading.Thread(
            target=_heartbeat, name="avatar-heartbeat", daemon=True
        ).start()
        if not early_avatar:
            logger.info("Аватар запущен отдельным окном (демон).")
    _install_signals(stop)
    acquire_headless_lock()

    def _watch_for_gui() -> None:
        """Уступает управление, как только открылось окно Немуси."""
        while not stop.wait(2.0):
            pid = gui_running()
            if not pid:
                continue
            logger.info(
                f"Открыт GUI (pid {pid}) — headless уступает управление "
                "и завершается, чтобы не дублировать игровой модуль."
            )
            stop.set()
            return

    threading.Thread(target=_watch_for_gui, name="gui-watch", daemon=True).start()
    try:
        # MCP не должен задерживать готовность polling: подключим в фоне.
        core = build_core(config, system_suffix="", mcp_async=True)
        # Импорт LiteLLM (~10 с) греем после сборки ядра: бот успевает
        # подняться, а первый запрос при необходимости дождётся импорта.
        threading.Thread(target=warm_up, name="llm-warmup", daemon=True).start()
        bot = TelegramBot(config, core)
        if not _start_bot_with_retry(bot, stop):
            if stop.is_set():
                return 0
            logger.error("Telegram-бот не запустился — смотри лог выше.")
            return 1
        if core.reminder is not None:
            # В headless-режиме напоминание должно прийти в Telegram, а не
            # потеряться: в GUI его показывает окно, здесь — сообщение бота.
            def _notify(text: str) -> None:
                if not bot.send_text(f"⏰ {text}", owner=True):
                    logger.error(
                        "Напоминание сработало, но отправить в Telegram не "
                        "удалось: бот не запущен или не известен чат."
                    )

            core.reminder.on_fire = _notify
        if core.modules is not None:
            core.modules.subscribe(
                lambda event: _forward_module_event(bot, event)
            )

        health = _health_path(config)
        try:
            _write_health(health)
        except OSError as exc:
            logger.warning(f"Не удалось записать heartbeat {health}: {exc}")

        _start_avatar()
        if config.voice.wake_word.enabled and config.voice.enabled and not args.no_voice:
            # Демон тоже слушает «Немуся» и другие слова активации: команда
            # уходит агенту, ответ озвучивается. Без микрофона просто
            # пишется предупреждение в лог, бот работает дальше.
            try:
                from nemus.voice.daemon import DaemonVoice

                voice = DaemonVoice(
                    config,
                    core,
                    on_reply=lambda text: bot.send_text(f"🎙 {text}", owner=True),
                    on_state=_avatar_send,
                )
                if not voice.start():
                    voice = None
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Голосовой режим демона не запущен: {exc}")
                voice = None

        logger.info("Telegram-бот работает. Ctrl+C — остановка.")
        down_since = 0.0
        next_recover = 0.0
        next_notice = 0.0
        api_ok = True
        last_ping = time.monotonic()
        while not stop.wait(5.0):
            now = time.monotonic()
            process_ok = bot.healthy
            if process_ok and now - last_ping >= PING_EVERY:
                last_ping = now
                api_ok = bot.ping()
                if not api_ok:
                    logger.warning(
                        "Telegram: Bot API не отвечает — проверяю ещё раз "
                        "перед перезапуском."
                    )

            if process_ok and api_ok:
                if down_since:
                    logger.info(
                        "Telegram: связь восстановлена после "
                        f"{now - down_since:.0f} с простоя."
                    )
                down_since = 0.0
                next_notice = 0.0
                try:
                    _write_health(health)
                except OSError as exc:
                    logger.warning(f"Не удалось обновить heartbeat {health}: {exc}")
                continue

            if not down_since:
                down_since = now
                next_recover = now
                next_notice = now + NOTICE_EVERY
                if process_ok:
                    # Штатное самовосстановление: кратковременный сбой сети
                    # не ошибка приложения (раньше автопилот присылал это
                    # в чат как «ошибка в логе»).
                    logger.warning(
                        "Telegram: Bot API не отвечает — держу процесс и "
                        "перезапущу бота, если простой затянется."
                    )
                else:
                    logger.error(
                        "Telegram: polling/поток бота не отвечает "
                        f"({bot.health_report()}) — держу процесс и восстанавливаю."
                    )

            down_for = now - down_since
            if down_for >= RESTART_AFTER:
                logger.warning(
                    f"Telegram: недоступен {down_for:.0f} с — перезапускаю бота."
                )
                try:
                    bot.stop()
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "Telegram: не удалось остановить бота перед перезапуском"
                    )
                if not _start_bot_with_retry(bot, stop):
                    return 0 if stop.is_set() else 1
                try:
                    _write_health(health)
                except OSError as exc:
                    logger.warning(f"Не удалось записать heartbeat {health}: {exc}")
                logger.info(
                    f"Telegram: бот снова работает после простоя {down_for:.0f} с."
                )
                down_since = 0.0
                next_notice = 0.0
                next_recover = 0.0
                api_ok = True
                last_ping = time.monotonic()
                continue

            if not process_ok and now >= next_recover:
                next_recover = now + RECOVER_EVERY
                if bot.recover_polling():
                    # Сеть при восстановлении ответила; следующий ping
                    # подтвердит это, а полный перезапуск не нужен.
                    api_ok = True
                    last_ping = time.monotonic()
                    logger.info(
                        "Telegram: polling восстановлен без перезапуска — "
                        "задача и бот продолжают работу."
                    )
                    # Таймер простоя не сбрасываем: если polling снова упадёт,
                    # полный перезапуск всё равно случится через 3 минуты.
                    # Сбросит его только подтверждённый bot.healthy выше.
                    continue

            if now >= next_notice:
                next_notice = now + NOTICE_EVERY
                logger.warning(
                    f"Telegram: недоступен {down_for:.0f} с — перезапуск через "
                    f"{RESTART_AFTER - down_for:.0f} с."
                )
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception:  # noqa: BLE001
        logger.exception("Headless-бот упал")
        return 1
    finally:
        if avatar_on:
            try:
                stop_process()
            except Exception:  # noqa: BLE001
                logger.exception("Не удалось остановить аватар")
        if bot is not None:
            try:
                bot.stop()
            except Exception:  # noqa: BLE001
                logger.exception("Не удалось остановить Telegram-бота")
        if voice is not None:
            try:
                voice.stop()
            except Exception:  # noqa: BLE001
                logger.exception("Не удалось остановить голос демона")
        if core is not None:
            if core.modules is not None:
                try:
                    core.modules.close()
                except Exception:  # noqa: BLE001
                    logger.exception("Не удалось остановить модули")
            try:
                core.llm.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                core.reminder.clear()
            except Exception:  # noqa: BLE001
                pass
            if core.mcp_manager is not None:
                try:
                    core.mcp_manager.close()
                except Exception:  # noqa: BLE001
                    pass
            if core.memory is not None:
                try:
                    core.memory.close()
                except Exception:  # noqa: BLE001
                    pass
            if core.telegram_memory is not None:
                try:
                    core.telegram_memory.close()
                except Exception:  # noqa: BLE001
                    pass
        try:
            _health_path(config).unlink(missing_ok=True)
        except OSError:
            pass
        release_headless_lock()
        logger.info("Headless-бот остановлен.")


if __name__ == "__main__":
    raise SystemExit(main())
