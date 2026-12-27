"""Голосовой wake-режим для headless-демона (``python -m nemus --telegram``).

Демон слушает микрофон, ждёт любое слово активации из ``voice.wake_word.words``
(«Немуся» и другие), записывает команду, отдаёт её агенту и озвучивает
ответ через TTS. Голосового подтверждения ``wake_ack`` нет: оно перекрывало
начало команды.

Если микрофона нет (VPS, Docker), запуск мягко отключается с записью в лог —
Telegram-бот продолжает работать как обычно.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

from nemus.config import Config
from nemus.core.factory import Core
from nemus.utils.logger import logger


class DaemonVoice:
    """Фоновый голосовой цикл для headless-демона."""

    def __init__(
        self,
        config: Config,
        core: Core,
        on_reply: Callable[[str], None] | None = None,
        on_state: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config
        self.core = core
        self.on_reply = on_reply
        self.on_state = on_state
        self._last_state = "idle"
        self._speak_seq = 0
        self._manager: Any = None
        self._lock = threading.Lock()
        #: единый замок start/stop/авто-возврата: не даёт поднять два manager
        self._lifecycle = threading.RLock()
        self._busy = False
        self._closed = False
        self._guard_wait: threading.Thread | None = None
        self._skills: list[Any] = []

    # ----------------------------------------------------------------- запуск
    def start(self) -> bool:
        """Запускает прослушивание; False, если голос недоступен.

        Повторный вызов при живом manager безопасен: второй экземпляр не
        создаётся (важно при гонке ручного старта и авто-возврата после
        разблокировки NemoGuard).
        """
        with self._lifecycle:
            self._closed = False
            if self._manager is not None:
                return True
            try:
                from nemus.voice.manager import VoiceManager
                from nemus.voice.wake_skills import build_skills

                self._skills = build_skills(self.config.voice.wake_word)
                manager = VoiceManager(
                    config=self.config,
                    on_text=self._on_text,
                    on_state=self._on_state,
                    on_wake=self._on_wake,
                    wake_only=False,
                    busy=lambda: self._busy,
                    respect_manual=True,
                    # фоновая служба пишет команду только после слова активации
                    require_wake=True,
                )
                self._manager = manager
                if not manager.start():
                    self._manager = None
                    logger.warning(
                        "Демон: голосовой wake-режим не запущен "
                        "(нет модели слова активации или микрофона)."
                    )
                    return False
                words = ", ".join(
                    self.config.voice.wake_word.words or ["Немуся"]
                )
                logger.info(f"Демон слушает слово активации: {words}")
                return True
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Демон: голосовой wake-режим недоступен: {exc}")
                self._manager = None
                return False

    def stop(self) -> None:
        with self._lifecycle:
            self._closed = True
            manager, self._manager = self._manager, None
        if manager is not None:
            try:
                manager.stop()
            except Exception:  # noqa: BLE001
                logger.debug("Демон: ошибка остановки голоса", exc_info=True)

    def listen_now(self) -> bool:
        """Push-to-talk в демоне: записать команду без слова активации."""
        if self._guard_locked():
            return False
        manager = self._manager
        trigger = getattr(manager, "trigger_listen", None)
        if manager is None or not callable(trigger):
            return False
        try:
            return bool(trigger())
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------- колбэки
    @staticmethod
    def _guard_locked() -> bool:
        """Реальное состояние NemoGuard (файл состояния, не локальный флаг)."""
        try:
            from nemoguard import store as guard_store

            return bool(guard_store.get_state().get("locked"))
        except Exception:  # noqa: BLE001
            return False

    def _emit(self, state: str) -> None:
        """Сообщает наружу состояние персонажа (idle/listening/thinking/speaking)."""
        # экран в NemoGuard: аватар показывает locked, даже если сюда пришло
        # запоздавшее idle/listening/speaking от голосового менеджера
        if state in ("idle", "listening", "thinking", "speaking", "alert"):
            if self._guard_locked():
                state = "locked"
        if state != self._last_state:
            logger.info(f"Демон: состояние аватара — {state}")
        self._last_state = state
        callback = self.on_state
        if callback is None:
            return
        try:
            callback(state)
        except Exception:  # noqa: BLE001
            logger.debug("Демон: on_state упал", exc_info=True)

    def _on_state(self, state: Any) -> None:
        """Состояние от VoiceManager — переводим в имя для аватара."""
        value = str(getattr(state, "value", state) or "").lower()
        # пока агент думает, не сбрасываем аватар в покой (менеджер шлёт idle
        # сразу после передачи команды в отдельный поток)
        if value == "idle" and self._busy:
            return
        if value in ("idle", "listening", "thinking", "speaking", "alert", "locked"):
            self._emit(value)

    def _speak(self, text: str) -> None:
        manager = self._manager
        if manager is None or not text.strip():
            return
        tts = getattr(manager, "tts", None)
        if tts is not None:
            try:
                self._speak_seq += 1
                seq = self._speak_seq
                # окно аватара двигает губами по тексту озвучки
                try:
                    from nemus.utils.avatar_state import write_say

                    write_say(text)
                except Exception:  # noqa: BLE001
                    pass
                tts.speak(text, block=False)
                self._emit("speaking")
                threading.Thread(
                    target=self._watch_speaking,
                    args=(tts, seq),
                    daemon=True,
                    name="daemon-voice-speak",
                ).start()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Демон: не удалось озвучить ответ: {exc}")

    def _watch_speaking(self, tts: Any, seq: int) -> None:
        """Ждёт конца озвучки и возвращает аватар в покой."""
        deadline = time.monotonic() + 120.0
        while time.monotonic() < deadline:
            if seq != self._speak_seq:
                return
            try:
                busy_value = getattr(tts, "busy", False)
                if callable(busy_value):
                    busy_value = busy_value()
                speaking_value = getattr(tts, "is_speaking", False)
                if callable(speaking_value):
                    speaking_value = speaking_value()
                busy = bool(busy_value) or bool(speaking_value)
            except Exception:  # noqa: BLE001
                busy = False
            if not busy:
                break
            time.sleep(0.1)
        if seq == self._speak_seq and self._last_state == "speaking":
            self._emit("idle")

    def _on_wake(self) -> None:
        """Реакция на одиночное слово активации: короткое «Слушаю».

        Звучит только когда в той же фразе нет команды. Менеджер дождётся
        конца озвучки и только потом начнёт записывать команду.
        """
        from nemus.voice.ack import pick_wake_ack

        phrase = pick_wake_ack()
        logger.info(f"Демон: отвечаю на слово активации: «{phrase}»")
        self._speak(phrase)

    def _on_text(self, text: str) -> None:
        """Текст команды после wake word: навык или агент в отдельном потоке."""
        if not text.strip():
            return
        threading.Thread(
            target=self._handle_text,
            args=(text,),
            daemon=True,
            name="daemon-voice-agent",
        ).start()

    def _handle_text(self, text: str) -> None:
        with self._lock:
            self._busy = True
            self._emit("thinking")
            try:
                # мгновенные системные команды — без LLM
                from nemus.core.fast_commands import try_fast_command

                fast = try_fast_command(text)
                if fast:
                    self._speak(fast)
                    if self.on_reply is not None:
                        try:
                            self.on_reply(fast)
                        except Exception:  # noqa: BLE001
                            pass
                    return
                from nemus.voice.wake_skills import match_skill

                skill = match_skill(text, self._skills)
                if skill is not None and self._run_skill(skill, text):
                    return
                # быстрый путь команд по фразе: без LLM, с короткой квитанцией
                engine = getattr(self.core, "scenarios", None)
                if engine is not None and getattr(engine, "enabled", True):
                    routed = engine.route_text(text)
                    if routed.get("matched"):
                        info = self._scenario_voice_receipt(routed)
                        if info["locked"]:
                            # экран уходит в NemoGuard: не озвучиваем квитанцию
                            # и закрываем микрофон до разблокировки
                            self._pause_after_guard_lock()
                            return
                        receipt = info["receipt"]
                        if receipt:
                            self._speak(receipt)
                            if self.on_reply is not None:
                                try:
                                    self.on_reply(receipt)
                                except Exception:  # noqa: BLE001
                                    pass
                        return
                reply = self._run_agent(text)
                if reply:
                    self._speak(reply)
                    if self.on_reply is not None:
                        try:
                            self.on_reply(reply)
                        except Exception:  # noqa: BLE001
                            logger.debug("Демон: on_reply упал", exc_info=True)
            finally:
                self._busy = False
                # если сейчас идёт озвучка, покой выставит её наблюдатель
                if self._last_state == "thinking":
                    self._emit("idle")

    def _scenario_uses_guard_lock(self, run: dict[str, Any]) -> bool:
        """Есть ли в команде шаг блокировки экрана NemoGuard."""
        engine = getattr(self.core, "scenarios", None)
        scenario_id = run.get("id")
        if engine is None or not scenario_id:
            return False
        find = getattr(engine, "find", None)
        scenario = find(scenario_id) if callable(find) else None
        if not isinstance(scenario, dict):
            return False
        return any(
            node.get("kind") == "action_nemoguard_lock"
            for node in scenario.get("nodes") or []
        )

    def _scenario_voice_receipt(self, routed: dict[str, Any]) -> dict[str, Any]:
        """Короткая квитанция голосом: ждёт результат не дольше 6 с.

        Возвращает ``receipt`` (текст), ``locked`` (экран ушёл в NemoGuard —
        озвучку и микрофон надо погасить).
        """
        out: dict[str, Any] = {"receipt": "", "locked": False}
        names = list(routed.get("launched") or [])
        if not names:
            suppressed = routed.get("suppressed") or []
            if suppressed:
                out["receipt"] = "Команда уже выполнялась, подожди пару секунд."
            return out
        lines: list[str] = []
        for run in routed.get("runs") or []:
            name = str(run.get("name") or "")
            uses_lock = self._scenario_uses_guard_lock(run)
            result = run.get("result")
            future = run.get("future")
            if result is None and future is not None:
                try:
                    result = future.result(timeout=6.0)
                except TimeoutError:
                    if uses_lock:
                        out["locked"] = True
                        continue
                    lines.append(f"Команда «{name}» выполняется.")
                    continue
                except Exception as exc:  # noqa: BLE001
                    lines.append(f"Команда «{name}»: {exc}")
                    continue
            steps = getattr(result, "steps", None) or []
            if uses_lock and getattr(result, "ok", True) and any(
                str(step).startswith("NemoGuard:") for step in steps
            ):
                # лок уже сработал — не говорим в экран и не держим микрофон
                out["locked"] = True
                continue
            receipt = getattr(result, "receipt", None)
            if callable(receipt):
                lines.append(str(receipt()))
            elif name:
                lines.append(f"Команда «{name}» запущена.")
        out["receipt"] = " ".join(lines)
        if out["locked"]:
            out["receipt"] = ""
        return out

    def _pause_after_guard_lock(self) -> None:
        """Закрывает микрофон и TTS на время блокировки NemoGuard."""
        with self._lifecycle:
            manager, self._manager = self._manager, None
        if manager is not None:
            try:
                manager.stop()
            except Exception:  # noqa: BLE001
                logger.debug("Демон: микрофон не закрыт", exc_info=True)
        watcher = self._guard_wait
        if watcher is not None and watcher.is_alive():
            return

        def _wait_unlock() -> None:
            seen_locked = False
            requested = time.monotonic()
            while True:
                if self._closed:
                    return
                locked = self._guard_locked()
                if locked:
                    seen_locked = True
                    # статус аватара — по реальному состоянию NemoGuard
                    if self._last_state != "locked":
                        self._emit("locked")
                elif seen_locked or time.monotonic() - requested > 3.0:
                    # сторож не успел войти в лок или уже разблокировали
                    break
                time.sleep(1.0 if seen_locked else 0.4)
            self._resume_after_unlock()

        watcher = threading.Thread(
            target=_wait_unlock, daemon=True, name="daemon-guard-wait"
        )
        self._guard_wait = watcher
        watcher.start()

    def _resume_after_unlock(self) -> None:
        """Возвращает голос после разблокировки, если пользователь не сделал это сам."""
        with self._lifecycle:
            if self._closed or self._manager is not None:
                return
            if self._guard_locked():
                return
            logger.info("NemoGuard: экран разблокирован — возвращаю голос.")
            self.start()

    def _run_skill(self, skill: Any, text: str) -> bool:
        from nemus.core.permissions import Decision

        tool = self.core.registry.get(skill.tool)
        if tool is None:
            return False
        if self.core.permissions.check(tool, skill.arguments) != Decision.ALLOW:
            return False
        try:
            result = self.core.registry.execute(skill.tool, skill.arguments)
            reply = result.content if result.ok else f"Не получилось: {result.content}"
        except Exception as exc:  # noqa: BLE001
            reply = f"Не получилось: {exc}"
        logger.info(f"Демон: навык «{skill.name}» → {skill.tool}")
        self._speak(reply)
        if self.on_reply is not None:
            try:
                self.on_reply(reply)
            except Exception:  # noqa: BLE001
                pass
        return True

    def _run_agent(self, text: str) -> str:
        """Прогоняет команду через агента и возвращает финальный текст."""
        final = ""
        try:
            for event in self.core.agent.run(text):
                if getattr(event, "kind", "") == "final" and event.text:
                    final = event.text
                elif getattr(event, "kind", "") == "assistant_text" and event.text:
                    final = final or event.text
                elif getattr(event, "kind", "") == "error" and event.error:
                    final = f"Ошибка: {event.error}"
        except Exception as exc:  # noqa: BLE001
            logger.exception("Демон: агент не обработал голосовую команду")
            final = f"Не получилось: {exc}"
        return final.strip()
