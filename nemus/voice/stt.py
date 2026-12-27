"""Распознавание речи (STT): облако OpenAI с локальным faster-whisper.

Голосовые из Telegram — это OGG/Opus. Локальный Whisper на CPU расшифровывает
минуту речи десятки секунд, а при первом запуске ещё и скачивает модель на
сотни мегабайт; если сети нет — пользователь получает ошибку вместо текста.
Поэтому по умолчанию (``engine: auto``) используется облачная расшифровка
OpenAI: она принимает OGG напрямую, отвечает за секунды и не требует ffmpeg.
Локальный движок остаётся фолбэком — и единственным, если ключа нет.
"""

from __future__ import annotations

import base64
import mimetypes
import os
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from nemus.utils.logger import logger

if TYPE_CHECKING:  # numpy нужен только локальному Whisper: импорт ленивый,
    # чтобы облачная расшифровка работала в контейнере без numpy (Telegram).
    import numpy as np

#: таймаут одной расшифровки, сек: голосовое в Telegram редко длиннее минуты
CLOUD_TIMEOUT = 120.0

#: расширение → MIME: угадывание по реестру Windows иногда отдаёт
#: application/octet-stream, и Gemini пытается читать OGG как видео
_AUDIO_MIME = {
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".webm": "audio/webm",
    ".amr": "audio/amr",
}


def audio_mime(path: Path) -> str:
    """Настоящий MIME аудиофайла: по расширению, а не по реестру ОС."""
    known = _AUDIO_MIME.get(path.suffix.lower())
    if known:
        return known
    return mimetypes.guess_type(path.name)[0] or "audio/ogg"


