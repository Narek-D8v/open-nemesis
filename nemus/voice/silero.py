"""Локальный синтез речи Silero (torch, модель v5.6, русский язык).

Silero звучит заметно теплее облачных голосов и работает офлайн: модель
(≈148 МБ) скачивается один раз в ``data/models/silero`` и дальше грузится
из диска за пару секунд.

Модуль ничего не знает про движки и настройки: его задача — отдать звук.
Список голосов статический, поэтому его можно показать в настройках ещё до
загрузки модели.

Речь намеренно не читается одной ровной волной: каждое предложение —
отдельная фраза со своим оттенком. Восклицание звучит чуть выше и быстрее,
вопрос — с подъёмом и паузой, многоточие — тише и задумчивее; между
фразами лёгкое чередование высоты (в пределах ±3,5 %) и паузы по знаку.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any, Callable

import numpy as np

from nemus.config import DATA_DIR
from nemus.utils.logger import logger

#: версия русской модели: v5.6 — самая свежая, с автоматическими ударениями
MODEL_ID = "v5_6_ru"
MODEL_URL = f"https://models.silero.ai/models/tts/ru/{MODEL_ID}.pt"
MODEL_PATH = DATA_DIR / "models" / "silero" / f"{MODEL_ID}.pt"
SAMPLE_RATE = 48000

#: голоса модели; имя в ShortName — как у edge-tts, чтобы список не отличался
VOICES: list[dict[str, str]] = [
    {
        "ShortName": "ru-RU-baya",
        "Gender": "Female",
        "Label": "бая · тёплый, мягкий",
    },
    {
        "ShortName": "ru-RU-kseniya",
        "Gender": "Female",
        "Label": "ксения · спокойный",
    },
    {
        "ShortName": "ru-RU-xenia",
        "Gender": "Female",
        "Label": "ксения · звонкий",
    },
    {
        "ShortName": "ru-RU-aidar",
        "Gender": "Male",
        "Label": "айдар · мужской",
    },
    {
        "ShortName": "ru-RU-eugene",
        "Gender": "Male",
        "Label": "евгений · мужской",
    },
]

#: голос по умолчанию — самый тёплый женский
DEFAULT_SPEAKER = "baya"

#: сколько символов собираем в одну фразу: в коротких фразах слышно интонацию
_PHRASE_CHARS = 110
#: разброс темпа по фразам, %: без него голос читает ровной волной
_PHRASE_RATE = (0, 5, -4, 3, -3, 6, -5, 2)
#: разброс высоты по фразам, %: лёгкое «дыхание» интонации, не смена голоса
_PHRASE_PITCH = (0, 1.8, -1.2, 2.2, -1.6, 1.2, -2.0, 0.8)
#: пауза по умолчанию (фраза без знака или с запятой)
_GAP_SECONDS = 0.12
#: оттенок по последнему знаку фразы: (высота %, темп %, пауза после, сек)
_MARK_TONE: dict[str, tuple[float, float, float]] = {
    "!": (2.0, 2.0, 0.10),   # восклицание — живее и чуть выше
    "?": (1.5, 0.0, 0.17),   # вопрос — с подъёмом и паузой «ждёт ответа»
    "…": (-2.0, -3.0, 0.26),  # многоточие — тише и задумчивее
    ".": (0.0, 0.0, 0.20),    # точка — спокойный конец мысли
}
#: предел сдвига высоты: больше — уже другой человек, а не оттенок
_PITCH_LIMIT = 3.5
#: настроение тоже двигает высоту: 30 Гц от speech_style ≈ 10,5 %, но не больше
_MOOD_PITCH_LIMIT = 8.0

_SENTENCE_RE = re.compile(r"[^.!?…\n]+[.!?…\n]?", re.UNICODE)

#: загруженная модель и замок: torch-модель грузится один раз на процесс
_model: Any = None
_model_lock = threading.Lock()


def model_ready() -> bool:
    """Скачана ли модель (нужно, чтобы предупредить о загрузке в GUI)."""
    return MODEL_PATH.is_file() and MODEL_PATH.stat().st_size > 0


def speaker_name(voice: str) -> str:
    """«ru-RU-baya» / «baya» → «baya»; неизвестное имя → голос по умолчанию."""
    name = str(voice or "").strip()
    if "-" in name:
        name = name.rsplit("-", 1)[-1]
    name = name.strip().lower()
    known = {v["ShortName"].rsplit("-", 1)[-1] for v in VOICES}
    if name not in known:
        if name:
            logger.warning(
                f"Silero: неизвестный голос {voice!r} — говорю голосом {DEFAULT_SPEAKER}."
            )
        return DEFAULT_SPEAKER
    return name


# ------------------------------------------------------------------ загрузка
def ensure_model(
    progress: Callable[[int, int], None] | None = None,
    retries: int = 3,
) -> Path:
    """Скачивает модель Silero, если её ещё нет; возвращает путь к файлу."""
    if model_ready():
        return MODEL_PATH
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        import requests
    except ImportError as exc:  # noqa: BLE001
        raise RuntimeError("Для Silero TTS нужен пакет requests.") from exc

    last: Exception | None = None
    for attempt in range(retries):
        tmp = MODEL_PATH.with_suffix(f".{uuid.uuid4().hex}.part")
        try:
            logger.info(f"Silero: скачиваю модель {MODEL_ID} (~148 МБ)…")
            with requests.get(MODEL_URL, stream=True, timeout=(15, 120)) as response:
                response.raise_for_status()
                total = int(response.headers.get("Content-Length") or 0)
                done = 0
                shown = -1
                with tmp.open("wb") as handle:
                    for chunk in response.iter_content(1024 * 512):
                        handle.write(chunk)
                        done += len(chunk)
                        if progress is not None:
                            progress(done, total)
                        # лог не чаще, чем каждые 10 %: не засоряем файл
                        if total:
                            decile = done * 10 // total
                            if decile != shown:
                                shown = decile
                                logger.info(
                                    f"Silero: скачано {decile * 10} % "
                                    f"({done // (1024 * 1024)} из {total // (1024 * 1024)} МБ)"
                                )
            if tmp.stat().st_size == 0:
                raise RuntimeError("скачался пустой файл модели")
            tmp.replace(MODEL_PATH)
            logger.info(f"Silero: модель готова ({MODEL_PATH.stat().st_size // (1024 * 1024)} МБ)")
            return MODEL_PATH
        except Exception as exc:  # noqa: BLE001
            last = exc
            tmp.unlink(missing_ok=True)
            if attempt + 1 < retries:
                logger.warning(f"Silero: загрузка модели не удалась ({exc}) — повторяю")
    raise RuntimeError(
        "Не удалось скачать модель Silero. Нужен интернет при первом запуске "
        f"(модель {MODEL_ID}, ~148 МБ). Подробности: {last}"
    )


def _load_model() -> Any:
    """Грузит torch-модель из скачанного пакета (один раз на процесс)."""
    global _model
    if _model is not None:
        return _model
    with _model_lock:
        if _model is not None:
            return _model
        path = ensure_model()
        try:
            from torch import package
        except ImportError as exc:  # noqa: BLE001
            raise RuntimeError(
                "Для Silero TTS нужен torch. Установите: pip install torch"
            ) from exc
        logger.info("Silero: загружаю модель в память…")
        importer = package.PackageImporter(str(path))
        import warnings

        with warnings.catch_warnings():
            # код модели ругается на невалидный regex-escape в своей же строке
            warnings.simplefilter("ignore", SyntaxWarning)
            _model = importer.load_pickle("tts_models", "model")
        return _model


# ------------------------------------------------------------------- синтез
def _split_long(sentence: str) -> list[str]:
    """Делит длинное предложение по запятым; совсем без них — по длине."""
    parts: list[str] = []
    buffer = ""
    for chunk in re.split(r"(?<=[,;:])\s+", sentence):
        candidate = f"{buffer} {chunk}".strip()
        if buffer and len(candidate) > _PHRASE_CHARS:
            parts.append(buffer)
            buffer = chunk
        else:
            buffer = candidate
    if buffer:
        parts.append(buffer)
    result: list[str] = []
    for part in parts:
        if len(part) <= _PHRASE_CHARS:
            result.append(part)
            continue
        result.extend(
            part[i : i + _PHRASE_CHARS].strip()
            for i in range(0, len(part), _PHRASE_CHARS)
        )
    return [p for p in result if p]


def _phrases(text: str) -> list[str]:
    """Режет текст на предложения: у каждого свой интонационный оттенок.

    Склеивать предложения нельзя — тогда восклицание и вопрос получают
    один общий оттенок, и живая интонация пропадает.
    """
    pieces: list[str] = []
    for match in _SENTENCE_RE.finditer(text):
        sentence = match.group().strip()
        if not sentence:
            continue
        if len(sentence) <= _PHRASE_CHARS:
            pieces.append(sentence)
        else:
            pieces.extend(_split_long(sentence))
    return pieces or ([text.strip()] if text.strip() else [])


def _percent(raw: Any) -> int:
    try:
        return int(str(raw).strip().rstrip("%").replace("+", ""))
    except (TypeError, ValueError):
        return 0


def mood_pitch(raw: Any) -> float:
    """«+20Hz» → сдвиг высоты в процентах для офлайн-синтеза.

    Эмоции приходят в формате edge-tts (±30 Гц). Silero меняет высоту через
    частоту дискретизации, поэтому переводим Гц в проценты и ограничиваем:
    обида делает голос ниже, радость — выше, но без мультяшности.
    """
    try:
        hz = float(str(raw or 0).strip().rstrip("zH").replace("+", ""))
    except (TypeError, ValueError):
        return 0.0
    return max(-_MOOD_PITCH_LIMIT, min(_MOOD_PITCH_LIMIT, hz * 0.35))


def _phrase_tone(phrase: str, index: int) -> tuple[float, float, float]:
    """Эмоциональный оттенок фразы: (темп %, высота %, пауза после, сек).

    Рисунок складывается из знака в конце фразы и лёгкого чередования
    высоты — так речь не превращается в ровное чтение, но и не «поёт».
    """
    mark = phrase.rstrip()[-1:] if phrase.strip() else ""
    pitch, tempo, gap = _MARK_TONE.get(mark, (0.0, 0.0, _GAP_SECONDS))
    pitch += _PHRASE_PITCH[index % len(_PHRASE_PITCH)]
    tempo += _PHRASE_RATE[index % len(_PHRASE_RATE)]
    return tempo, max(-_PITCH_LIMIT, min(_PITCH_LIMIT, pitch)), gap


def _fade(data: np.ndarray, seconds: float = 0.008) -> np.ndarray:
    """Короткие плавные края фразы: без них склейка щёлкает."""
    edge = min(int(SAMPLE_RATE * seconds), data.shape[0] // 2)
    if edge <= 0:
        return data
    ramp = np.linspace(0.0, 1.0, edge, dtype=np.float32)
    data = data.copy()
    data[:edge] *= ramp
    data[-edge:] *= ramp[::-1]
    return data


def _shape(src: Path, out: Path, tempo: float, pitch: float) -> bool:
    """Меняет темп и высоту фразы независимо; False — если нет ffmpeg."""
    exe = shutil.which("ffmpeg")
    if not exe:
        return False
    tempo = max(0.5, min(2.0, tempo))
    filters: list[str] = []
    if abs(pitch) >= 0.05:
        # asetrate ускоряет и поднимает высоту, а atempo возвращает темп
        factor = 1.0 + pitch / 100.0
        filters.append(f"asetrate={SAMPLE_RATE * factor:.1f}")
        filters.append(f"aresample={SAMPLE_RATE}")
        tempo /= factor
    filters.append(f"atempo={max(0.5, min(2.0, tempo)):.3f}")
    no_window: dict[str, Any] = (
        {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        if os.name == "nt"
        else {}
    )
    try:
        subprocess.run(
            [
                exe, "-y", "-loglevel", "error", "-i", str(src),
                "-filter:a", ",".join(filters),
                str(out),
            ],
            check=True,
            capture_output=True,
            timeout=60,
            **no_window,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug(f"Silero: обработка фразы не удалась ({exc})")
        return False
    return out.is_file() and out.stat().st_size > 0


#: слова, которые Silero читает неправильно (put_yo превращает «е» в «ё»),
#: и их запись для верного произношения
_PRONUNCIATION: tuple[tuple[str, str], ...] = (
    ("Нарека", "Нарэка"),
    ("Нареку", "Нарэку"),
    ("Нареком", "Нарэком"),
    ("Нареке", "Нарэке"),
    ("Нарек", "Нарэк"),
)


def _fix_pronunciation(text: str) -> str:
    """Подменяет слова, которые синтезатор читает с лишним «ё»."""
    for word, spoken in _PRONUNCIATION:
        text = re.sub(word, spoken, text, flags=re.IGNORECASE)
    return text


def synthesize(
    text: str,
    voice: str,
    rate: str,
    volume: str,
    out: Path,
    pitch: str = "+0Hz",
) -> Path:
    """Синтезирует текст в WAV и возвращает путь к файлу."""
    import soundfile as sf

    model = _load_model()
    text = _fix_pronunciation(text)
    speaker = speaker_name(voice)
    base_rate = _percent(rate)
    mood_shift = mood_pitch(pitch)
    gain = max(0.1, min(2.0, 1.0 + _percent(volume) / 100.0))

    phrases = _phrases(text)
    if not phrases:
        raise RuntimeError("Silero: нечего озвучивать")

    have_ffmpeg = shutil.which("ffmpeg") is not None
    chunks: list[np.ndarray] = []
    temp_files: list[Path] = []
    gaps: list[np.ndarray] = []
    try:
        for index, phrase in enumerate(phrases):
            tempo, phrase_pitch, gap_seconds = _phrase_tone(phrase, index)
            # настроение сдвигает всю речь, пунктуация — только фразу
            phrase_pitch = max(
                -_MOOD_PITCH_LIMIT, min(_MOOD_PITCH_LIMIT, phrase_pitch + mood_shift)
            )
            audio = model.apply_tts(
                text=phrase,
                speaker=speaker,
                sample_rate=SAMPLE_RATE,
                put_accent=True,
                put_yo=True,
            )
            data = audio.detach().numpy().astype(np.float32).reshape(-1)
            if have_ffmpeg:
                step = Path(tempfile.gettempdir()) / f"silero_{uuid.uuid4().hex}"
                raw, shaped = step.with_suffix(".raw.wav"), step.with_suffix(".wav")
                temp_files.extend((raw, shaped))
                sf.write(str(raw), data, SAMPLE_RATE, subtype="PCM_16")
                if _shape(raw, shaped, 1.0 + (base_rate + tempo) / 100.0, phrase_pitch):
                    data, _ = sf.read(str(shaped), dtype="float32")
                # ffmpeg не сработал — фраза остаётся в исходном темпе
            data = np.clip(_fade(data) * gain, -1.0, 1.0)
            if chunks:
                chunks.append(gaps[-1])
            chunks.append(data)
            # пауза — уже с учётом знака этой фразы
            gaps.append(
                np.zeros(int(SAMPLE_RATE * gap_seconds), dtype=np.float32)
            )
        if not chunks:
            raise RuntimeError("Silero не вернул звук")
        sf.write(str(out), np.concatenate(chunks), SAMPLE_RATE, subtype="PCM_16")
    finally:
        for path in temp_files:
            path.unlink(missing_ok=True)
    if not out.is_file() or out.stat().st_size == 0:
        raise RuntimeError("Silero не вернул звук")
    return out
