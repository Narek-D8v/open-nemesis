"""Voice ID: локальный отпечаток голоса владельца.

Модель — WeSpeaker ResNet34 (ONNX, ~6.7 МБ, лицензия CC-BY-4.0) через
``onnxruntime``. Звук превращается в 80-канальные log-mel признаки (Kaldi
fbank, Hamming, CMN), модель даёт 256-мерный вектор; голоса сравниваются по
косинусной близости.

Во время настройки владелец произносит 8 фраз — сохраняется средний
отпечаток и порог, откалиброванный по сходству этих фраз. Если профиль есть,
команды с чужим голосом (телевизор, видео, другой человек) не уходят в STT.

Команды::

    python -m nemus.voice.voiceid enroll          # записать 8 фраз с микрофона
    python -m nemus.voice.voiceid test file.wav   # проверить запись
    python -m nemus.voice.voiceid status
    python -m nemus.voice.voiceid remove
"""

from __future__ import annotations

import argparse
import json
import math
import re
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


def pick_input_device() -> int | None:
    """Выбирает настоящий микрофон для записи.

    В Windows устройством ввода по умолчанию часто оказывается «Стерео микшер»
    или другой виртуальный драйвер: он отдаёт тишину, пока играет звук.
    Ищем реальный микрофон (Realtek, USB-микрофон и т. п.), а если не нашли —
    возвращаем None, чтобы sounddevice использовал системный ввод.
    """
    try:
        import sounddevice as sd

        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
        default = sd.default.device
        default_in = int(default[0]) if isinstance(default, (list, tuple)) and default else -1
    except Exception:  # noqa: BLE001
        return None
    bad_words = (
        "стерео микшер", "stereo mix", "микшер", "mix", "loopback", "переназнач",
        "what u hear", "virtual", "cable", "wave", "первичный драйвер",
    )
    best: tuple[int, int] | None = None
    for index, dev in enumerate(devices):
        try:
            if int(dev.get("max_input_channels") or 0) <= 0:
                continue
            name = str(dev.get("name") or "").lower()
            if any(word in name for word in bad_words):
                continue
            host = str(hostapis[int(dev.get("hostapi") or 0)].get("name") or "")
            # MME и DirectSound сами переводят частоту в 16 кГц; WASAPI
            # на части устройств не открывается с нужной частотой
            if host not in ("MME", "Windows DirectSound"):
                continue
            score = 0
            if any(key in name for key in ("микрофон", "microphone", "набор микрофонов", "mic")):
                score += 10
            if "realtek" in name:
                score += 5
            if "steam" in name:
                score -= 8  # виртуальный, молчит без стрима
            if host == "MME":
                score += 4  # через InputStream надёжнее DirectSound
            if index == default_in:
                score += 3
            if best is None or score > best[0]:
                best = (score, index)
        except Exception:  # noqa: BLE001
            continue
    if best is None or best[0] < 0:
        return None
    return int(best[1])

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
    """Строит профиль по 2–12 записям голоса (обычно 8 фраз)."""
    if len(samples) < 2:
        raise ValueError("Нужно минимум 2 записи голоса (лучше 8).")
    recorded = len(samples)
    vectors = [engine.embedding(s) for s in samples]
    if len(vectors) >= 4:
        # одна неудачная или шумная фраза не должна портить средний отпечаток
        # и занижать порог: отбрасываем явные выбросы по среднему сходству
        means = [
            float(
                np.mean([cosine(vectors[i], vectors[j]) for j in range(len(vectors)) if j != i])
            )
            for i in range(len(vectors))
        ]
        med = float(np.median(means))
        keep = [i for i, value in enumerate(means) if value >= med - 0.12]
        if 2 <= len(keep) < len(vectors):
            vectors = [vectors[i] for i in keep]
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
            "recorded": recorded,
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


# --------------------------------------------------- распознавание слов фразы
_PHRASE_WORD_RE = re.compile(r"[а-яёa-z]+", re.IGNORECASE)


def phrase_words(phrase: str) -> list[str]:
    """Слова фразы для записи (без знаков препинания)."""
    return _PHRASE_WORD_RE.findall((phrase or "").lower())


def _word_matches(heard: str, expected: str) -> bool:
    """Похоже ли услышанное слово на слово фразы."""
    from nemus.voice.wakeword import phonetic_distance, phonetic_key

    hk = phonetic_key(heard)
    ek = phonetic_key(expected)
    if not hk or not ek:
        return False
    if hk == ek:
        return True
    limit = 1 if max(len(hk), len(ek)) < 7 else 2
    if phonetic_distance(hk, ek) <= limit:
        return True
    # недописанное слово в промежуточном результате распознавания
    if len(hk) >= 3 and len(ek) >= 3:
        return ek.startswith(hk) or hk.startswith(ek)
    return False


class PhraseTracker:
    """Считает, сколько слов фразы уже распознано во время записи.

    Используется для подсветки слов в окне записи голоса: слова
    загораются по очереди, когда локальное распознавание их услышало.
    """

    def __init__(self, phrase: str) -> None:
        self.words = phrase_words(phrase)
        self.matched = 0

    @property
    def total(self) -> int:
        return len(self.words)

    @property
    def done(self) -> bool:
        return self.total > 0 and self.matched >= self.total

    def reset(self) -> None:
        self.matched = 0

    def update(self, heard: str) -> int:
        """Обновляет прогресс по распознанному тексту, возвращает число слов."""
        tokens = phrase_words(heard)
        matched = 0
        cursor = 0
        for word in self.words:
            found = -1
            for index in range(cursor, len(tokens)):
                if _word_matches(tokens[index], word):
                    found = index
                    break
            if found < 0:
                break
            matched += 1
            cursor = found + 1
        self.matched = max(self.matched, matched)
        return self.matched


