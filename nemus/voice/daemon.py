"""Голосовой wake-режим для headless-демона (``python -m nemus --telegram``).

Демон слушает микрофон, ждёт любое слово активации из ``voice.wake_word.words``
(«Немуся» и другие), сразу отвечает подтверждением ``wake_ack``, записывает
команду, отдаёт её агенту и озвучивает ответ через TTS.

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
        self._busy = False
        self._skills: list[Any] = []

    # ----------------------------------------------------------------- запуск
    def start(self) -> bool:
        """Запускает прослушивание; False, если голос недоступен."""
        try:
            from nemus.voice.manager import VoiceManager
            from nemus.voice.wake_skills import build_skills

            self._skills = build_skills(self.config.voice.wake_word)
            self._manager = VoiceManager(
                config=self.config,
                on_text=self._on_text,
                on_state=self._on_state,
                on_wake=self._on_wake,
                wake_only=False,
                busy=lambda: self._busy,
                respect_manual=True,
            )
            if not self._manager.start():
                self._manager = None
                logger.warning(
                    "Демон: голосовой wake-режим не запущен "
                    "(нет модели слова активации или микрофона)."
                )
                return False
            words = ", ".join(self.config.voice.wake_word.words or ["Немуся"])
            logger.info(f"Демон слушает слово активации: {words}")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Демон: голосовой wake-режим недоступен: {exc}")
            self._manager = None
            return False

    def stop(self) -> None:
        manager, self._manager = self._manager, None
        if manager is not None:
            try:
                manager.stop()
            except Exception:  # noqa: BLE001
                logger.debug("Демон: ошибка остановки голоса", exc_info=True)

    # ------------------------------------------------------------- колбэки
    def _emit(self, state: str) -> None:
        """Сообщает наружу состояние персонажа (idle/listening/thinking/speaking)."""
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
                busy = bool(tts.busy()) or bool(tts.is_speaking())
            except Exception:  # noqa: BLE001
                busy = False
            if not busy:
                break
            time.sleep(0.1)
        if seq == self._speak_seq and self._last_state == "speaking":
            self._emit("idle")

    def _on_wake(self) -> None:
        """Мгновенная реакция на слово активации — короткое подтверждение."""
        companion = getattr(self.config.voice, "companion", None)
        ack = str(getattr(companion, "wake_ack", "") or "").strip()
        if ack:
            self._speak(ack)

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
