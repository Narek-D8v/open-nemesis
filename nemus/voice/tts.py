"""Синтез речи (TTS) с выбором движка и плавным очередным воспроизведением.

Движки:
- ``edge-tts`` — облачный, бесплатный, сотни голосов (по умолчанию);
- ``silero`` — локальный нейросетевой синтез (torch, модель v5.6, офлайн);
- ``openai`` — OpenAI TTS (нужен API-ключ llm.providers.openai.api_key);
- ``system`` — системный синтез Windows SAPI (офлайн, без зависимостей).
"""

from __future__ import annotations

import asyncio
import base64
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from nemus.core.tools.shell import run_capture
from nemus.utils.logger import logger

_SENTENCE_RE = re.compile(r"[^.!?…\n]+[.!?…\n]?", re.UNICODE)

#: Поддерживаемые движки синтеза (порядок — как в списке настроек).
ENGINES = ("edge-tts", "silero", "openai", "system")

#: Модель OpenAI TTS по умолчанию (поддерживает десятки языков, включая русский).
OPENAI_TTS_MODEL = "gpt-4o-mini-tts"

#: Голоса OpenAI TTS (фиксированный список API, сеть не нужна).
OPENAI_VOICES: list[dict[str, str]] = [
    {"ShortName": "alloy", "Locale": "", "Gender": ""},
    {"ShortName": "ash", "Locale": "", "Gender": ""},
    {"ShortName": "ballad", "Locale": "", "Gender": ""},
    {"ShortName": "coral", "Locale": "", "Gender": ""},
    {"ShortName": "echo", "Locale": "", "Gender": ""},
    {"ShortName": "fable", "Locale": "", "Gender": ""},
    {"ShortName": "marin", "Locale": "", "Gender": ""},
    {"ShortName": "nova", "Locale": "", "Gender": ""},
    {"ShortName": "onyx", "Locale": "", "Gender": ""},
    {"ShortName": "sage", "Locale": "", "Gender": ""},
    {"ShortName": "shimmer", "Locale": "", "Gender": ""},
    {"ShortName": "verse", "Locale": "", "Gender": ""},
]


def split_sentences(text: str, max_len: int = 220) -> list[str]:
    """Дробит текст на фразы, чтобы речь начиналась быстрее и не рвалась."""
    parts: list[str] = []
    for match in _SENTENCE_RE.finditer(text):
        piece = match.group().strip()
        if not piece:
            continue
        if len(piece) > max_len:
            for i in range(0, len(piece), max_len):
                parts.append(piece[i : i + max_len])
        else:
            parts.append(piece)
    return parts or ([text.strip()] if text.strip() else [])


def _percent(raw: Any) -> int:
    """«+10%» / «-15» / мусор → целые проценты (по умолчанию 0)."""
    try:
        return int(str(raw).strip().rstrip("%").replace("+", ""))
    except (TypeError, ValueError):
        return 0


def resolve_openai_key(providers: Any) -> str:
    """Достаёт API-ключ OpenAI из ``config.llm.providers`` (или пустую строку)."""
    try:
        provider = (providers or {}).get("openai")
    except AttributeError:
        return ""
    return str(getattr(provider, "api_key", "") or "").strip()


# --------------------------------------------------------------- синтез edge
def _synthesize_edge(
    text: str, voice: str, rate: str, volume: str, out: Path, pitch: str = "+0Hz"
) -> None:
    import edge_tts

    # edge-tts иногда отвечает «No audio received» на нормальный текст —
    # это редкий сбой сервиса, и повтор через секунду обычно проходит.
    last: Exception | None = None
    base_pitch = pitch or "+0Hz"
    for attempt in range(3):
        # Повтор с точными теми же параметрами сервис иногда просто не отдаёт:
        # сдвигаем высоту на незаметный 1 Гц, чтобы запрос был новым.
        current_pitch = (
            _shift_delta(base_pitch, attempt, "Hz") if attempt else base_pitch
        )
        try:
            communicate = edge_tts.Communicate(
                text, voice, rate=rate, volume=volume, pitch=current_pitch
            )
            asyncio.run(communicate.save(str(out)))
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.4 * (attempt + 1))
            continue
        if out.exists() and out.stat().st_size:
            return
        last = RuntimeError("edge-tts вернул пустое аудио")
        time.sleep(0.4 * (attempt + 1))
    raise last or RuntimeError("edge-tts не вернул аудио")