# --------------------------------------------------------------------- гейт
#: короткие записи («да», «стоп», «Немуся») не годятся для отпечатка — пропускаем
MIN_SPEECH_SECONDS = 1.0
#: максимальный порог после смягчения: чужие голоса дают ~0.03–0.09,
#: поэтому 0.25 не пропускает чужих, но надёжнее пускает владельца
SOFTENED_MAX_THRESHOLD = 0.25


def speech_bounds(
    audio: np.ndarray, sample_rate: int = SAMPLE_RATE, frame_s: float = 0.02
) -> tuple[int, int, float]:
    """Находит речь в записи: (начало, конец, длительность речи в секундах).

    Нужно, чтобы отпечаток голоса считался только по голосу, без длинной
    тишины до и после фразы, и чтобы короткое «Немуся» не проверялось вовсе.
    """
    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return 0, 0, 0.0
    if float(np.max(np.abs(arr))) > 1.5:
        arr = arr / 32768.0
    frame = max(1, int(frame_s * sample_rate))
    count = arr.size // frame
    if count <= 0:
        return 0, arr.size, 0.0
    frames = arr[: count * frame].reshape(count, frame)
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    top = float(np.percentile(rms, 95))
    if top <= 1e-5:
        return 0, arr.size, 0.0
    active = np.flatnonzero(rms >= max(top * 0.12, 0.002))
    if active.size == 0:
        return 0, arr.size, 0.0
    start = int(active[0]) * frame
    end = int(active[-1] + 1) * frame
    return start, end, float(active.size) * frame_s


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
        base_threshold = cfg_threshold or float(
            (self.profile or {}).get("threshold", DEFAULT_THRESHOLD)
        )
        # смягчаем порог: не выше 0.30, чтобы владелец не переспрашивал имя
        self.threshold = min(base_threshold, SOFTENED_MAX_THRESHOLD)

    def score(self, audio: np.ndarray) -> float | None:
        if not self.active or self.engine is None or self.profile is None:
            return None
        try:
            start, end, _ = speech_bounds(audio)
            clip = np.asarray(audio, dtype=np.float32).reshape(-1)[start:end]
            if clip.size == 0:
                clip = np.asarray(audio, dtype=np.float32).reshape(-1)
            vector = self.engine.embedding(clip)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Voice ID: не удалось вычислить отпечаток: {exc}")
            return None
        return cosine(vector, np.asarray(self.profile["embedding"], dtype=np.float32))

    def accept(self, audio: np.ndarray) -> bool:
        """True — голос владельца (или проверка недоступна)."""
        if not self.active:
            return True
        # одно короткое слово активации («Немуся») — слишком мало речи для
        # отпечатка голоса: модель выдаёт случайный вектор и ошибочно
        # отбрасывает владельца. Короткую запись пропускаем к STT.
        _, _, speech = speech_bounds(audio)
        if speech < MIN_SPEECH_SECONDS:
            logger.debug(
                f"Voice ID: речи {speech:.2f} с — слишком короткая запись, не проверяю."
            )
            return True
        score = self.score(audio)
        if score is None:
            return True  # сбой модели не должен блокировать голосовой ввод
        threshold = self.threshold
        if speech < 4.0:
            # короткая команда даёт менее устойчивый отпечаток — сильно
            # смягчаем порог, чтобы владелец не переспрашивал по несколько раз
            threshold = min(threshold, max(0.10, threshold * 0.5))
        if score < threshold:
            logger.info(
                f"Voice ID: чужой голос (сходство {score:.2f} < {threshold:.2f}, речи {speech:.1f} с) — команда пропущена."
            )
            return False
        logger.info(
            f"Voice ID: голос владельца (сходство {score:.2f}, порог {threshold:.2f}, речи {speech:.1f} с)."
        )
        return True


# ---------------------------------------------------------------------- CLI
_ENROLL_PHRASES = (
    "Немуся, это мой голос. Запомни меня.",
    "Сегодня хорошая погода, и я рад тебя слышать.",
    "Открой блокнот и запиши список дел на завтра.",
    "Пожалуйста, поставь тихую музыку для работы.",
    "Напомни мне позвонить маме в шесть часов вечера.",
    "Расскажи короткую новость и включи любимую песню.",
    "Сколько времени осталось до конца рабочего дня?",
    "Спасибо, что помогаешь мне каждый день.",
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
        device=pick_input_device(),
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
        print(
            f"Запись голоса: {len(_ENROLL_PHRASES)} фраз по 4 секунды. "
            "Говорите спокойно, близко к микрофону."
        )
        for i, phrase in enumerate(_ENROLL_PHRASES, 1):
            print(f"\nФраза {i}/{len(_ENROLL_PHRASES)}: «{phrase}»")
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

    p_enroll = sub.add_parser("enroll", help="записать 8 фраз и сохранить отпечаток")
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
