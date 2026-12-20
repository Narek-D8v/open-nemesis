"""Voice ID: локальный отпечаток голоса владельца.

Модель — WeSpeaker ResNet34 (ONNX, ~6.7 МБ, лицензия CC-BY-4.0) через
``onnxruntime``. Звук превращается в 80-канальные log-mel признаки (Kaldi
fbank, Hamming, CMN), модель даёт 256-мерный вектор; голоса сравниваются по
косинусной близости.

Во время настройки владелец произносит 3 фразы — сохраняется средний
отпечаток и порог, откалиброванный по сходству этих фраз. Если профиль есть,
команды с чужим голосом (телевизор, видео, другой человек) не уходят в STT.

Команды::

    python -m nemus.voice.voiceid enroll          # записать 3 фразы с микрофона
    python -m nemus.voice.voiceid test file.wav   # проверить запись
    python -m nemus.voice.voiceid status
    python -m nemus.voice.voiceid remove
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from nemus.config import PROJECT_ROOT
from nemus.utils.logger import logger

SAMPLE_RATE = 16000
NUM_MEL_BINS = 80
FRAME_LEN = 400  # 25 мс
FRAME_SHIFT = 160  # 10 мс
NFFT = 512
PREEMPH = 0.97
LOW_FREQ = 20.0
HIGH_FREQ = 8000.0
DEFAULT_THRESHOLD = 0.55

#: публичная ссылка на компактную квантованную модель (6.7 МБ)
MODEL_REPO = "onnx-community/wespeaker-voxceleb-resnet34-LM"
MODEL_FILE = "onnx/model_quantized.onnx"
MODEL_URL = f"https://huggingface.co/{MODEL_REPO}/resolve/main/{MODEL_FILE}"
DEFAULT_MODEL_PATH = "data/models/voiceid/model_quantized.onnx"
DEFAULT_PROFILE_PATH = "data/voice_id.json"


def _resolve(path: str | Path) -> Path:
    p = Path(path)
    if not p.is_absolute():
        p = PROJECT_ROOT / p
    return p


# ------------------------------------------------------------- fbank (Kaldi)
def _hz_to_mel(freq: np.ndarray | float) -> np.ndarray | float:
    return 1127.0 * np.log1p(np.asarray(freq) / 700.0)


def _mel_to_hz(mel: np.ndarray) -> np.ndarray:
    return 700.0 * (np.exp(mel / 1127.0) - 1.0)


def _mel_filterbank(
    n_mels: int = NUM_MEL_BINS,
    nfft: int = NFFT,
    sample_rate: int = SAMPLE_RATE,
    low_freq: float = LOW_FREQ,
    high_freq: float = HIGH_FREQ,
) -> np.ndarray:
    """Треугольные фильтры в шкале mel: матрица [nfft//2+1, n_mels]."""
    nyquist = sample_rate / 2.0
    high = min(high_freq, nyquist) if high_freq > 0 else nyquist
    mel_low, mel_high = _hz_to_mel(low_freq), _hz_to_mel(high)
    mel_points = np.linspace(mel_low, mel_high, n_mels + 2)
    hz_points = _mel_to_hz(mel_points)
    freqs = np.linspace(0.0, nyquist, nfft // 2 + 1)
    bank = np.zeros((freqs.size, n_mels), dtype=np.float32)
    for m in range(n_mels):
        left, center, right = hz_points[m], hz_points[m + 1], hz_points[m + 2]
        up = (freqs - left) / max(center - left, 1e-6)
        down = (right - freqs) / max(right - center, 1e-6)
        bank[:, m] = np.maximum(0.0, np.minimum(up, down))
    return bank


_FBANK_CACHE: dict[tuple[int, int], np.ndarray] = {}


def log_mel_fbank(
    audio: np.ndarray,
    sample_rate: int = SAMPLE_RATE,
    cmvn: bool = True,
) -> np.ndarray:
    """Kaldi-подобные log-mel признаки: [кадры, 80], float32."""
    x = np.asarray(audio, dtype=np.float32)
    if x.ndim > 1:
        x = x.mean(axis=1)
    if x.size == 0:
        return np.zeros((0, NUM_MEL_BINS), dtype=np.float32)
    if float(np.max(np.abs(x))) <= 1.5:
        x = x * 32768.0
    if x.size < FRAME_LEN:
        x = np.pad(x, (0, FRAME_LEN - x.size))
    num_frames = 1 + (x.size - FRAME_LEN) // FRAME_SHIFT
    idx = (
        np.arange(num_frames)[:, None] * FRAME_SHIFT
        + np.arange(FRAME_LEN)[None, :]
    )
    frames = x[idx].astype(np.float32)
    frames = frames - frames.mean(axis=1, keepdims=True)
    frames = np.concatenate(
        [frames[:, :1] * (1.0 - PREEMPH), frames[:, 1:] - PREEMPH * frames[:, :-1]],
        axis=1,
    )
    window = np.hamming(FRAME_LEN).astype(np.float32)
    frames *= window
    spectrum = np.fft.rfft(frames, n=NFFT, axis=1)
    power = (spectrum.real ** 2 + spectrum.imag ** 2).astype(np.float32)
    key = (NUM_MEL_BINS, NFFT)
    bank = _FBANK_CACHE.get(key)
    if bank is None:
        bank = _mel_filterbank()
        _FBANK_CACHE[key] = bank
    mel = power @ bank
    feats = np.log(np.maximum(mel, 1e-10)).astype(np.float32)
    if cmvn and feats.shape[0] > 0:
        feats = feats - feats.mean(axis=0, keepdims=True)
    return feats


# ------------------------------------------------------------------- модель
class VoiceIdEngine:
    """Обёртка над ONNX-моделью WeSpeaker ResNet34."""

    def __init__(self, model_path: str | Path = DEFAULT_MODEL_PATH) -> None:
        self.model_path = _resolve(model_path)
        self._session: Any = None

    @property
    def available(self) -> bool:
        return self.model_path.is_file()

    def _get_session(self) -> Any:
        if self._session is None:
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.log_severity_level = 3
            self._session = ort.InferenceSession(
                str(self.model_path),
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
        return self._session

    def embedding(self, audio: np.ndarray, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
        """Возвращает L2-нормированный вектор голоса (256 чисел)."""
        feats = log_mel_fbank(audio, sample_rate=sample_rate)
        if feats.shape[0] < 9:
            raise ValueError("Слишком короткая запись для Voice ID.")
        session = self._get_session()
        inputs = {session.get_inputs()[0].name: feats[None, :, :]}
        output = session.run(None, inputs)[0]
        vec = np.asarray(output, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(vec))
        if norm <= 1e-9:
            raise ValueError("Модель вернула нулевой отпечаток.")
        return vec / norm


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    a = np.asarray(a, dtype=np.float32).reshape(-1)
    b = np.asarray(b, dtype=np.float32).reshape(-1)
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom <= 1e-9:
        return 0.0
    return float(np.dot(a, b) / denom)


# ------------------------------------------------------------------ профиль
def load_profile(path: str | Path = DEFAULT_PROFILE_PATH) -> dict[str, Any] | None:
    try:
        raw = json.loads(_resolve(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict) or not raw.get("embedding"):
        return None
    return raw


def save_profile(profile: dict[str, Any], path: str | Path = DEFAULT_PROFILE_PATH) -> Path:
    target = _resolve(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(profile, ensure_ascii=False), encoding="utf-8")
    tmp.replace(target)
    return target


def build_profile(
    samples: list[np.ndarray],
    engine: VoiceIdEngine,
    threshold: float | None = None,
) -> dict[str, Any]:
    """Строит профиль по 2–5 записям голоса (обычно 3 фразы)."""
    if len(samples) < 2:
        raise ValueError("Нужно минимум 2 записи голоса (лучше 3).")
    vectors = [engine.embedding(s) for s in samples]
    mean = np.mean(np.stack(vectors), axis=0)
    mean = mean / max(float(np.linalg.norm(mean)), 1e-9)
    similarities = [
        cosine(vectors[i], vectors[j])
        for i in range(len(vectors))
        for j in range(i + 1, len(vectors))
    ]
    min_sim = min(similarities) if similarities else DEFAULT_THRESHOLD
    auto_threshold = float(min(0.72, max(0.35, min_sim - 0.15)))
    return {
        "version": 1,
        "model": "wespeaker-resnet34",
        "created": datetime.now(timezone.utc).isoformat(),
        "threshold": float(threshold) if threshold else round(auto_threshold, 3),
        "calibration": {
            "samples": len(vectors),
            "min_similarity": round(float(min_sim), 4),
            "mean_similarity": round(float(np.mean(similarities)), 4),
        },
        "embedding": [round(float(v), 6) for v in mean],
    }


def enroll_from_audio(
    samples: list[np.ndarray],
    model_path: str | Path = DEFAULT_MODEL_PATH,
    profile_path: str | Path = DEFAULT_PROFILE_PATH,
    threshold: float | None = None,
) -> dict[str, Any]:
    engine = VoiceIdEngine(model_path)
    if not engine.available:
        raise FileNotFoundError(f"Нет модели Voice ID: {engine.model_path}")
    profile = build_profile(samples, engine, threshold=threshold)
    save_profile(profile, profile_path)
    return profile


# --------------------------------------------------------------------- гейт
class VoiceIdGate:
    """Проверка «говорит ли владелец» для потока распознавания."""

    def __init__(self, config: Any) -> None:
        cfg = getattr(getattr(config, "voice", None), "voice_id", None)
        self.enabled = bool(getattr(cfg, "enabled", True))
        self.model_path = getattr(cfg, "model_path", DEFAULT_MODEL_PATH)
        self.profile_path = getattr(cfg, "profile_path", DEFAULT_PROFILE_PATH)
        cfg_threshold = float(getattr(cfg, "threshold", 0.0) or 0.0)
        self.profile = load_profile(self.profile_path) if self.enabled else None
        self.engine = VoiceIdEngine(self.model_path) if self.profile else None
        self._threshold_cfg = cfg_threshold
        if self.profile is None or self.engine is None or not self.engine.available:
            self.active = False
        else:
            self.active = True
        self.threshold = cfg_threshold or float(
            (self.profile or {}).get("threshold", DEFAULT_THRESHOLD)
        )

    def score(self, audio: np.ndarray) -> float | None:
        if not self.active or self.engine is None or self.profile is None:
            return None
        try:
            vector = self.engine.embedding(audio)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Voice ID: не удалось вычислить отпечаток: {exc}")
            return None
        return cosine(vector, np.asarray(self.profile["embedding"], dtype=np.float32))

    def accept(self, audio: np.ndarray) -> bool:
        """True — голос владельца (или проверка недоступна)."""
        if not self.active:
            return True
        score = self.score(audio)
        if score is None:
            return True  # сбой модели не должен блокировать голосовой ввод
        if score < self.threshold:
            logger.info(
                f"Voice ID: чужой голос (сходство {score:.2f} < {self.threshold:.2f}) — команда пропущена."
            )
            return False
        logger.debug(f"Voice ID: голос владельца (сходство {score:.2f}).")
        return True


# ---------------------------------------------------------------------- CLI
_ENROLL_PHRASES = (
    "Немуся, это мой голос. Запомни меня.",
    "Сегодня хорошая погода, и я рад тебя слышать.",
    "Открой блокнот и запиши список дел на завтра.",
)


def _read_wav(path: str | Path) -> tuple[np.ndarray, int]:
    import soundfile as sf

    data, sr = sf.read(str(path), dtype="float32", always_2d=False)
    if data.ndim > 1:
        data = data.mean(axis=1)
    if sr != SAMPLE_RATE:
        # простое ресемплирование через линейную интерполяцию
        ratio = SAMPLE_RATE / float(sr)
        n = max(1, int(len(data) * ratio))
        data = np.interp(np.linspace(0, len(data) - 1, n), np.arange(len(data)), data)
    return data.astype(np.float32), SAMPLE_RATE


def _record(seconds: float = 4.0) -> np.ndarray:
    import sounddevice as sd

    audio = sd.rec(
        int(seconds * SAMPLE_RATE),
        samplerate=SAMPLE_RATE,
        channels=1,
        dtype="float32",
    )
    sd.wait()
    return np.asarray(audio, dtype=np.float32).reshape(-1)


def _enroll_cli(args: argparse.Namespace) -> int:
    engine = VoiceIdEngine(args.model)
    if not engine.available:
        print(f"Модель не найдена: {engine.model_path}")
        return 1
    samples: list[np.ndarray] = []
    if args.wav:
        for path in args.wav:
            data, _ = _read_wav(path)
            samples.append(data)
    else:
        print("Запись голоса: 3 фразы по 4 секунды. Говорите спокойно, близко к микрофону.")
        for i, phrase in enumerate(_ENROLL_PHRASES, 1):
            print(f"\nФраза {i}/3: «{phrase}»")
            input("Нажмите Enter и произнесите фразу… ")
            audio = _record(4.0)
            if float(np.max(np.abs(audio))) < 1e-4:
                print("Тишина в записи — проверьте микрофон.")
                return 1
            samples.append(audio)
            time.sleep(0.3)
    try:
        profile = build_profile(samples, engine, threshold=args.threshold or None)
    except Exception as exc:  # noqa: BLE001
        print(f"Не удалось построить отпечаток: {exc}")
        return 1
    save_profile(profile, args.profile)
    cal = profile["calibration"]
    print(
        f"Готово. Отпечаток сохранён: {_resolve(args.profile)}\n"
        f"Порог сходства: {profile['threshold']} "
        f"(сходство фраз между собой: мин {cal['min_similarity']}, "
        f"среднее {cal['mean_similarity']})."
    )
    return 0


def _test_cli(args: argparse.Namespace) -> int:
    profile = load_profile(args.profile)
    if profile is None:
        print("Профиль Voice ID не найден. Сначала выполните: enroll")
        return 1
    engine = VoiceIdEngine(args.model)
    data, _ = _read_wav(args.file)
    score = cosine(engine.embedding(data), np.asarray(profile["embedding"], dtype=np.float32))
    threshold = float(args.threshold or profile.get("threshold", DEFAULT_THRESHOLD))
    verdict = "владелец" if score >= threshold else "чужой голос"
    print(f"Сходство: {score:.3f} (порог {threshold:.3f}) → {verdict}")
    return 0


def _status_cli(args: argparse.Namespace) -> int:
    profile = load_profile(args.profile)
    model = VoiceIdEngine(args.model)
    print(f"Модель: {'есть' if model.available else 'нет'} — {model.model_path}")
    if profile is None:
        print("Профиль: нет (голосовые команды не фильтруются)")
        return 0
    cal = profile.get("calibration") or {}
    print(
        f"Профиль: {_resolve(args.profile)}; порог {profile.get('threshold')}; "
        f"фраз при записи: {cal.get('samples', '?')}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Voice ID Немуси (WeSpeaker ResNet34)")
    parser.add_argument("--model", default=DEFAULT_MODEL_PATH, help="путь к ONNX-модели")
    parser.add_argument("--profile", default=DEFAULT_PROFILE_PATH, help="путь к профилю голоса")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_enroll = sub.add_parser("enroll", help="записать 3 фразы и сохранить отпечаток")
    p_enroll.add_argument("--wav", nargs="+", default=None, help="готовые wav-файлы вместо микрофона")
    p_enroll.add_argument("--threshold", type=float, default=0.0, help="порог вручную (0 — авто)")
    p_enroll.set_defaults(func=_enroll_cli)

    p_test = sub.add_parser("test", help="проверить wav-файл")
    p_test.add_argument("file")
    p_test.add_argument("--threshold", type=float, default=0.0)
    p_test.set_defaults(func=_test_cli)

    p_status = sub.add_parser("status", help="показать состояние Voice ID")
    p_status.set_defaults(func=_status_cli)

    p_remove = sub.add_parser("remove", help="удалить профиль голоса")
    p_remove.set_defaults(func=lambda a: (_resolve(a.profile).unlink(missing_ok=True), print("Профиль удалён."))[0] or 0)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())


__all__ = [
    "VoiceIdEngine",
    "VoiceIdGate",
    "build_profile",
    "cosine",
    "enroll_from_audio",
    "load_profile",
    "log_mel_fbank",
    "save_profile",
]
