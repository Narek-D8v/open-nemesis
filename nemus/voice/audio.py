"""Запись звука и энергетический VAD."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import numpy as np
import sounddevice as sd

from nemus.utils.logger import logger
from nemus.voice.params import BLOCK_MS, SAMPLE_RATE


def block_rms(block: np.ndarray) -> float:
    """RMS блока в нормализованном диапазоне [-1, 1].

    Записи приходят как ``int16`` (амплитуда до 32768), а пороги VAD заданы
    в долях единицы. Без нормализации порог ``0.012`` оказывался ниже любого
    шума — VAD считал речью всё подряд. Функция принимает и int16, и float.
    """
    array = np.asarray(block)
    if array.size == 0:
        return 0.0
    x = array.astype(np.float32)
    if np.issubdtype(array.dtype, np.integer) or float(np.max(np.abs(x))) > 1.5:
        x = x / 32768.0
    return float(np.sqrt(np.mean(x * x)))


@dataclass
class AudioConfig:
    sample_rate: int = SAMPLE_RATE
    channels: int = 1
    block_ms: int = BLOCK_MS  # размер блока в мс

    @property
    def blocksize(self) -> int:
        return int(self.sample_rate * self.block_ms / 1000)


class EnergyVAD:
    """Простой энергетический детектор речи (по RMS)."""

    def __init__(
        self,
        threshold: float = 0.015,
        silence_ms: int = 1200,
        min_speech_ms: int = 300,
    ) -> None:
        self.threshold = threshold
        self.silence_ms = silence_ms
        self.min_speech_ms = min_speech_ms
        self._speaking = False
        self._speech_ms = 0
        self._silence_ms = 0
        self._min_blocks = int(min_speech_ms / 30)

    @property
    def speaking(self) -> bool:
        return self._speaking

    def feed(self, block: np.ndarray, block_ms: int) -> str | None:
        """Обрабатывает блок, возвращает событие: 'start'|'end'|None."""
        energy = block_rms(block)
        is_speech = energy >= self.threshold

        if is_speech:
            self._silence_ms = 0
            if not self._speaking:
                self._speech_ms += block_ms
                if self._speech_ms >= self.min_speech_ms:
                    self._speaking = True
                    return "start"
            return None

        if self._speaking:
            self._speech_ms = 0
            self._silence_ms += block_ms
            if self._silence_ms >= self.silence_ms:
                self._speaking = False
                self._silence_ms = 0
                return "end"
        else:
            self._speech_ms = 0
        return None

    def reset(self) -> None:
        self._speaking = False
        self._speech_ms = 0
        self._silence_ms = 0


class Recorder:
    """Записывает звук с микрофона через sounddevice.

    Потокобезопасно: ``open()``/``close()`` могут вызываться одновременно из
    GUI-потока (VoiceManager.stop) и фонового цикла записи (_loop). Раньше
    двойной вызов ``Stream.close()`` приводил к STATUS_HEAP_CORRUPTION
    (0xC0000374) в PortAudio — вылет всего приложения.
    """

    def __init__(self, config: AudioConfig | None = None) -> None:
        self.config = config or AudioConfig()
        self._stream: sd.InputStream | None = None
        self._lock = threading.Lock()

    #: сколько секунд ждать звук от микрофона, прежде чем считать поток зависшим
    READ_TIMEOUT = 5.0

    def read_block(self) -> np.ndarray:
        """Чтение одного блока звука без вечного ожидания.

        Раньше ``stream.read()`` мог заблокироваться навсегда (микрофон
        отключили/усыпили), и голосовой цикл застревал в состоянии «слушаю».
        Теперь ждём не дольше READ_TIMEOUT и бросаем TimeoutError.
        """
        stream = self._stream
        if stream is None:
            raise RuntimeError("Поток не открыт. Используй open().")
        need = self.config.blocksize
        deadline = time.monotonic() + self.READ_TIMEOUT
        while True:
            if self._stream is not stream:
                raise RuntimeError("Поток закрыт.")
            try:
                avail = int(getattr(stream, "read_available", 0) or 0)
            except Exception:  # noqa: BLE001
                avail = 0
            if avail >= need:
                block, _ = stream.read(need)
                return np.asarray(block).reshape(-1)
            if time.monotonic() >= deadline:
                raise TimeoutError("Микрофон не отдаёт звук")
            time.sleep(0.004)

    def open(self) -> None:
        with self._lock:
            if self._stream is not None:
                return
            from nemus.voice.voiceid import pick_input_device

            device = pick_input_device()
            try:
                name = (
                    str(sd.query_devices(device).get("name") or "микрофон")
                    if device is not None
                    else "системный ввод"
                )
            except Exception:  # noqa: BLE001
                name = "микрофон"
            logger.info(f"Микрофон: {name}")
            stream = sd.InputStream(
                samplerate=self.config.sample_rate,
                channels=self.config.channels,
                dtype="int16",
                blocksize=self.config.blocksize,
                device=device,
            )
            stream.start()
            self._stream = stream

    def close(self) -> None:
        # «Отписываем» поток под локом: только один поток дойдёт до
        # stop()/close(), повторный вызов станет no-op.
        with self._lock:
            stream, self._stream = self._stream, None
        if stream is None:
            return
        try:
            stream.stop()
            stream.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self) -> "Recorder":
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
