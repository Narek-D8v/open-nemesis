"""Тренажёр голосового распознавания Немуси.

Показывает фразу и стиль речи, записывает 4 секунды с микрофона, сохраняет
WAV и сразу печатает, что услышал текущий STT и распознано ли слово
активации. Записи можно потом разобрать офлайн и подстроить пороги.
"""

from __future__ import annotations

import json
import sys
import time
import wave
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from nemus.config import get_config  # noqa: E402
from nemus.voice.audio import AudioConfig, Recorder, block_rms  # noqa: E402
from nemus.voice.stt import STTChain  # noqa: E402
from nemus.voice.voiceid import speech_bounds  # noqa: E402
from nemus.voice.wakeword import (  # noqa: E402
    normalize_words,
    strip_wake_prefix,
)

#: фразы для проверки: имя отдельно и короткие команды после имени
PHRASES = [
    "Немуся",
    "Немуся, открой блокнот",
    "Немуся, который час",
    "Немуся, включи музыку",
    "Немуся, как дела",
    "Немуся, стоп",
]

#: стили речи: название для лога и подсказка пользователю
STYLES = [
    ("обычный", "обычным голосом"),
    ("шёпот", "шёпотом"),
    ("громко", "громко, как крик"),
    ("быстро", "быстро, скороговоркой"),
]

RECORD_SECONDS = 4.0


def record_fixed(recorder: Recorder, seconds: float) -> np.ndarray:
    """Пишет микрофон заданное время и возвращает PCM int16."""
    rate = recorder.config.sample_rate
    target = int(rate * seconds)
    chunks: list[np.ndarray] = []
    got = 0
    deadline = time.monotonic() + seconds + 6.0
    while got < target and time.monotonic() < deadline:
        try:
            block = recorder.read_block()
        except TimeoutError:
            continue
        chunks.append(block)
        got += len(block)
    if not chunks:
        return np.zeros(0, dtype=np.int16)
    return np.concatenate(chunks)[:target].astype(np.int16)


def save_wav(path: Path, audio: np.ndarray, sample_rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as fh:
        fh.setnchannels(1)
        fh.setsampwidth(2)
        fh.setframerate(sample_rate)
        fh.writeframes(audio.astype(np.int16).tobytes())


def main() -> int:
    config = get_config()
    rate = int(getattr(config.voice, "sample_rate", 16000) or 16000)
    # в конфиге частота может быть в AudioConfig по умолчанию
    audio_cfg = AudioConfig(sample_rate=rate)
    recorder = Recorder(audio_cfg)
    try:
        recorder.open()
    except Exception as exc:  # noqa: BLE001
        print(f"Нет доступа к микрофону: {exc}")
        return 1

    try:
        stt = STTChain(config)
    except Exception as exc:  # noqa: BLE001
        print(f"STT недоступен: {exc}")
        recorder.close()
        return 1

    words = normalize_words(
        list(
            getattr(
                getattr(config.voice, "wake_word", None), "words", None
            )
            or ["Немуся"]
        )
    )
    session_dir = (
        ROOT / "data" / "voice_training" / datetime.now().strftime("%Y%m%d_%H%M%S")
    )
    session_dir.mkdir(parents=True, exist_ok=True)
    report_path = session_dir / "results.jsonl"
    total = len(PHRASES) * len(STYLES)
    print("Тренажёр Немуси")
    print(f"Записи сохраняются в: {session_dir}")
    print(f"STT: {stt.description}")
    print(f"Слово активации: {', '.join(words)}")
    print("Отвечай на вопросы в этом окне. Для выхода нажми Ctrl+C.\n")

    results: list[dict[str, object]] = []
    index = 0
    try:
        for phrase in PHRASES:
            for style_key, style_hint in STYLES:
                index += 1
                print(f"[{index}/{total}] Скажи {style_hint}: «{phrase}»")
                try:
                    input("Enter — готов, дальше идёт запись... ")
                except EOFError:
                    print("\nНет ввода — останов.")
                    return 0
                for tick in ("3", "2", "1"):
                    print(tick, end=" ", flush=True)
                    time.sleep(0.7)
                print("ГОВОРИ!", flush=True)
                audio = record_fixed(recorder, RECORD_SECONDS)
                print("Готово, обрабатываю...", flush=True)
                if audio.size == 0:
                    print("  Микрофон не дал звука.")
                    continue

                file_name = f"{index:02d}_{style_key}.wav"
                save_wav(session_dir / file_name, audio, rate)

                _, _, speech_s = speech_bounds(audio)
                peak = float(np.max(np.abs(audio.astype(np.float32)))) / 32768.0
                rms = block_rms(audio.astype(np.int16))

                try:
                    text = stt.transcribe(audio)
                except Exception as exc:  # noqa: BLE001
                    text = ""
                    print(f"  STT ошибка: {exc}")
                cleaned = strip_wake_prefix(text, words).strip()
                wake_ok = bool(text and cleaned != text.strip())
                print(f"  Речь: {speech_s:.2f} с, громкость: {rms:.3f} (пик {peak:.2f})")
                print(f"  Распознано: «{text or '—'}»")
                print(f"  Слово активации: {'да' if wake_ok else 'НЕТ'}\n")

                item = {
                    "index": index,
                    "phrase": phrase,
                    "style": style_key,
                    "file": file_name,
                    "transcript": text,
                    "wake_ok": wake_ok,
                    "speech_s": round(float(speech_s), 2),
                    "rms": round(float(rms), 4),
                    "peak": round(float(peak), 3),
                }
                results.append(item)
                with report_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    except KeyboardInterrupt:
        print("\nОстановлено пользователем.")
    finally:
        recorder.close()

    print("\nИтог сессии:")
    for style_key, _hint in STYLES:
        items = [r for r in results if r["style"] == style_key]
        if not items:
            continue
        wake_hits = sum(1 for r in items if r["wake_ok"])
        print(
            f"  {style_key}: записей {len(items)}, слово активации найдено "
            f"{wake_hits}/{len(items)}"
        )
    print(f"Файлы и results.jsonl: {session_dir}")
    print("Пришли этот путь или results.jsonl — по нему подстрою пороги.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
