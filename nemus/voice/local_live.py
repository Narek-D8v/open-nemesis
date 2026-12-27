"""Локальный аналог режима реального времени (офлайн-диалог).

Непрерывный голосовой диалог без облака: микрофон → VAD → локальный STT →
агент (LLM + инструменты) → локальный TTS. Используется, когда нет интернета
или API-ключа, а также как самостоятельный режим (``provider: local``).
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

import numpy as np

from nemus.config import Config
from nemus.core.agent import Agent
from nemus.core.permissions import PermissionManager
from nemus.core.tools.base import Tool
from nemus.core.tools.registry import ToolRegistry
from nemus.utils.logger import logger
from nemus.voice.audio import AudioConfig, EnergyVAD, Recorder, block_rms
from nemus.voice.noise import create_noise_reducer
from nemus.voice.params import SAMPLE_RATE, VAD_SILENCE_MS, VAD_THRESHOLD
from nemus.voice.realtime.base import RealtimeCallbacks, RealtimeState
from nemus.voice.stt import STTChain
from nemus.voice.tts import TTSEngine, resolve_openai_key

#: порог нормализованного RMS для перебивания речи ассистента (выше VAD)
_BARGE_RMS = 0.12
#: сколько блоков подряд нужно превысить порог (защита от щелчков/эха)
_BARGE_HOLD_BLOCKS = 3
#: сколько секунд после окончания TTS не слушать — дать эху затихнуть
_TTS_SETTLE_S = 0.3


def _tts_busy(tts: Any) -> bool:
    """Занят ли синтез/воспроизведением (терпимо к заглушкам в тестах)."""
    busy = getattr(tts, "busy", None)
    if busy is not None:
        return bool(busy)
    return bool(getattr(tts, "is_speaking", False))


class LocalLiveSession:
    """Офлайн-сессия непрерывного диалога (локальный аналог Realtime).

    Публичный интерфейс совпадает с облачными realtime-сессиями
    (``start``/``stop``/``send_text``), поэтому приложение управляет ими одинаково.
    """

    provider = "local"
    sample_rate = SAMPLE_RATE

    def __init__(
        self,
        *,
        config: Config,
        callbacks: RealtimeCallbacks,
        registry: ToolRegistry,
        permissions: PermissionManager,
        confirm: Callable[[Tool, dict[str, Any]], bool] | None = None,
        ask: Callable[[str, list[str]], str] | None = None,
        system_prompt: str = "",
        barge_in: bool = True,
        llm: Any = None,
        memory: Any = None,
        modules: Any = None,
        ack: str = "",
        idle_timeout: float = 0.0,
    ) -> None:
        self.config = config
        self.modules = modules
        self.cb = callbacks
        self.registry = registry
        self.permissions = permissions
        self.confirm = confirm
        self.ask = ask
        self.system_prompt = system_prompt
        self.barge_in = barge_in
        self.llm = llm
        self.memory = memory
        #: короткое подтверждение активации ("Слушаю") и окно продолжения
        self.ack = ack.strip()
        self.idle_timeout = max(0.0, float(idle_timeout or 0))
        self._last_activity = 0.0

        self._thread: threading.Thread | None = None
        self._running = False
        self._recorder: Recorder | None = None
        self._cleaner: Any = None
        self._stt: STTChain | None = None
        self._tts: TTSEngine | None = None
        self._agent: Agent | None = None
        self._voiceid: Any = None
        #: приложение заглушило микрофон (например, озвучивает напоминание)
        self._mic_muted = False

    # ------------------------------------------------------------- lifecycle
    def start(self) -> bool:
        if self._running:
            return True
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="local-live")
        self._thread.start()
        return True

    def stop(self) -> None:
        self._running = False
        # закрываем поток — это разблокирует блокирующий read()
        try:
            if self._recorder is not None:
                self._recorder.close()
        except Exception:  # noqa: BLE001
            pass
        if self._tts is not None:
            self._tts.stop()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
        self._close_cleaner()

    def send_text(self, text: str) -> None:
        """Внешний текстовый ввод (из GUI) — обрабатывается как реплика."""
        if not text.strip() or not self._running:
            return
        threading.Thread(
            target=self._respond, args=(text,), daemon=True, name="local-live-respond"
        ).start()

    def set_mic_muted(self, muted: bool) -> None:
        """Пауза захвата на время внешней озвучки (без AEC-опоры)."""
        self._mic_muted = bool(muted)

    # ------------------------------------------------------------------ loop
    def _loop(self) -> None:
        cfg = self.config
        audio_cfg = AudioConfig(sample_rate=self.sample_rate)
        self._recorder = Recorder(audio_cfg)
        self._cleaner = create_noise_reducer(
            cfg.voice.noise, sample_rate=self.sample_rate, block_ms=audio_cfg.block_ms
        )
        self._tts = TTSEngine(
            voice=cfg.voice.tts.voice,
            rate=cfg.voice.tts.rate,
            volume=cfg.voice.tts.volume,
            engine=cfg.voice.tts.engine,
            model=cfg.voice.tts.openai_model,
            api_key=resolve_openai_key(cfg.llm.providers),
        )
        self._stt = STTChain(cfg)
        logger.info(f"Локальный диалог, STT: {self._stt.description}")
        try:
            from nemus.voice.voiceid import VoiceIdGate

            gate = VoiceIdGate(cfg)
            if gate.active:
                self._voiceid = gate
                logger.info(
                    "Локальный диалог: Voice ID включён "
                    f"(порог {gate.threshold:.2f})."
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Локальный диалог: Voice ID не подключён: {exc}")
        # Silero грузится 8 секунд: прогреваем в фоне, чтобы первый ответ
        # не заставлял ждать
        threading.Thread(
            target=self._warm_tts, daemon=True, name="local-tts-warmup"
        ).start()
        self._agent = Agent(
            config=cfg,
            llm=self.llm,
            registry=self.registry,
            permissions=self.permissions,
            confirm=self.confirm,
            ask=self.ask,
            memory=self.memory,
            modules=self.modules,
        )

        try:
            self._recorder.open()
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Локальный диалог: нет доступа к микрофону: {exc}")
            self._emit_error(f"Нет доступа к микрофону: {exc}")
            self._running = False
            self._emit_state(RealtimeState.CLOSED)
            return

        threading.Thread(target=self._stt.warmup, daemon=True, name="local-stt-warmup").start()
        self._emit_state(RealtimeState.READY)
        self._last_activity = time.monotonic()
        if self.ack and self._tts is not None:
            self._tts.speak(self.ack, block=False)
            deadline = time.monotonic() + 1.0
            while (
                self._running
                and not self._tts.is_speaking
                and time.monotonic() < deadline
            ):
                time.sleep(0.02)
        vad = EnergyVAD(threshold=VAD_THRESHOLD, silence_ms=VAD_SILENCE_MS)

        try:
            while self._running:
                self._emit_state(RealtimeState.LISTENING)
                audio = self._capture_turn(vad)
                if not self._running:
                    break
                if audio.size == 0:
                    if (
                        self.idle_timeout
                        and time.monotonic() - self._last_activity >= self.idle_timeout
                    ):
                        logger.info("Голосовой компаньон: пауза — возвращаюсь к wake word")
                        break
                    continue
                # слишком короткий шум (щелчок, кашель) в STT не отправляем:
                # Whisper на таком придумывает целые фразы
                try:
                    from nemus.voice.voiceid import speech_bounds

                    _, _, speech = speech_bounds(audio)
                except Exception:  # noqa: BLE001
                    speech = audio.size / self.sample_rate
                if speech < 0.35:
                    logger.debug(
                        f"Локальный диалог: короткий звук ({speech:.2f} с) — пропускаю."
                    )
                    continue
                gate = self._voiceid
                if gate is not None and not gate.accept(audio):
                    logger.info(
                        "Локальный диалог: голос не владельца — пропускаю."
                    )
                    continue
                self._emit_state(RealtimeState.THINKING)
                text = self._stt.transcribe(audio) if self._stt else ""
                if not text:
                    continue
                self._last_activity = time.monotonic()
                logger.info(f"Локальный диалог, распознано: {text}")
                self._emit_user_text(text)
                self._respond(text)
                self._last_activity = time.monotonic()
        except Exception as exc:  # noqa: BLE001
            if self._running:
                logger.exception("Сбой локального диалога")
                self._emit_error(str(exc))
            else:
                logger.debug(f"Локальный диалог завершён: {exc}")
        finally:
            self._running = False
            try:
                if self._recorder is not None:
                    self._recorder.close()
            except Exception:  # noqa: BLE001
                pass
            self._close_cleaner()
            self._emit_state(RealtimeState.CLOSED)

    # -------------------------------------------------------------- turn I/O
    def _capture_turn(self, vad: EnergyVAD) -> np.ndarray:
        """Записывает одну реплику до паузы. Пустой массив — речи не было."""
        assert self._recorder is not None
        vad.reset()
        blocks: list[np.ndarray] = []
        block_ms = self._recorder.config.block_ms
        max_wait_blocks = max(1, int(4000 / block_ms))  # ждём начала речи до 4 с
        barge_blocks = 0
        seen_tts = False
        settle_until = 0.0
        deadline = time.monotonic() + 30.0
        while self._running:
            if time.monotonic() > deadline:
                break
            try:
                block = self._recorder.read_block()
            except TimeoutError:
                continue
            except RuntimeError:
                if not self._running:
                    break
                raise
            block = self._cleaner.clean(block)
            # внешняя озвучка (напоминание и т.п.): микрофон не слушаем
            if self._mic_muted:
                vad.reset()
                blocks = []
                continue
            # пока ассистент говорит — только следим за перебиванием
            if self._tts is not None and _tts_busy(self._tts):
                seen_tts = True
                settle_until = 0.0
                if self.barge_in and block_rms(block) >= _BARGE_RMS:
                    barge_blocks += 1
                    if barge_blocks >= _BARGE_HOLD_BLOCKS:
                        self._tts.stop()
                        vad.reset()
                        blocks = []
                        barge_blocks = 0
                else:
                    barge_blocks = 0
                continue
            # ассистент только что закончил: не записываем хвост его эха
            if seen_tts:
                if settle_until == 0.0:
                    settle_until = time.monotonic() + _TTS_SETTLE_S
                if time.monotonic() < settle_until:
                    continue
                seen_tts = False
            blocks.append(block)
            event = vad.feed(block, block_ms)
            if event == "end":
                break
            if not vad.speaking and len(blocks) > max_wait_blocks:
                blocks = []
                break
            if len(blocks) > 1500:  # защита от «зависшего» звука
                break
        if not self._running or not blocks:
            return np.zeros(0, dtype=np.int16)
        return np.concatenate(blocks)

    def _respond(self, text: str) -> None:
        """Прогоняет текст через агента и озвучивает финальный ответ."""
        if self._agent is None:
            return
        final = ""
        try:
            for event in self._agent.run(text):
                if not self._running:
                    return
                if event.kind == "final":
                    final = event.text or final
                elif event.kind == "error":
                    self._emit_error(event.error or "Ошибка агента")
                    return
        except Exception as exc:  # noqa: BLE001
            logger.exception("Локальный диалог: сбой агента")
            self._emit_error(str(exc))
            return

        if not final.strip():
            return
        self._emit_assistant_text(final)
        self._emit_state(RealtimeState.SPEAKING)
        if self._tts is not None:
            self._tts.speak(final, block=False)
            # дождаться старта речи (макс 0.5 с), чтобы захват не поймал хвост паузы
            deadline = time.monotonic() + 0.5
            while self._running and not self._tts.is_speaking and time.monotonic() < deadline:
                time.sleep(0.02)

    # --------------------------------------------------------------- helpers
    def _warm_tts(self) -> None:
        """Заранее загружает модель TTS в фоне."""
        if self._tts is None:
            return
        try:
            path = self._tts.synthesize("Готов.")
            try:
                path.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Локальный диалог: TTS не прогрет: {exc}")

    def _close_cleaner(self) -> None:
        close = getattr(self._cleaner, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass

    def _emit_state(self, state: RealtimeState) -> None:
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
        logger.warning(f"Локальный диалог: {message}")
        if self.cb.on_error:
            self.cb.on_error(message)
