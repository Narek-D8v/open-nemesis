"""Тест движков синтеза речи: диспетчер, openai-голоса, Silero, Windows SAPI.

Без сети и API-ключей: openai проверяется на уровне диспетчера, Silero и
системный — реальным (офлайн) синтезом (модель Silero должна быть скачана).

Запуск:  venv\\Scripts\\python.exe scripts\\test_tts_engines.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nemus.voice.tts import (  # noqa: E402
    ENGINES,
    OPENAI_VOICES,
    TTSEngine,
    list_engine_voices,
    resolve_openai_key,
    split_sentences,
    synthesize_text,
)


def test_dispatch_unknown_engine() -> None:
    try:
        synthesize_text("bogus", "привет", "v", "+0%", "+0%")
    except ValueError as exc:
        assert "Неизвестный движок" in str(exc)
    else:
        raise AssertionError("Неизвестный движок должен давать ValueError")
    # сам движок при этом деградирует на edge-tts, а не падает
    engine = TTSEngine(engine="bogus")
    assert engine.engine == "edge-tts"
    print("  диспетчер: неизвестный движок → ValueError, TTSEngine → edge-tts")


def test_openai_no_key() -> None:
    try:
        synthesize_text("openai", "привет", "alloy", "+0%", "+0%", api_key="")
    except RuntimeError as exc:
        assert "API-ключ" in str(exc)
    else:
        raise AssertionError("openai без ключа должен давать RuntimeError")
    print("  openai без ключа: понятная ошибка")


def test_openai_voices_static() -> None:
    voices = list_engine_voices("openai")
    assert len(voices) == len(OPENAI_VOICES) >= 10
    assert all(v.get("ShortName") for v in voices)
    assert "alloy" in {v["ShortName"] for v in voices}
    print(f"  openai: фиксированный список из {len(voices)} голосов")


def test_resolve_openai_key() -> None:
    import types

    providers = {"openai": types.SimpleNamespace(api_key=" sk-test ")}
    assert resolve_openai_key(providers) == "sk-test"
    assert resolve_openai_key({}) == ""
    assert resolve_openai_key(None) == ""
    print("  resolve_openai_key: ок")


def test_silero_voices() -> None:
    from nemus.voice.silero import DEFAULT_SPEAKER, VOICES, speaker_name

    voices = list_engine_voices("silero")
    assert len(voices) == len(VOICES) >= 5
    assert all(v.get("ShortName") for v in voices)
    assert all(v.get("Label") for v in voices)
    assert speaker_name("ru-RU-baya") == "baya"
    assert speaker_name("baya") == "baya"
    assert speaker_name("ru-RU-nope") == DEFAULT_SPEAKER
    assert speaker_name("") == DEFAULT_SPEAKER
    print(f"  silero: {len(voices)} локальных голосов")


def test_silero_phrase_tones() -> None:
    from nemus.voice import silero

    # знак в конце фразы задаёт оттенок: ! выше, ? с паузой, … тише
    assert silero._phrase_tone("Привет!", 0)[1] > 1.5
    assert silero._phrase_tone("Ты где?", 0)[2] == 0.17
    assert silero._phrase_tone("Не знаю…", 0)[1] < 0
    assert silero._phrase_tone("Хорошо.", 0)[2] == 0.20
    # чередование высоты живое, но не выходит за предел оттенка
    pitches = [silero._phrase_tone("Текст.", i)[1] for i in range(8)]
    assert max(pitches) <= silero._PITCH_LIMIT
    assert min(pitches) >= -silero._PITCH_LIMIT
    assert len({round(p, 2) for p in pitches}) > 3
    print("  silero: оттенки по знаку фразы и чередование высоты")


def test_silero_emotion_per_phrase() -> None:
    from nemus.voice import silero

    if not silero.MODEL_PATH.is_file():
        print("  silero-оттенки: пропущено (модель не скачана)")
        return
    calls: list[tuple[float, float]] = []
    original = silero._shape

    def spy(src, out, tempo, pitch):  # noqa: ANN001, ANN202 — тестовая обёртка
        calls.append((tempo, pitch))
        return original(src, out, tempo, pitch)

    silero._shape = spy
    try:
        wav = synthesize_text(
            "silero", "Привет! Как дела? Не знаю…", "ru-RU-baya", "+0%", "+0%"
        )
    finally:
        silero._shape = original
    try:
        assert calls, "фразы не прошли через эмоциональную обработку"
        pitches = [pitch for _, pitch in calls]
        assert any(p > 0.5 for p in pitches), pitches
        assert any(p < -0.5 for p in pitches), pitches
        print(f"  silero: высота по фразам {[round(p, 1) for p in pitches]}")
    finally:
        wav.unlink(missing_ok=True)


def test_silero_synth() -> None:
    from nemus.voice.silero import MODEL_PATH

    if not MODEL_PATH.is_file():
        print("  silero-синтез: пропущено (модель не скачана)")
        return
    import soundfile as sf

    wav = synthesize_text("silero", "Привет! Я Немуся, как твои дела?", "ru-RU-baya", "+0%", "+0%")
    data, rate = sf.read(str(wav), dtype="float32")
    print(f"  silero WAV: {round(len(data) / rate, 2)} с, {rate} Гц")
    assert rate == 48000
    assert len(data) / rate > 0.8, "Silero вернул слишком короткий звук"
    wav.unlink(missing_ok=True)


def test_system_voices_and_synth() -> None:
    if not sys.platform.startswith("win"):
        print("  системный движок: пропущено (не Windows)")
        return
    voices = list_engine_voices("system")
    print(f"  системные голоса Windows: {len(voices)} — {[v['ShortName'] for v in voices][:4]}")
    assert all(v.get("ShortName") for v in voices)
    voice = voices[0]["ShortName"] if voices else ""
    wav = synthesize_text("system", "Привет, я Немуся!", voice, "+0%", "+0%")
    size = wav.stat().st_size
    print(f"  WAV: {size} байт (голос: {voice or 'по умолчанию'})")
    assert size > 1000, "системный синтез вернул пустой файл"
    wav.unlink(missing_ok=True)


def test_system_engine_normalizes() -> None:
    engine = TTSEngine(engine="system")
    assert engine.engine == "system"
    assert engine.synthesize.__self__ is engine
    print("  TTSEngine(engine='system'): ок")


def test_split_sentences() -> None:
    parts = split_sentences("Привет! Как дела? Нормально.")
    assert parts == ["Привет!", "Как дела?", "Нормально."]
    print("  split_sentences: ок")


def test_emotional_voice() -> None:
    engine = TTSEngine(rate="+0%", volume="+0%")
    engine.apply_emotion(mood=80, energy=90, hurt=0)
    happy_rate = int(engine.rate.rstrip("%"))
    happy_pitch = int(engine.pitch.rstrip("Hz"))
    engine.apply_emotion(mood=-80, energy=20, hurt=90)
    tired_rate = int(engine.rate.rstrip("%"))
    tired_pitch = int(engine.pitch.rstrip("Hz"))
    assert tired_rate < happy_rate, (happy_rate, tired_rate)
    assert int(engine.volume.rstrip("%")) < 0
    # чувства звучат и высотой голоса, а не только темпом
    assert tired_pitch < happy_pitch, (happy_pitch, tired_pitch)
    engine.reset_emotion()
    assert engine.rate == "+0%" and engine.volume == "+0%"
    assert engine.pitch == "+0Hz"

    from nemus.voice.silero import _MOOD_PITCH_LIMIT, mood_pitch

    assert mood_pitch("+20Hz") > 0
    assert mood_pitch("-20Hz") < 0
    assert abs(mood_pitch("+90Hz")) <= _MOOD_PITCH_LIMIT
    assert mood_pitch("мусор") == 0.0
    print("  эмоциональный голос: обида и усталость замедляют речь")


def main() -> int:
    assert ENGINES == ("edge-tts", "silero", "openai", "system")
    tests = [
        test_dispatch_unknown_engine,
        test_openai_no_key,
        test_openai_voices_static,
        test_resolve_openai_key,
        test_silero_voices,
        test_silero_phrase_tones,
        test_silero_emotion_per_phrase,
        test_silero_synth,
        test_system_voices_and_synth,
        test_system_engine_normalizes,
        test_split_sentences,
        test_emotional_voice,
    ]
    for test in tests:
        test()
    print("\nTTS ENGINES TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
