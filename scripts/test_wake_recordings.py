"""Прогон сохранённых записей тренажёра через текущий wake-word детектор."""

from __future__ import annotations

import sys
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nemus.config import get_config  # noqa: E402
from nemus.voice.wakeword import VoskWakeWord, normalize_words  # noqa: E402


def main() -> int:
    session = Path(sys.argv[1]) if len(sys.argv) > 1 else sorted(
        (ROOT / "data" / "voice_training").iterdir()
    )[-1]
    cfg = get_config()
    ww = cfg.voice.wake_word
    words = normalize_words(list(ww.words))
    model = ROOT / ww.vosk_model_path
    detector = VoskWakeWord(model, words)
    print("mode:", detector.mode, "grammar:", detector.grammar_entries, "open:", detector.open_words)

    hits = 0
    total = 0
    for path in sorted(session.glob("*.wav")):
        with wave.open(str(path), "rb") as fh:
            rate = fh.getframerate()
            pcm = fh.readframes(fh.getnframes())
        if rate != 16000:
            print(path.name, "иная частота", rate)
            continue
        detector.reset()
        found = False
        block_bytes = int(16000 * 2 * 0.03)
        for i in range(0, len(pcm), block_bytes):
            if detector.feed(pcm[i : i + block_bytes]):
                found = True
                break
        total += 1
        hits += int(found)
        print(f"{path.name:18} {'ДА' if found else 'нет'}  cmd={detector.last_command!r} wake_only={detector.last_wake_only}")
        detector.reset()
    print(f"Итог: {hits}/{total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