# -------------------------------------------------------------- синтез openai
def _synthesize_openai(
    text: str, voice: str, rate: str, model: str, api_key: str, out: Path
) -> None:
    if not api_key:
        raise RuntimeError(
            "Для движка OpenAI TTS нужен API-ключ: Настройки → LLM → "
            "провайдер openai (llm.providers.openai.api_key)."
        )
    try:
        from openai import OpenAI
    except ImportError as exc:  # noqa: BLE001
        raise RuntimeError("Не установлен пакет openai. Выполните: pip install openai") from exc

    speed = max(0.25, min(4.0, 1.0 + _percent(rate) / 100.0))
    client = OpenAI(api_key=api_key, timeout=60.0)
    response = client.audio.speech.create(
        model=model or OPENAI_TTS_MODEL, voice=voice, input=text, speed=speed
    )
    out.write_bytes(response.content)


# -------------------------------------------------------------- синтез system
def _ps_quote(value: str) -> str:
    """Экранирование строкового литерала PowerShell (одинарная кавычка)."""
    return value.replace("'", "''")


def _run_powershell(script: str) -> str:
    """Запускает скрипт PowerShell без окна, возвращает stdout (UTF-8).

    Через run_capture: по таймауту убивается дерево процессов, ожидание
    ограничено — вызов не может зависнуть, а напечатанное не теряется.
    """
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    captured = run_capture(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        timeout=60,
        creationflags=flags,
    )
    if captured.timed_out:
        logger.warning("PowerShell: скрипт синтеза не уложился в 60 с")
    return captured.stdout.decode("utf-8", errors="replace")


_PS_HEADER = (
    "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false\n"
    "Add-Type -AssemblyName System.Speech\n"
)


def _system_supported() -> bool:
    return sys.platform.startswith("win")


def _synthesize_system(text: str, voice: str, rate: str, volume: str, out: Path) -> None:
    if not _system_supported():
        raise RuntimeError("Системный синтез речи доступен только в Windows.")
    rate_value = max(-10, min(10, round(_percent(rate) / 10)))
    volume_value = max(0, min(100, 100 + _percent(volume)))
    script = (
        _PS_HEADER
        + "$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer\n"
        + f"try {{ $synth.SelectVoice('{_ps_quote(voice)}') }} catch {{ }}\n"
        + f"$synth.Rate = {rate_value}\n"
        + f"$synth.Volume = {volume_value}\n"
        + f"$synth.SetOutputToWaveFile('{_ps_quote(str(out))}')\n"
        + f"$synth.Speak('{_ps_quote(text)}')\n"
        + "$synth.Dispose()\n"
    )
    try:
        _run_powershell(script)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Системный синтез недоступен: {exc}") from exc
    if not out.exists() or out.stat().st_size == 0:
        raise RuntimeError(
            "Системный синтез не вернул звук. Проверьте, что голоса Windows "
            "установлены (Параметры → Время и язык → Речь)."
        )


# ------------------------------------------------------------------ диспетчер
def synthesize_text(
    engine: str,
    text: str,
    voice: str,
    rate: str,
    volume: str,
    model: str = "",
    api_key: str = "",
    pitch: str = "+0Hz",
) -> Path:
    """Синтезирует текст указанным движком и возвращает путь к файлу.

    ``edge-tts``/``openai`` → mp3, ``system`` → wav. Неизвестный движок — ValueError.
    ``pitch`` понимает только edge-tts; остальные движки его игнорируют.
    """
    engine = (engine or "").strip()
    if engine == "silero":
        from nemus.voice import silero

        out = Path(tempfile.gettempdir()) / f"nemus_tts_{uuid.uuid4().hex}.wav"
        return silero.synthesize(text, voice, rate, volume, out, pitch=pitch)
    if engine == "system":
        out = Path(tempfile.gettempdir()) / f"nemus_tts_{uuid.uuid4().hex}.wav"
        _synthesize_system(text, voice, rate, volume, out)
        return out
    out = Path(tempfile.gettempdir()) / f"nemus_tts_{uuid.uuid4().hex}.mp3"
    if engine == "edge-tts":
        _synthesize_edge(text, voice, rate, volume, out, pitch)
        return out
    if engine == "openai":
        _synthesize_openai(text, voice, rate, model, api_key, out)
        return out
    raise ValueError(f"Неизвестный движок синтеза: {engine!r} (доступны: {', '.join(ENGINES)})")


