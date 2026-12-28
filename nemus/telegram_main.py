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
import json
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
from nemus.utils.avatar_state import ensure_process, lock_pid, stop_process, write_state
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
#: код выхода «уступаю управление открытому GUI» (не ошибка, но и не «всё готово»)
EXIT_YIELD_TO_GUI = 3
#: паузы надзирателя между перезапусками упавшего демона
SUPERVISE_DELAYS = (2.0, 5.0, 10.0, 30.0, 60.0)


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
    parser.add_argument(
        "--supervise",
        action="store_true",
        help="держать демона живым: поднимать заново после сбоя и закрытия GUI",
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
    # Но не в игровом режиме: иначе аватар появляется при каждом старте.
    try:
        from nemus.core import game_mode as _gm_start

        _game_at_start = _gm_start.is_active()
    except Exception:  # noqa: BLE001
        _game_at_start = False
    early_avatar = False if _game_at_start else _ensure_avatar(config, args)
    if early_avatar:
        logger.info("Аватар запущен отдельным окном (демон).")

    # Если открыт GUI, headless не нужен: два ядра поднимают два экземпляра
    # игрового бота с одним ником, и они выкидывают друг друга из мира.
    gui_pid = gui_running()
    if gui_pid:
        logger.info(
            f"Открыт GUI (pid {gui_pid}) — headless-бот уступает управление."
        )
        return EXIT_YIELD_TO_GUI
    other = headless_running()
    if other and other != os.getpid():
        logger.info(
            f"Headless-бот уже работает (pid {other}) — второй не нужен."
        )
        return EXIT_YIELD_TO_GUI

    logger.info("Запуск Telegram-бота без GUI…")
    core: Core | None = None
    bot: TelegramBot | None = None
    voice: Any = None
    avatar_on = False
    avatar_last_state = "idle"
    stop = threading.Event()
    yielded_to_gui = {"value": False}

    def _avatar_send(state: str) -> None:
        """Пишет состояние персонажа в общий файл — его читает окно аватара."""
        nonlocal avatar_last_state
        avatar_last_state = str(state or "idle")
        if avatar_on:
            write_state(avatar_last_state)

    avatar_heartbeat = {"started": False}

    def _start_avatar() -> None:
        """Окно персонажа без GUI: если avatar.enabled в настройках."""
        nonlocal avatar_on
        if not _avatar_allowed(config, args):
            return
        # В игровом режиме окно не запускаем, но помним, что оно нужно:
        # при выключении режима аватар вернётся.
        try:
            from nemus.core import game_mode

            in_game = game_mode.is_active()
        except Exception:  # noqa: BLE001
            in_game = False
        if not in_game and not _ensure_avatar(config, args):
            return
        avatar_on = True
        write_state(avatar_last_state)

        def _heartbeat() -> None:
            while not stop.wait(2.5):
                if avatar_on:
                    write_state(avatar_last_state)

        if not avatar_heartbeat["started"]:
            avatar_heartbeat["started"] = True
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
            yielded_to_gui["value"] = True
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
        # быстрый путь команд-сценариев работает и без GUI: действия
        # подключаем к Telegram и голосу демона, планировщик запускаем
        scenario_engine = getattr(core, "scenarios", None)
        if scenario_engine is not None:
            from nemus.core import security as _security
            from nemus.core.permissions import Decision
            from nemus.core.scenarios import ScenarioActions

            def _scenario_notify(text: str) -> None:
                if not bot.send_text(f"▶ {text}", owner=True):
                    logger.info(f"Сценарий: уведомление не отправлено — {text}")

            def _scenario_speak(text: str) -> None:
                if voice is not None:
                    try:
                        voice._speak(text)
                    except Exception:  # noqa: BLE001
                        logger.debug("Сценарий: озвучка не удалась", exc_info=True)

            def _scenario_tool(name: str, args: dict[str, Any]) -> str:
                tool = core.registry.get(name)
                if tool is None:
                    raise ValueError(f"Инструмент '{name}' не найден.")
                blocked = _security.LAYER.blocked_reason(name, args)
                if blocked:
                    raise PermissionError(
                        f"запрещено политикой безопасности: {blocked}"
                    )
                decision = core.permissions.check(tool, args)
                if decision == Decision.DENY:
                    raise PermissionError(f"инструмент '{name}' запрещён политикой.")
                if decision == Decision.ASK:
                    # в headless нет окна подтверждения — не выполняем
                    raise PermissionError(
                        f"инструмент '{name}' требует подтверждения в GUI"
                    )
                result = core.registry.execute(name, args)
                content = str(getattr(result, "content", "") or "")
                if not getattr(result, "ok", True):
                    raise RuntimeError(
                        content or f"{name} завершился с ошибкой"
                    )
                return content

            scenario_engine.actions = ScenarioActions(
                notify=_scenario_notify,
                speak=_scenario_speak,
                run_tool=_scenario_tool,
            )
            if scenario_engine.enabled:
                scenario_engine.start()
        if not _start_bot_with_retry(bot, stop):
            if stop.is_set():
                return EXIT_YIELD_TO_GUI if yielded_to_gui["value"] else 0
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

        def _start_voice() -> None:
            """Поднимает фоновое прослушивание слова активации."""
            nonlocal voice
            if voice is not None:
                return
            if not (
                config.voice.wake_word.enabled and config.voice.enabled
                and not args.no_voice
            ):
                return
            # Демон тоже слушает «Немуся» и другие слова активации: команда
            # уходит агенту, ответ озвучивается. Без микрофона просто
            # пишется предупреждение в лог, бот работает дальше.
            try:
                from nemus.voice.daemon import DaemonVoice

                # ответы голосового демона озвучиваются, но не дублируются
                # в Telegram: чат не должен превращаться в ленту событий
                candidate = DaemonVoice(
                    config,
                    core,
                    on_state=_avatar_send,
                )
                if candidate.start():
                    voice = candidate
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Голосовой режим демона не запущен: {exc}")
                voice = None

        _start_voice()

        # --- игровой режим: тишина, ничего лишнего в фоне, буст игры
        from nemus.core import game_mode, hotkeys, translator

        game_cfg = config.game_mode
        game_stop = threading.Event()
        suspended = {"voice": False, "avatar": False, "services": False}
        # первый вызов watcher — это просто начальное состояние при старте,
        # о нём не сообщаем
        game_notify = {"ready": False}

        def _notify_owner(text: str) -> None:
            """Системное уведомление Windows (без Telegram — не засоряем чат)."""
            def _show() -> None:
                try:
                    from nemus.utils.system_notify import notify

                    notify("Немуся", text)
                except Exception:  # noqa: BLE001
                    logger.debug("Системное уведомление не показано")

            threading.Thread(
                target=_show, daemon=True, name="game-mode-notify"
            ).start()

        def _on_game_mode(enabled: bool) -> None:
            """Применяет игровой режим при его включении/выключении."""
            nonlocal voice, avatar_on
            if enabled:
                suspended["voice"] = voice is not None
                suspended["avatar"] = bool(game_cfg.stop_avatar and avatar_on)
                suspended["services"] = bool(bot.healthy)
                if voice is not None:
                    try:
                        voice.stop()
                    except Exception:  # noqa: BLE001
                        logger.exception("Игровой режим: голос не остановлен")
                    voice = None
                if suspended["avatar"]:
                    if avatar_on or lock_pid() is not None:
                        try:
                            stop_process()
                        except Exception:  # noqa: BLE001
                            logger.exception("Игровой режим: аватар не остановлен")
                    avatar_on = False
                if suspended["services"]:
                    try:
                        bot._stop_services()
                    except Exception:  # noqa: BLE001
                        logger.exception("Игровой режим: службы не остановлены")
            else:
                if suspended["avatar"]:
                    _start_avatar()
                if suspended["voice"]:
                    _start_voice()
                if suspended["services"]:
                    try:
                        bot._start_services()
                    except Exception:  # noqa: BLE001
                        logger.exception("Игровой режим: службы не запущены")
                suspended.update(voice=False, avatar=False, services=False)
            if game_cfg.boost:
                try:
                    game_mode.apply_boost(enabled)
                except Exception:  # noqa: BLE001
                    logger.exception("Игровой режим: буст не сработал")
            # Системное уведомление при любом переключении режима.
            if game_notify["ready"]:
                _notify_owner(
                    "Игровой режим "
                    + ("включён." if enabled else "выключен.")
                )
            else:
                game_notify["ready"] = True

        game_mode.run_watcher(_on_game_mode, game_stop)
        if game_cfg.boost:
            game_mode.run_boost_keeper(game_stop)

        def _hotkey_toggle_game() -> None:
            data = game_mode.toggle("hotkey")
            active = bool(data.get("enabled"))
            logger.info(
                "Горячая клавиша: игровой режим "
                + ("включён." if active else "выключен.")
            )

        tcfg = getattr(config, "translate", None)
        hotkey_translate = (
            getattr(tcfg, "hotkey", "") or game_cfg.translate_hotkey
            if tcfg is not None
            else game_cfg.translate_hotkey
        )
        target_lang = game_cfg.translate_to
        if target_lang == "auto" and tcfg is not None:
            target_lang = getattr(tcfg, "target_lang", "auto") or "auto"

        def _hotkey_translate() -> None:
            ok = translator.translate_selection_or_window(target_lang)
            if not ok:
                ok = translator.open_translator_popup("", target_lang)
            logger.info(
                "Горячая клавиша: переводчик "
                + ("запущен." if ok else "не запустился.")
            )

        def _hotkey_palette() -> None:
            """Круговая палитра отдельным окном поверх всего экрана."""
            try:
                from nemus.config import PROJECT_ROOT
                from nemus.gui.radial_palette import RESULT_FILE, spawn_remote

                result = Path(PROJECT_ROOT) / RESULT_FILE
                try:
                    macros_dir = Path(config.tools.workspace) / "macros"
                except Exception:  # noqa: BLE001
                    macros_dir = Path(PROJECT_ROOT) / "data" / "workspace" / "macros"
                if not spawn_remote(result, macros_dir):
                    logger.warning("Горячая клавиша: палитра не запустилась.")
            except Exception:  # noqa: BLE001
                logger.exception("Горячая клавиша: ошибка палитры")

        shortcut_handlers: dict[str, Any] = {}

        bindings = {
            "game_mode": game_cfg.toggle_hotkey,
            "translate": hotkey_translate,
        }
        handlers = {
            "game_mode": _hotkey_toggle_game,
            "translate": _hotkey_translate,
        }
        hcfg = getattr(config, "hotkeys", None)
        if hcfg is not None and getattr(hcfg, "enabled", True):
            from nemus.core import shortcut_actions as sc

            def _notify(title: str, message: str) -> None:
                """Системное уведомление Windows, без сообщений в Telegram."""
                logger.info(f"Горячая клавиша «{title}»: {message}")

                def _show() -> None:
                    try:
                        from nemus.utils.system_notify import notify

                        notify(title, message)
                    except Exception:  # noqa: BLE001
                        logger.debug("Горячая клавиша: уведомление не показано")

                threading.Thread(
                    target=_show, daemon=True, name="hotkey-notify"
                ).start()

            def _ask(prompt: str) -> None:
                def _work() -> None:
                    try:
                        sc.reset_stop()
                        stop_event = sc._stop_event
                        final = ""
                        deltas: list[str] = []
                        for event in core.agent.run(
                            prompt, stop=stop_event, observe=False
                        ):
                            if event.kind == "assistant_delta":
                                deltas.append(event.text)
                            elif event.kind in ("assistant_text", "final") and (
                                event.text
                            ):
                                final = event.text
                        answer = (final or "".join(deltas)).strip()
                        if not answer:
                            _notify("Экран", "Агент не дал ответ.")
                            return
                        _notify("Экран", answer)
                        if voice is not None:
                            try:
                                voice._speak(answer)
                            except Exception:  # noqa: BLE001
                                pass
                    except Exception as exc:  # noqa: BLE001
                        _notify("Экран", f"Ошибка: {exc}")

                threading.Thread(
                    target=_work, name="hotkey-look", daemon=True
                ).start()

            def _speak(text: str) -> None:
                if voice is None:
                    _notify("Озвучка", "Голосовой режим недоступен.")
                    return
                voice._speak(text)

            def _ptt() -> None:
                if voice is None or not voice.listen_now():
                    _notify("Микрофон", "Голосовой ввод недоступен.")

            def _stop_agent() -> None:
                try:
                    ev = getattr(bot, "_stop_event", None)
                    if ev is not None:
                        ev.set()
                    sessions = getattr(bot, "_sessions", {}) or {}
                    for session in sessions.values():
                        sev = getattr(session, "stop_event", None)
                        if sev is not None:
                            sev.set()
                except Exception:  # noqa: BLE001
                    pass
                if voice is not None:
                    mgr = getattr(voice, "_manager", None)
                    tts = getattr(mgr, "tts", None)
                    if tts is not None:
                        try:
                            tts.stop()
                        except Exception:  # noqa: BLE001
                            pass

            actions = sc.ShortcutActions(
                core,
                notify=_notify,
                ask=_ask,
                speak=_speak,
                ptt=_ptt,
                palette=_hotkey_palette,
                stop_agent=_stop_agent,
            )
            shortcut_handlers = actions.handlers()
            for name, handler in shortcut_handlers.items():
                combo = str(getattr(hcfg, name, "") or "").strip()
                if combo:
                    bindings[name] = combo
                    handlers[name] = handler
            afk_cfg = getattr(config, "anti_afk", None)
            if afk_cfg is not None and getattr(afk_cfg, "enabled", True):
                combo = str(getattr(afk_cfg, "hotkey", "") or "").strip()
                if combo and "anti_afk" in shortcut_handlers:
                    bindings["anti_afk"] = combo
                    handlers["anti_afk"] = shortcut_handlers["anti_afk"]
        hotkeys.start_hotkeys(bindings, handlers)

        def _run_palette_action(action_id: str, arg: str = "") -> None:
            """Выполняет действие, выбранное в круговой палитре."""
            if action_id == "game_mode":
                threading.Thread(
                    target=_hotkey_toggle_game, daemon=True, name="palette-game"
                ).start()
                return
            if action_id == "translate":
                threading.Thread(
                    target=_hotkey_translate, daemon=True, name="palette-translate"
                ).start()
                return
            if action_id == "macro" and arg:
                registry = getattr(core, "registry", None)
                if registry is not None and "run_macro" in registry:
                    from nemus.core import shortcut_actions as sc

                    def _macro() -> None:
                        try:
                            sc.reset_stop()
                            registry.execute(
                                "run_macro", {"action": "run", "name": arg}
                            )
                        except Exception:  # noqa: BLE001
                            logger.exception("Палитра: макрос не запущен")

                    threading.Thread(
                        target=_macro, daemon=True, name="palette-macro"
                    ).start()
                return
            fn = shortcut_handlers.get(action_id)
            if fn is not None:
                threading.Thread(
                    target=fn, daemon=True, name=f"palette-{action_id}"
                ).start()

        def _palette_watch() -> None:
            from nemus.config import PROJECT_ROOT
            from nemus.gui.radial_palette import RESULT_FILE

            path = Path(PROJECT_ROOT) / RESULT_FILE
            # старое действие из прошлого запуска не выполняем повторно
            try:
                old = json.loads(path.read_text(encoding="utf-8"))
                last_seq = int(old.get("seq") or 0)
            except Exception:  # noqa: BLE001
                last_seq = 0
            while not game_stop.is_set():
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    data = None
                if isinstance(data, dict):
                    try:
                        seq = int(data.get("seq") or 0)
                    except (TypeError, ValueError):
                        seq = 0
                    if seq and seq != last_seq:
                        last_seq = seq
                        action_id = str(data.get("action") or "")
                        arg = str(data.get("arg") or "")
                        if action_id:
                            logger.info(
                                f"Палитра: выбрано действие «{action_id}»"
                            )
                            _run_palette_action(action_id, arg)
                game_stop.wait(0.2)

        threading.Thread(
            target=_palette_watch, name="palette-watch", daemon=True
        ).start()

        if getattr(game_cfg, "live_translate", True):
            try:
                from nemus.core import live_translate

                live_translate.run_watcher(game_stop, target_lang)
            except Exception:  # noqa: BLE001
                logger.exception("Живой перевод не запущен")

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
        return EXIT_YIELD_TO_GUI if yielded_to_gui["value"] else 0
    except KeyboardInterrupt:
        return 0
    except Exception:  # noqa: BLE001
        logger.exception("Headless-бот упал")
        return 1
    finally:
        try:
            game_stop.set()
        except NameError:
            pass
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
            if getattr(core, "scenarios", None) is not None:
                try:
                    core.scenarios.stop()
                except Exception:  # noqa: BLE001
                    logger.exception("Не удалось остановить сценарии")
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


def supervise(argv: list[str] | None = None, stop: threading.Event | None = None) -> int:
    """Держит headless-демона живым внутри одной задачи Планировщика.

    ``RestartOnFailure`` не спасает, если процесс убили извне (код
    0x40010004) или он штатно уступил открытому GUI: задача остаётся в
    ``Ready`` до следующего входа в Windows. Надзиратель перезапускает
    :func:`main` при падении, а пока открыт GUI — ждёт его закрытия и
    поднимает демона обратно, без ручного запуска.
    """
    args = _parse_args(argv)
    if args.check or args.health:
        return main(argv)
    own_stop = stop is None
    stop = stop if stop is not None else threading.Event()
    if own_stop:
        _install_signals(stop)
    attempt = 0
    while not stop.is_set():
        other = headless_running()
        if other and other != os.getpid():
            logger.info(
                f"Надзиратель: headless уже работает (pid {other}) — жду."
            )
            if stop.wait(10.0):
                return 0
            continue
        started = time.monotonic()
        try:
            code = main(argv)
        except KeyboardInterrupt:
            return 0
        except Exception:  # noqa: BLE001
            logger.exception("Надзиратель: headless-бот упал")
            code = 1
        if code == 2 or stop.is_set():
            return code
        if code == EXIT_YIELD_TO_GUI or gui_running():
            attempt = 0
            logger.info(
                "Надзиратель: GUI открыт — жду закрытия, затем подниму демона."
            )
            while gui_running() and not stop.wait(5.0):
                pass
            if stop.is_set():
                return 0
            continue
        attempt = 0 if time.monotonic() - started >= 60.0 else attempt + 1
        delay = SUPERVISE_DELAYS[min(attempt, len(SUPERVISE_DELAYS)) - 1]
        logger.warning(
            f"Надзиратель: демон завершился (код {code}) — "
            f"поднимаю заново через {int(delay)} с."
        )
        if stop.wait(delay):
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(supervise() if "--supervise" in sys.argv else main())