def normalize_audio(audio: Any) -> Any:
    """PCM в float32 ±1 с подъёмом тихой записи.

    Тихий микрофон даёт амплитуду 0.01–0.03: наш VAD такую речь слышит, а
    Whisper/Silero VAD — нет, и расшифровка выходит пустой. Поднимаем тихую
    запись до пика ~0.6 (не больше чем в 30 раз), громкую не трогаем.
    """
    import numpy as np

    if isinstance(audio, (bytes, bytearray)):
        arr = np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0
    else:
        arr = np.asarray(audio)
        if arr.size == 0:
            return np.zeros(0, dtype=np.float32)
        if np.issubdtype(arr.dtype, np.integer) or float(np.max(np.abs(arr))) > 1.5:
            arr = arr.astype(np.float32) / 32768.0
        else:
            arr = arr.astype(np.float32)
    arr = np.asarray(arr, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return arr
    peak = float(np.max(np.abs(arr)))
    if peak > 1e-5:
        gain = max(1.0, min(0.6 / peak, 30.0))
        if gain > 1.0:
            arr = np.clip(arr * gain, -1.0, 1.0)
    return arr


def write_wav_pcm16(audio: Any, sample_rate: int = 16000) -> Path:
    """Сохраняет PCM (int16 или float ±1) во временный WAV 16 кГц моно."""
    import numpy as np

    arr = normalize_audio(audio)
    pcm = (np.clip(arr, -1.0, 1.0) * 32767.0).astype(np.int16)
    fd, name = tempfile.mkstemp(prefix="nemus-stt-", suffix=".wav")
    os.close(fd)
    path = Path(name)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return path


def _has_cyrillic(text: str) -> bool:
    """Есть ли в тексте русские буквы."""
    return any("а" <= ch.lower() <= "я" or ch.lower() == "ё" for ch in text or "")


def build_hotwords(config: Any) -> str:
    """Собирает подсказки-слова для STT: имя ассистента + частые команды."""
    words: list[str] = []
    name = getattr(getattr(config, "assistant", None), "name", "")
    if name:
        words.append(name)
    full_name = getattr(getattr(config, "assistant", None), "full_name", "")
    if full_name:
        words.append(full_name)
    wake_cfg = getattr(getattr(config, "voice", None), "wake_word", None)
    words.extend(getattr(wake_cfg, "words", None) or [])
    words.extend(
        [
            "открой", "закрой", "включи", "выключи", "запусти", "останови",
            "громче", "тише", "поставь", "напиши", "создай", "удали",
            "напомни", "таймер", "часы", "будильник", "музыка", "погода",
            "сверни", "разверни", "окна", "телеграм", "телеграмм", "Telegram",
            "ютуб", "YouTube", "гугл", "Google", "яндекс", "вконтакте",
            "хром", "Chrome", "блокнот", "калькулятор", "проводник",
            "спотифай", "Нарек",
        ]
    )
    stt = getattr(getattr(config, "voice", None), "stt", None)
    extra = getattr(stt, "hotwords", "") if stt is not None else ""
    if extra:
        words.extend(w for w in extra.replace(",", " ").split() if w)
    # убираем дубли, сохраняя порядок
    seen: set[str] = set()
    uniq = [w for w in words if not (w in seen or seen.add(w))]
    return " ".join(uniq)


class GeminiTranscriber:
    """Расшифровка аудио через Gemini ``generateContent`` (ключ Gemini).

    Модель ``gemini-3.5-transcribe`` отдаёт текст в поле
    ``audioTranscription``; это дешевле и быстрее локального Whisper, а
    бесплатный tier Gemini у пользователя уже есть. Принимает WAV/OGG/MP3
    как inline-данные — без ffmpeg.
    """

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-3.5-transcribe",
        language: str = "ru",
        prompt: str = "",
        api_base: str = "",
    ) -> None:
        if not api_key.strip():
            raise ValueError("Не задан API-ключ Gemini для распознавания речи.")
        self.api_key = api_key.strip()
        self.model = (model or "gemini-3.5-transcribe").strip()
        self.language = (language or "").strip()
        self.prompt = prompt.strip()
        self.api_base = (
            api_base or "https://generativelanguage.googleapis.com/v1beta"
        ).rstrip("/")

    def transcribe(self, path: str | Path, extra: str = "") -> str:
        """Возвращает текст аудиофайла; ошибки API пробрасываются наверх."""
        audio = Path(path)
        if not audio.is_file():
            raise FileNotFoundError(f"аудиофайл не найден: {audio}")
        mime = audio_mime(audio)
        instruction = (
            "Распознай речь из аудио дословно. Верни только распознанный текст, "
            "без комментариев и форматирования. Не переводи и не меняй язык."
        )
        if self.language == "ru":
            instruction += (
                " Речь на русском языке — пиши только русскими буквами, "
                "никогда не используй другие языки и иероглифы."
                " Если звучит только имя ассистента, верни «Немуся»."
            )
        if self.prompt:
            instruction += f" Возможные слова и имена: {self.prompt[:1000]}."
        if extra:
            instruction += f" {extra}"
        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": instruction},
                        {
                            "inline_data": {
                                "mime_type": mime,
                                "data": base64.b64encode(audio.read_bytes()).decode(),
                            }
                        },
                    ]
                }
            ],
            "generationConfig": {"temperature": 0},
        }
        response = httpx.post(
            f"{self.api_base}/models/{self.model}:generateContent",
            params={"key": self.api_key},
            json=payload,
            timeout=CLOUD_TIMEOUT,
        )
        if response.status_code >= 400:
            detail = response.text.strip()[:500]
            raise RuntimeError(
                f"Gemini STT вернул {response.status_code}: {detail or 'без текста'}"
            )
        data = response.json()
        for candidate in (data or {}).get("candidates", []) or []:
            for part in candidate.get("content", {}).get("parts", []) or []:
                transcription = part.get("audioTranscription") or {}
                text = transcription.get("text")
                if text:
                    return str(text).strip()
                if part.get("text"):
                    return str(part["text"]).strip()
        return ""