#: разброс интонации по фразам: без него голос читает всё одной ровной волной
_PHRASE_PITCH = (0, 6, -5, 4, -4, 7, -6, 3, -2, 5)
_PHRASE_RATE = (0, 3, -2, 2, -3, 4, -3, 1, -1, 2)
#: сколько символов собираем в одну фразу, чтобы не звать сеть на каждое слово
_PHRASE_CHARS = 80


def _shift_delta(raw: Any, delta: int, unit: str) -> str:
    """«+0Hz» + 6 → «+6Hz»; мусор считаем нулём."""
    try:
        base = int(str(raw or 0).strip().rstrip(unit).replace("+", ""))
    except (TypeError, ValueError):
        base = 0
    return f"{base + delta:+d}{unit}"


def _speech_phrases(text: str) -> list[str]:
    """Фразы для живой речи: не длиннее абзаца, но и не по одному слову."""
    phrases: list[str] = []
    buffer = ""
    for sentence in split_sentences(text):
        candidate = f"{buffer} {sentence}".strip()
        if buffer and len(candidate) > _PHRASE_CHARS:
            phrases.append(buffer)
            buffer = sentence
        else:
            buffer = candidate
    if buffer:
        phrases.append(buffer)
    return phrases


def _concat_mp3(parts: list[Path], out: Path, gap: float = 0.14) -> Path | None:
    """Склеивает фразы с короткой паузой; None — если ffmpeg недоступен."""
    exe = shutil.which("ffmpeg")
    if not exe or len(parts) < 2:
        return None
    silence = out.with_name(f"{out.stem}_gap.mp3")
    listing = out.with_name(f"{out.stem}_list.txt")
    no_window: dict[str, Any] = (
        {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        if sys.platform.startswith("win")
        else {}
    )
    try:
        subprocess.run(
            [
                exe, "-y", "-loglevel", "error", "-f", "lavfi",
                "-i", "anullsrc=r=24000:cl=mono", "-t", f"{gap:.2f}",
                str(silence),
            ],
            check=True,
            capture_output=True,
            timeout=30,
            **no_window,
        )
        lines: list[str] = []
        for index, part in enumerate(parts):
            lines.append(f"file '{part.as_posix()}'")
            if index < len(parts) - 1:
                lines.append(f"file '{silence.as_posix()}'")
        listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
        subprocess.run(
            [
                exe, "-y", "-loglevel", "error", "-f", "concat",
                "-safe", "0", "-i", str(listing), "-c", "copy", str(out),
            ],
            check=True,
            capture_output=True,
            timeout=60,
            **no_window,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug(f"Склейка речи не удалась: {exc}")
        return None
    finally:
        silence.unlink(missing_ok=True)
        listing.unlink(missing_ok=True)
    return out if out.is_file() and out.stat().st_size else None


def synthesize_lively(
    engine: str,
    text: str,
    voice: str,
    rate: str,
    volume: str,
    model: str = "",
    api_key: str = "",
    pitch: str = "+0Hz",
) -> Path:
    """Живая речь: каждая фраза читается со своим оттенком интонации.

    edge-tts на одном вызове читает весь текст ровно, и это слышно как
    робота. Поэтому текст режется на фразы, каждая синтезируется с небольшой
    разницей в высоте и скорости, а паузы между ними склеивает ffmpeg.
    Остальные движки и любой сбой — обычный цельный синтез.
    """
    if (engine or "").strip() != "edge-tts":
        return synthesize_text(engine, text, voice, rate, volume, model, api_key, pitch)
    phrases = _speech_phrases(text)
    if len(phrases) < 2:
        return synthesize_text(engine, text, voice, rate, volume, model, api_key, pitch)
    parts: list[Path] = []
    try:
        for index, phrase in enumerate(phrases):
            parts.append(
                synthesize_text(
                    "edge-tts",
                    phrase,
                    voice,
                    _shift_delta(rate, _PHRASE_RATE[index % len(_PHRASE_RATE)], "%"),
                    volume,
                    model,
                    api_key,
                    _shift_delta(pitch, _PHRASE_PITCH[index % len(_PHRASE_PITCH)], "Hz"),
                )
            )
        out = Path(tempfile.gettempdir()) / f"nemus_tts_{uuid.uuid4().hex}.mp3"
        merged = _concat_mp3(parts, out)
        if merged is not None:
            return merged
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Живая речь не собралась ({exc}) — читаю целиком")
    finally:
        for part in parts:
            part.unlink(missing_ok=True)
    return synthesize_text(engine, text, voice, rate, volume, model, api_key, pitch)


def list_engine_voices(engine: str, api_key: str = "") -> list[dict[str, str]]:
    """Возвращает голоса движка в формате ``list_voices`` edge-tts.

    Для edge-tts — полный облачный список (нужен интернет), для openai —
    фиксированный список API, для system — установленные голоса Windows.
    """
    engine = (engine or "").strip()
    if engine == "edge-tts":
        import edge_tts

        return list(asyncio.run(edge_tts.list_voices()))
    if engine == "openai":
        return [dict(v) for v in OPENAI_VOICES]
    if engine == "silero":
        from nemus.voice.silero import VOICES

        return [dict(v) for v in VOICES]
    if engine == "system":
        if not _system_supported():
            return []
        script = (
            _PS_HEADER
            + "$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer\n"
            + "foreach ($v in $synth.GetInstalledVoices()) {\n"
            + "  if ($v.Enabled) {\n"
            + "    $i = $v.VoiceInfo\n"
            + "    Write-Output ($i.Name + [char]9 + $i.Culture.Name + [char]9 + $i.Gender.ToString())\n"
            + "  }\n"
            + "}\n"
            + "$synth.Dispose()\n"
        )
        try:
            raw = _run_powershell(script)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning(f"Список системных голосов недоступен: {exc}")
            return []
        voices: list[dict[str, str]] = []
        for line in raw.splitlines():
            parts = line.strip().split("\t")
            if len(parts) >= 2 and parts[0]:
                voices.append(
                    {"ShortName": parts[0], "Locale": parts[1], "Gender": parts[2] if len(parts) > 2 else ""}
                )
        return voices
    return []


class TTSEngine:
    """Синтезирует и воспроизводит речь строго последовательно (без наложений)."""

    def __init__(
        self,
        voice: str = "ru-RU-DmitryNeural",
        rate: str = "+0%",
        volume: str = "+0%",
        engine: str = "edge-tts",
        model: str = "",
        api_key: str = "",
    ) -> None:
        engine = (engine or "").strip()
        if engine not in ENGINES:
            logger.warning(f"Неизвестный движок синтеза {engine!r} — использую edge-tts.")
            engine = "edge-tts"
        self.voice = voice
        self.rate = rate
        self.volume = volume
        #: базовые настройки из «Озвучки», от них считаем эмоциональный оттенок
        self.base_rate = _percent(rate)
        self.base_volume = _percent(volume)
        self.engine = engine
        self.model = model
        self.api_key = api_key
        #: высота от эмоций: обида и усталость ниже, радость выше
        self.pitch = "+0Hz"

        self._queue: queue.Queue[str | None] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._running = False
        self._stop_flag = threading.Event()
        self._speaking = threading.Event()
        self._play_lock = threading.Lock()
        #: сколько фраз в работе (в очереди + синтезируется/звучит): без этого
        #: busy на миг становился False между взятием фразы из очереди и
        #: началом синтеза, и состояние «говорит» у аватара пропадало
        self._pending = 0
        self._pending_lock = threading.Lock()

    def apply_emotion(self, *, mood: int = 0, energy: int = 65, hurt: int = 0) -> None:
        """Меняет скорость и громкость речи под текущее состояние.

        Обида и усталость делают голос тише и медленнее, хорошее настроение —
        чуть живее. Значения не выходят за разумные пределы, а базовые
        настройки из конфига остаются точкой отсчёта.
        """
        mood_delta = max(-1.0, min(1.0, mood / 100.0))
        energy_delta = max(-1.0, min(1.0, (energy - 65) / 35.0))
        hurt_delta = max(0.0, min(1.0, hurt / 100.0))
        rate = self.base_rate + round(
            mood_delta * 8 + energy_delta * 4 - hurt_delta * 7
        )
        volume = self.base_volume + round(
            mood_delta * 5 + energy_delta * 3 - hurt_delta * 6
        )
        rate = max(-30, min(30, rate))
        volume = max(-30, min(30, volume))
        pitch = round(mood_delta * 12 + energy_delta * 8 - hurt_delta * 10)
        self.rate = f"{rate:+d}%"
        self.volume = f"{volume:+d}%"
        self.pitch = f"{max(-30, min(30, pitch)):+d}Hz"

    def reset_emotion(self) -> None:
        """Возвращает голос к базовым настройкам."""
        self.rate = f"{self.base_rate:+d}%"
        self.volume = f"{self.base_volume:+d}%"
        self.pitch = "+0Hz"

    # ------------------------------------------------------------- synthesize
    def synthesize(self, text: str) -> Path:
        """Синтезирует текст выбранным движком и возвращает путь к файлу."""
        return synthesize_text(
            self.engine,
            text,
            self.voice,
            self.rate,
            self.volume,
            model=self.model,
            api_key=self.api_key,
            pitch=self.pitch,
        )

    # ---------------------------------------------------------------- playback
    @staticmethod
    def _decode(path: Path) -> tuple[Any, int]:
        import av
        import numpy as np

        container = av.open(str(path))
        stream = container.streams.audio[0]
        sample_rate = stream.rate or 24000
        resampler = av.AudioResampler(format="fltp", layout="mono", rate=sample_rate)
        chunks: list[Any] = []
        for frame in container.decode(stream):
            frame.pts = None
            for resampled in resampler.resample(frame):
                arr = resampled.to_ndarray()
                if arr.ndim == 2:
                    arr = arr[0]
                chunks.append(arr)
        container.close()
        if not chunks:
            return np.zeros(0, dtype=np.float32), sample_rate
        return np.concatenate(chunks), sample_rate

    # ------------------------------------------------------------------ worker
    def _ensure_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._running = True
        self._worker = threading.Thread(target=self._loop, daemon=True, name="tts")
        self._worker.start()

    def _loop(self) -> None:
        while self._running:
            try:
                text = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if text is None:
                break
            try:
                with self._play_lock:
                    self._play_text(text)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"TTS сбой: {exc}")
            finally:
                with self._pending_lock:
                    self._pending = max(0, self._pending - 1)

    # --------------------------------------------------------------- speaking
    def _play_text(self, text: str) -> None:
        import sounddevice as sd

        self._stop_flag.clear()
        sentences = split_sentences(text)
        if not sentences:
            return

        current: Path | None = None
        try:
            self._speaking.set()
            for i, sentence in enumerate(sentences):
                if self._stop_flag.is_set():
                    break
                # синтез текущего предложения (первое — сразу, дальше предзагрузка)
                if current is None:
                    current = self.synthesize(sentence)
                # предзагрузка следующего предложения параллельно воспроизведению
                nxt: dict[str, Any] = {}
                if i + 1 < len(sentences):
                    nxt["path"] = self.synthesize(sentences[i + 1])
                audio, sample_rate = self._decode(current)
                if audio.size and not self._stop_flag.is_set():
                    sd.play(audio, sample_rate)
                    sd.wait()
                current.unlink(missing_ok=True)
                current = nxt.get("path")
                if self._stop_flag.is_set():
                    if current is not None:
                        Path(current).unlink(missing_ok=True)
                    current = None
                    break
        finally:
            self._speaking.clear()
            if current is not None:
                Path(current).unlink(missing_ok=True)

    @property
    def is_speaking(self) -> bool:
        return self._speaking.is_set()

    @property
    def busy(self) -> bool:
        """Есть текущая или ожидающая озвучка (включая синтез)."""
        return (
            self._speaking.is_set()
            or self._pending > 0
            or not self._queue.empty()
        )

    # ------------------------------------------------------------------ speak
    def speak(self, text: str, block: bool = False) -> None:
        """Ставит текст в очередь (block=False) или озвучивает сразу (block=True)."""
        if not text.strip():
            return
        if block:
            with self._pending_lock:
                self._pending += 1
            try:
                with self._play_lock:
                    self._play_text(text)
            finally:
                with self._pending_lock:
                    self._pending = max(0, self._pending - 1)
            return
        self._ensure_worker()
        with self._pending_lock:
            self._pending += 1
        self._queue.put(text)

    def stop(self) -> None:
        """Обрывает текущую речь и очищает очередь (barge-in)."""
        self._stop_flag.set()
        dropped = 0
        while True:
            try:
                self._queue.get_nowait()
                dropped += 1
            except queue.Empty:
                break
        if dropped:
            with self._pending_lock:
                self._pending = max(0, self._pending - dropped)
        try:
            import sounddevice as sd

            sd.stop()
        except Exception:  # noqa: BLE001
            pass
        self._speaking.clear()

    def shutdown(self) -> None:
        self.stop()
        self._running = False
        self._queue.put(None)
