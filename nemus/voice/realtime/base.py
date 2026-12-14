"""Базовый класс realtime-сессии и общие типы."""

from __future__ import annotations

import asyncio
import re
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable

from nemus.core.language import (
    REPLY_AUTO,
    hallucination_guard_directive,
    normalize,
    reply_language_directive,
)
from nemus.core.permissions import Decision, PermissionManager
from nemus.core.tools.base import Tool, ToolResult
from nemus.core.tools.registry import ToolRegistry
from nemus.utils.logger import logger
from nemus.utils.redact import redact_secrets
from nemus.voice.params import SAMPLE_RATE


def pcm16_rms(chunk: bytes) -> float:
    """Среднеквадратичная амплитуда PCM16-чанка (0..32768)."""
    usable = len(chunk) - len(chunk) % 2
    if usable < 2:
        return 0.0
    samples = memoryview(chunk)[:usable].cast("h")
    return (sum(s * s for s in samples) / len(samples)) ** 0.5


_WORD_RE = re.compile(r"[\w']+", re.UNICODE)


def _word_set(text: str) -> set[str]:
    """Слова длиной от 3 символов — для сравнения реплик без пунктуации."""
    return {word for word in _WORD_RE.findall(text.lower()) if len(word) >= 3}


class RealtimeState(str, Enum):
    """Состояние realtime-сессии (для GUI)."""

    CONNECTING = "connecting"
    READY = "ready"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    ERROR = "error"
    CLOSED = "closed"


@dataclass
class RealtimeCallbacks:
    """Колбэки, вызываемые из потока realtime-сессии."""

    on_state: Callable[[RealtimeState], None] | None = None
    on_user_text: Callable[[str], None] | None = None
    on_assistant_text: Callable[[str], None] | None = None
    on_error: Callable[[str], None] | None = None
    #: вызов инструмента в GUI: (имя, аргументы, фаза, детали);
    #: фаза "start" — началось (детали пустые), "ok"/"fail" — результат
    on_tool: Callable[[str, dict[str, Any], str, str], None] | None = None