class OpenAITranscriber:
    """Расшифровка аудиофайла через ``/v1/audio/transcriptions`` OpenAI.

    Отправляем исходный файл (OGG/MP3/M4A), а не PCM: Telegram отдаёт OGG/Opus,
    API понимает его без перекодирования. Это убирает зависимость от ffmpeg и
    экономит время на декодирование.
    """

    def __init__(
        self,
        api_key: str,
        model: str = "gpt-4o-mini-transcribe",
        language: str = "ru",
        prompt: str = "",
        api_base: str = "",
    ) -> None:
        if not api_key.strip():
            raise ValueError("Не задан API-ключ OpenAI для распознавания речи.")
        self.api_key = api_key.strip()
        self.model = (model or "gpt-4o-mini-transcribe").strip()
        self.language = (language or "").strip()
        self.prompt = prompt.strip()
        self.api_base = (api_base or "https://api.openai.com/v1").rstrip("/")

    def transcribe(self, path: str | Path) -> str:
        """Возвращает текст аудиофайла; ошибки сети/API пробрасываются наверх."""
        audio = Path(path)
        if not audio.is_file():
            raise FileNotFoundError(f"аудиофайл не найден: {audio}")
        mime = audio_mime(audio)
        models = [self.model]
        if self.model != "whisper-1":
            # запасной вариант: новая модель может быть недоступна ключу
            models.append("whisper-1")
        last_error = ""
        for model in models:
            data: dict[str, str] = {"model": model}
            if self.language:
                data["language"] = self.language
            if self.prompt:
                data["prompt"] = self.prompt[:1000]
            # response_format=text не нужен: json даёт ещё и служебные поля
            with audio.open("rb") as fh:
                response = httpx.post(
                    f"{self.api_base}/audio/transcriptions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    data=data,
                    files={"file": (audio.name, fh, mime)},
                    timeout=CLOUD_TIMEOUT,
                )
            if response.status_code < 400:
                payload = response.json()
                text = payload.get("text") if isinstance(payload, dict) else ""
                return str(text or "").strip()
            last_error = response.text.strip()[:500]
            # 404/400 про модель — пробуем whisper-1, остальные ошибки сразу
            if response.status_code not in (400, 404) or "model" not in (
                last_error.lower()
            ):
                break
        raise RuntimeError(
            f"OpenAI STT вернул ошибку: {last_error or 'без текста'}"
        )


class STTEngine:
    """Лениво загружаемая модель faster-whisper с прогревом и быстрым decode."""

    def __init__(
        self,
        model: str = "small",
        language: str = "ru",
        device: str = "auto",
        beam_size: int = 5,
        hotwords: str = "",
        initial_prompt: str = "Это короткая голосовая команда ассистенту.",
    ) -> None:
        self.model_size = model
        self.language = language
        self.device = device
        # beam_size>1 заметно снижает ошибки распознавания коротких команд
        self.beam_size = max(1, int(beam_size))
        # подсказки-слова (hotwords) повышают вероятность верного варианта
        self.hotwords = hotwords.strip()
        self.initial_prompt = initial_prompt
        self._model: Any = None
        self._lock = threading.Lock()

    def _load(self) -> Any:
        with self._lock:
            if self._model is not None:
                return self._model
            from faster_whisper import WhisperModel

            device = self.device
            compute = "int8"
            if device in ("auto", ""):
                try:
                    import ctranslate2  # noqa: F401

                    device = (
                        "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
                    )
                except Exception:  # noqa: BLE001
                    device = "cpu"
            if device == "cuda":
                compute = "float16"
            cpu_threads = max(1, (os.cpu_count() or 4) - 1)
            logger.info(
                f"Загружаю STT-модель '{self.model_size}' на {device} ({compute}), "
                f"потоков CPU: {cpu_threads}…"
            )
            self._model = WhisperModel(
                self.model_size,
                device=device,
                compute_type=compute,
                cpu_threads=cpu_threads,
            )
            return self._model

    def warmup(self) -> bool:
        """Заранее грузит модель, чтобы первая команда обрабатывалась быстро."""
        try:
            self._load()
            logger.info("STT-модель прогрета.")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Не удалось прогреть STT: {exc}")
            return False

    def transcribe(self, audio: np.ndarray | bytes) -> str:
        """Распознаёт PCM-аудио (int16 @16кГц или float32) в текст."""
        import numpy as np  # ленивый импорт: облачному STT numpy не нужен

        arr = normalize_audio(audio)
        if arr.size == 0:
            return ""
        model = self._load()
        kwargs: dict[str, Any] = {
            "language": self.language,
            "beam_size": self.beam_size,
            # речь уже отрезал наш VAD; Silero-VAD внутри Whisper на тихом
            # микрофоне выбрасывал всю запись целиком («пустая расшифровка»)
            "vad_filter": False,
            "condition_on_previous_text": False,
            "temperature": 0.0,
            "initial_prompt": self.initial_prompt,
        }
        if self.hotwords:
            kwargs["hotwords"] = self.hotwords
        segments, _info = model.transcribe(arr, **kwargs)
        # шум и тишина: whisper выдаёт галлюцинации («спасибо», «включите
        # субтитры», фразы на других языках) — фильтруем по no_speech_prob
        parts = [
            seg.text.strip()
            for seg in segments
            if getattr(seg, "no_speech_prob", 0.0) < 0.8 and seg.text.strip()
        ]
        return " ".join(parts).strip()


class STTChain:
    """Быстрое распознавание PCM: облако (Gemini/OpenAI), затем локальный Whisper.

    Настройка ``voice.stt.engine``: ``auto`` — облако при наличии ключа (как
    у голосовых в Telegram), иначе локальный faster-whisper; ``gemini`` /
    ``openai`` — только этот провайдер; ``local`` — только локально.
    """

    def __init__(self, config: Any) -> None:
        stt_cfg = config.voice.stt
        self.language = stt_cfg.language
        self.hotwords = build_hotwords(config)
        self.engine = str(getattr(stt_cfg, "engine", "auto") or "auto").lower()
        self._stt_cfg = stt_cfg
        #: облачные движки по порядку: первый — основной, остальные — запасные
        self._clouds: list[tuple[str, Any]] = []
        #: поля для совместимости: первый облачный движок
        self._cloud: Any = None
        self._cloud_name = ""
        self._local: STTEngine | None = None
        self._lock = threading.Lock()
        providers = config.llm.providers
        # Groq Whisper: быстрый и точно пишет по-русски, в отличие от Gemini,
        # который короткую фразу путал с польской/китайской
        if self.engine in ("auto", "groq"):
            groq = providers.get("groq")
            if groq is not None and groq.api_key:
                try:
                    self._add_cloud(
                        "groq",
                        OpenAITranscriber(
                            api_key=groq.api_key,
                            model=getattr(
                                stt_cfg, "groq_model", "whisper-large-v3-turbo"
                            ),
                            language=self.language,
                            prompt=self.hotwords,
                            api_base=groq.api_base
                            or "https://api.groq.com/openai/v1",
                        ),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"Groq STT не настроен: {exc}")
            elif self.engine == "groq":
                logger.warning("STT: выбран Groq, но ключ не задан — локальный Whisper")
        if self.engine in ("auto", "gemini"):
            gem = providers.get("gemini")
            if gem is not None and gem.api_key:
                try:
                    self._add_cloud(
                        "gemini",
                        GeminiTranscriber(
                            api_key=gem.api_key,
                            model=getattr(
                                stt_cfg, "gemini_model", "gemini-3.5-transcribe"
                            ),
                            language=self.language,
                            prompt=self.hotwords,
                        ),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"Gemini STT не настроен: {exc}")
            elif self.engine == "gemini":
                logger.warning("STT: выбран Gemini, но ключ не задан — локальный Whisper")
        if self.engine in ("auto", "openai"):
            oai = providers.get("openai")
            if oai is not None and oai.api_key:
                try:
                    self._add_cloud(
                        "openai",
                        OpenAITranscriber(
                            api_key=oai.api_key,
                            model=getattr(
                                stt_cfg, "cloud_model", "gpt-4o-mini-transcribe"
                            ),
                            language=self.language,
                            prompt=self.hotwords,
                            api_base=oai.api_base or "",
                        ),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"OpenAI STT не настроен: {exc}")
            elif self.engine == "openai":
                logger.warning("STT: выбран OpenAI, но ключ не задан — локальный Whisper")

    def _add_cloud(self, name: str, transcriber: Any) -> None:
        self._clouds.append((name, transcriber))
        if self._cloud is None:
            self._cloud = transcriber
            self._cloud_name = name

    @property
    def description(self) -> str:
        if self._clouds:
            names = ", ".join(name for name, _ in self._clouds)
            return f"облако {names} (запасной — локальный Whisper)"
        return f"локальный faster-whisper '{self._stt_cfg.model}'"

    @property
    def needs_local(self) -> bool:
        """Нужно ли греть локальный Whisper."""
        return self._cloud is None

    def _warm_local(self) -> bool:
        try:
            self._local_engine()
            logger.info("STT-модель прогрета.")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Не удалось прогреть STT: {exc}")
            return False

    def warmup(self) -> bool:
        """Готовит движок заранее, чтобы первая команда не ждала.

        Локальный Whisper греем и при работающем облаке: если облако
        споткнётся о короткую фразу, запасная модель должна ответить без
        2-секундной загрузки.
        """
        if self._clouds:
            threading.Thread(
                target=self._warm_local, daemon=True, name="stt-local-warmup"
            ).start()
            return True
        return self._warm_local()

    def _local_engine(self) -> STTEngine:
        with self._lock:
            if self._local is None:
                self._local = STTEngine(
                    model=self._stt_cfg.model,
                    language=self._stt_cfg.language,
                    device=self._stt_cfg.device,
                    beam_size=self._stt_cfg.beam_size,
                    hotwords=self.hotwords,
                )
            return self._local

    def transcribe(self, audio: Any) -> str:
        """PCM 16 кГц -> текст. Сбой облака не должен съедать команду."""
        arr = normalize_audio(audio)
        if arr.size == 0:
            return ""
        started = time.monotonic()
        if self._clouds:
            foreign = ""
            path = write_wav_pcm16(arr)
            try:
                for name, cloud in self._clouds:
                    try:
                        text = cloud.transcribe(path)
                        # Gemini иногда отвечает на другом языке (польский,
                        # хинди, китайский…): просим ещё раз по-русски
                        if name == "gemini" and text and not _has_cyrillic(text):
                            logger.info(
                                f"STT: Gemini вернул не по-русски: «{text[:60]}» — повторяю"
                            )
                            retry = cloud.transcribe(
                                path,
                                extra=(
                                    "В аудио звучит русская речь. Верни текст только "
                                    "русскими буквами, без перевода и без других языков."
                                    " Если это короткое обращение, напиши «Немуся»."
                                ),
                            )
                            if retry and _has_cyrillic(retry):
                                text = retry
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(f"STT: {name} не сработал ({exc})")
                        continue
                    if text and _has_cyrillic(text):
                        logger.info(
                            f"STT: {name} — {time.monotonic() - started:.2f} с"
                        )
                        return text
                    if text and not foreign:
                        foreign = text
                        logger.info(
                            f"STT: {name} вернул не по-русски: «{text[:60]}» — "
                            "пробую следующий движок"
                        )
                    elif not text:
                        logger.info(f"STT: {name} вернул пустой текст")
            finally:
                path.unlink(missing_ok=True)
            if foreign:
                logger.info(
                    f"STT: облако не распознало русскую речь «{foreign[:60]}» — "
                    "пробую локально"
                )
        try:
            local = self._local_engine().transcribe(arr)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"STT: локальный Whisper не сработал ({exc})")
            local = ""
        if local and _has_cyrillic(local):
            logger.info(f"STT: локальный Whisper — {time.monotonic() - started:.2f} с")
            return local
        if local:
            logger.info(f"STT: не русский текст «{local[:60]}» — отбрасываю")
        return ""