class BaseRealtimeSession(ABC):
    """Абстрактная сессия реального времени.

    Управляет собственным event-циклом asyncio в отдельном потоке.
    Подклассы реализуют протокол конкретного провайдера.
    """

    provider: str = ""
    send_rate: int = SAMPLE_RATE
    receive_rate: int = 24000
    #: RMS (PCM16), начиная с которого чанк считается звуком, а не тишиной
    SEND_RMS: float = 200
    #: сколько секунд тишины после звука продолжать слать (хвост реплики)
    SEND_GRACE_S: float = 1.2
    #: минимальный RMS для локального перебивания во время речи ассистента
    BARGE_RMS: float = 1000.0
    #: голос пользователя должен быть громче предполагаемого эха динамика
    ECHO_RATIO: float = 0.5
    #: сколько секунд держать громкий звук, прежде чем счесть это перебиванием
    BARGE_HOLD_S: float = 0.2
    #: сколько секунд помнить сказанное ассистентом для отсева эха в расшифровке
    ECHO_TEXT_WINDOW_S: float = 12.0
    #: доля слов «реплики пользователя», встречающихся в недавнем ответе
    ECHO_TEXT_OVERLAP: float = 0.7

    def __init__(
        self,
        callbacks: RealtimeCallbacks,
        registry: ToolRegistry,
        permissions: PermissionManager,
        confirm: Callable[[Tool, dict[str, Any]], bool] | None = None,
        system_prompt: str = "",
        barge_in: bool = True,
        noise_reducer: Any = None,
        reply_language: str = REPLY_AUTO,
        aec: bool = True,
        aec_delay_ms: int = 0,
    ) -> None:
        self.cb = callbacks
        self.registry = registry
        self.permissions = permissions
        self.confirm = confirm
        self.system_prompt = system_prompt
        self.barge_in = barge_in
        self.noise_reducer = noise_reducer
        #: запрошено ли аппаратное/программное эхоподавление
        self.aec = aec
        #: подсказка AEC3 о задержке «динамик → микрофон» (0 — автооценка)
        self.aec_delay_ms = max(0, int(aec_delay_ms or 0))
        #: язык ответов: auto — язык собеседника, либо фиксированный тег
        self.reply_language = normalize(reply_language)
        #: последний момент с ненулевой громкостью (гейт тишины, см. _gate_audio)
        self._last_loud_ts = 0.0
        # локальное перебивание: буфер и момент начала громкой речи
        self._barge_since: float | None = None
        self._barge_buf: deque[bytes] = deque(maxlen=8)
        self._barge_active = False
        #: приложение может временно заглушить микрофон (например, на время
        #: озвучки через отдельный TTS, который не попадает в AEC-опору)
        self._mic_muted = threading.Event()
        #: недавний текст ассистента — чтобы не принять его эхо за реплику
        self._recent_asst_text = ""
        self._recent_asst_ts = 0.0

        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._last_state: RealtimeState | None = None

    # ------------------------------------------------------------- lifecycle
    def start(self) -> bool:
        """Запускает сессию в фоновом потоке. Возвращает False при сбое."""
        if self._running:
            return True
        self._running = True
        self._thread = threading.Thread(
            target=self._thread_main, daemon=True, name=f"realtime-{self.provider}"
        )
        self._thread.start()
        return True

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._run())
        except Exception as exc:  # noqa: BLE001
            logger.exception(f"Realtime {self.provider} аварийно завершён")
            self._emit_error(str(exc))
        finally:
            self._running = False
            self._emit_state(RealtimeState.CLOSED)

    @abstractmethod
    async def _run(self) -> None:
        """Основной цикл сессии (реализуется подклассом)."""

    def stop(self) -> None:
        """Просит сессию корректно закрыться."""
        self._running = False
        self._schedule(self._close())

    @abstractmethod
    async def _close(self) -> None:
        """Закрывает соединение (реализуется подклассом)."""

    def send_text(self, text: str) -> None:
        """Отправляет текстовый ввод в сессию (потокобезопасно)."""
        if self._running:
            self._schedule(self._send_text(text))

    @abstractmethod
    async def _send_text(self, text: str) -> None: ...

    # --------------------------------------------------------------- helpers
    def language_instruction(self) -> str:
        """Инструкция о языке ответа (добавляется к системному промпту)."""
        return reply_language_directive(self.reply_language)

    def guard_instruction(self) -> str:
        """Антигаллюцинационная инструкция: не отвечать на тишину/шум."""
        return hallucination_guard_directive()

    def _gate_audio(self, rms: float, now: float) -> bool:
        """Пускает звук и короткий хвост после него, режет затянувшуюся тишину.

        На сплошной тишине/фоновом шуме realtime-модели галлюцинируют
        (придумывают реплику и отвечают на неё), поэтому такие чанки
        в сессию не отправляются.
        """
        if rms >= self.SEND_RMS:
            self._last_loud_ts = now
            return True
        return (now - self._last_loud_ts) <= self.SEND_GRACE_S

    def _echo_guard(
        self,
        chunk: bytes,
        rms: float,
        now: float,
        speaker: Any,
        drain,
        aec_active: bool = False,
    ) -> list[bytes] | None:
        """Не пускает эхо динамика в модель, но оставляет возможность перебить.

        Пока ассистент говорит, его голос попадает в микрофон и серверный VAD
        принимает эхо за реплику пользователя. Поэтому во время воспроизведения
        микрофон молчит, кроме случая, когда пользователь заметно громче
        предполагаемого эха и держит голос ``BARGE_HOLD_S``.

        Возвращает чанки для отправки или ``None``, если это эхо/тишина.
        """
        # Пока приложение играет звук через отдельный TTS, микрофон не нужен:
        # этот звук не попадает в AEC-опору и был бы принят за речь.
        if self._mic_muted.is_set():
            return None

        if speaker is None or not speaker.is_playing:
            self._barge_since = None
            self._barge_buf.clear()
            self._barge_active = False
            return [chunk]

        if not self.barge_in:
            return None

        if self._barge_active:
            return [chunk]

        echo = float(getattr(speaker, "output_rms", 0.0) or 0.0)
        threshold = max(self.BARGE_RMS, echo * self.ECHO_RATIO)
        if rms < threshold:
            self._barge_since = None
            self._barge_buf.clear()
            return None

        if self._barge_since is None:
            self._barge_since = now
        self._barge_buf.append(chunk)
        if now - self._barge_since < self.BARGE_HOLD_S:
            return None

        # Пользователь действительно перебивает: останавливаем ответ локально,
        # чтобы его голос не смешивался с остатком фразы ассистента.
        self._barge_active = True
        self._barge_since = None
        speaker.clear()
        loop = self._loop
        if callable(drain) and loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(drain)
        chunks = list(self._barge_buf)
        self._barge_buf.clear()
        return chunks

    # --------------------------------------------------------- echo by text
    def _remember_assistant_text(self, text: str) -> None:
        """Запоминает, что ассистент только что произнёс (для отсева эха)."""
        text = (text or "").strip()
        if not text:
            return
        now = time.monotonic()
        if now - self._recent_asst_ts > self.ECHO_TEXT_WINDOW_S:
            self._recent_asst_text = ""
        self._recent_asst_text = f"{self._recent_asst_text} {text}"[-2000:]
        self._recent_asst_ts = now

    def _is_self_echo(self, text: str) -> bool:
        """Похожа ли расшифровка входа на недавно произнесённый ответ.

        Серверный VAD иногда «слышит» остаточное эхо ассистента и отдаёт его
        как ``inputTranscription``. Если слова реплики почти целиком совпадают
        с недавним ответом — это эхо, а не пользователь.
        """
        text = (text or "").strip()
        if not text or not self._recent_asst_text:
            return False
        if time.monotonic() - self._recent_asst_ts > self.ECHO_TEXT_WINDOW_S:
            return False
        words = _word_set(text)
        if len(words) < 3:
            return False
        assistant_words = _word_set(self._recent_asst_text)
        if not assistant_words:
            return False
        overlap = len(words & assistant_words) / len(words)
        return overlap >= self.ECHO_TEXT_OVERLAP

    def set_mic_muted(self, muted: bool) -> None:
        """Заглушает/возобновляет отправку микрофона (потокобезопасно)."""
        if muted:
            self._mic_muted.set()
            self._drain_mic_queue()
        else:
            self._mic_muted.clear()

    def _drain_mic_queue(self) -> None:
        """Выбрасывает уже захваченные чанки, чтобы они не ушли после mute."""
        queue = getattr(self, "_mic_queue", None)
        loop = self._loop
        if queue is None or loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._clear_mic_queue_now)
        except RuntimeError:
            pass

    def _clear_mic_queue_now(self) -> None:
        queue = getattr(self, "_mic_queue", None)
        if queue is None:
            return
        try:
            while True:
                queue.get_nowait()
        except asyncio.QueueEmpty:
            pass

    def _schedule(self, coro) -> None:
        """Запускает корутину в потоке сессии."""
        if self._loop and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(coro, self._loop)

    def _emit_state(self, state: RealtimeState) -> None:
        # каждые 60 мс приходит новый аудио-чанк: не дёргаем GUI повтором
        if state == self._last_state:
            return
        self._last_state = state
        if self.cb.on_state:
            try:
                self.cb.on_state(state)
            except Exception:  # noqa: BLE001
                pass

    def _emit_user_text(self, text: str) -> None:
        if text and self.cb.on_user_text:
            self.cb.on_user_text(text)

    def _emit_assistant_text(self, text: str) -> None:
        if text and self.cb.on_assistant_text:
            self.cb.on_assistant_text(text)

    def _emit_error(self, message: str) -> None:
        message = redact_secrets(message)
        logger.warning(f"Realtime {self.provider}: {message}")
        if self.cb.on_error:
            self.cb.on_error(message)

    def _emit_tool(
        self, name: str, args: dict[str, Any], phase: str, detail: str = ""
    ) -> None:
        """Транслирует вызов инструмента в GUI (карточка и статус в чате)."""
        if self.cb.on_tool:
            try:
                self.cb.on_tool(name, dict(args), phase, detail)
            except Exception:  # noqa: BLE001
                pass

    # ----------------------------------------------------------- tool calls
    def _execute_tool(self, name: str, args: dict[str, Any]) -> ToolResult:
        """Выполняет инструмент с учётом разрешений и подтверждения."""
        tool = self.registry.get(name)
        if tool is None:
            return ToolResult.failure(f"Инструмент '{name}' не найден.")
        decision = self.permissions.check(tool, args)
        if decision == Decision.DENY:
            return ToolResult.failure(f"Инструмент '{name}' запрещён политикой.")
        if decision == Decision.ASK:
            if self.confirm is None or not self.confirm(tool, args):
                return ToolResult.failure(f"Пользователь отклонил '{name}'.")
        return self.registry.execute(name, args)
