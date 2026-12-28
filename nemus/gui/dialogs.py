"""Диалоги: настройки (в т.ч. вход в Spotify) и подтверждение вызова."""

from __future__ import annotations

import html
import json
import os
import re
import shlex
import sys
import threading
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, QObject, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QMouseEvent, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nemus import __version__, telegram_autostart
from nemus.config import (
    DATA_DIR,
    PROJECT_ROOT,
    MCPServerConfig,
    ModuleItemConfig,
    ProviderConfig,
    _resolve_path,
    apply_config_changes,
    config_changes,
    get_config,
    load_config,
    save_config,
)
from nemus.core.cleanup import DEFAULT_CLEANUP_DAYS, cleanup_storage, human_bytes
from nemus.core.language import REPLY_AUTO, REPLY_CHOICES
from nemus.core.language import normalize as normalize_lang
from nemus.core.mcp import MCP_PRESETS, parse_claude_config, parse_mcp_command
from nemus.core.modules.manifest import load_manifest
from nemus.core.providers import PROVIDER_SPECS
from nemus.core.providers.hf_download import format_bytes
from nemus.core.providers.llama_cpp import (
    LlamaCppInstallCancelled,
    install_llama_cpp,
    package_status,
)
from nemus.core.providers.models import list_models, static_models
from nemus.core.skills import load_skills, skill_highlights, skills_root
from nemus.core.tools.base import RiskLevel, Tool
from nemus.gui import i18n
from nemus.gui.module_settings import ModuleSettingsDialog
from nemus.gui.theme import (
    ACCENT_DANGER,
    ACCENT_PRIMARY,
    ACCENT_SUCCESS,
    ACCENT_WARNING,
    TEXT,
    TEXT_DIM,
    qss,
)
from nemus.gui.widgets import ROLE_FREE, ElidedLabel, ModelComboBox, ToggleSwitch
from nemus.utils.secrets import set_secret
from nemus.voice.silero import VOICES as SILERO_VOICES
from nemus.voice.tts import OPENAI_VOICES, TTSEngine, list_engine_voices, resolve_openai_key

PROVIDER_OPTIONS = list(PROVIDER_SPECS.keys())

_HINT = f"color:{TEXT_DIM};font-size:12px;"

#: дискретные периоды обновления инструментов MCP (секунды) — их ходит ползунок
_REFRESH_STEPS: tuple[int, ...] = (5, 15, 30, 60, 300, 900, 1800, 3600, 10800, 21600, 43200, 86400)


def _parse_user_ids(text: str) -> list[int]:
    """ID пользователей из строки «123, 456; 789» (мусор пропускаем)."""
    ids: list[int] = []
    for chunk in re.split(r"[,;\s]+", text or ""):
        value = chunk.strip()
        if not value:
            continue
        try:
            uid = int(value)
        except ValueError:
            continue
        if uid > 0:  # ID пользователя всегда положительный, группы — нет
            ids.append(uid)
    return ids


def _fmt_refresh(seconds: int) -> str:
    """5 → «5 с», 900 → «15 мин», 3600 → «1 ч», 86400 → «1 д»."""
    if seconds % 86400 == 0:
        return i18n.tr("mcp.unit_day", n=seconds // 86400)
    if seconds % 3600 == 0:
        return i18n.tr("mcp.unit_h", n=seconds // 3600)
    if seconds % 60 == 0:
        return i18n.tr("mcp.unit_min", n=seconds // 60)
    return i18n.tr("mcp.unit_s", n=seconds)

#: подписи риска берутся через i18n.tr на момент построения диалога
_RISK_KEYS = {
    RiskLevel.SAFE: ("risk.safe", ACCENT_SUCCESS),
    RiskLevel.MEDIUM: ("risk.medium", ACCENT_WARNING),
    RiskLevel.DANGEROUS: ("risk.dangerous", ACCENT_DANGER),
}


class _SpotifyAuthWorker(QThread):
    """Выполняет OAuth-вход Spotify в фоне, чтобы не блокировать GUI."""

    done = Signal(bool, str)

    def __init__(self, settings: Any) -> None:
        super().__init__()
        self._settings = settings

    def run(self) -> None:  # noqa: D102
        try:
            from nemus.core.tools.spotify import authorize

            path = authorize(self._settings, open_browser=True)
            self.done.emit(True, path)
        except Exception as exc:  # noqa: BLE001
            self.done.emit(False, str(exc))


def _redirect_uri_warning(uri: str) -> str:
    """Проверяет Redirect URI на типичные ошибки, из-за которых Spotify отказывает."""
    from nemus.core.tools.spotify import redirect_uri_problem

    return redirect_uri_problem(uri)


# ------------------------------------------------------------------- voices
#: запасной набор голосов edge-tts — показывается до загрузки полного списка
_FALLBACK_VOICES: list[dict[str, str]] = [
    {"ShortName": "ru-RU-DmitryNeural", "Gender": "Male"},
    {"ShortName": "ru-RU-SvetlanaNeural", "Gender": "Female"},
    {"ShortName": "uk-UA-OstapNeural", "Gender": "Male"},
    {"ShortName": "uk-UA-PolinaNeural", "Gender": "Female"},
    {"ShortName": "kk-KZ-DauletNeural", "Gender": "Male"},
    {"ShortName": "kk-KZ-AigulNeural", "Gender": "Female"},
    {"ShortName": "en-US-GuyNeural", "Gender": "Male"},
    {"ShortName": "en-US-JennyNeural", "Gender": "Female"},
    {"ShortName": "en-US-AriaNeural", "Gender": "Female"},
    {"ShortName": "en-GB-RyanNeural", "Gender": "Male"},
    {"ShortName": "en-GB-SoniaNeural", "Gender": "Female"},
    {"ShortName": "de-DE-ConradNeural", "Gender": "Male"},
    {"ShortName": "de-DE-KatjaNeural", "Gender": "Female"},
    {"ShortName": "fr-FR-HenriNeural", "Gender": "Male"},
    {"ShortName": "fr-FR-DeniseNeural", "Gender": "Female"},
    {"ShortName": "es-ES-AlvaroNeural", "Gender": "Male"},
    {"ShortName": "es-ES-ElviraNeural", "Gender": "Female"},
    {"ShortName": "it-IT-DiegoNeural", "Gender": "Male"},
    {"ShortName": "it-IT-ElsaNeural", "Gender": "Female"},
    {"ShortName": "pt-BR-AntonioNeural", "Gender": "Male"},
    {"ShortName": "pt-BR-FranciscaNeural", "Gender": "Female"},
    {"ShortName": "pl-PL-MarekNeural", "Gender": "Male"},
    {"ShortName": "pl-PL-ZofiaNeural", "Gender": "Female"},
    {"ShortName": "tr-TR-AhmetNeural", "Gender": "Male"},
    {"ShortName": "tr-TR-EmelNeural", "Gender": "Female"},
    {"ShortName": "ja-JP-KeitaNeural", "Gender": "Male"},
    {"ShortName": "ja-JP-NanamiNeural", "Gender": "Female"},
    {"ShortName": "zh-CN-YunxiNeural", "Gender": "Male"},
    {"ShortName": "zh-CN-XiaoxiaoNeural", "Gender": "Female"},
]


def _voice_parts(voice: Any) -> tuple[str, str, str, str]:
    """Нормализует запись ``list_voices`` → (имя, локаль, пол, подпись).

    У голосов без локали (OpenAI, системные Windows) локаль — пустая строка,
    такие голоса не фильтруются по языку и всегда показываются в списке.
    Подпись — человеческое название голоса (Silero), пусто — показываем имя.
    """
    if isinstance(voice, str):
        short = voice
        gender = ""
        label = ""
    else:
        short = str(voice.get("ShortName") or voice.get("short_name") or "")
        gender = str(voice.get("Gender") or voice.get("gender") or "")
        label = str(voice.get("Label") or "")
    parts = short.split("-")
    locale = "-".join(parts[:2]) if len(parts) >= 2 else ""
    return short, locale, gender, label


def _pct(value: int) -> str:
    """Проценты в формате edge-tts: «+0%», «-15%»."""
    return f"{value:+d}%"


def _pct_value(raw: Any) -> int:
    """Обратное преобразование: «+10%» → 10 (нечисла → 0)."""
    try:
        return int(str(raw).strip().rstrip("%").replace("+", ""))
    except (TypeError, ValueError):
        return 0


def _split_args(text: str) -> list[str]:
    """Кавычки учитывает, обратный слэш в путях Windows — нет."""
    lexer = shlex.shlex(text, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    lexer.escape = ""
    try:
        return list(lexer)
    except ValueError:
        return text.split()


def _soft_wrap(text: str, limit: int = 28) -> str:
    """Вставляет невидимые разрывы в токены без пробелов (пути, base64).

    QLabel с переносом по словам не режет длинный токен: минимум по ширине
    равен его длине, и текст уезжает за край диалога. Невидимый пробел
    (U+200B) даёт место переноса, внешний вид текста не меняется.
    """
    out: list[str] = []
    for token in re.split(r"(\s+)", str(text)):
        if len(token) <= limit or token.isspace():
            out.append(token)
            continue
        out.append(
            "".join(
                token[i : i + limit] + "\u200b" for i in range(0, len(token), limit)
            )
        )
    return "".join(out)


def _short_text(text: str, limit: int = 180) -> str:
    """Сжимает длинное описание скилла в одну читаемую фразу.

    Описания Agent Skills бывают по несколько абзацев: в списке они показаны
    кратко (полный текст — в подсказке), иначе строка распирает всю вкладку.
    """
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    cut = clean[:limit].rsplit(" ", 1)[0].rstrip(" ,.;:—-")
    return f"{cut}…"


def _parse_env(text: str) -> dict[str, str]:
    """«KEY=значение;KEY2=значение2» → словарь (пустые пары пропускаются)."""
    env: dict[str, str] = {}
    for chunk in text.replace("\n", ";").split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        key, _, value = chunk.partition("=")
        if key.strip():
            env[key.strip()] = value.strip()
    return env


# ------------------------------------------------------------------ workers
#: воркеры, которые не успели завершиться к закрытию диалога: держим в живых,
#: чтобы Python не удалил работающий QThread (это роняет Qt)
_DETACHED: set[QThread] = set()


class _VoicesWorker(QThread):
    """Загружает список голосов выбранного движка в фоне."""

    done = Signal(object)  # list | None (None — не удалось загрузить)

    def __init__(self, engine: str = "edge-tts", api_key: str = "") -> None:
        super().__init__()
        self._engine = engine
        self._api_key = api_key

    def run(self) -> None:  # noqa: D102
        try:
            voices = list_engine_voices(self._engine, self._api_key)
            self.done.emit(list(voices) if voices else None)
        except Exception:  # noqa: BLE001
            self.done.emit(None)


class _TTSPreviewWorker(QThread):
    """Озвучивает короткую фразу выбранным голосом (фон, не блокирует GUI)."""

    done = Signal(str)  # "" — ок, иначе текст ошибки

    def __init__(
        self,
        voice: str,
        rate: str,
        volume: str,
        text: str,
        engine: str = "edge-tts",
        model: str = "",
        api_key: str = "",
    ) -> None:
        super().__init__()
        self._engine = TTSEngine(
            voice=voice, rate=rate, volume=volume, engine=engine, model=model, api_key=api_key
        )
        self._text = text

    def run(self) -> None:  # noqa: D102
        try:
            self._engine.speak(self._text, block=True)
            self.done.emit("")
        except Exception as exc:  # noqa: BLE001
            self.done.emit(str(exc))

    def cancel(self) -> None:
        """Останавливает воспроизведение (вызывается из главного потока)."""
        try:
            self._engine.stop()
        except Exception:  # noqa: BLE001
            pass


class _VoiceIdWorker(QThread):
    """Записывает фразы с микрофона и строит профиль Voice ID.

    Как в настройке «Hey Google»: по одной фразе, с подсказками, общим
    прогрессом, живым уровнем микрофона и кнопкой «Повторить фразу».
    """

    progress = Signal(int, int, str)  # номер фразы, всего фраз, текст
    word_progress = Signal(int)  # сколько слов фразы уже распознано
    phase = Signal(str)  # prepare / recording / saved / processing
    level = Signal(float)  # громкость микрофона 0..1
    fraction = Signal(float)  # общий прогресс записи 0..1
    result = Signal(dict)  # готовый профиль (порог, калибровка)
    done = Signal(bool, str)  # ok, сообщение

    #: максимум секунд на одну фразу (запись кончится раньше, когда все
    #: слова фразы распознаны)
    PHRASE_SECONDS = 6.5
    #: пауза «приготовьтесь» перед каждой фразой
    PREPARE_SECONDS = 0.9

    def __init__(
        self, model_path: str = "", profile_path: str = "", threshold: float = 0.0
    ) -> None:
        super().__init__()
        self._model_path = model_path
        self._profile_path = profile_path
        self._threshold = float(threshold or 0.0)
        self._cancel = threading.Event()
        self._retry = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def retry(self) -> None:
        """Начать текущую фразу заново, не сбрасывая остальные записи."""
        self._retry.set()

    def run(self) -> None:  # noqa: D102
        try:
            self._run()
        except Exception as exc:  # noqa: BLE001
            self.done.emit(False, str(exc) or i18n.tr("voice.voiceid_cancelled"))

    def _record_phrase(
        self,
        np: Any,
        sd: Any,
        idx: int,
        total: int,
        rate: int,
        device: Any = None,
        tracker: Any = None,
        recognizer: Any = None,
    ) -> tuple[Any, str]:
        """Пишет одну фразу кусками: отдаёт уровень, прогресс и распознанные слова.

        Запись останавливается сама, когда все слова фразы услышаны
        (плюс короткий хвост), но не позже ``PHRASE_SECONDS``.
        """
        target = int(self.PHRASE_SECONDS * rate)
        block = max(1, int(rate * 0.05))
        chunks: list[Any] = []
        got = 0
        loud_samples = 0
        heard_final = ""
        last_matched = 0
        last_match_got = -1
        silence_samples = 0
        tail = int(rate * 0.4)
        if tracker is not None:
            tracker.reset()
            self.word_progress.emit(0)
        with sd.InputStream(
            samplerate=rate, channels=1, dtype="float32", blocksize=block, device=device
        ) as stream:
            while got < target:
                if self._cancel.is_set():
                    return None, "cancel"
                if self._retry.is_set():
                    return None, "retry"
                data, _overflow = stream.read(min(block, target - got))
                arr = np.asarray(data, dtype=np.float32).reshape(-1)
                if arr.size == 0:
                    break
                chunks.append(arr.copy())
                got += int(arr.size)
                rms = float(np.sqrt(np.mean(arr * arr)))
                self.level.emit(min(1.0, rms * 12.0))
                self.fraction.emit((idx - 1 + got / target) / total)
                if rms > 0.002:
                    loud_samples += int(arr.size)
                    silence_samples = 0
                else:
                    silence_samples += int(arr.size)
                if tracker is not None and recognizer is not None:
                    pcm = (
                        (np.clip(arr, -1.0, 1.0) * 32767.0)
                        .astype(np.int16)
                        .tobytes()
                    )
                    try:
                        if recognizer.AcceptWaveform(pcm):
                            res = json.loads(recognizer.Result() or "{}")
                            heard_final = (
                                heard_final + " " + str(res.get("text") or "")
                            ).strip()
                            heard = heard_final
                        else:
                            part = json.loads(recognizer.PartialResult() or "{}")
                            heard = (
                                heard_final + " " + str(part.get("partial") or "")
                            ).strip()
                    except Exception:  # noqa: BLE001
                        heard = heard_final
                    matched = tracker.update(heard)
                    if matched != last_matched:
                        last_matched = matched
                        last_match_got = got
                        self.word_progress.emit(matched)
                    if tracker.done and last_match_got >= 0 and got - last_match_got >= tail:
                        break
                # человек договорил и молчит — заканчиваем запись фразы
                if loud_samples >= int(rate * 0.3) and silence_samples >= int(rate * 1.0):
                    break
        if tracker is not None and recognizer is not None:
            # забираем финальный текст распознавания (в нём есть последнее слово)
            try:
                final = json.loads(recognizer.FinalResult() or "{}")
                heard = (heard_final + " " + str(final.get("text") or "")).strip()
                matched = tracker.update(heard)
                if matched != last_matched:
                    self.word_progress.emit(matched)
            except Exception:  # noqa: BLE001
                pass
        audio = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)
        # тишина или только шорох — просим проверить микрофон
        if float(np.max(np.abs(audio))) < 5e-4 or loud_samples < int(rate * 0.15):
            return audio, "silence"
        return audio, "ok"

    def _run(self) -> None:
        import numpy as np
        import sounddevice as sd

        from nemus.voice import mic_guard
        from nemus.voice.voiceid import (
            DEFAULT_MODEL_PATH,
            DEFAULT_PROFILE_PATH,
            SAMPLE_RATE,
            PhraseTracker,
            VoiceIdEngine,
            _ENROLL_PHRASES,
            build_profile,
            pick_input_device,
            save_profile,
        )
        from nemus.voice.wakeword import DEFAULT_MODEL as VOSK_MODEL

        engine = VoiceIdEngine(self._model_path or DEFAULT_MODEL_PATH)
        if not engine.available:
            self.done.emit(False, i18n.tr("voice.voiceid_no_model"))
            return
        # распознавание слов фразы для подсветки: локальный Vosk, без сети
        live_rec = None
        try:
            import vosk  # noqa: PLC0415

            vosk_dir = PROJECT_ROOT / "data" / "models" / VOSK_MODEL
            if vosk_dir.exists():
                live_model = vosk.Model(str(vosk_dir))
                live_rec = vosk.KaldiRecognizer(live_model, SAMPLE_RATE)
        except Exception as exc:  # noqa: BLE001
            from nemus.utils.logger import logger

            logger.debug(f"Voice ID: подсветка слов недоступна: {exc}")
        owner = f"voiceid-{os.getpid()}"
        # пока идёт запись, фоновая wake-слушалка молчит
        try:
            mic_guard.claim_manual(owner)
        except Exception:  # noqa: BLE001
            pass
        try:
            device = pick_input_device()
            phrases = list(_ENROLL_PHRASES)
            total = len(phrases)
            samples: list[Any] = []
            for idx, phrase in enumerate(phrases, 1):
                while True:
                    if self._cancel.is_set():
                        self.done.emit(False, i18n.tr("voice.voiceid_cancelled"))
                        return
                    self._retry.clear()
                    self.progress.emit(idx, total, phrase)
                    self.phase.emit("prepare")
                    self.fraction.emit((idx - 1) / total)
                    time.sleep(0)
                    if self._cancel.wait(self.PREPARE_SECONDS):
                        self.done.emit(False, i18n.tr("voice.voiceid_cancelled"))
                        return
                    self.phase.emit("recording")
                    tracker = PhraseTracker(phrase)
                    audio, status = self._record_phrase(
                        np,
                        sd,
                        idx,
                        total,
                        SAMPLE_RATE,
                        device,
                        tracker=tracker,
                        recognizer=live_rec,
                    )
                    self.level.emit(0.0)
                    if status == "cancel":
                        self.done.emit(False, i18n.tr("voice.voiceid_cancelled"))
                        return
                    if status == "retry":
                        continue
                    if status == "silence":
                        self.done.emit(False, i18n.tr("voice.voiceid_silence"))
                        return
                    samples.append(audio)
                    self.phase.emit("saved")
                    if self._cancel.wait(0.45):
                        self.done.emit(False, i18n.tr("voice.voiceid_cancelled"))
                        return
                    break
            if self._cancel.is_set():
                self.done.emit(False, i18n.tr("voice.voiceid_cancelled"))
                return
            self.phase.emit("processing")
            self.fraction.emit(1.0)
            profile = build_profile(
                samples, engine, threshold=self._threshold or None
            )
            save_profile(profile, self._profile_path or DEFAULT_PROFILE_PATH)
            self.result.emit(dict(profile))
            self.done.emit(True, "")
        finally:
            try:
                mic_guard.release_manual(owner)
            except Exception:  # noqa: BLE001
                pass


class _MCPProbeWorker(QThread):
    """Проверяет MCP-сервер: подключается, читает инструменты, отключается."""

    done = Signal(bool, str)

    def __init__(self, server: MCPServerConfig) -> None:
        super().__init__()
        self._server = server

    def run(self) -> None:  # noqa: D102
        try:
            from nemus.core.mcp import probe_server

            ok, message = probe_server(self._server)
            self.done.emit(ok, message)
        except Exception as exc:  # noqa: BLE001
            self.done.emit(False, str(exc))


class _MCPRefreshWorker(QThread):
    """Принудительно перечитывает инструменты живого MCP-менеджера в фоне."""

    done = Signal(bool, str)

    def __init__(self, manager: Any) -> None:
        super().__init__()
        self._manager = manager

    def run(self) -> None:  # noqa: D102
        try:
            self._manager.refresh()
            names = ", ".join(self._manager.tool_names)
            self.done.emit(True, names or i18n.tr("mcp.no_tools"))
        except Exception as exc:  # noqa: BLE001
            self.done.emit(False, str(exc))


class _UpdateWorker(QThread):
    """Спрашивает GitHub Releases в фоне: диалог не должен ждать сеть."""

    done = Signal(object)  # UpdateCheck

    def run(self) -> None:  # noqa: D102
        from nemus.core.updates import check_for_update

        try:
            self.done.emit(check_for_update())
        except Exception as exc:  # noqa: BLE001
            from nemus.core.updates import UpdateCheck

            self.done.emit(UpdateCheck(False, __version__, error=str(exc)))


class _UpdateApplyWorker(QThread):
    """Скачивает и устанавливает обновление в фоне."""

    progress = Signal(int, int)
    done = Signal(object)  # UpdateApplyResult

    def __init__(self, release: Any) -> None:
        super().__init__()
        self._release = release

    def run(self) -> None:  # noqa: D102
        from nemus.core.updates import UpdateApplyResult, apply_update

        try:
            result = apply_update(
                self._release,
                progress=lambda done, total: self.progress.emit(done, total),
            )
            self.done.emit(result)
        except Exception as exc:  # noqa: BLE001
            self.done.emit(UpdateApplyResult(False, str(exc)))


class _DiagnosticsWorker(QThread):
    """Собирает отчёт диагностики (включая Defender) вне GUI-потока."""

    done = Signal(object)  # Report

    def __init__(self, config: Any) -> None:
        super().__init__()
        self._config = config

    def run(self) -> None:  # noqa: D102
        from nemus.core.diagnostics import build_report

        try:
            self.done.emit(build_report(self._config))
        except Exception as exc:  # noqa: BLE001
            from nemus.core.diagnostics import Check, Report

            report = Report()
            report.add(Check("Диагностика", "fail", f"внутренняя ошибка: {exc}"))
            self.done.emit(report)


class _LlamaInstallWorker(QThread):
    """Ставит llama-cpp-python в venv, не блокируя окно настроек."""

    stage = Signal(str)
    progress = Signal(int, int)  # получено байт, всего байт (0 — неизвестно)
    done = Signal(bool, str, bool)  # ok, error, cancelled

    def __init__(self, force: bool = False) -> None:
        super().__init__()
        self._cancel = threading.Event()
        self._force = force

    def cancel_install(self) -> None:
        self._cancel.set()

    def run(self) -> None:  # noqa: D102
        try:
            install_llama_cpp(
                on_stage=self.stage.emit,
                cancel=self._cancel,
                on_progress=self.progress.emit,
                force=self._force,
            )
            self.done.emit(True, "", False)
        except LlamaCppInstallCancelled:
            self.done.emit(False, "", True)
        except Exception as exc:  # noqa: BLE001
            self.done.emit(False, str(exc), False)


class _ModelsWorker(QThread):
    """Тянет живой список моделей провайдера в фоне, не блокируя GUI."""

    done = Signal(str, list)

    def __init__(self, provider: str, cfg: Any) -> None:
        super().__init__()
        self._provider = provider
        self._cfg = cfg

    def run(self) -> None:  # noqa: D102
        try:
            models, _ = list_models(self._provider, self._cfg)
        except Exception:  # noqa: BLE001
            models = []
        self.done.emit(self._provider, models)


class _TelegramCheckWorker(QThread):
    """Проверяет токен бота через getMe, не блокируя GUI."""

    done = Signal(bool, str)

    def __init__(self, token: str) -> None:
        super().__init__()
        self._token = token

    def run(self) -> None:  # noqa: D102
        import urllib.request

        try:
            url = f"https://api.telegram.org/bot{self._token}/getMe"
            with urllib.request.urlopen(url, timeout=15) as response:
                data = json.loads(response.read().decode("utf-8"))
            if data.get("ok"):
                self.done.emit(True, str(data["result"].get("username") or ""))
            else:
                self.done.emit(False, str(data.get("description") or ""))
        except Exception as exc:  # noqa: BLE001
            # В тексте HTTPError может оказаться URL с токеном — маскируем
            self.done.emit(False, str(exc).replace(self._token, "***"))


class _MCPServerCard(QFrame):
    """Карточка одного MCP-сервера в списке: шапка с тумблером и статусом + форма.

    Живёт рядом с моделью ``server``: шапка (название, команда, счётчик
    инструментов, точка состояния) перерисовывается из неё, а форма пишет
    правки прямо в ``server`` — отдельного «толкания» не требуется.
    """

    probe_requested = Signal(object)  # просит диалог проверить этот сервер
    delete_requested = Signal(object)  # просит диалог удалить этот сервер

    def __init__(self, server: MCPServerConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("MCPCard")
        self.server = server
        #: состояние последней проверки: "" | "ok" | "fail"
        self.state = ""
        #: текст последней проверки (инструменты или ошибка)
        self.message = ""

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(10)

        # --- шапка: тумблер, название/команда, статус, кнопки
        head = QHBoxLayout()
        head.setSpacing(10)
        self.sw_enable = ToggleSwitch()
        self.sw_enable.setAccessibleName(i18n.tr("mcp.server_enable"))
        self.sw_enable.setToolTip(i18n.tr("mcp.server_enable_tip"))
        head.addWidget(self.sw_enable, 0, Qt.AlignmentFlag.AlignTop)

        titles = QVBoxLayout()
        titles.setSpacing(1)
        self.lbl_name = ElidedLabel()
        self.lbl_name.setStyleSheet("font-weight:600;font-size:13px;")
        self.lbl_cmd = ElidedLabel()
        self.lbl_cmd.setStyleSheet(_HINT)
        titles.addWidget(self.lbl_name)
        titles.addWidget(self.lbl_cmd)
        head.addLayout(titles, 1)

        self.lbl_tools = QLabel("")
        self.lbl_tools.setStyleSheet(_HINT)
        head.addWidget(self.lbl_tools, 0, Qt.AlignmentFlag.AlignTop)
        self.lbl_dot = QLabel("●")
        self.lbl_dot.setObjectName("DotLabel")
        self.lbl_dot.setStyleSheet(f"color:{TEXT_DIM};font-size:13px;")
        head.addWidget(self.lbl_dot, 0, Qt.AlignmentFlag.AlignTop)

        self.btn_probe = QPushButton(i18n.tr("mcp.probe"))
        self.btn_probe.setProperty("variant", "ghost")
        self.btn_probe.setToolTip(i18n.tr("mcp.probe_tip"))
        head.addWidget(self.btn_probe, 0, Qt.AlignmentFlag.AlignTop)
        self.btn_delete = QPushButton(i18n.tr("mcp.delete"))
        self.btn_delete.setProperty("variant", "ghost")
        self.btn_delete.setToolTip(i18n.tr("mcp.delete_tip"))
        head.addWidget(self.btn_delete, 0, Qt.AlignmentFlag.AlignTop)
        self.btn_expand = QPushButton("▾")
        self.btn_expand.setProperty("variant", "ghost")
        self.btn_expand.setCheckable(True)
        self.btn_expand.setFixedWidth(34)
        self.btn_expand.setToolTip(i18n.tr("mcp.expand_tip"))
        self.btn_expand.setAccessibleName(i18n.tr("mcp.expand_tip"))
        head.addWidget(self.btn_expand, 0, Qt.AlignmentFlag.AlignTop)
        outer.addLayout(head)

        # --- раскрываемая форма настроек
        form_wrap = QWidget()
        form_wrap.setObjectName("MCPCardForm")
        form = QFormLayout(form_wrap)
        form.setContentsMargins(0, 4, 0, 0)
        form.setSpacing(10)
        self.edit_name = QLineEdit()
        self.edit_name.setPlaceholderText(i18n.tr("mcp.name_hint"))
        self.edit_cmd = QLineEdit()
        self.edit_cmd.setPlaceholderText(i18n.tr("mcp.cmd_ph"))
        self.edit_cmd.setToolTip(i18n.tr("mcp.cmd_tip"))
        self.edit_args = QLineEdit()
        self.edit_args.setPlaceholderText(i18n.tr("mcp.args_ph"))
        self.edit_cwd = QLineEdit()
        self.edit_cwd.setPlaceholderText(".")
        self.edit_env = QPlainTextEdit()
        self.edit_env.setPlaceholderText(i18n.tr("mcp.env_hint"))
        self.edit_env.setFixedHeight(56)
        form.addRow(i18n.tr("mcp.name"), self.edit_name)
        form.addRow(i18n.tr("mcp.cmd"), self.edit_cmd)
        form.addRow(i18n.tr("mcp.args"), self.edit_args)
        form.addRow(i18n.tr("mcp.cwd"), self.edit_cwd)
        form.addRow(i18n.tr("mcp.env"), self.edit_env)
        outer.addWidget(form_wrap)
        self._form_wrap = form_wrap
        form_wrap.hide()

        # --- модель ↔ вид
        self.sw_enable.toggled.connect(self._on_edited)
        self.edit_name.textChanged.connect(self._on_edited)
        self.edit_cmd.textChanged.connect(self._on_edited)
        self.edit_args.textChanged.connect(self._on_edited)
        self.edit_cwd.textChanged.connect(self._on_edited)
        self.edit_env.textChanged.connect(self._on_edited)
        self.btn_expand.toggled.connect(self._on_expand)
        self.btn_probe.clicked.connect(lambda: self.probe_requested.emit(self))
        self.btn_delete.clicked.connect(lambda: self.delete_requested.emit(self))

        self.pull()

    # -- модель ↔ вид
    def pull(self) -> None:
        """Заполняет виджеты из модели (без сигналов, чтобы не зациклиться)."""
        server = self.server
        for wdg in (
            self.sw_enable,
            self.edit_name,
            self.edit_cmd,
            self.edit_args,
            self.edit_cwd,
            self.edit_env,
        ):
            wdg.blockSignals(True)
        self.sw_enable.setChecked(server.enabled)
        self.edit_name.setText(server.name)
        self.edit_cmd.setText(server.command)
        self.edit_args.setText(" ".join(server.args))
        self.edit_cwd.setText(server.cwd)
        self.edit_env.setPlainText("\n".join(f"{k}={v}" for k, v in server.env.items()))
        for wdg in (
            self.sw_enable,
            self.edit_name,
            self.edit_cmd,
            self.edit_args,
            self.edit_cwd,
            self.edit_env,
        ):
            wdg.blockSignals(False)
        self.repaint_header()

    def _on_edited(self, *_args: Any) -> None:
        """Правки формы и тумблер сразу попадают в модель."""
        server = self.server
        server.name = self.edit_name.text().strip()
        server.command = self.edit_cmd.text().strip()
        server.args = _split_args(self.edit_args.text())
        server.cwd = self.edit_cwd.text().strip() or "."
        server.env = _parse_env(self.edit_env.toPlainText())
        server.enabled = self.sw_enable.isChecked()
        self.repaint_header()

    def _on_expand(self, checked: bool) -> None:
        self._form_wrap.setVisible(checked)
        self.btn_expand.setText("▴" if checked else "▾")

    def set_expanded(self, expanded: bool) -> None:
        """Раскрывает/сворачивает форму (гасит сигналы кнопки)."""
        self.btn_expand.blockSignals(True)
        self.btn_expand.setChecked(expanded)
        self.btn_expand.blockSignals(False)
        self._form_wrap.setVisible(expanded)
        self.btn_expand.setText("▴" if expanded else "▾")

    # -- вид
    def repaint_header(self) -> None:
        """Перерисовывает шапку по модели: название, команда, точка состояния."""
        server = self.server
        self.lbl_name.setText(server.name.strip() or i18n.tr("mcp.nameless"))
        args = " ".join(server.args)
        self.lbl_cmd.setText(f"{server.command} {args}".strip() or i18n.tr("mcp.cmd_empty"))
        color = {"ok": ACCENT_SUCCESS, "fail": ACCENT_DANGER}.get(self.state, TEXT_DIM)
        self.lbl_dot.setStyleSheet(f"color:{color};font-size:13px;")
        # рамка карточки тонируется по состоянию (#MCPCard[probe=...])
        self.setProperty("probe", self.state)
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        if self.message:
            key = "mcp.tools_tip" if self.state == "ok" else "mcp.fail_tip"
            tip = i18n.tr(key, tools=self.message, msg=self.message)
            self.lbl_dot.setToolTip(tip)
            self.lbl_tools.setToolTip(tip)
        else:
            self.lbl_dot.setToolTip("")
            self.lbl_tools.setToolTip("")

    def set_tools(self, count: int | None) -> None:
        """Показывает/прячет счётчик инструментов в шапке."""
        self.lbl_tools.setText(i18n.tr("mcp.tools_count", n=count) if count is not None else "")


class _SkillRow(QFrame):
    """Строка списка скиллов: галочка, название и краткое описание в переносе.

    Описания скиллов — абзацы текста, поэтому строка двухстрочная: одна строка
    с длинным текстом распирала вкладку и обрезалась по краю окна. Клик по
    краткому описанию разворачивает подробности прямо под ним — в ширину строки,
    а не отдельным окном на всю ширину экрана.
    """

    def __init__(
        self,
        name: str,
        description: str,
        path: str,
        checked: bool,
        skill: Any = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SkillRow")
        self.name = name
        self._description = str(description or "")
        self._path = path
        self._highlights = skill_highlights(getattr(skill, "body", "") or "")
        self._tools = list(getattr(skill, "allowed_tools", None) or [])
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        tooltip = f"{name}\n{path}"
        if self._description:
            tooltip += f"\n\n{self._description}"
        self.setToolTip(tooltip)

        row = QHBoxLayout(self)
        row.setContentsMargins(12, 10, 12, 10)
        row.setSpacing(10)
        self.box = QCheckBox()
        self.box.setChecked(checked)
        self.box.setAccessibleName(name)
        self.box.setToolTip(i18n.tr("skills.toggle_tip", name=name))
        row.addWidget(self.box, 0, Qt.AlignmentFlag.AlignTop)

        texts = QVBoxLayout()
        texts.setSpacing(2)
        self.lbl_name = QLabel(name)
        self.lbl_name.setStyleSheet("font-weight:600;font-size:13px;")
        self.lbl_desc = QLabel()
        self.lbl_desc.setWordWrap(True)
        self.lbl_desc.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.lbl_desc.setStyleSheet(f"color:{TEXT_DIM};font-size:12px;")
        # описание — кнопка «подробнее»: клик не переключает скилл
        self.lbl_desc.setCursor(Qt.CursorShape.PointingHandCursor)
        self.lbl_desc.setToolTip(i18n.tr("skills.more"))
        self.lbl_desc.installEventFilter(self)
        texts.addWidget(self.lbl_name)
        texts.addWidget(self.lbl_desc)
        #: подробности открыты (isVisible() не годится: вкладка может быть скрыта)
        self._details_open = False
        #: подробности строятся при первом раскрытии: для сотни скиллов это
        #: экономит сотни виджетов и заметно ускоряет открытие настроек
        self._detail_built = False
        self.detail = QFrame()
        self.detail.setObjectName("SkillDetail")
        self.detail.setVisible(False)
        texts.addWidget(self.detail)
        row.addLayout(texts, 1)
        self._refresh_desc()

        self.box.toggled.connect(self._on_toggled)
        self._paint_state()

    # ------------------------------------------------------------ подробности
    def _build_detail(self) -> None:
        """Панель подробностей: полное описание, разделы инструкции, инструменты.

        Всё в переносе и с невидимыми разрывами в длинных токенах, поэтому
        панель не шире строки и не растягивает вкладку.
        """
        if self._detail_built:
            return
        self._detail_built = True
        box = self.detail
        v = QVBoxLayout(box)
        v.setContentsMargins(10, 8, 10, 8)
        v.setSpacing(6)

        def add(text: str, dim: bool = False) -> QLabel:
            lbl = QLabel(_soft_wrap(text))
            lbl.setWordWrap(True)
            # текст скилла — не разметка: показываем ровно то, что в файле
            lbl.setTextFormat(Qt.TextFormat.PlainText)
            lbl.setStyleSheet(f"font-size:12px;color:{TEXT_DIM};" if dim else "font-size:12px;")
            v.addWidget(lbl)
            return lbl

        if self._description:
            add(self._description)
        if self._highlights:
            bullets = "\n".join(f"• {h}" for h in self._highlights)
            add(f"{i18n.tr('skills.in_instruction')}\n{bullets}")
        if self._tools:
            add(i18n.tr("skills.tools") + " " + ", ".join(self._tools), dim=True)
        add(i18n.tr("skills.path") + " " + self._path, dim=True)

    def _refresh_desc(self) -> None:
        """Краткое описание со стрелкой: ▸ свёрнуто, ▾ подробности открыты."""
        mark = "▾" if self._details_open else "▸"
        short = _short_text(self._description) or i18n.tr("skills.no_desc")
        self.lbl_desc.setText(f"{mark} {short}")

    def _toggle_details(self) -> None:
        """Разворачивает/сворачивает подробности по клику на описание."""
        self._details_open = not self._details_open
        if self._details_open:
            self._build_detail()
        self.detail.setVisible(self._details_open)
        self._refresh_desc()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        if obj is self.lbl_desc and event.type() == QEvent.Type.MouseButtonPress:
            if event.button() == Qt.MouseButton.LeftButton:
                self._toggle_details()
                return True
        return super().eventFilter(obj, event)

    def _on_toggled(self, _checked: bool) -> None:
        self._paint_state()

    def _paint_state(self) -> None:
        """Выключенный скилл виден сразу: строка тускнеет и теряет фон."""
        on = self.box.isChecked()
        self.setProperty("state", "on" if on else "off")
        color = TEXT if on else TEXT_DIM
        self.lbl_name.setStyleSheet(f"font-weight:600;font-size:13px;color:{color};")
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        """Клик по строке (не только по квадратику) переключает скилл."""
        if event.button() == Qt.MouseButton.LeftButton and self.box.isEnabled():
            self.box.toggle()
            event.accept()
            return
        super().mousePressEvent(event)


class SettingsDialog(QDialog):
    """Диалог настроек: провайдеры, ключи API, голос, инструменты."""

    def __init__(self, parent: QWidget | None = None, core: Any = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(i18n.tr("set.window"))
        self.setStyleSheet(qss())
        self.resize(940, 640)
        self.setMinimumSize(820, 560)
        self.config = load_config()
        #: снимок на момент открытия: при сохранении пишем только то, что
        #: человек реально поменял, а не весь устаревший файл (демон мог
        #: изменить настройки, пока диалог открыт)
        self._baseline = self.config.model_copy(deep=True)
        #: живое ядро приложения (для статуса/обновления MCP) — может быть None
        self.core = core
        #: последний живой список моделей по провайдерам (кэш для фильтров)
        self._models_cache: dict[str, list[tuple[str, bool]]] = {}
        #: все живые воркеры списков: быстрые переключения не должны убивать QThread
        self._models_workers: set[_ModelsWorker] = set()
        #: скиллы читаются с диска в фоне, пока открыта первая вкладка
        self._skills_cache_lock = threading.Lock()
        self._skills_cache: tuple[Path, list[Any] | None] = (Path(), None)
        self._preload_skills()
        self._build_ui()
        self._load()
        # подключаем после _load: начальное заполнение списка моделей —
        # синхронное (статический фолбэк), живая подгрузка — только по действию
        # пользователя, чтобы не держать фоновый поток при закрытии диалога
        self.cb_provider.currentIndexChanged.connect(self._on_provider_changed)

    # --------------------------------------------------------------- build ui
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(18)
        layout.setContentsMargins(28, 24, 28, 24)

        header = QVBoxLayout()
        header.setSpacing(2)
        title = QLabel(i18n.tr("set.title"))
        title.setObjectName("HeaderLabel")
        sub = QLabel(i18n.tr("set.sub"))
        sub.setObjectName("SubLabel")
        header.addWidget(title)
        header.addWidget(sub)
        layout.addLayout(header)

        tabs = QTabWidget()
        self._tts_page = self._scrollable(self._build_tts_tab())
        self._mcp_page = self._scrollable(self._build_mcp_tab())
        tabs.addTab(self._scrollable(self._build_llm_tab()), i18n.tr("tab.llm"))
        tabs.addTab(self._scrollable(self._build_voice_tab()), i18n.tr("tab.voice"))
        tabs.addTab(
            self._scrollable(self._build_character_tab()), i18n.tr("tab.character")
        )
        tabs.addTab(self._scrollable(self._build_avatar_tab()), i18n.tr("tab.avatar"))
        tabs.addTab(self._tts_page, i18n.tr("tab.tts"))
        tabs.addTab(
            self._scrollable(self._build_spotify_tab()), i18n.tr("tab.spotify")
        )
        tabs.addTab(
            self._scrollable(self._build_telegram_tab()), i18n.tr("tab.telegram")
        )
        tabs.addTab(self._scrollable(self._build_tools_tab()), i18n.tr("tab.tools"))
        tabs.addTab(self._scrollable(self._build_game_tab()), i18n.tr("tab.game"))
        tabs.addTab(self._mcp_page, i18n.tr("tab.mcp"))
        self._skills_page = self._scrollable(self._build_skills_tab())
        tabs.addTab(self._skills_page, i18n.tr("tab.skills"))
        self._modules_page = self._scrollable(self._build_modules_tab())
        tabs.addTab(self._modules_page, i18n.tr("tab.modules"))
        self._guard_page = self._scrollable(self._build_guard_tab())
        tabs.addTab(self._guard_page, i18n.tr("tab.guard"))
        tabs.addTab(self._scrollable(self._build_about_tab()), i18n.tr("tab.about"))
        tabs.tabBar().setExpanding(False)
        tabs.setDocumentMode(False)
        tabs.currentChanged.connect(self._on_tab_changed)
        self._tabs = tabs
        layout.addWidget(tabs)

        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        cancel_btn = QPushButton(i18n.tr("btn.cancel"))
        cancel_btn.setProperty("variant", "ghost")
        save_btn = QPushButton(i18n.tr("btn.save"))
        save_btn.setProperty("variant", "primary")
        save_btn.clicked.connect(self._save)
        cancel_btn.clicked.connect(self.reject)
        buttons.addStretch(1)
        buttons.addWidget(cancel_btn)
        buttons.addWidget(save_btn)
        layout.addLayout(buttons)

    @staticmethod
    def _scrollable(widget: QWidget) -> QScrollArea:
        """Оборачивает содержимое вкладки в прокручиваемую область."""
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        # если содержимое не влезает по ширине — показываем полосу, а не прячем
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        area.setWidget(widget)
        return area

    # --------------------------------------------------------------- АВАТАР
    def _build_avatar_tab(self) -> QWidget:
        """Окно персонажа: спрайты, 2D-скелет или 3D в отдельном процессе."""
        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(12)
        intro = QLabel(i18n.tr("avatar.intro"))
        intro.setObjectName("SubLabel")
        intro.setWordWrap(True)
        v.addWidget(intro)
        self.chk_avatar_enabled = QCheckBox(i18n.tr("avatar.enabled"))
        v.addWidget(self.chk_avatar_enabled)

        form = QFormLayout()
        form.setSpacing(10)
        self.cb_avatar_mode = QComboBox()
        self.cb_avatar_mode.addItem(i18n.tr("avatar.mode.sprites"), "sprites")
        self.cb_avatar_mode.addItem(i18n.tr("avatar.mode.skeleton"), "skeleton")
        self.cb_avatar_mode.addItem(i18n.tr("avatar.mode.model3d"), "3d")
        form.addRow(i18n.tr("avatar.mode"), self.cb_avatar_mode)

        self.spin_avatar_size = QSpinBox()
        self.spin_avatar_size.setRange(140, 640)
        self.spin_avatar_size.setSingleStep(20)
        self.spin_avatar_size.setSuffix(" px")
        form.addRow(i18n.tr("avatar.size"), self.spin_avatar_size)

        self.spin_avatar_opacity = QSpinBox()
        self.spin_avatar_opacity.setRange(20, 100)
        self.spin_avatar_opacity.setSuffix(" %")
        form.addRow(i18n.tr("avatar.opacity"), self.spin_avatar_opacity)

        model_row = QHBoxLayout()
        self.edit_avatar_model = QLineEdit()
        self.edit_avatar_model.setPlaceholderText(
            "data/avatar/models/Nemesis.vrm (по умолчанию модель Немуси)"
        )
        model_row.addWidget(self.edit_avatar_model, 1)
        btn_model = QPushButton("…")
        btn_model.setFixedWidth(36)
        btn_model.clicked.connect(self._pick_avatar_model)
        model_row.addWidget(btn_model)
        form.addRow(i18n.tr("avatar.model"), model_row)

        sprites_row = QHBoxLayout()
        self.edit_avatar_sprites = QLineEdit()
        self.edit_avatar_sprites.setPlaceholderText("data/avatar/sprites")
        sprites_row.addWidget(self.edit_avatar_sprites, 1)
        btn_sprites = QPushButton("…")
        btn_sprites.setFixedWidth(36)
        btn_sprites.clicked.connect(self._pick_avatar_sprites)
        sprites_row.addWidget(btn_sprites)
        form.addRow(i18n.tr("avatar.sprites"), sprites_row)
        v.addLayout(form)

        hints = QLabel(
            i18n.tr("avatar.model_hint") + "\n" + i18n.tr("avatar.sprites_hint")
        )
        hints.setObjectName("SubLabel")
        hints.setWordWrap(True)
        v.addWidget(hints)
        v.addStretch(1)
        return w

    def _pick_avatar_model(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            i18n.tr("avatar.model"),
            str(PROJECT_ROOT),
            "3D (*.vrm *.glb *.gltf)",
        )
        if path:
            self.edit_avatar_model.setText(path)

    def _pick_avatar_sprites(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, i18n.tr("avatar.sprites"), str(PROJECT_ROOT)
        )
        if path:
            self.edit_avatar_sprites.setText(path)

    # ------------------------------------------------------------- ХАРАКТЕР
    def _build_character_tab(self) -> QWidget:
        """Базовый и расширенный характер, чувства и инициатива."""
        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(12)

        intro = QLabel(i18n.tr("character.intro"))
        intro.setWordWrap(True)
        intro.setStyleSheet(_HINT)
        v.addWidget(intro)

        self.chk_character_enabled = QCheckBox(i18n.tr("character.enabled"))
        v.addWidget(self.chk_character_enabled)

        mode_row = QHBoxLayout()
        mode_row.setSpacing(8)
        mode_row.addWidget(QLabel(i18n.tr("character.mode")))
        self.cb_character_mode = QComboBox()
        self.cb_character_mode.addItem(
            i18n.tr("character.mode.basic"), "basic"
        )
        self.cb_character_mode.addItem(
            i18n.tr("character.mode.advanced"), "advanced"
        )
        mode_row.addWidget(self.cb_character_mode, 1)
        v.addLayout(mode_row)

        self._character_stack = QStackedWidget()

        basic = QWidget()
        bv = QVBoxLayout(basic)
        bv.setContentsMargins(0, 0, 0, 0)
        bv.setSpacing(12)

        traits = QGroupBox(i18n.tr("character.traits"))
        tform = QFormLayout(traits)
        tform.setSpacing(8)
        self._character_spins: dict[str, QSpinBox] = {}
        for attr, key in (
            ("playfulness", "character.playfulness"),
            ("sensitivity", "character.sensitivity"),
            ("attachment", "character.attachment"),
            ("independence", "character.independence"),
            ("curiosity", "character.curiosity"),
        ):
            spin = QSpinBox()
            spin.setRange(0, 100)
            spin.setSingleStep(5)
            spin.setSuffix(" / 100")
            self._character_spins[attr] = spin
            tform.addRow(i18n.tr(key), spin)
        bv.addWidget(traits)

        feelings = QGroupBox(i18n.tr("character.feelings"))
        fform = QFormLayout(feelings)
        fform.setSpacing(8)
        self._character_feelings: dict[str, QSpinBox] = {}
        for attr, key, low, high in (
            ("base_mood", "character.mood", -100, 100),
            ("base_energy", "character.energy", 0, 100),
            ("base_trust", "character.trust", 0, 100),
            ("base_hurt", "character.hurt", 0, 100),
        ):
            spin = QSpinBox()
            spin.setRange(low, high)
            spin.setSingleStep(5)
            self._character_feelings[attr] = spin
            fform.addRow(i18n.tr(key), spin)
        bv.addWidget(feelings)

        proactive = QGroupBox(i18n.tr("character.proactive"))
        pform = QFormLayout(proactive)
        pform.setSpacing(8)
        self.chk_character_proactive = QCheckBox(
            i18n.tr("character.proactive_enabled")
        )
        pform.addRow(self.chk_character_proactive)
        rhythm = QLabel(i18n.tr("character.rhythm"))
        rhythm.setWordWrap(True)
        rhythm.setStyleSheet(_HINT)
        pform.addRow(rhythm)
        quiet_row = QHBoxLayout()
        quiet_row.setSpacing(8)
        self.edit_character_quiet_start = QLineEdit()
        self.edit_character_quiet_start.setPlaceholderText("23:00")
        self.edit_character_quiet_end = QLineEdit()
        self.edit_character_quiet_end.setPlaceholderText("08:00")
        quiet_row.addWidget(QLabel(i18n.tr("character.quiet")))
        quiet_row.addWidget(self.edit_character_quiet_start, 1)
        quiet_row.addWidget(QLabel("—"))
        quiet_row.addWidget(self.edit_character_quiet_end, 1)
        pform.addRow(quiet_row)
        bv.addWidget(proactive)

        basic_hint = QLabel(i18n.tr("character.hint"))
        basic_hint.setWordWrap(True)
        basic_hint.setStyleSheet(_HINT)
        bv.addWidget(basic_hint)
        bv.addStretch(1)
        self._character_stack.addWidget(basic)

        advanced_page = QWidget()
        av = QVBoxLayout(advanced_page)
        av.setContentsMargins(0, 0, 0, 0)
        av.setSpacing(10)
        advanced_intro = QLabel(i18n.tr("character.advanced_intro"))
        advanced_intro.setWordWrap(True)
        advanced_intro.setStyleSheet(_HINT)
        av.addWidget(advanced_intro)
        self.edit_character_prompt = QPlainTextEdit()
        self.edit_character_prompt.setPlaceholderText(
            i18n.tr("character.advanced_placeholder")
        )
        self.edit_character_prompt.setMinimumHeight(220)
        av.addWidget(self.edit_character_prompt, 1)
        advanced_hint = QLabel(i18n.tr("character.advanced_hint"))
        advanced_hint.setWordWrap(True)
        advanced_hint.setStyleSheet(_HINT)
        av.addWidget(advanced_hint)
        self._character_stack.addWidget(advanced_page)

        self.cb_character_mode.currentIndexChanged.connect(
            self._character_stack.setCurrentIndex
        )
        v.addWidget(self._character_stack, 1)

        state_box = QGroupBox(i18n.tr("character.state"))
        sv = QVBoxLayout(state_box)
        sv.setSpacing(8)
        self.lbl_character_state = QLabel("")
        self.lbl_character_state.setWordWrap(True)
        self.lbl_character_state.setStyleSheet(_HINT)
        sv.addWidget(self.lbl_character_state)
        state_buttons = QHBoxLayout()
        state_buttons.setSpacing(8)
        refresh = QPushButton(i18n.tr("character.refresh"))
        refresh.setProperty("variant", "ghost")
        refresh.clicked.connect(self._refresh_character_state)
        reset = QPushButton(i18n.tr("character.reset"))
        reset.setProperty("variant", "ghost")
        reset.clicked.connect(self._reset_character_state)
        state_buttons.addWidget(refresh)
        state_buttons.addWidget(reset)
        state_buttons.addStretch(1)
        sv.addLayout(state_buttons)
        v.addWidget(state_box)
        return w

    def _character_store(self):
        from nemus.core.emotions import EmotionStore

        return EmotionStore(self.config.character.state_file)

    def _refresh_character_state(self) -> None:
        """Показывает текущее настроение из общего файла состояния."""
        try:
            from nemus.core.emotions import summary_text

            state = self._character_store().snapshot()
            self.lbl_character_state.setText(summary_text(self.config, state))
        except Exception as exc:  # noqa: BLE001
            self.lbl_character_state.setText(str(exc))

    def _reset_character_state(self) -> None:
        if (
            QMessageBox.question(
                self,
                i18n.tr("character.reset"),
                i18n.tr("character.reset_confirm"),
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        try:
            self._character_store().reset(self.config.character)
            self._refresh_character_state()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, i18n.tr("character.reset"), str(exc))

    # ------------------------------------------------------------------ LLM
    def _build_llm_tab(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        form.setSpacing(12)

        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("Немуся")

        self._llm_form = form
        self.cb_provider = QComboBox()
        self.cb_provider.addItems(PROVIDER_OPTIONS)
        # комбо со своим попапом: поиск по подстроке, фильтры
        # «Все / Бесплатные / Платные», счётчик (456 моделей OpenRouter)
        self.cb_model = ModelComboBox()
        self.cb_model.setToolTip(i18n.tr("llm.model_tip"))
        self.edit_temp = QLineEdit()
        self.edit_max_tokens = QSpinBox()
        self.edit_max_tokens.setRange(256, 200000)
        self.edit_max_tokens.setSingleStep(256)

        form.addRow(i18n.tr("llm.name"), self.name_input)
        form.addRow(i18n.tr("llm.provider"), self.cb_provider)
        form.addRow(i18n.tr("llm.model"), self.cb_model)
        self.chk_auto_free = QCheckBox(i18n.tr("llm.auto_free"))
        self.chk_auto_free.setToolTip(i18n.tr("llm.auto_free_tip"))
        form.addRow("", self.chk_auto_free)
        form.addRow(i18n.tr("llm.temp"), self.edit_temp)
        form.addRow(i18n.tr("llm.max_tokens"), self.edit_max_tokens)

        os_group = QGroupBox(i18n.tr("llm.os_group"))
        oform = QFormLayout(os_group)
        oform.setSpacing(10)
        self.cb_os_family = QComboBox()
        for code in ("auto", "windows", "linux", "macos"):
            self.cb_os_family.addItem(i18n.tr(f"os.opt.{code}"), code)
        self.edit_os_details = QLineEdit()
        self.edit_os_details.setPlaceholderText(
            "Ubuntu 24.04 · Windows 11 Pro · Fedora 40 · macOS Sonoma"
        )
        oform.addRow(i18n.tr("os.family"), self.cb_os_family)
        oform.addRow(i18n.tr("os.details"), self.edit_os_details)
        os_hint = QLabel(i18n.tr("os.tip"))
        os_hint.setWordWrap(True)
        os_hint.setStyleSheet(_HINT)
        oform.addRow("", os_hint)
        form.addRow(os_group)

        local = self._local_group = QGroupBox(i18n.tr("llm.local_group"))
        lform = QFormLayout(local)
        lform.setSpacing(10)
        self.edit_lc_path = QLineEdit()
        self.edit_lc_path.setPlaceholderText("data/models/model.gguf")
        self.btn_lc_browse = QPushButton(i18n.tr("llm.local_browse"))
        self.btn_lc_browse.clicked.connect(self._browse_gguf)
        path_row = QHBoxLayout()
        path_row.setSpacing(8)
        path_row.addWidget(self.edit_lc_path, 1)
        path_row.addWidget(self.btn_lc_browse)
        self.edit_lc_host = QLineEdit()
        self.edit_lc_host.setPlaceholderText("127.0.0.1")
        self.spin_lc_port = QSpinBox()
        self.spin_lc_port.setRange(1, 65535)
        self.spin_lc_ctx = QSpinBox()
        self.spin_lc_ctx.setRange(512, 262144)
        self.spin_lc_ctx.setSingleStep(1024)
        self.spin_lc_gpu = QSpinBox()
        self.spin_lc_gpu.setRange(-1, 512)
        self.spin_lc_gpu.setToolTip(i18n.tr("llm.local_gpu_tip"))
        self.spin_lc_threads = QSpinBox()
        self.spin_lc_threads.setRange(0, 256)
        self.chk_lc_autostart = QCheckBox(i18n.tr("llm.local_autostart"))
        lform.addRow(i18n.tr("llm.local_path"), path_row)
        lform.addRow("", self.chk_lc_autostart)

        self.lbl_lc_pkg = QLabel("")
        self.lbl_lc_pkg.setWordWrap(True)
        self.btn_lc_install = QPushButton(i18n.tr("llm.local_install"))
        self.btn_lc_install.clicked.connect(self._install_or_cancel_lc)
        pkg_row = QHBoxLayout()
        pkg_row.setSpacing(8)
        pkg_row.addWidget(self.lbl_lc_pkg, 1)
        pkg_row.addWidget(self.btn_lc_install)
        self.lc_install_progress = QProgressBar()
        self.lc_install_progress.setRange(0, 0)
        self.lc_install_progress.setTextVisible(False)
        self.lc_install_progress.setVisible(False)
        lform.addRow(i18n.tr("llm.local_pkg"), pkg_row)
        lform.addRow("", self.lc_install_progress)

        self.btn_lc_advanced = QPushButton("▸ " + i18n.tr("llm.local_advanced"))
        self.btn_lc_advanced.setProperty("variant", "ghost")
        self.btn_lc_advanced.setCheckable(True)
        self.btn_lc_advanced.toggled.connect(self._toggle_lc_advanced)
        self._lc_advanced = QWidget()
        aform = QFormLayout(self._lc_advanced)
        aform.setContentsMargins(0, 0, 0, 0)
        aform.setSpacing(10)
        aform.addRow(i18n.tr("llm.local_host"), self.edit_lc_host)
        aform.addRow(i18n.tr("llm.local_port"), self.spin_lc_port)
        aform.addRow(i18n.tr("llm.local_ctx"), self.spin_lc_ctx)
        aform.addRow(i18n.tr("llm.local_gpu"), self.spin_lc_gpu)
        aform.addRow(i18n.tr("llm.local_threads"), self.spin_lc_threads)
        self._lc_advanced.setVisible(False)
        lform.addRow("", self.btn_lc_advanced)
        lform.addRow("", self._lc_advanced)

        local_hint = QLabel(i18n.tr("llm.local_tip"))
        local_hint.setWordWrap(True)
        local_hint.setStyleSheet(_HINT)
        lform.addRow("", local_hint)
        store_hint = QLabel(i18n.tr("llm.local_models_hint"))
        store_hint.setWordWrap(True)
        store_hint.setStyleSheet(_HINT)
        lform.addRow("", store_hint)
        form.addRow(local)

        self._lc_install_worker: _LlamaInstallWorker | None = None
        self._lc_install_running = False
        self._lc_package_ok = False
        self._lc_force_reinstall = False
        self._refresh_lc_package_state()

        keys = self._keys_group = QGroupBox(i18n.tr("llm.keys"))
        kform = QFormLayout(keys)
        kform.setSpacing(10)
        self.key_edits: dict[str, QLineEdit] = {}
        for name in PROVIDER_OPTIONS:
            le = QLineEdit()
            le.setEchoMode(QLineEdit.EchoMode.Password)
            le.setPlaceholderText(i18n.tr("llm.key_for", name=name))
            kform.addRow(name, le)
            self.key_edits[name] = le
        form.addRow(keys)

        langs = QGroupBox(i18n.tr("lang.group"))
        lform = QFormLayout(langs)
        lform.setSpacing(10)
        self.cb_reply_lang = QComboBox()
        for code, label in REPLY_CHOICES:
            self.cb_reply_lang.addItem(i18n.tr(f"lang.opt.{code}") or label, code)
        self.cb_ui_lang = QComboBox()
        for code, label in i18n.available_languages():
            self.cb_ui_lang.addItem(label, code)
        lform.addRow(i18n.tr("lang.reply"), self.cb_reply_lang)
        lform.addRow(i18n.tr("lang.ui"), self.cb_ui_lang)
        lang_hint = QLabel(
            i18n.tr("lang.reply_tip") + "\n" + i18n.tr("lang.ui_tip")
        )
        lang_hint.setWordWrap(True)
        lang_hint.setStyleSheet(_HINT)
        lform.addRow("", lang_hint)
        form.addRow(langs)

        return w

    # ------------------------------------------------------- список моделей
    def _fill_models(
        self,
        provider: str,
        keep: str = "",
        models: list[tuple[str, bool]] | None = None,
    ) -> None:
        """Заполняет combo моделей: бесплатные сверху, у каждого — бейдж.

        С учётом фильтра «только бесплатные»: список сужается, но если
        выбранная/введённая модель не проходит фильтр — она остаётся в строке.
        """
        if models is None:
            models = self._models_cache.get(provider) or static_models(provider)
        current = keep if keep is not None else ""
        self.cb_model.blockSignals(True)
        self.cb_model.clear()
        for model, free in models:
            badge = i18n.tr("llm.free") if free else i18n.tr("llm.paid")
            self.cb_model.addItem(f"{model} — {badge}", model)
            self.cb_model.setItemData(self.cb_model.count() - 1, free, ROLE_FREE)
        index = self.cb_model.findData(current)
        if index >= 0:
            self.cb_model.setCurrentIndex(index)
        else:
            self.cb_model.setEditText(current)
        self.cb_model.blockSignals(False)

    def _browse_gguf(self) -> None:
        """Выбор локального GGUF-файла для llama.cpp."""
        start = self.edit_lc_path.text().strip() or "data/models"
        path, _ = QFileDialog.getOpenFileName(
            self,
            i18n.tr("llm.local_group"),
            start,
            "GGUF (*.gguf);;All files (*)",
        )
        if path:
            self.edit_lc_path.setText(path)

    def _toggle_lc_advanced(self, checked: bool) -> None:
        """Параметры сервера нужны редко — держим их свёрнутыми."""
        self._lc_advanced.setVisible(checked)
        arrow = "▾" if checked else "▸"
        self.btn_lc_advanced.setText(f"{arrow} {i18n.tr('llm.local_advanced')}")

    def _refresh_lc_package_state(self) -> None:
        """Показывает, работает ли llama-cpp-python, и нужную кнопку."""
        if self._lc_install_running:
            return
        status = package_status()
        self.lbl_lc_pkg.setToolTip("")
        self._lc_package_ok = status.available
        self._lc_force_reinstall = status.broken
        if status.available:
            self.lbl_lc_pkg.setText(i18n.tr("llm.local_pkg_ok"))
            self.lbl_lc_pkg.setStyleSheet(
                f"color:{ACCENT_SUCCESS};font-weight:600;"
            )
            self.btn_lc_install.setVisible(False)
            self.lc_install_progress.setVisible(False)
            return

        if status.broken:
            self.lbl_lc_pkg.setText(i18n.tr("llm.local_pkg_broken"))
            self.lbl_lc_pkg.setToolTip(status.detail)
            self.lbl_lc_pkg.setStyleSheet(
                f"color:{ACCENT_DANGER};font-weight:600;"
            )
        else:
            self.lbl_lc_pkg.setText(i18n.tr("llm.local_pkg_missing"))
            self.lbl_lc_pkg.setStyleSheet(
                f"color:{ACCENT_WARNING};font-weight:600;"
            )
        if getattr(sys, "frozen", False):
            self.lbl_lc_pkg.setText(i18n.tr("llm.local_pkg_manual"))
            self.btn_lc_install.setVisible(False)
        elif status.broken:
            self.btn_lc_install.setText(i18n.tr("llm.local_reinstall"))
            self.btn_lc_install.setEnabled(True)
            self.btn_lc_install.setVisible(True)
        else:
            self.btn_lc_install.setText(i18n.tr("llm.local_install"))
            self.btn_lc_install.setEnabled(True)
            self.btn_lc_install.setVisible(True)

    def _install_or_cancel_lc(self) -> None:
        """Запускает установку пакета или отменяет уже идущую."""
        worker = self._lc_install_worker
        if self._lc_install_running and worker is not None:
            self.lbl_lc_pkg.setText(i18n.tr("llm.local_install_cancelling"))
            self.btn_lc_install.setEnabled(False)
            worker.cancel_install()
            return
        if getattr(sys, "frozen", False):
            return

        worker = _LlamaInstallWorker(force=self._lc_force_reinstall)
        worker.stage.connect(self._lc_install_stage)
        worker.progress.connect(self._lc_install_progress)
        worker.done.connect(self._lc_install_done)
        self._lc_install_worker = worker
        self._lc_install_running = True
        self.btn_lc_install.setText(i18n.tr("llm.local_install_cancel"))
        self.btn_lc_install.setEnabled(True)
        self.lc_install_progress.setRange(0, 0)
        self.lc_install_progress.setVisible(True)
        self.lbl_lc_pkg.setToolTip("")
        self.lbl_lc_pkg.setStyleSheet(f"color:{TEXT_DIM};")
        self.lbl_lc_pkg.setText(i18n.tr("llm.local_install_starting"))
        worker.start()

    def _lc_install_stage(self, stage: str) -> None:
        """Показывает текущий этап установки в строке статуса."""
        key = {
            "resolve": "llm.local_install_resolve",
            "download": "llm.local_install_download",
            "install": "llm.local_install_installing",
            "done": "llm.local_install_finishing",
        }.get(stage)
        if key:
            self.lbl_lc_pkg.setText(i18n.tr(key))

    def _lc_install_progress(self, done: int, total: int) -> None:
        """Показывает точный процент скачивания пакета и зависимостей."""
        if total > 0:
            percent = min(100, int(done * 100 / total))
            self.lc_install_progress.setRange(0, 100)
            self.lc_install_progress.setValue(percent)
            self.lbl_lc_pkg.setText(
                i18n.tr(
                    "llm.local_install_progress",
                    percent=percent,
                    done=format_bytes(done),
                    total=format_bytes(total),
                )
            )
        else:
            self.lc_install_progress.setRange(0, 0)
            self.lbl_lc_pkg.setText(
                i18n.tr("llm.local_install_downloaded", done=format_bytes(done))
            )

    def _lc_install_done(self, ok: bool, error: str, cancelled: bool) -> None:
        """Завершает установку и обновляет статус пакета."""
        self._lc_install_running = False
        self.btn_lc_install.setEnabled(True)
        if cancelled:
            self.lc_install_progress.setVisible(False)
            self._refresh_lc_package_state()
            if self._lc_package_ok:
                return
            self.lbl_lc_pkg.setText(i18n.tr("llm.local_install_cancelled"))
            self.lbl_lc_pkg.setStyleSheet(f"color:{TEXT_DIM};")
            return
        if not ok:
            self.lc_install_progress.setVisible(False)
            # после частичной установки повтор должен быть принудительным
            self._lc_force_reinstall = True
            self.lbl_lc_pkg.setText(
                i18n.tr(
                    "llm.local_install_failed",
                    msg=error.splitlines()[0] if error else "?",
                )
            )
            self.lbl_lc_pkg.setToolTip(error)
            self.lbl_lc_pkg.setStyleSheet(
                f"color:{ACCENT_DANGER};font-weight:600;"
            )
            self.btn_lc_install.setText(i18n.tr("llm.local_install_retry"))
            self.btn_lc_install.setEnabled(True)
            return

        self.lc_install_progress.setRange(0, 100)
        self.lc_install_progress.setValue(100)
        self.lc_install_progress.setVisible(True)
        self._lc_package_ok = True
        self._lc_force_reinstall = False
        self.lbl_lc_pkg.setText(i18n.tr("llm.local_install_done"))
        self.lbl_lc_pkg.setStyleSheet(f"color:{ACCENT_SUCCESS};font-weight:600;")
        self.btn_lc_install.setVisible(False)

    def _cancel_lc_install(self) -> None:
        worker = self._lc_install_worker
        if self._lc_install_running and worker is not None:
            worker.cancel_install()

    def reject(self) -> None:
        """Отмена настроек не оставляет фоновую установку без присмотра."""
        self._cancel_lc_install()
        super().reject()

    def _set_llm_group_visible(self, group: QGroupBox, visible: bool) -> None:
        """Скрывает не только группу, но и строку формы — без пустого зазора."""
        group.setVisible(visible)
        try:
            self._llm_form.setRowVisible(group, visible)
        except (AttributeError, TypeError):
            pass

    def _update_provider_visibility(self) -> None:
        """llama.cpp и ключи API взаимоисключающие: меньше лишних полей."""
        local = self.cb_provider.currentText().strip() == "llama_cpp"
        self._set_llm_group_visible(self._local_group, local)
        self._set_llm_group_visible(self._keys_group, not local)

    def _on_provider_changed(self) -> None:
        """Сменили провайдера — сразу показать статический список, потом живой."""
        provider = self.cb_provider.currentText().strip()
        self._update_provider_visibility()
        keep = self._current_model()
        self._fill_models(provider, keep=keep)
        if provider == "llama_cpp":
            # локальный список уже собран из конфига; сеть и лишний QThread не нужны
            return
        worker = _ModelsWorker(provider, self.config)
        worker.done.connect(self._models_ready)
        worker.finished.connect(lambda w=worker: self._models_workers.discard(w))
        self._models_worker = worker
        self._models_workers.add(worker)
        worker.start()

    def _models_ready(self, provider: str, models: list) -> None:
        """Живой список пришёл — перерисовать combo, сохранив выбор."""
        if provider != self.cb_provider.currentText().strip() or not models:
            return
        self._models_cache[provider] = list(models)
        self._fill_models(provider, keep=self._current_model(), models=models)

    def _current_model(self) -> str:
        """Выбранная модель без бейджа; произвольный ввод — как есть."""
        index = self.cb_model.currentIndex()
        if index >= 0:
            data = self.cb_model.currentData()
            # пункт выбран и строка совпадает с ним — это выбор из списка
            same_text = (
                self.cb_model.currentText().strip()
                == self.cb_model.itemText(index).strip()
            )
            if isinstance(data, str) and data and same_text:
                return data
        raw = self.cb_model.currentText().strip()
        for badge in (i18n.tr("llm.free"), i18n.tr("llm.paid")):
            marker = f" — {badge}"
            if raw.endswith(marker):
                raw = raw[: -len(marker)].strip()
        return raw

    # ----------------------------------------------------------------- Voice
    def _build_voice_tab(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        form.setSpacing(12)

        self.cb_wake_engine = QComboBox()
        self.cb_wake_engine.addItems(["vosk", "porcupine", "off"])
        self.edit_wake_words = QLineEdit()
        self.chk_wake = QCheckBox(i18n.tr("voice.wake_enable"))
        form.addRow(i18n.tr("voice.wake"), self.chk_wake)
        form.addRow(i18n.tr("voice.engine"), self.cb_wake_engine)
        self.edit_wake_words.setToolTip(i18n.tr("voice.words_tip"))
        form.addRow(i18n.tr("voice.words"), self.edit_wake_words)

        stt_box = QGroupBox(i18n.tr("voice.stt_group"))
        sform = QFormLayout(stt_box)
        sform.setSpacing(10)
        self.cb_stt_engine = QComboBox()
        self.cb_stt_engine.addItem(i18n.tr("voice.stt_auto"), "auto")
        self.cb_stt_engine.addItem(i18n.tr("voice.stt_gemini"), "gemini")
        self.cb_stt_engine.addItem(i18n.tr("voice.stt_openai"), "openai")
        self.cb_stt_engine.addItem(i18n.tr("voice.stt_local"), "local")
        sform.addRow(i18n.tr("voice.stt_engine"), self.cb_stt_engine)
        form.addRow(stt_box)

        self._voiceid_worker: _VoiceIdWorker | None = None
        self._voiceid_profile: dict[str, Any] | None = None
        #: слова текущей фразы, которые подсвечиваются по мере распознавания
        self._voiceid_phrase_words: list[str] = []
        vid = QGroupBox(i18n.tr("voice.voiceid_group"))
        vid.setToolTip(i18n.tr("voice.voiceid_group_tip"))
        vbox = QVBoxLayout(vid)
        vbox.setSpacing(12)
        self.chk_voiceid = QCheckBox(i18n.tr("voice.voiceid_enable"))
        vbox.addWidget(self.chk_voiceid)

        head = QHBoxLayout()
        head.setSpacing(8)
        self.lbl_voiceid = QLabel("")
        self.lbl_voiceid.setWordWrap(True)
        self.lbl_voiceid.setObjectName("StatusLine")
        self.lbl_voiceid_badge = QLabel("")
        self.lbl_voiceid_badge.setObjectName("VoiceBadge")
        head.addWidget(self.lbl_voiceid, 1)
        head.addWidget(self.lbl_voiceid_badge, 0, Qt.AlignmentFlag.AlignTop)
        vbox.addLayout(head)

        # карточка записи в стиле пошаговой настройки «Hey Google»
        self.voiceid_panel = QFrame()
        self.voiceid_panel.setObjectName("VoiceIdPanel")
        pl = QVBoxLayout(self.voiceid_panel)
        pl.setContentsMargins(18, 16, 18, 16)
        pl.setSpacing(10)
        step_row = QHBoxLayout()
        step_row.setSpacing(10)
        self.lbl_voiceid_step = QLabel("")
        self.lbl_voiceid_step.setObjectName("SectionLabel")
        self.bar_voiceid = QProgressBar()
        self.bar_voiceid.setRange(0, 1000)
        self.bar_voiceid.setTextVisible(False)
        self.bar_voiceid.setValue(0)
        step_row.addWidget(self.lbl_voiceid_step)
        step_row.addWidget(self.bar_voiceid, 1)
        pl.addLayout(step_row)

        self.lbl_voiceid_phrase = QLabel("")
        self.lbl_voiceid_phrase.setObjectName("VoicePhrase")
        self.lbl_voiceid_phrase.setWordWrap(True)
        self.lbl_voiceid_phrase.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_voiceid_phrase.setMinimumHeight(76)
        pl.addWidget(self.lbl_voiceid_phrase)

        self.lbl_voiceid_hint = QLabel("")
        self.lbl_voiceid_hint.setObjectName("SubLabel")
        self.lbl_voiceid_hint.setWordWrap(True)
        self.lbl_voiceid_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pl.addWidget(self.lbl_voiceid_hint)

        self.bar_voiceid_level = QProgressBar()
        self.bar_voiceid_level.setObjectName("VoiceLevel")
        self.bar_voiceid_level.setRange(0, 100)
        self.bar_voiceid_level.setTextVisible(False)
        self.bar_voiceid_level.setValue(0)
        pl.addWidget(self.bar_voiceid_level)
        vbox.addWidget(self.voiceid_panel)

        vid_row = QHBoxLayout()
        vid_row.setSpacing(8)
        self.btn_voiceid_record = QPushButton(i18n.tr("voice.voiceid_record"))
        self.btn_voiceid_record.setProperty("variant", "primary")
        self.btn_voiceid_record.clicked.connect(self._record_voiceid)
        self.btn_voiceid_retry = QPushButton(i18n.tr("voice.voiceid_retry"))
        self.btn_voiceid_retry.setProperty("variant", "ghost")
        self.btn_voiceid_retry.clicked.connect(self._retry_voiceid)
        self.btn_voiceid_retry.setVisible(False)
        self.btn_voiceid_remove = QPushButton(i18n.tr("voice.voiceid_remove"))
        self.btn_voiceid_remove.setProperty("variant", "ghost")
        self.btn_voiceid_remove.clicked.connect(self._remove_voiceid)
        vid_row.addWidget(self.btn_voiceid_record)
        vid_row.addWidget(self.btn_voiceid_retry)
        vid_row.addStretch(1)
        vid_row.addWidget(self.btn_voiceid_remove)
        vbox.addLayout(vid_row)
        form.addRow(vid)

        rt = QGroupBox(i18n.tr("voice.rt_group"))
        rt.setToolTip(i18n.tr("voice.rt_group_tip"))
        rform = QFormLayout(rt)
        rform.setSpacing(10)
        self.chk_realtime = QCheckBox(i18n.tr("voice.rt_enable"))
        self.cb_rt_provider = QComboBox()
        self.cb_rt_provider.addItems(["gemini", "openai", "local"])
        self.edit_rt_gemini = QLineEdit()
        self.edit_rt_openai = QLineEdit()
        self.edit_rt_voice = QLineEdit()
        self.chk_rt_audio = QCheckBox(i18n.tr("voice.rt_audio"))
        self.chk_rt_aec = QCheckBox(i18n.tr("voice.rt_aec"))
        self.chk_rt_aec.setToolTip(i18n.tr("voice.rt_aec_tip"))
        self.chk_rt_wake = QCheckBox(i18n.tr("voice.rt_wake"))
        self.chk_rt_fallback = QCheckBox(i18n.tr("voice.rt_fallback"))
        self.chk_barge = QCheckBox(i18n.tr("voice.barge_in"))
        self.chk_barge.setToolTip(i18n.tr("voice.barge_in_tip"))
        rform.addRow(self.chk_realtime)
        rform.addRow(i18n.tr("voice.rt_provider"), self.cb_rt_provider)
        rform.addRow(i18n.tr("voice.rt_gemini"), self.edit_rt_gemini)
        rform.addRow(i18n.tr("voice.rt_openai"), self.edit_rt_openai)
        rform.addRow(i18n.tr("voice.rt_voice"), self.edit_rt_voice)
        rform.addRow(self.chk_rt_audio)
        rform.addRow(self.chk_rt_aec)
        rform.addRow(self.chk_rt_wake)
        rform.addRow(self.chk_rt_fallback)
        rform.addRow(self.chk_barge)
        form.addRow(rt)
        return w

    # ------------------------------------------------------------- Voice ID
    def _voiceid_paths(self) -> tuple[str, str]:
        """Пути модели и профиля Voice ID из текущего конфига."""
        vid = self.config.voice.voice_id
        return str(vid.model_path or ""), str(vid.profile_path or "")

    def _set_voiceid_badge(self, text: str, state: str) -> None:
        """Цветной бейдж состояния профиля голоса."""
        badge = self.lbl_voiceid_badge
        badge.setText(text)
        badge.setProperty("state", state)
        style = badge.style()
        if style is not None:
            style.unpolish(badge)
            style.polish(badge)
        badge.update()

    def _voiceid_idle_card(self, profile: dict[str, Any] | None, has_model: bool) -> None:
        """Начальная/итоговая карточка в зависимости от состояния профиля."""
        self.bar_voiceid.setValue(0)
        self.bar_voiceid_level.setValue(0)
        self.lbl_voiceid_step.setText(i18n.tr("voice.voiceid_step_idle"))
        if profile is not None:
            cal = profile.get("calibration") or {}
            n = int(cal.get("samples") or 0)
            sim = float(cal.get("mean_similarity") or 0.0)
            thr = float(profile.get("threshold") or 0.0)
            self.lbl_voiceid_phrase.setText(i18n.tr("voice.voiceid_enrolled_phrase"))
            self.lbl_voiceid_hint.setText(
                i18n.tr("voice.voiceid_enrolled_hint", n=n, sim=sim, thr=thr)
            )
        elif not has_model:
            self.lbl_voiceid_phrase.setText(i18n.tr("voice.voiceid_no_model_phrase"))
            self.lbl_voiceid_hint.setText(i18n.tr("voice.voiceid_no_model_hint"))
        else:
            self.lbl_voiceid_phrase.setText(i18n.tr("voice.voiceid_idle_phrase"))
            self.lbl_voiceid_hint.setText(i18n.tr("voice.voiceid_idle_hint"))

    def _refresh_voiceid_status(self, card: bool = True) -> None:
        """Показывает, записан ли профиль голоса и есть ли модель."""
        profile: dict[str, Any] | None = None
        has_model = False
        try:
            from nemus.voice.voiceid import (
                DEFAULT_MODEL_PATH,
                DEFAULT_PROFILE_PATH,
                VoiceIdEngine,
                load_profile,
            )

            model_path, profile_path = self._voiceid_paths()
            profile = load_profile(profile_path or DEFAULT_PROFILE_PATH)
            has_model = VoiceIdEngine(
                model_path or DEFAULT_MODEL_PATH
            ).available
            running = self._voiceid_worker is not None and self._voiceid_worker.isRunning()
            if profile is not None:
                cal = profile.get("calibration") or {}
                thr = float(profile.get("threshold") or 0.0)
                n = int(cal.get("samples") or 0)
                text = (
                    i18n.tr("voice.voiceid_ok", n=n, thr=thr)
                    if n
                    else i18n.tr("voice.voiceid_ok_thr", thr=thr)
                )
                self._set_voiceid_badge(
                    i18n.tr("voice.voiceid_badge_ok"), "ok"
                )
                self.btn_voiceid_remove.setEnabled(not running)
            elif not has_model:
                text = i18n.tr("voice.voiceid_no_model")
                self._set_voiceid_badge(
                    i18n.tr("voice.voiceid_badge_no_model"), "warn"
                )
                self.btn_voiceid_remove.setEnabled(False)
            else:
                text = i18n.tr("voice.voiceid_none")
                self._set_voiceid_badge(
                    i18n.tr("voice.voiceid_badge_none"), "none"
                )
                self.btn_voiceid_remove.setEnabled(False)
        except Exception as exc:  # noqa: BLE001
            text = str(exc)
            self.btn_voiceid_remove.setEnabled(False)
            self._set_voiceid_badge(i18n.tr("voice.voiceid_badge_none"), "warn")
        self.lbl_voiceid.setText(text)
        if card:
            self._voiceid_idle_card(profile, has_model)

    def _record_voiceid(self) -> None:
        """Записывает 8 фраз или останавливает уже идущую запись."""
        worker = self._voiceid_worker
        if worker is not None and worker.isRunning():
            worker.cancel()
            self.btn_voiceid_record.setEnabled(False)
            self.btn_voiceid_retry.setEnabled(False)
            return
        model_path, profile_path = self._voiceid_paths()
        worker = _VoiceIdWorker(
            model_path=model_path,
            profile_path=profile_path,
            threshold=float(self.config.voice.voice_id.threshold or 0.0),
        )
        worker.progress.connect(self._voiceid_progress)
        worker.word_progress.connect(self._voiceid_word)
        worker.phase.connect(self._voiceid_phase)
        worker.level.connect(self._voiceid_level)
        worker.fraction.connect(self._voiceid_fraction)
        worker.result.connect(self._voiceid_result)
        worker.done.connect(self._voiceid_done)
        # object живёт до реального конца потока: done приходит ещё из run(),
        # а удалять QThread, пока он работает, нельзя — Qt аварийно закрывает окно
        worker.finished.connect(lambda w=worker: self._voiceid_finished(w))
        self._voiceid_worker = worker
        self._voiceid_profile = None
        self.btn_voiceid_record.setText(i18n.tr("voice.voiceid_cancel"))
        self.btn_voiceid_record.setEnabled(True)
        self.btn_voiceid_retry.setVisible(True)
        self.btn_voiceid_retry.setEnabled(False)
        self.btn_voiceid_remove.setEnabled(False)
        self.chk_voiceid.setEnabled(False)
        self.bar_voiceid.setValue(0)
        self.bar_voiceid_level.setValue(0)
        self.lbl_voiceid_step.setText(i18n.tr("voice.voiceid_step_idle"))
        self.lbl_voiceid_phrase.setText(i18n.tr("voice.voiceid_preparing"))
        self.lbl_voiceid_hint.setText(i18n.tr("voice.voiceid_mic_check"))
        worker.start()

    def _retry_voiceid(self) -> None:
        """Перезаписать текущую фразу, не начиная всё заново."""
        worker = self._voiceid_worker
        if worker is not None and worker.isRunning():
            worker.retry()
            self.btn_voiceid_retry.setEnabled(False)

    def _voiceid_finished(self, worker: Any) -> None:
        if self._voiceid_worker is worker:
            self._voiceid_worker = None
        worker.deleteLater()
        has_profile = self.lbl_voiceid_badge.property("state") == "ok"
        self.btn_voiceid_remove.setEnabled(has_profile)

    def _voiceid_result(self, profile: dict[str, Any]) -> None:
        self._voiceid_profile = dict(profile)

    def _voiceid_progress(self, n: int, total: int, phrase: str) -> None:
        from nemus.voice.voiceid import phrase_words

        self._voiceid_phrase_words = phrase_words(phrase)
        self.lbl_voiceid_step.setText(
            i18n.tr("voice.voiceid_step", n=n, total=total)
        )
        self._render_voiceid_phrase(0)

    def _render_voiceid_phrase(self, matched: int = 0) -> None:
        """Рисует фразу: распознанные слова — синие, остальные — серые."""
        words = getattr(self, "_voiceid_phrase_words", [])
        if not words:
            return
        parts: list[str] = []
        for index, word in enumerate(words):
            text = html.escape(word)
            if index < matched:
                parts.append(
                    f'<span style="color:{ACCENT_PRIMARY}; font-weight:700;">{text}</span>'
                )
            else:
                parts.append(f'<span style="color:{TEXT_DIM};">{text}</span>')
        self.lbl_voiceid_phrase.setTextFormat(Qt.TextFormat.RichText)
        self.lbl_voiceid_phrase.setText(" ".join(parts))

    def _voiceid_word(self, matched: int) -> None:
        """Слово фразы распознано во время записи — подсвечиваем."""
        self._render_voiceid_phrase(matched)
        total = len(getattr(self, "_voiceid_phrase_words", []))
        if total and matched >= total:
            self.lbl_voiceid_hint.setText(i18n.tr("voice.voiceid_all_words"))

    def _voiceid_phase(self, phase: str) -> None:
        if phase == "prepare":
            self.lbl_voiceid_hint.setText(i18n.tr("voice.voiceid_get_ready"))
            self.btn_voiceid_retry.setEnabled(False)
        elif phase == "recording":
            self.lbl_voiceid_hint.setText(i18n.tr("voice.voiceid_say_now"))
            self.btn_voiceid_retry.setEnabled(True)
        elif phase == "saved":
            self.lbl_voiceid_hint.setText(i18n.tr("voice.voiceid_phrase_saved"))
            self.bar_voiceid_level.setValue(0)
        elif phase == "processing":
            self.lbl_voiceid_step.setText(i18n.tr("voice.voiceid_step_processing"))
            self.lbl_voiceid_phrase.setText(i18n.tr("voice.voiceid_processing_phrase"))
            self.lbl_voiceid_hint.setText(i18n.tr("voice.voiceid_processing_hint"))
            self.btn_voiceid_retry.setVisible(False)
            self.bar_voiceid.setValue(1000)
            self.bar_voiceid_level.setValue(0)

    def _voiceid_level(self, value: float) -> None:
        self.bar_voiceid_level.setValue(int(max(0.0, min(1.0, float(value))) * 100))

    def _voiceid_fraction(self, value: float) -> None:
        self.bar_voiceid.setValue(int(max(0.0, min(1.0, float(value))) * 1000))

    def _voiceid_done(self, ok: bool, message: str) -> None:
        self.btn_voiceid_record.setEnabled(True)
        self.btn_voiceid_record.setText(i18n.tr("voice.voiceid_record"))
        self.btn_voiceid_retry.setVisible(False)
        self.btn_voiceid_retry.setEnabled(False)
        self.chk_voiceid.setEnabled(True)
        self.bar_voiceid_level.setValue(0)
        self._refresh_voiceid_status()
        if not ok:
            self.lbl_voiceid_step.setText(i18n.tr("voice.voiceid_step_stopped"))
            self.lbl_voiceid_phrase.setText(
                message or i18n.tr("voice.voiceid_cancelled")
            )
            self.lbl_voiceid_hint.setText(i18n.tr("voice.voiceid_try_again"))
            self.bar_voiceid.setValue(0)

    def _remove_voiceid(self) -> None:
        """Удаляет профиль голоса с диска."""
        try:
            from nemus.voice.voiceid import DEFAULT_PROFILE_PATH, _resolve

            _, profile_path = self._voiceid_paths()
            target = _resolve(profile_path or DEFAULT_PROFILE_PATH)
            target.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001
            self.lbl_voiceid.setText(str(exc))
            return
        self._voiceid_profile = None
        self._refresh_voiceid_status()
        self.lbl_voiceid.setText(i18n.tr("voice.voiceid_removed"))

    # ------------------------------------------------------------------- TTS
    def _build_tts_tab(self) -> QWidget:
        """Голос озвучки: движок, локаль, голос, скорость/громкость, пример."""
        self._tts_voices: list[tuple[str, str, str, str]] = [
            _voice_parts(v) for v in _FALLBACK_VOICES
        ]
        # голоса каждого движка кэшируются: возврат к движку не грузит список заново
        self._tts_voices_by_engine: dict[str, list[tuple[str, str, str, str]]] = {}
        self._tts_full_by_engine: set[str] = set()
        self._tts_desired_voice = ""
        #: движок голоса из конфига: в чужом списке его показывать нельзя
        self._tts_desired_engine = ""
        self._voices_worker: _VoicesWorker | None = None
        self._preview_worker: _TTSPreviewWorker | None = None

        w = QWidget()
        form = QFormLayout(w)
        form.setSpacing(12)

        self.cb_tts_engine = QComboBox()
        for engine_id in ("edge-tts", "silero", "openai", "system"):
            self.cb_tts_engine.addItem(
                i18n.tr(f"tts.engine_{engine_id.replace('-', '_')}"), engine_id
            )
        self.cb_tts_engine.currentIndexChanged.connect(self._on_tts_engine_changed)
        form.addRow(i18n.tr("tts.engine"), self.cb_tts_engine)

        self.cb_tts_lang = QComboBox()
        self.cb_tts_lang.currentIndexChanged.connect(self._fill_tts_voices)
        form.addRow(i18n.tr("tts.lang"), self.cb_tts_lang)

        self.cb_tts_voice = QComboBox()
        form.addRow(i18n.tr("tts.voice"), self.cb_tts_voice)

        self.spin_tts_rate = QSpinBox()
        self.spin_tts_rate.setRange(-100, 100)
        self.spin_tts_rate.setSuffix(" %")
        self.spin_tts_volume = QSpinBox()
        self.spin_tts_volume.setRange(-100, 100)
        self.spin_tts_volume.setSuffix(" %")
        form.addRow(i18n.tr("tts.rate"), self.spin_tts_rate)
        form.addRow(i18n.tr("tts.volume"), self.spin_tts_volume)

        hint = QLabel(i18n.tr("tts.hint"))
        hint.setWordWrap(True)
        hint.setStyleSheet(_HINT)
        form.addRow("", hint)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.btn_tts_load = QPushButton(i18n.tr("tts.load"))
        self.btn_tts_load.setProperty("variant", "ghost")
        self.btn_tts_load.clicked.connect(self._load_voices)
        self.btn_tts_preview = QPushButton(i18n.tr("tts.preview"))
        self.btn_tts_preview.setProperty("variant", "ghost")
        self.btn_tts_preview.clicked.connect(self._preview_voice)
        row.addWidget(self.btn_tts_load)
        row.addWidget(self.btn_tts_preview)
        row.addStretch(1)
        form.addRow("", row)

        self.lbl_tts_status = QLabel("")
        self.lbl_tts_status.setWordWrap(True)
        self.lbl_tts_status.setStyleSheet(_HINT)
        form.addRow("", self.lbl_tts_status)

        self._fill_tts_langs()
        self._fill_tts_voices()
        return w

    def _tts_engine_id(self) -> str:
        """Машинный id выбранного движка синтеза."""
        return str(self.cb_tts_engine.currentData() or "edge-tts")

    @staticmethod
    def _default_tts_voices(engine: str) -> list[tuple[str, str, str, str]]:
        """Базовый набор голосов движка до загрузки полного списка."""
        if engine == "openai":
            return [_voice_parts(v) for v in OPENAI_VOICES]
        if engine == "silero":
            return [_voice_parts(v) for v in SILERO_VOICES]
        if engine == "system":
            return []  # системные голоса узнаются локально при загрузке
        return [_voice_parts(v) for v in _FALLBACK_VOICES]

    def _on_tts_engine_changed(self) -> None:
        """Смена движка: показывает его голоса и догружает список при необходимости."""
        engine = self._tts_engine_id()
        voices = self._tts_voices_by_engine.get(engine) or self._default_tts_voices(engine)
        self._tts_voices = voices
        self._tts_voices_by_engine[engine] = voices
        if engine in ("openai", "silero"):
            self._tts_full_by_engine.add(engine)  # список фиксирован — грузить нечего
        self._fill_tts_langs()
        self._fill_tts_voices()
        if engine in self._tts_full_by_engine:
            self.lbl_tts_status.setText(i18n.tr("tts.loaded", n=len(voices)))
        else:
            self._load_voices()

    def _fill_tts_langs(self) -> None:
        """Перезаполняет фильтр локалей, сохраняя текущий выбор."""
        keep = str(self.cb_tts_lang.currentData() or "")
        # голоса без локали (OpenAI, системные) не участвуют в фильтре
        locales = sorted({locale for _, locale, _, _ in self._tts_voices if locale})
        self.cb_tts_lang.blockSignals(True)
        self.cb_tts_lang.clear()
        self.cb_tts_lang.addItem(i18n.tr("tts.all_langs"), "")
        for locale in locales:
            self.cb_tts_lang.addItem(locale, locale)
        self._select_by_data(self.cb_tts_lang, keep)
        self.cb_tts_lang.blockSignals(False)

    def _fill_tts_voices(self) -> None:
        """Список голосов отфильтрован по выбранной локали."""
        locale = str(self.cb_tts_lang.currentData() or "")
        keep = str(self.cb_tts_voice.currentData() or self._tts_desired_voice)
        self.cb_tts_voice.clear()
        added: set[str] = set()
        for short, voice_locale, gender, caption in self._tts_voices:
            if locale and voice_locale != locale:
                continue
            label = caption or (f"{short} ({gender})" if gender else short)
            self.cb_tts_voice.addItem(label, short)
            added.add(short)
        # голос из конфига остаётся в списке, даже если его ещё нет
        # в загруженном наборе (иначе он потерялся бы после загрузки)
        wanted = self._tts_desired_voice
        wanted_engine = self._tts_desired_engine or "edge-tts"
        if (
            wanted
            and wanted_engine == self._tts_engine_id()
            and wanted not in added
            and (not locale or _voice_parts(wanted)[1] == locale)
        ):
            self.cb_tts_voice.addItem(wanted, wanted)
        if keep:
            self._select_by_data(self.cb_tts_voice, keep)

    def _on_tab_changed(self, index: int) -> None:
        """Ленивое наполнение вкладок: TTS и скиллы грузятся при первом показе."""
        widget = self._tabs.widget(index)
        if widget is self._tts_page and self._tts_engine_id() not in self._tts_full_by_engine:
            self._load_voices()
        elif widget is self._skills_page and not self._skills_loaded:
            self._skills_refresh()
        elif widget is self._guard_page:
            self._refresh_guard_status()
            self._guard_refresh_totp_code()

    def _load_voices(self) -> None:
        """Запрашивает полный список голосов выбранного движка (фоновый поток)."""
        if self._voices_worker is not None and self._voices_worker.isRunning():
            return
        self.btn_tts_load.setEnabled(False)
        self.lbl_tts_status.setText(i18n.tr("tts.loading"))
        engine = self._tts_engine_id()
        api_key = resolve_openai_key(self.config.llm.providers)
        worker = _VoicesWorker(engine, api_key)
        worker.done.connect(lambda voices, eng=engine: self._on_voices_loaded(voices, eng))
        self._voices_worker = worker
        worker.start()

    def _on_voices_loaded(self, voices: Any, engine: str) -> None:
        self.btn_tts_load.setEnabled(True)
        parsed = [_voice_parts(v) for v in (voices or [])]
        parsed = [p for p in parsed if p[0]]
        if not parsed:
            if engine == self._tts_engine_id():
                self.lbl_tts_status.setText(i18n.tr("tts.load_failed"))
            return
        self._tts_voices_by_engine[engine] = parsed
        self._tts_full_by_engine.add(engine)
        if engine != self._tts_engine_id():
            return  # пользователь уже переключился на другой движок
        keep_lang = str(self.cb_tts_lang.currentData() or "")
        keep_voice = str(self.cb_tts_voice.currentData() or "")
        self._tts_voices = parsed
        self._fill_tts_langs()
        self._select_by_data(self.cb_tts_lang, keep_lang)
        self._fill_tts_voices()
        self._select_by_data(self.cb_tts_voice, keep_voice)
        self.lbl_tts_status.setText(i18n.tr("tts.loaded", n=len(parsed)))

    def _preview_voice(self) -> None:
        """Озвучивает короткую фразу выбранным голосом в фоне."""
        voice = str(self.cb_tts_voice.currentData() or "")
        if not voice:
            return
        if self._preview_worker is not None and self._preview_worker.isRunning():
            self._preview_worker.cancel()
            return
        engine = self._tts_engine_id()
        if engine == "silero":
            from nemus.voice import silero as silero_tts

            if not silero_tts.model_ready():
                # модель качается один раз и долго: предупреждаем до начала
                self.lbl_tts_status.setText(i18n.tr("tts.silero_download"))
        worker = _TTSPreviewWorker(
            voice=voice,
            rate=_pct(self.spin_tts_rate.value()),
            volume=_pct(self.spin_tts_volume.value()),
            text=i18n.tr("tts.preview_text"),
            engine=engine,
            model=self.config.voice.tts.openai_model,
            api_key=resolve_openai_key(self.config.llm.providers) if engine == "openai" else "",
        )
        worker.done.connect(self._on_preview_done)
        self._preview_worker = worker
        self.btn_tts_preview.setEnabled(False)
        worker.start()

    def _on_preview_done(self, error: str) -> None:
        self.btn_tts_preview.setEnabled(True)
        if error:
            self.lbl_tts_status.setText(i18n.tr("tts.preview_failed", msg=error))

    # ------------------------------------------------------------------- MCP
    # Готовые пресеты MCP-серверов живут в nemus.core.mcp.MCP_PRESETS (GUI лишь читает их).

    # ------------------------------------------------------------- GAME MODE
    def _build_game_tab(self) -> QWidget:
        """Игровой режим: горячие клавиши, язык перевода и что останавливать."""
        w = QWidget()
        form = QFormLayout(w)
        form.setSpacing(12)
        intro = QLabel(i18n.tr("game.intro"))
        intro.setWordWrap(True)
        intro.setStyleSheet(f"color:{TEXT_DIM};")
        form.addRow(intro)

        self.lbl_game_state = QLabel("")
        self.lbl_game_state.setObjectName("StatusLine")
        form.addRow(i18n.tr("game.status"), self.lbl_game_state)

        self.edit_game_toggle = QLineEdit()
        self.edit_game_toggle.setPlaceholderText("ctrl+alt+g")
        form.addRow(i18n.tr("game.toggle_hotkey"), self.edit_game_toggle)
        self.edit_game_translate = QLineEdit()
        self.edit_game_translate.setPlaceholderText("ctrl+alt+t")
        form.addRow(i18n.tr("game.translate_hotkey"), self.edit_game_translate)
        hint = QLabel(i18n.tr("game.hotkey_hint"))
        hint.setWordWrap(True)
        hint.setStyleSheet(_HINT)
        form.addRow("", hint)

        self.cb_game_lang = QComboBox()
        self.cb_game_lang.addItem(i18n.tr("game.translate_auto"), "auto")
        self.cb_game_lang.addItem(i18n.tr("game.lang_ru"), "ru")
        self.cb_game_lang.addItem(i18n.tr("game.lang_en"), "en")
        form.addRow(i18n.tr("game.translate_to"), self.cb_game_lang)

        box = QGroupBox(i18n.tr("tab.game"))
        bv = QVBoxLayout(box)
        bv.setSpacing(8)
        self.chk_game_boost = QCheckBox(i18n.tr("game.boost"))
        self.chk_game_avatar = QCheckBox(i18n.tr("game.stop_avatar"))
        self.chk_game_live = QCheckBox(i18n.tr("game.live_translate"))
        self.chk_game_refine = QCheckBox(i18n.tr("game.ai_refine"))
        bv.addWidget(self.chk_game_boost)
        bv.addWidget(self.chk_game_avatar)
        bv.addWidget(self.chk_game_live)
        bv.addWidget(self.chk_game_refine)
        form.addRow(box)
        return w

    def _build_mcp_tab(self) -> QWidget:
        """MCP-серверы: тумблер и ползунок сверху, серверы — карточками."""
        self._mcp_servers: list[MCPServerConfig] = []
        self.mcp_cards: list[_MCPServerCard] = []
        self._mcp_probe_card: _MCPServerCard | None = None
        self._mcp_probe_worker: _MCPProbeWorker | None = None
        self._mcp_refresh_worker: _MCPRefreshWorker | None = None

        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(10)

        # --- общий тумблер, под ним отдельной строкой период обновления
        # (в одну строку тумблер+подпись+ползунок не влезали по ширине)
        self.chk_mcp_enabled = ToggleSwitch(i18n.tr("mcp.enable"))
        v.addWidget(self.chk_mcp_enabled)

        refresh_row = QHBoxLayout()
        refresh_row.setSpacing(8)
        refresh_row.addWidget(QLabel(i18n.tr("mcp.refresh")))
        self.slider_mcp_refresh = QSlider(Qt.Orientation.Horizontal)
        self.slider_mcp_refresh.setObjectName("McpRefreshSlider")
        self.slider_mcp_refresh.setRange(0, len(_REFRESH_STEPS) - 1)
        self.slider_mcp_refresh.setMinimumWidth(140)
        self.slider_mcp_refresh.setMaximumWidth(240)
        self.slider_mcp_refresh.setToolTip(i18n.tr("mcp.refresh_tip_period"))
        self.slider_mcp_refresh.valueChanged.connect(self._mcp_refresh_changed)
        refresh_row.addWidget(self.slider_mcp_refresh, 1)
        self.lbl_mcp_refresh_val = QLabel("")
        self.lbl_mcp_refresh_val.setMinimumWidth(56)
        refresh_row.addWidget(self.lbl_mcp_refresh_val)
        refresh_row.addStretch(1)
        v.addLayout(refresh_row)
        self._mcp_refresh_changed(self.slider_mcp_refresh.value())

        self.lbl_mcp_status = QLabel("")
        self.lbl_mcp_status.setWordWrap(True)
        self.lbl_mcp_status.setStyleSheet(_HINT)
        v.addWidget(self.lbl_mcp_status)

        hint = QLabel(i18n.tr("mcp.hint"))
        hint.setWordWrap(True)
        hint.setStyleSheet(_HINT)
        hint.setToolTip(i18n.tr("mcp.help"))
        v.addWidget(hint)

        # --- быстрое добавление: готовый пример или импорт чужого конфига
        presets = QHBoxLayout()
        presets.setSpacing(8)
        presets.addWidget(QLabel(i18n.tr("mcp.presets")))
        self.cb_mcp_presets = QComboBox()
        for preset_key, *_ in MCP_PRESETS:
            self.cb_mcp_presets.addItem(i18n.tr(f"mcp.preset.{preset_key}"))
        self.cb_mcp_presets.setCurrentIndex(-1)
        self.cb_mcp_presets.setToolTip(i18n.tr("mcp.presets_tip"))
        presets.addWidget(self.cb_mcp_presets, 1)
        btn_preset = QPushButton(i18n.tr("mcp.preset_add"))
        btn_preset.setProperty("variant", "ghost")
        btn_preset.setToolTip(i18n.tr("mcp.preset_add_tip"))
        btn_preset.clicked.connect(self._mcp_add_preset)
        presets.addWidget(btn_preset)
        btn_import = QPushButton(i18n.tr("mcp.import"))
        btn_import.setProperty("variant", "ghost")
        btn_import.setToolTip(i18n.tr("mcp.import_tip"))
        btn_import.clicked.connect(self._mcp_import_file)
        presets.addWidget(btn_import)
        v.addLayout(presets)

        # --- карточки серверов: каждая — своя карточка с тумблером и формой
        self.lbl_mcp_empty = QLabel(i18n.tr("mcp.empty"))
        self.lbl_mcp_empty.setWordWrap(True)
        self.lbl_mcp_empty.setStyleSheet(_HINT)
        self.lbl_mcp_empty.setVisible(False)
        v.addWidget(self.lbl_mcp_empty)

        cards_scroll = QScrollArea()
        cards_scroll.setWidgetResizable(True)
        cards_scroll.setFrameShape(QFrame.Shape.NoFrame)
        cards_host = QWidget()
        cards_host.setStyleSheet("background: transparent;")
        self.mcp_cards_layout = QVBoxLayout(cards_host)
        self.mcp_cards_layout.setContentsMargins(0, 0, 0, 0)
        self.mcp_cards_layout.setSpacing(10)
        self.mcp_cards_layout.addStretch(1)
        cards_scroll.setWidget(cards_host)
        v.addWidget(cards_scroll, 1)

        # --- низ: добавление сервера, обновление инструментов, результат
        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.btn_mcp_add = QPushButton(i18n.tr("mcp.add"))
        self.btn_mcp_add.setProperty("variant", "ghost")
        self.btn_mcp_add.setToolTip(i18n.tr("mcp.add_tip"))
        self.btn_mcp_add.clicked.connect(self._mcp_add)
        self.btn_mcp_paste = QPushButton(i18n.tr("mcp.paste"))
        self.btn_mcp_paste.setProperty("variant", "ghost")
        self.btn_mcp_paste.setToolTip(i18n.tr("mcp.paste_tip"))
        self.btn_mcp_paste.clicked.connect(self._mcp_paste_command)
        self.btn_mcp_refresh = QPushButton(i18n.tr("mcp.refresh_tools"))
        self.btn_mcp_refresh.setProperty("variant", "ghost")
        self.btn_mcp_refresh.setToolTip(i18n.tr("mcp.refresh_tip"))
        self.btn_mcp_refresh.clicked.connect(self._mcp_refresh_tools)
        bottom.addWidget(self.btn_mcp_add)
        bottom.addWidget(self.btn_mcp_paste)
        bottom.addWidget(self.btn_mcp_refresh)
        bottom.addStretch(1)
        v.addLayout(bottom)

        self.lbl_mcp_result = QLabel("")
        self.lbl_mcp_result.setWordWrap(True)
        self.lbl_mcp_result.setStyleSheet(_HINT)
        v.addWidget(self.lbl_mcp_result)
        return w

    # -- MCP: модель ↔ вид (карточки)
    def _mcp_refresh_changed(self, index: int) -> None:
        """Подпись значения периода рядом со слайдером («5 с», «1 ч», «1 д»)."""
        self.lbl_mcp_refresh_val.setText(_fmt_refresh(_REFRESH_STEPS[index]))

    @staticmethod
    def _mcp_refresh_index(seconds: int) -> int:
        """Индекс ближайшего шага ползунка для периода в секундах."""
        return min(
            range(len(_REFRESH_STEPS)),
            key=lambda i: abs(_REFRESH_STEPS[i] - seconds),
        )

    def _mcp_add_card(self, server: MCPServerConfig) -> _MCPServerCard:
        """Добавляет карточку сервера в конец списка (над растяжкой)."""
        card = _MCPServerCard(server)
        card.probe_requested.connect(self._mcp_probe)
        card.delete_requested.connect(self._mcp_delete)
        self._mcp_servers.append(server)
        self.mcp_cards.append(card)
        self.mcp_cards_layout.insertWidget(self.mcp_cards_layout.count() - 1, card)
        self._mcp_paint_card(card)
        self.lbl_mcp_empty.setVisible(False)
        return card

    def _mcp_rebuild_cards(self, servers: list[MCPServerConfig]) -> None:
        """Пересобирает карточки по списку моделей (загрузка конфига)."""
        for card in self.mcp_cards:
            self.mcp_cards_layout.removeWidget(card)
            card.deleteLater()
        self.mcp_cards.clear()
        self._mcp_servers = []
        for server in servers:
            self._mcp_add_card(server)
        self.lbl_mcp_empty.setVisible(not self.mcp_cards)

    def _mcp_paint_card(self, card: _MCPServerCard) -> None:
        """Красит карточку: счётчик инструментов от менеджера + шапка."""
        manager = self._mcp_manager()
        count: int | None = None
        if manager is not None and card.server.enabled:
            connected, count = manager.server_status(card.server)
            if not connected:
                count = None
        card.set_tools(count)
        card.repaint_header()

    def _mcp_repaint_all(self) -> None:
        """Перекрашивает все карточки (после обновления статусов)."""
        for card in self.mcp_cards:
            self._mcp_paint_card(card)

    def _mcp_push(self) -> None:
        """Карточки пишут в модель сами — остаётся перерисовать шапки."""
        for card in self.mcp_cards:
            card.repaint_header()

    def _mcp_add(self) -> None:
        card = self._mcp_add_card(
            MCPServerConfig(name="", command="", args=[], cwd=".", enabled=False)
        )
        card.set_expanded(True)
        card.edit_name.setFocus()

    def _mcp_paste_command(self) -> None:
        """Принимает вставленную команду, включая Smithery с --client claude."""
        text, ok = QInputDialog.getText(
            self,
            i18n.tr("mcp.paste_title"),
            i18n.tr("mcp.paste_prompt"),
        )
        if not ok or not text.strip():
            return
        try:
            server = parse_mcp_command(text)
        except ValueError as exc:
            self._set_mcp_result(
                i18n.tr("mcp.paste_fail", msg=str(exc)), False
            )
            return
        card = self._mcp_add_card(server)
        card.set_expanded(True)
        self._set_mcp_result(
            i18n.tr("mcp.paste_done", name=server.name), True
        )

    def _mcp_add_preset(self) -> None:
        """Добавляет сервер из готового примера (команды уже прописаны)."""
        index = self.cb_mcp_presets.currentIndex()
        if not (0 <= index < len(MCP_PRESETS)):
            return
        preset_key, command, args, env = MCP_PRESETS[index]
        workspace = getattr(getattr(self.config, "tools", None), "workspace", "")
        resolved = [a.replace("{path}", workspace or ".") for a in args]
        self._mcp_add_card(
            MCPServerConfig(
                name=i18n.tr(f"mcp.preset.{preset_key}"),
                command=command,
                args=resolved,
                env=dict(env),
                enabled=True,
            )
        )
        self.cb_mcp_presets.setCurrentIndex(-1)

    def _mcp_import_file(self) -> None:
        """Импортирует серверы из mcp_config.json (формат Claude Desktop)."""
        path, _ = QFileDialog.getOpenFileName(
            self, i18n.tr("mcp.import"), str(Path.home()), "JSON (*.json)"
        )
        if not path:
            return
        try:
            servers = parse_claude_config(Path(path).read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            self._set_mcp_result(i18n.tr("mcp.import_fail", msg=str(exc)), False)
            return
        if not servers:
            self._set_mcp_result(i18n.tr("mcp.import_none"), False)
            return
        existing = {(s.command, tuple(s.args)) for s in self._mcp_servers}
        added = 0
        for server in servers:
            if (server.command, tuple(server.args)) in existing:
                continue
            self._mcp_add_card(server)
            existing.add((server.command, tuple(server.args)))
            added += 1
        self._set_mcp_result(i18n.tr("mcp.import_done", n=added), True)

    def _mcp_delete(self, card: _MCPServerCard) -> None:
        """Убирает карточку и её модель из списка."""
        if card not in self.mcp_cards:
            return
        if self._mcp_probe_card is card:
            self._mcp_probe_card = None
        self.mcp_cards.remove(card)
        for index, server in enumerate(self._mcp_servers):
            if server is card.server:
                del self._mcp_servers[index]
                break
        self.mcp_cards_layout.removeWidget(card)
        card.deleteLater()
        self.lbl_mcp_empty.setVisible(not self.mcp_cards)

    # -- MCP: проверка и обновление
    def _mcp_manager(self) -> Any:
        return getattr(self.core, "mcp_manager", None) if self.core else None

    def _set_mcp_result(self, text: str, ok: bool | None) -> None:
        """Показывает результат проверки под формой (цветом успеха/ошибки)."""
        self.lbl_mcp_result.setText(text)
        if not text:
            self.lbl_mcp_result.setStyleSheet(_HINT)
        elif ok:
            self.lbl_mcp_result.setStyleSheet(f"color:{ACCENT_SUCCESS};font-size:12px;")
        else:
            self.lbl_mcp_result.setStyleSheet(f"color:{ACCENT_DANGER};font-size:12px;")

    def _update_mcp_status(self, extra: str = "") -> None:
        from nemus.core.mcp import package_installed

        manager = self._mcp_manager()
        if not package_installed():
            text = i18n.tr("mcp.need_pkg")
        elif manager is None:
            text = i18n.tr("mcp.status_no_core")
        elif manager.enabled:
            text = i18n.tr("mcp.status_on", n=len(manager.tool_names))
        else:
            text = i18n.tr("mcp.status_off")
        self.lbl_mcp_status.setText(f"{text} {extra}".strip())
        self.btn_mcp_refresh.setEnabled(manager is not None and manager.enabled)
        self._mcp_repaint_all()

    def _mcp_probe(self, card: _MCPServerCard) -> None:
        """Проверяет сервер карточки: подключение и список инструментов."""
        server = card.server.model_copy()
        if not server.command:
            self._set_mcp_result(i18n.tr("mcp.need_cmd"), False)
            return
        if self._mcp_probe_worker is not None and self._mcp_probe_worker.isRunning():
            return
        self._set_mcp_result(i18n.tr("mcp.probe_running"), None)
        worker = _MCPProbeWorker(server)
        worker.done.connect(self._on_mcp_probe_done)
        self._mcp_probe_worker = worker
        self._mcp_probe_card = card
        card.btn_probe.setEnabled(False)
        worker.start()

    def _on_mcp_probe_done(self, ok: bool, message: str) -> None:
        card, self._mcp_probe_card = self._mcp_probe_card, None
        if card is not None:
            card.btn_probe.setEnabled(True)
            card.state = "ok" if ok else "fail"
            card.message = message
            card.repaint_header()
        key = "mcp.probe_ok" if ok else "mcp.probe_fail"
        self._set_mcp_result(i18n.tr(key, tools=message, msg=message), ok)

    def _mcp_refresh_tools(self) -> None:
        manager = self._mcp_manager()
        if manager is None:
            self._update_mcp_status()
            return
        if self._mcp_refresh_worker is not None and self._mcp_refresh_worker.isRunning():
            return
        self._set_mcp_result(i18n.tr("mcp.refresh_running"), None)
        worker = _MCPRefreshWorker(manager)
        worker.done.connect(self._on_mcp_refresh_done)
        self._mcp_refresh_worker = worker
        worker.start()

    def _on_mcp_refresh_done(self, ok: bool, message: str) -> None:
        if ok:
            self._update_mcp_status(extra=i18n.tr("mcp.refresh_done", tools=message))
            self._set_mcp_result(i18n.tr("mcp.refresh_done", tools=message), True)
        else:
            self._set_mcp_result(i18n.tr("mcp.probe_fail", msg=message), False)
        self._mcp_repaint_all()


    # --------------------------------------------------------------- Spotify
    def _build_spotify_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(12)
        self.chk_sp_enabled = QCheckBox(i18n.tr("spotify.enable"))
        v.addWidget(self.chk_sp_enabled)

        info = QLabel(i18n.tr("spotify.info"))
        info.setWordWrap(True)
        info.setStyleSheet(_HINT)
        v.addWidget(info)

        form = QFormLayout()
        form.setSpacing(12)
        self.edit_sp_id = QLineEdit()
        self.edit_sp_secret = QLineEdit()
        self.edit_sp_secret.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit_sp_device = QLineEdit()
        self.edit_sp_device.setPlaceholderText(i18n.tr("spotify.device_hint"))
        self.edit_sp_market = QLineEdit()
        self.edit_sp_redirect = QLineEdit()
        redirect_row = QHBoxLayout()
        redirect_row.setContentsMargins(0, 0, 0, 0)
        redirect_row.setSpacing(8)
        redirect_row.addWidget(self.edit_sp_redirect)
        self.btn_sp_copy = QPushButton(i18n.tr("spotify.copy"))
        self.btn_sp_copy.setProperty("variant", "ghost")
        self.btn_sp_copy.clicked.connect(self._copy_redirect)
        redirect_row.addWidget(self.btn_sp_copy)
        form.addRow("Client ID", self.edit_sp_id)
        form.addRow("Client Secret", self.edit_sp_secret)
        form.addRow(i18n.tr("spotify.device"), self.edit_sp_device)
        form.addRow("Market", self.edit_sp_market)
        form.addRow("Redirect URI", redirect_row)
        v.addLayout(form)

        self.btn_sp_login = QPushButton(i18n.tr("spotify.signin"))
        self.btn_sp_login.setProperty("variant", "primary")
        self.btn_sp_login.clicked.connect(self._spotify_login)
        v.addWidget(self.btn_sp_login)
        self.lbl_sp_status = QLabel("")
        self.lbl_sp_status.setWordWrap(True)
        self.lbl_sp_status.setStyleSheet(_HINT)
        v.addWidget(self.lbl_sp_status)
        self._sp_worker: _SpotifyAuthWorker | None = None
        v.addStretch(1)
        return w

    def _spotify_login(self) -> None:
        base = self.config.spotify
        redirect = self.edit_sp_redirect.text().strip() or base.redirect_uri
        warning = _redirect_uri_warning(redirect)
        if warning:
            self.lbl_sp_status.setText(i18n.tr("spotify.check_uri") + warning)
            return
        sp = base.model_copy(
            update={
                "client_id": self.edit_sp_id.text().strip(),
                "client_secret": self.edit_sp_secret.text().strip(),
                "redirect_uri": redirect,
            }
        )
        if not sp.client_id or not sp.client_secret:
            self.lbl_sp_status.setText(i18n.tr("spotify.need_ids"))
            return
        self.btn_sp_login.setEnabled(False)
        self.lbl_sp_status.setText(i18n.tr("spotify.opening"))
        worker = _SpotifyAuthWorker(sp)
        worker.done.connect(self._on_spotify_login_done)
        self._sp_worker = worker
        worker.start()

    def _copy_redirect(self) -> None:
        from PySide6.QtWidgets import QApplication

        text = self.edit_sp_redirect.text().strip()
        QApplication.clipboard().setText(text)
        self.lbl_sp_status.setText(i18n.tr("spotify.copied", text=text))

    def _on_spotify_login_done(self, ok: bool, message: str) -> None:
        self.btn_sp_login.setEnabled(True)
        if ok:
            self.lbl_sp_status.setText(i18n.tr("spotify.ok"))
        else:
            self.lbl_sp_status.setText(i18n.tr("spotify.fail", msg=message))

    # --------------------------------------------------------------- Telegram
    def _build_telegram_tab(self) -> QWidget:
        """Настройки бота: токен, кому разрешено писать, статус подключения."""
        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(12)

        self.chk_tg_enabled = QCheckBox(i18n.tr("tg.enable"))
        self.chk_tg_enabled.setToolTip(i18n.tr("tg.enable_tip"))
        v.addWidget(self.chk_tg_enabled)

        info = QLabel(i18n.tr("tg.hint"))
        info.setWordWrap(True)
        info.setStyleSheet(_HINT)
        v.addWidget(info)

        form = QFormLayout()
        form.setSpacing(12)
        self.edit_tg_token = QLineEdit()
        self.edit_tg_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit_tg_token.setPlaceholderText("123456789:AA…")
        form.addRow(i18n.tr("tg.token"), self.edit_tg_token)

        self.edit_tg_users = QLineEdit()
        self.edit_tg_users.setPlaceholderText("123456789, 987654321")
        self.edit_tg_users.setToolTip(i18n.tr("tg.users_tip"))
        form.addRow(i18n.tr("tg.users"), self.edit_tg_users)

        self.edit_tg_admin = QLineEdit()
        self.edit_tg_admin.setPlaceholderText("123456789")
        self.edit_tg_admin.setToolTip(i18n.tr("tg.admin_tip"))
        form.addRow(i18n.tr("tg.admin"), self.edit_tg_admin)

        self.chk_tg_groups = QCheckBox(i18n.tr("tg.allow_groups"))
        form.addRow("", self.chk_tg_groups)
        self.chk_tg_voice = QCheckBox(i18n.tr("tg.transcribe"))
        form.addRow("", self.chk_tg_voice)
        self.chk_tg_hints = QCheckBox(i18n.tr("tg.hints"))
        self.chk_tg_hints.setToolTip(i18n.tr("tg.hints_tip"))
        form.addRow("", self.chk_tg_hints)
        self.chk_tg_advanced_ui = QCheckBox(i18n.tr("tg.advanced_ui"))
        self.chk_tg_advanced_ui.setToolTip(i18n.tr("tg.advanced_ui_tip"))
        form.addRow("", self.chk_tg_advanced_ui)

        self.spin_tg_size = QSpinBox()
        self.spin_tg_size.setRange(1, 20)
        self.spin_tg_size.setSuffix(" " + i18n.tr("tg.mb"))
        form.addRow(i18n.tr("tg.max_file"), self.spin_tg_size)
        v.addLayout(form)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.btn_tg_check = QPushButton(i18n.tr("tg.check"))
        self.btn_tg_check.setProperty("variant", "ghost")
        self.btn_tg_check.clicked.connect(self._check_telegram)
        row.addWidget(self.btn_tg_check)
        btn_father = QPushButton(i18n.tr("tg.botfather"))
        btn_father.setProperty("variant", "ghost")
        btn_father.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl("https://t.me/BotFather"))
        )
        row.addWidget(btn_father)
        row.addStretch(1)
        v.addLayout(row)

        self.lbl_tg_status = QLabel("")
        self.lbl_tg_status.setWordWrap(True)
        self.lbl_tg_status.setStyleSheet(_HINT)
        v.addWidget(self.lbl_tg_status)

        daemon = QGroupBox(i18n.tr("tg.autostart_group"))
        dform = QVBoxLayout(daemon)
        dform.setSpacing(6)
        self.chk_tg_autostart = QCheckBox(i18n.tr("tg.autostart"))
        self.chk_tg_autostart.setToolTip(i18n.tr("tg.autostart_tip"))
        self.chk_tg_autostart.toggled.connect(self._on_tg_autostart_toggled)
        dform.addWidget(self.chk_tg_autostart)
        self.lbl_tg_autostart = QLabel("")
        self.lbl_tg_autostart.setWordWrap(True)
        self.lbl_tg_autostart.setStyleSheet(_HINT)
        dform.addWidget(self.lbl_tg_autostart)
        self.btn_tg_daemon_start = QPushButton(i18n.tr("tg.daemon_start"))
        self.btn_tg_daemon_start.clicked.connect(self._on_tg_daemon_start)
        dform.addWidget(self.btn_tg_daemon_start)
        v.addWidget(daemon)
        #: реальное состояние задачи на момент открытия — чтобы не трогать её,
        #: если пользователь просто открыл настройки и нажал «Сохранить»
        self._tg_autostart_initial = False
        self._tg_autostart_loading = True

        howto = QLabel(i18n.tr("tg.howto"))
        howto.setWordWrap(True)
        howto.setStyleSheet(_HINT)
        v.addWidget(howto)
        v.addStretch(1)
        return w

    def _telegram_status_text(self) -> str:
        """Строка состояния: работает ли бот прямо сейчас."""
        from nemus.core.telegram_bot import telegram_status

        status = telegram_status()
        if status.get("running"):
            return i18n.tr("tg.status_running", username=status.get("username") or "?")
        if status.get("error"):
            return i18n.tr("tg.status_error", msg=status["error"])
        return i18n.tr("tg.status_off")

    def _check_telegram(self) -> None:
        """Кнопка «Проверить токен»: getMe в фоне."""
        token = self.edit_tg_token.text().strip()
        if not token:
            self.lbl_tg_status.setText(i18n.tr("tg.need_token"))
            return
        self.btn_tg_check.setEnabled(False)
        self.lbl_tg_status.setText(i18n.tr("tg.checking"))
        worker = _TelegramCheckWorker(token)
        worker.done.connect(self._on_telegram_checked)
        self._tg_check_worker = worker
        worker.start()

    def _on_telegram_checked(self, ok: bool, message: str) -> None:
        self.btn_tg_check.setEnabled(True)
        if ok:
            self.lbl_tg_status.setText(i18n.tr("tg.check_ok", username=message))
        else:
            self.lbl_tg_status.setText(i18n.tr("tg.check_fail", msg=message))

    def _on_tg_autostart_toggled(self, checked: bool) -> None:
        """Показывает, что автозапуск применится после «Сохранить»."""
        if self._tg_autostart_loading:
            return
        if not telegram_autostart.supported():
            return
        key = "tg.autostart_pending_on" if checked else "tg.autostart_pending_off"
        self.lbl_tg_autostart.setText(i18n.tr(key))

    def _on_tg_daemon_start(self) -> None:
        """Поднимает задачу NemusTelegram; надзиратель сам переживёт сбой."""
        if not telegram_autostart.supported():
            self.lbl_tg_autostart.setText(i18n.tr("tg.autostart_unsupported"))
            return
        self.btn_tg_daemon_start.setEnabled(False)
        try:
            ok, message = telegram_autostart.start_now()
        finally:
            self.btn_tg_daemon_start.setEnabled(True)
        self.lbl_tg_autostart.setText(
            i18n.tr(
                "tg.daemon_start_ok" if ok else "tg.daemon_start_fail",
                msg=message,
            )
        )

    def _apply_tg_autostart(self) -> bool:
        """Применяет галочку автозапуска. False — показали ошибку, диалог открыт."""
        if not telegram_autostart.supported():
            return True
        desired = self.chk_tg_autostart.isChecked()
        if desired == self._tg_autostart_initial:
            return True
        ok, message = telegram_autostart.set_enabled(desired)
        if not ok:
            self.lbl_tg_autostart.setText(
                i18n.tr("tg.autostart_fail", msg=message)
            )
            return False
        self._tg_autostart_initial = desired
        self.lbl_tg_autostart.setText(
            i18n.tr("tg.autostart_on" if desired else "tg.autostart_off")
        )
        return True

    # ----------------------------------------------------------------- Tools
    def _build_tools_tab(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        form.setSpacing(12)
        self.cb_perm = QComboBox()
        self.cb_perm.addItems(["full-auto", "smart", "confirm-all"])
        form.addRow(i18n.tr("tools.perm_mode"), self.cb_perm)
        self.edit_auto_allow = QLineEdit()
        self.edit_auto_allow.setPlaceholderText("get_time,web_search")
        form.addRow(i18n.tr("tools.auto_allow"), self.edit_auto_allow)
        self.edit_workspace = QLineEdit()
        self.edit_workspace.setPlaceholderText("data/workspace")
        form.addRow(i18n.tr("tools.workspace"), self.edit_workspace)
        hint = QLabel(i18n.tr("tools.workspace_hint"))
        hint.setWordWrap(True)
        hint.setStyleSheet(_HINT)
        form.addRow("", hint)

        cleanup = QGroupBox(i18n.tr("tools.cleanup_group"))
        cform = QFormLayout(cleanup)
        cform.setSpacing(10)
        self.spin_cleanup_days = QSpinBox()
        self.spin_cleanup_days.setRange(1, 3650)
        self.spin_cleanup_days.setValue(DEFAULT_CLEANUP_DAYS)
        self.spin_cleanup_days.setSuffix(i18n.tr("tools.cleanup_days_suffix"))
        cform.addRow(i18n.tr("tools.cleanup_days"), self.spin_cleanup_days)
        self.btn_cleanup = QPushButton(i18n.tr("tools.cleanup_button"))
        self.btn_cleanup.setProperty("variant", "ghost")
        self.btn_cleanup.clicked.connect(self._cleanup_old_files)
        cform.addRow("", self.btn_cleanup)
        cleanup_hint = QLabel(i18n.tr("tools.cleanup_hint"))
        cleanup_hint.setWordWrap(True)
        cleanup_hint.setStyleSheet(_HINT)
        cform.addRow("", cleanup_hint)
        form.addRow(cleanup)

        limits = QGroupBox(i18n.tr("tools.limits_group"))
        lform = QFormLayout(limits)
        lform.setSpacing(10)
        self.spin_max_steps = QSpinBox()
        self.spin_max_steps.setRange(5, 1000)
        self.spin_max_steps.setSingleStep(5)
        self.spin_time_budget = QSpinBox()
        self.spin_time_budget.setRange(30, 7200)
        self.spin_time_budget.setSingleStep(30)
        self.spin_time_budget.setSuffix(" с")
        lform.addRow(i18n.tr("tools.max_steps"), self.spin_max_steps)
        lform.addRow(i18n.tr("tools.time_budget"), self.spin_time_budget)
        lim_hint = QLabel(i18n.tr("tools.limits_hint"))
        lim_hint.setWordWrap(True)
        lim_hint.setStyleSheet(_HINT)
        lform.addRow("", lim_hint)
        form.addRow(limits)
        return w

    def _cleanup_old_files(self) -> None:
        """Показывает предпросмотр и удаляет старые файлы рабочей папки."""
        days = self.spin_cleanup_days.value()
        raw = self.edit_workspace.text().strip() or "data/workspace"
        workspace = Path(raw).expanduser()
        if not workspace.is_absolute():
            workspace = PROJECT_ROOT / workspace
        preview = cleanup_storage(workspace, days=days, dry_run=True)
        if not preview.candidates:
            QMessageBox.information(
                self,
                i18n.tr("tools.cleanup_title"),
                i18n.tr("tools.cleanup_nothing", days=days),
            )
            return
        answer = QMessageBox.question(
            self,
            i18n.tr("tools.cleanup_title"),
            i18n.tr(
                "tools.cleanup_confirm",
                count=preview.candidates,
                days=days,
                size=human_bytes(preview.candidate_bytes),
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        result = cleanup_storage(workspace, days=days)
        text = i18n.tr(
            "tools.cleanup_done",
            count=result.removed,
            size=human_bytes(result.freed),
        )
        if result.failed:
            text += "\n" + i18n.tr("tools.cleanup_failed", count=result.failed)
        QMessageBox.information(self, i18n.tr("tools.cleanup_title"), text)

    # ----------------------------------------------------------------- About
    def _build_about_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(12)
        about = QLabel(i18n.tr("about.text", version=__version__))
        about.setWordWrap(True)
        about.setOpenExternalLinks(True)
        about.setTextFormat(Qt.TextFormat.RichText)
        v.addWidget(about)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.btn_updates = QPushButton(i18n.tr("about.check_updates"))
        self.btn_install_update = QPushButton(i18n.tr("about.install_update"))
        self.btn_install_update.setProperty("variant", "primary")
        self.btn_install_update.setToolTip(i18n.tr("about.install_update_tip"))
        self.btn_diagnostics = QPushButton(i18n.tr("about.diagnostics"))
        row.addWidget(self.btn_updates)
        row.addWidget(self.btn_install_update)
        row.addWidget(self.btn_diagnostics)
        row.addStretch(1)
        v.addLayout(row)

        self.lbl_update = QLabel("")
        self.lbl_update.setWordWrap(True)
        self.lbl_update.setStyleSheet(_HINT)
        v.addWidget(self.lbl_update)
        v.addStretch(1)

        self._update_worker: _UpdateWorker | None = None
        self._apply_worker: _UpdateApplyWorker | None = None
        self._diagnostics_worker: _DiagnosticsWorker | None = None
        self._update_applying = False
        self.btn_updates.clicked.connect(self._check_updates)
        self.btn_install_update.clicked.connect(self._install_update_pressed)
        self.btn_diagnostics.clicked.connect(self._run_diagnostics)
        return w

    # -------------------------------------------------------------- NEMOGUARD
    def _build_guard_tab(self) -> QWidget:
        """NemoGuard: пароль, Google Authenticator, статус и блокировка."""
        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(12)

        intro = QLabel(i18n.tr("guard.intro"))
        intro.setWordWrap(True)
        intro.setStyleSheet(_HINT)
        v.addWidget(intro)

        self.lbl_guard_status = QLabel("")
        self.lbl_guard_status.setWordWrap(True)
        v.addWidget(self.lbl_guard_status)

        # --- пароль
        box = QGroupBox(i18n.tr("guard.password_box"))
        form = QFormLayout(box)
        form.setSpacing(10)
        self.edit_guard_pass = QLineEdit()
        self.edit_guard_pass.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit_guard_pass.setPlaceholderText(i18n.tr("guard.password_placeholder"))
        self.edit_guard_pass2 = QLineEdit()
        self.edit_guard_pass2.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow(i18n.tr("guard.new_password"), self.edit_guard_pass)
        form.addRow(i18n.tr("guard.repeat_password"), self.edit_guard_pass2)
        pwd_row = QHBoxLayout()
        self.btn_guard_set = QPushButton(i18n.tr("guard.set_password"))
        self.btn_guard_set.setProperty("variant", "primary")
        pwd_row.addWidget(self.btn_guard_set)
        pwd_row.addStretch(1)
        form.addRow("", pwd_row)
        v.addWidget(box)

        self.lbl_guard_recovery = QLabel("")
        self.lbl_guard_recovery.setWordWrap(True)
        self.lbl_guard_recovery.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.lbl_guard_recovery.setVisible(False)
        v.addWidget(self.lbl_guard_recovery)

        # --- Google Authenticator
        totp_box = QGroupBox(i18n.tr("guard.totp"))
        tv = QVBoxLayout(totp_box)
        tv.setSpacing(10)
        totp_hint = QLabel(i18n.tr("guard.totp_hint"))
        totp_hint.setWordWrap(True)
        totp_hint.setStyleSheet(_HINT)
        tv.addWidget(totp_hint)
        self.lbl_guard_totp = QLabel("")
        self.lbl_guard_totp.setWordWrap(True)
        self.lbl_guard_totp.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.lbl_guard_totp.setVisible(False)
        tv.addWidget(self.lbl_guard_totp)
        self.lbl_guard_qr = QLabel("")
        self.lbl_guard_qr.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_guard_qr.setVisible(False)
        tv.addWidget(self.lbl_guard_qr)
        totp_row = QHBoxLayout()
        totp_row.setSpacing(8)
        self.btn_guard_show_totp = QPushButton(i18n.tr("guard.show_totp"))
        self.edit_guard_code = QLineEdit()
        self.edit_guard_code.setPlaceholderText(i18n.tr("guard.code_placeholder"))
        self.edit_guard_code.setMaxLength(7)
        self.edit_guard_code.textEdited.connect(self._guard_format_code)
        self.btn_guard_check = QPushButton(i18n.tr("guard.check_code"))
        totp_row.addWidget(self.btn_guard_show_totp)
        totp_row.addWidget(self.edit_guard_code, 1)
        totp_row.addWidget(self.btn_guard_check)
        tv.addLayout(totp_row)
        self.lbl_guard_totp_status = QLabel("")
        self.lbl_guard_totp_status.setWordWrap(True)
        self.lbl_guard_totp_status.setStyleSheet(_HINT)
        tv.addWidget(self.lbl_guard_totp_status)
        v.addWidget(totp_box)

        # --- действия и примечание
        action_row = QHBoxLayout()
        self.btn_guard_lock = QPushButton(i18n.tr("guard.lock_now"))
        action_row.addWidget(self.btn_guard_lock)
        action_row.addStretch(1)
        v.addLayout(action_row)
        self.lbl_guard_action = QLabel("")
        self.lbl_guard_action.setWordWrap(True)
        self.lbl_guard_action.setStyleSheet(_HINT)
        v.addWidget(self.lbl_guard_action)

        # --- наблюдение за ПК
        watch_box = QGroupBox(i18n.tr("guard.watch_box"))
        wv = QVBoxLayout(watch_box)
        wv.setSpacing(8)
        watch_hint = QLabel(i18n.tr("guard.watch_hint"))
        watch_hint.setWordWrap(True)
        watch_hint.setStyleSheet(_HINT)
        wv.addWidget(watch_hint)
        self.lbl_guard_watch = QLabel("")
        self.lbl_guard_watch.setWordWrap(True)
        wv.addWidget(self.lbl_guard_watch)
        self.txt_guard_events = QPlainTextEdit()
        self.txt_guard_events.setReadOnly(True)
        self.txt_guard_events.setMaximumBlockCount(200)
        self.txt_guard_events.setMinimumHeight(120)
        self.txt_guard_events.setMaximumHeight(180)
        wv.addWidget(self.txt_guard_events)
        watch_row = QHBoxLayout()
        self.btn_guard_watch_refresh = QPushButton(i18n.tr("guard.watch_refresh"))
        self.btn_guard_watch_baseline = QPushButton(i18n.tr("guard.watch_baseline"))
        self.btn_guard_watch_trap = QPushButton(i18n.tr("guard.watch_trap_reset"))
        watch_row.addWidget(self.btn_guard_watch_refresh)
        watch_row.addWidget(self.btn_guard_watch_baseline)
        watch_row.addWidget(self.btn_guard_watch_trap)
        watch_row.addStretch(1)
        wv.addLayout(watch_row)
        v.addWidget(watch_box)

        note = QLabel(i18n.tr("guard.note"))
        note.setWordWrap(True)
        note.setStyleSheet(_HINT)
        v.addWidget(note)
        v.addStretch(1)

        self.btn_guard_set.clicked.connect(self._guard_set_password)
        self.btn_guard_show_totp.clicked.connect(self._guard_show_totp)
        self.btn_guard_check.clicked.connect(self._guard_check_code)
        self.btn_guard_lock.clicked.connect(self._guard_lock_now)
        self.btn_guard_watch_refresh.clicked.connect(self._refresh_guard_watch)
        self.btn_guard_watch_baseline.clicked.connect(
            self._guard_update_integrity_baseline
        )
        self.btn_guard_watch_trap.clicked.connect(self._guard_reset_honeypot)
        # следим за сторожем: если он умер, вкладка поднимет его сама
        self._guard_poll = QTimer(w)
        self._guard_poll.setInterval(5000)
        self._guard_poll.timeout.connect(self._refresh_guard_status)
        self._guard_poll.start()
        # «Код сейчас» обновляется раз в секунду, чтобы код и остаток
        # времени менялись сразу на границе 30-секундного шага TOTP
        self._guard_totp_secret = ""
        self._guard_totp_show_code = False
        self._guard_totp_timer = QTimer(w)
        self._guard_totp_timer.setInterval(1000)
        self._guard_totp_timer.timeout.connect(self._guard_refresh_totp_code)
        self._guard_totp_timer.start()
        self._refresh_guard_status()
        return w

    def _refresh_guard_status(self) -> None:
        try:
            from nemoguard import client as guard_client

            st = guard_client.status()
        except Exception as exc:  # noqa: BLE001
            self.lbl_guard_status.setText(i18n.tr("guard.status_error", msg=str(exc)))
            return
        parts = [
            i18n.tr(
                "guard.status_configured"
                if st.get("configured")
                else "guard.status_not_configured"
            ),
            i18n.tr("guard.status_locked" if st.get("locked") else "guard.status_unlocked"),
            i18n.tr("guard.status_daemon_on", pid=st.get("daemon_pid"))
            if st.get("daemon_pid")
            else i18n.tr("guard.status_daemon_off"),
        ]
        configured = bool(st.get("configured"))
        if configured and not st.get("daemon_pid"):
            # не дёргаем перезапуск чаще раза в 30 с, если сторож падает сразу
            now = time.monotonic()
            if now - getattr(self, "_guard_heal_at", 0.0) >= 30.0:
                self._guard_heal_at = now
                try:
                    guard_client.ensure_daemon_running()
                    st = guard_client.status()
                    parts[-1] = i18n.tr(
                        "guard.status_daemon_on", pid=st.get("daemon_pid")
                    ) if st.get("daemon_pid") else i18n.tr("guard.status_daemon_off")
                except Exception:  # noqa: BLE001
                    pass
        self.lbl_guard_status.setText(" · ".join(parts))
        try:
            from nemoguard import auth as guard_auth

            pending = guard_auth.pending_setup()
        except Exception:  # noqa: BLE001
            pending = False
        self.btn_guard_show_totp.setEnabled(configured)
        self.btn_guard_check.setEnabled(configured and not pending)
        # на шаге подтверждения пароль ещё не сохранён — поле кода нужно открыть
        self.edit_guard_code.setEnabled(configured or pending)
        self.btn_guard_lock.setEnabled(configured)
        self._refresh_guard_watch()

    def _guard_format_code(self, text: str) -> None:
        """Ставит дефис после третьей цифры: «123456» → «123-456»."""
        from nemoguard import totp as guard_totp

        pretty = guard_totp.format_code(text)
        if pretty != text:
            self.edit_guard_code.setText(pretty)
            self.edit_guard_code.setCursorPosition(len(pretty))

    def _guard_set_password(self) -> None:
        from nemoguard import auth as guard_auth

        p1 = self.edit_guard_pass.text()
        p2 = self.edit_guard_pass2.text()
        # второй шаг: пароль уже введён, ждём код из Google Authenticator
        if guard_auth.pending_setup() and not p1.strip():
            try:
                result = guard_auth.confirm_setup(self.edit_guard_code.text())
            except ValueError as exc:
                QMessageBox.warning(
                    self, i18n.tr("guard.password_box"), i18n.tr("guard.err_code", msg=str(exc))
                )
                return
            self.edit_guard_code.clear()
            self.btn_guard_set.setText(i18n.tr("guard.set_password"))
            self.lbl_guard_recovery.setText(
                i18n.tr("guard.recovery", code=result["recovery"])
            )
            self.lbl_guard_recovery.setVisible(True)
            self.lbl_guard_totp_status.setText(i18n.tr("guard.totp_confirmed"))
            self.lbl_guard_action.setText(i18n.tr("guard.saved_ok"))
            try:
                from nemoguard import autostart as guard_autostart

                guard_autostart.install()
            except Exception:  # noqa: BLE001
                pass
            self._refresh_guard_status()
            return
        if len(p1.strip()) < guard_auth.MIN_PASSWORD_LEN:
            QMessageBox.warning(
                self, i18n.tr("guard.password_box"), i18n.tr("guard.err_short")
            )
            return
        if p1 != p2:
            QMessageBox.warning(self, i18n.tr("guard.password_box"), i18n.tr("guard.err_mismatch"))
            return
        keep_totp = False
        if guard_auth.is_configured():
            ans = QMessageBox.question(
                self,
                i18n.tr("guard.password_box"),
                i18n.tr("guard.replace_confirm"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
            keep_totp = True
        try:
            result = guard_auth.prepare_setup(p1, keep_totp=keep_totp)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self, i18n.tr("guard.password_box"), i18n.tr("guard.err_set", msg=str(exc))
            )
            return
        self.edit_guard_pass.clear()
        self.edit_guard_pass2.clear()
        self.edit_guard_code.clear()
        self.lbl_guard_recovery.setVisible(False)
        self.lbl_guard_totp_status.setText("")
        self._guard_fill_totp(result["totp_secret"], show_qr=not keep_totp)
        self.btn_guard_set.setText(i18n.tr("guard.confirm_totp"))
        self.lbl_guard_action.setText(
            i18n.tr("guard.confirm_step_keep" if keep_totp else "guard.confirm_step")
        )
        self._refresh_guard_status()

    def _guard_refresh_totp_code(self) -> None:
        """Пересчитывает «Код сейчас» и остаток шага TOTP."""
        from nemoguard import totp as guard_totp

        secret = getattr(self, "_guard_totp_secret", "")
        if not secret or not getattr(self, "_guard_totp_show_code", False):
            return
        if not self.lbl_guard_totp.isVisible():
            return
        now = time.time()
        text = i18n.tr("guard.totp_key", secret=guard_totp.pretty_secret(secret))
        code = guard_totp.code_at(secret, int(now // guard_totp.PERIOD))
        text += "\n" + i18n.tr("guard.totp_now", code=code)
        left = max(1, guard_totp.PERIOD - int(now) % guard_totp.PERIOD)
        text += "  ·  " + i18n.tr("guard.totp_left", seconds=left)
        self.lbl_guard_totp.setText(text)

    def _guard_fill_totp(
        self, secret: str, now_code: str | None = None, show_qr: bool = True
    ) -> None:
        from nemoguard import qr as guard_qr, totp as guard_totp

        self._guard_totp_secret = secret
        self._guard_totp_show_code = bool(secret)
        self.lbl_guard_totp.setVisible(True)
        self._guard_refresh_totp_code()
        if not show_qr:
            self.lbl_guard_qr.setVisible(False)
            return
        try:
            pix = QPixmap()
            pix.loadFromData(guard_qr.qr_png(guard_totp.provisioning_uri(secret)), "PNG")
        except Exception as exc:  # noqa: BLE001
            self.lbl_guard_qr.setVisible(False)
            self.lbl_guard_totp_status.setText(i18n.tr("guard.qr_error", msg=str(exc)))
            return
        self.lbl_guard_qr.setPixmap(pix)
        self.lbl_guard_qr.setVisible(True)

    def _guard_show_totp(self) -> None:
        from nemoguard import auth as guard_auth, totp as guard_totp

        secret = guard_auth.totp_secret()
        if not secret:
            self._guard_totp_secret = ""
            self._guard_totp_show_code = False
            self.lbl_guard_totp.setText(i18n.tr("guard.totp_missing"))
            self.lbl_guard_totp.setVisible(True)
            self.lbl_guard_qr.setVisible(False)
            return
        now_code = guard_totp.code_at(secret, int(time.time() // guard_totp.PERIOD))
        self.lbl_guard_totp_status.setText("")
        self._guard_fill_totp(secret, now_code)

    def _guard_check_code(self) -> None:
        from nemoguard import auth as guard_auth

        if guard_auth.verify_totp(self.edit_guard_code.text()):
            self.lbl_guard_totp_status.setText(i18n.tr("guard.code_ok"))
        else:
            self.lbl_guard_totp_status.setText(i18n.tr("guard.code_bad"))

    def _guard_lock_now(self) -> None:
        from nemoguard import client as guard_client

        ans = QMessageBox.question(
            self,
            i18n.tr("guard.lock_title"),
            i18n.tr("guard.lock_confirm"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        _ok, message = guard_client.request_lock(source="gui", reason="кнопка в настройках")
        self.lbl_guard_action.setText(message)
        self._refresh_guard_status()

    def _refresh_guard_watch(self) -> None:
        """Показывает снимок наблюдения за ПК и последние события аудита."""
        try:
            from nemoguard import monitor as guard_monitor

            state = guard_monitor.read_monitor_state()
            events = guard_monitor.recent_events(80)
        except Exception as exc:  # noqa: BLE001
            self.lbl_guard_watch.setText(i18n.tr("guard.status_error", msg=str(exc)))
            return
        autostart = state.get("autostart") if isinstance(state.get("autostart"), dict) else {}
        tasks = state.get("tasks") if isinstance(state.get("tasks"), list) else []
        drives = state.get("drives") if isinstance(state.get("drives"), dict) else {}
        lines = [
            i18n.tr("guard.watch.autostart", count=len(autostart))
            + "  ·  "
            + i18n.tr("guard.watch.tasks", count=len(tasks))
        ]
        if drives:
            shown = [
                f"{drive} ({label})" if label else str(drive)
                for drive, label in sorted(drives.items())
            ]
            lines.append(i18n.tr("guard.watch.drives", drives=", ".join(shown)))
        else:
            lines.append(
                i18n.tr("guard.watch.drives", drives=i18n.tr("guard.watch.drives_none"))
            )
        ssid = str(state.get("wifi") or "")
        dns = state.get("dns") if isinstance(state.get("dns"), list) else []
        if ssid or dns:
            lines.append(
                i18n.tr(
                    "guard.watch.network",
                    ssid=ssid or "—",
                    dns=", ".join(str(x) for x in dns) or "—",
                )
            )
        else:
            lines.append(i18n.tr("guard.watch.network_none"))
        access = state.get("access") if isinstance(state.get("access"), dict) else {}
        if access:
            items = []
            for info in access.values():
                if not isinstance(info, dict):
                    continue
                kind = str(info.get("kind") or "")
                app = str(info.get("app") or "")
                kind_text = i18n.tr(f"guard.watch.kind_{kind}") if kind else ""
                items.append(f"{kind_text}: {app}")
            lines.append(
                i18n.tr("guard.watch.access", items="; ".join(sorted(items)))
                if items
                else i18n.tr("guard.watch.access_none")
            )
        else:
            lines.append(i18n.tr("guard.watch.access_none"))
        try:
            from nemoguard import honeypot as guard_honeypot
            from nemoguard import integrity as guard_integrity
            from nemoguard import selfdefense as guard_selfdefense

            lines.append(
                i18n.tr(
                    "guard.watch.selfdefense_on"
                    if guard_selfdefense.watchdog_alive()
                    else "guard.watch.selfdefense_off"
                )
            )
            hp = guard_honeypot.status()
            if hp.get("triggered"):
                lines.append(i18n.tr("guard.watch.honeypot_triggered"))
            elif hp.get("active"):
                lines.append(
                    i18n.tr(
                        "guard.watch.honeypot_ready",
                        count=int(hp.get("files") or 0),
                    )
                )
            else:
                lines.append(i18n.tr("guard.watch.honeypot_none"))
            ist = guard_integrity.status_summary()
            lines.append(
                i18n.tr("guard.watch.integrity", count=int(ist.get("count") or 0))
                if ist.get("baseline")
                else i18n.tr("guard.watch.integrity_none")
            )
        except Exception:  # noqa: BLE001
            pass
        self.lbl_guard_watch.setText("\n".join(lines))
        if not events:
            self.txt_guard_events.setPlainText(i18n.tr("guard.watch.empty"))
            return
        rendered = [self._format_guard_event(entry) for entry in events]
        self.txt_guard_events.setPlainText("\n".join(rendered))
        bar = self.txt_guard_events.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _guard_update_integrity_baseline(self) -> None:
        try:
            from nemoguard import integrity as guard_integrity

            count = guard_integrity.update_baseline()
        except Exception as exc:  # noqa: BLE001
            self.lbl_guard_action.setText(
                i18n.tr("guard.status_error", msg=str(exc))
            )
            return
        self.lbl_guard_action.setText(
            i18n.tr("guard.watch.baseline_ok", count=count)
        )
        self._refresh_guard_status()

    def _guard_reset_honeypot(self) -> None:
        from nemoguard import honeypot as guard_honeypot

        ans = QMessageBox.question(
            self,
            i18n.tr("guard.watch_box"),
            i18n.tr("guard.watch_trap_confirm"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        try:
            count = guard_honeypot.reset_trap()
        except Exception as exc:  # noqa: BLE001
            self.lbl_guard_action.setText(
                i18n.tr("guard.status_error", msg=str(exc))
            )
            return
        self.lbl_guard_action.setText(
            i18n.tr("guard.watch.trap_reset_ok", count=count)
        )
        self._refresh_guard_status()

    def _format_guard_event(self, entry: dict[str, Any]) -> str:
        """Одна строка журнала безопасности на языке интерфейса."""
        from datetime import datetime

        event = str(entry.get("event") or "")
        ts = str(entry.get("ts") or "")
        stamp = ts
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                dt = dt.astimezone()
            stamp = dt.strftime("%d.%m %H:%M:%S")
        except ValueError:
            pass
        fields: dict[str, str] = {}
        for key, value in entry.items():
            if key in ("ts", "event"):
                continue
            if isinstance(value, list):
                text = ", ".join(str(x) for x in value) or "—"
            elif value is None:
                text = ""
            else:
                text = str(value)
            fields[key] = text
        if event in ("access_started", "access_stopped"):
            kind = fields.get("kind", "")
            fields["kind"] = i18n.tr(f"guard.watch.kind_{kind}") if kind else ""
        if event == "ransomware_detected":
            reason = fields.get("reason", "")
            fields["reason"] = (
                i18n.tr(f"guard.watch.reason_{reason}") if reason else ""
            )
            if not fields.get("suspects") or fields.get("suspects") == "—":
                fields["suspects"] = i18n.tr("guard.watch.suspects_none")
        for key in (
            "name", "source", "drive", "label", "ssid", "previous",
            "servers", "kind", "app", "check", "error", "count", "file",
            "suspects", "reason",
        ):
            fields.setdefault(key, "")
        text = i18n.tr(f"guard.watch.ev.{event}", **fields)
        return f"{stamp}  {text}".strip()

    # ------------------------------------------------- обновления/диагностика
    def _set_update_buttons(self, enabled: bool) -> None:
        if enabled and self._update_applying:
            return
        self.btn_updates.setEnabled(enabled)
        self.btn_install_update.setEnabled(enabled)

    def _check_updates(self) -> None:
        """GitHub Releases в фоне: окно настроек не должно ждать сеть."""
        if self._update_applying:
            return
        self._set_update_buttons(False)
        self.lbl_update.setText(i18n.tr("about.checking"))
        worker = _UpdateWorker()
        self._update_worker = worker
        worker.done.connect(self._on_update_checked)
        worker.finished.connect(lambda: self._set_update_buttons(True))
        worker.start()

    def _install_update_pressed(self) -> None:
        """Кнопка «Обновить с GitHub»: проверяем и сразу ставим релиз."""
        if self._update_applying:
            return
        self._set_update_buttons(False)
        self.lbl_update.setText(i18n.tr("about.checking"))
        worker = _UpdateWorker()
        self._update_worker = worker
        worker.done.connect(self._on_update_checked_for_install)
        worker.finished.connect(lambda: self._set_update_buttons(True))
        worker.start()

    def _confirm_update_box(
        self, result: Any, *, offer_install: bool
    ) -> Any:
        """Показывает, что нового; возвращает кнопку установки, если она была."""
        release = result.release
        notes = (release.notes or "").strip()
        text = result.summary()
        if notes:
            text += "\n\n" + notes[:800]
        box = QMessageBox(self)
        box.setWindowTitle(i18n.tr("about.check_updates"))
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(text)
        install_btn = None
        if offer_install:
            install_btn = box.addButton(
                i18n.tr("about.update_install_now"), QMessageBox.ButtonRole.AcceptRole
            )
            box.addButton(
                i18n.tr("about.update_later"), QMessageBox.ButtonRole.RejectRole
            )
        else:
            open_btn = box.addButton(
                i18n.tr("about.update_open"), QMessageBox.ButtonRole.AcceptRole
            )
            box.addButton(
                i18n.tr("about.update_later"), QMessageBox.ButtonRole.RejectRole
            )
            box.exec()
            if box.clickedButton() is open_btn:
                QDesktopServices.openUrl(QUrl(release.asset_url or release.url))
            return None
        box.exec()
        return install_btn if box.clickedButton() is install_btn else None

    def _on_update_checked_for_install(self, result: Any) -> None:
        from nemus.core.updates import UpdateCheck

        if not isinstance(result, UpdateCheck):
            self.lbl_update.setText(i18n.tr("about.update_failed"))
            return
        if not result.ok or not result.newer or result.release is None:
            self.lbl_update.setText(result.summary())
            return
        release = result.release
        self.lbl_update.setText(
            i18n.tr("about.update_found", version=release.version)
        )
        if self._confirm_update_box(result, offer_install=True) is not None:
            self._start_apply_update(release)

    def _on_update_checked(self, result: Any) -> None:
        from nemus.core.updates import UpdateCheck

        if not isinstance(result, UpdateCheck):
            self.lbl_update.setText(i18n.tr("about.update_failed"))
            return
        if not result.ok:
            self.lbl_update.setText(result.summary())
            return
        if not result.newer or result.release is None:
            self.lbl_update.setText(result.summary())
            return
        release = result.release
        self.lbl_update.setText(
            i18n.tr("about.update_found", version=release.version)
        )
        install_btn = self._confirm_update_box(result, offer_install=True)
        if install_btn is not None:
            self._start_apply_update(release)

    def _start_apply_update(self, release: Any) -> None:
        """Запускает скачивание и установку обновления в фоне."""
        self._update_applying = True
        self._set_update_buttons(False)
        self.lbl_update.setText(i18n.tr("about.installing"))
        worker = _UpdateApplyWorker(release)
        self._apply_worker = worker
        worker.progress.connect(self._on_update_progress)
        worker.done.connect(self._on_update_applied)
        worker.finished.connect(lambda: self._set_update_buttons(True))
        worker.start()

    def _on_update_progress(self, done: int, total: int) -> None:
        if total > 0:
            percent = min(100, int(done * 100 / total))
            self.lbl_update.setText(
                i18n.tr("about.installing_percent", percent=percent)
            )
        else:
            self.lbl_update.setText(i18n.tr("about.installing"))

    def _on_update_applied(self, result: Any) -> None:
        """Итог установки: предлагаем перезапуск или показываем ошибку."""
        self._update_applying = False
        ok = bool(getattr(result, "ok", False))
        message = str(getattr(result, "message", "") or "")
        if not ok:
            self.lbl_update.setText(
                i18n.tr("about.update_apply_failed", msg=message or "?")
            )
            self._show_update_error(message, str(getattr(result, "download_url", "")))
            return
        self.lbl_update.setText(i18n.tr("about.update_ready"))
        if not getattr(result, "restart_needed", False):
            QMessageBox.information(
                self, i18n.tr("about.update_ready"), message
            )
            return
        answer = QMessageBox.question(
            self,
            i18n.tr("about.update_ready"),
            i18n.tr("about.update_restart_ask"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            if message:
                self.lbl_update.setText(message)
            return
        self._restart_after_update(str(getattr(result, "script", "")))

    def _show_update_error(self, message: str, url: str) -> None:
        box = QMessageBox(self)
        box.setWindowTitle(i18n.tr("about.check_updates"))
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(i18n.tr("about.update_apply_failed", msg=message or "?"))
        open_btn = None
        if url:
            open_btn = box.addButton(
                i18n.tr("about.update_open"), QMessageBox.ButtonRole.AcceptRole
            )
        box.addButton(
            i18n.tr("about.diag_close"), QMessageBox.ButtonRole.RejectRole
        )
        box.exec()
        if open_btn is not None and box.clickedButton() is open_btn:
            QDesktopServices.openUrl(QUrl(url))

    def _restart_after_update(self, script: str) -> None:
        """Закрывает окно и перезапускает Немусю (или запускает замену exe)."""
        from PySide6.QtWidgets import QApplication

        from nemus.core.updates import launch_update_script

        parent = self.parent()
        if script:
            if not launch_update_script(script):
                QMessageBox.warning(
                    self,
                    i18n.tr("about.update_ready"),
                    i18n.tr("about.update_apply_failed", msg=script),
                )
                return
            self.accept()
            quit_signal = getattr(parent, "quit_requested", None)
            if quit_signal is not None:
                quit_signal.emit()
            else:
                app = QApplication.instance()
                if app is not None:
                    app.quit()
            return
        # исходники уже обновлены — обычный перезапуск приложения
        self.accept()
        restart_signal = getattr(parent, "restart_requested", None)
        if restart_signal is not None:
            restart_signal.emit()
            return
        from nemus.core.restart import relaunch_process

        QTimer.singleShot(200, relaunch_process)

    def _run_diagnostics(self) -> None:
        """Полная диагностика (SmartScreen, Defender, модули) вне GUI-потока."""
        self.btn_diagnostics.setEnabled(False)
        self.lbl_update.setText(i18n.tr("about.diag_running"))
        worker = _DiagnosticsWorker(self.config)
        self._diagnostics_worker = worker
        worker.done.connect(self._on_diagnostics)
        worker.finished.connect(lambda: self.btn_diagnostics.setEnabled(True))
        worker.start()

    def _on_diagnostics(self, report: Any) -> None:
        self.lbl_update.setText("")
        if not hasattr(report, "render"):
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(i18n.tr("about.diag_title"))
        dialog.resize(760, 540)
        layout = QVBoxLayout(dialog)
        view = QPlainTextEdit()
        view.setReadOnly(True)
        view.setPlainText(report.render())
        view.setStyleSheet("font-family: Consolas, 'Courier New', monospace;")
        layout.addWidget(view, 1)
        buttons = QHBoxLayout()
        copy_btn = QPushButton(i18n.tr("about.diag_copy"))
        folder_btn = QPushButton(i18n.tr("about.diag_open_data"))
        close_btn = QPushButton(i18n.tr("about.diag_close"))

        def _copy() -> None:
            from PySide6.QtWidgets import QApplication

            QApplication.clipboard().setText(view.toPlainText())
            copy_btn.setText(i18n.tr("about.diag_copied"))

        copy_btn.clicked.connect(_copy)
        folder_btn.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(DATA_DIR)))
        )
        close_btn.clicked.connect(dialog.accept)
        buttons.addStretch(1)
        buttons.addWidget(folder_btn)
        buttons.addWidget(copy_btn)
        buttons.addWidget(close_btn)
        layout.addLayout(buttons)
        dialog.exec()
        dialog.deleteLater()

    # --------------------------------------------------------------- load/save
    # ---------------------------------------------------------------- Modules
    def _build_modules_tab(self) -> QWidget:
        """Модули: общий тумблер, включение и настройки из манифеста."""
        self._module_checks: dict[str, QCheckBox] = {}
        self._module_manifests: dict[str, Any] = {}
        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(10)

        self.chk_modules_enabled = ToggleSwitch(i18n.tr("modules.enable"))
        self.chk_modules_enabled.setToolTip(i18n.tr("modules.enable_tip"))
        v.addWidget(self.chk_modules_enabled)

        hint = QLabel(i18n.tr("modules.hint"))
        hint.setWordWrap(True)
        hint.setStyleSheet(_HINT)
        v.addWidget(hint)

        for row in self._module_rows():
            line = QWidget()
            h = QHBoxLayout(line)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(8)
            box = QCheckBox(f"{row['id']} — {row['name']}")
            item = self.config.modules.items.get(row["id"])
            box.setChecked(bool(item and item.enabled))
            self._module_checks[row["id"]] = box
            h.addWidget(box)
            h.addStretch(1)
            btn_settings = QPushButton(i18n.tr("modules.settings"))
            btn_settings.setProperty("variant", "ghost")
            btn_settings.setToolTip(i18n.tr("modules.settings_tip"))
            btn_settings.clicked.connect(
                lambda _checked=False, mid=row["id"]: self._open_module_settings(mid)
            )
            h.addWidget(btn_settings)
            state = QLabel(f"{row.get('version', '')} · {row.get('state', '')}")
            state.setStyleSheet(_HINT)
            h.addWidget(state)
            v.addWidget(line)

        if not self._module_checks:
            empty = QLabel(i18n.tr("modules.empty"))
            empty.setWordWrap(True)
            empty.setStyleSheet(_HINT)
            v.addWidget(empty)
        v.addStretch(1)
        return w

    def _module_rows(self) -> list[dict[str, Any]]:
        manager = getattr(getattr(self, "core", None), "modules", None)
        if manager is not None:
            try:
                return manager.status()
            except Exception:  # noqa: BLE001
                pass
        rows: list[dict[str, Any]] = []
        root = Path(self.config.modules.dir)
        if not root.is_dir():
            return rows
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            try:
                manifest = load_manifest(child)
            except Exception:  # noqa: BLE001
                continue
            self._module_manifests[manifest.id] = manifest
            item = self.config.modules.items.get(manifest.id)
            rows.append(
                {
                    "id": manifest.id,
                    "name": manifest.name,
                    "version": manifest.version,
                    "state": "enabled" if item and item.enabled else "disabled",
                    "enabled": bool(item and item.enabled),
                }
            )
        return rows

    def _module_manifest(self, module_id: str) -> Any:
        """Манифест модуля по id: папка может не совпадать с идентификатором."""
        cached = self._module_manifests.get(module_id)
        if cached is not None:
            return cached
        root = Path(self.config.modules.dir)
        if not root.is_dir():
            raise FileNotFoundError(f"нет папки модулей: {root}")
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            try:
                manifest = load_manifest(child)
            except Exception:  # noqa: BLE001
                continue
            self._module_manifests[manifest.id] = manifest
            if manifest.id == module_id:
                return manifest
        raise FileNotFoundError(f"модуль {module_id!r} не найден в {root}")

    def _open_module_settings(self, module_id: str) -> None:
        """Открывает форму настроек модуля; изменения попадут в общий Save."""
        try:
            manifest = self._module_manifest(module_id)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, i18n.tr("tab.modules"), str(exc))
            return
        dialog = ModuleSettingsDialog(
            manifest, self.config.modules.items.get(module_id), self
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        if dialog.result_item is None:
            return
        self.config.modules.items[module_id] = dialog.result_item
        box = self._module_checks.get(module_id)
        if box is not None:
            box.setChecked(dialog.result_item.enabled)

    # ---------------------------------------------------------------- Skills
    def _preload_skills(self) -> None:
        """Читает SKILL.md с диска в фоне: вкладка скиллов открывается сразу."""
        root = self._skills_root_path()

        def work() -> None:
            try:
                loaded: list[Any] | None = [
                    skill for skill in load_skills(root) if skill.kind != "command"
                ]
            except OSError:
                loaded = None
            with self._skills_cache_lock:
                self._skills_cache = (root, loaded)

        threading.Thread(target=work, name="skills-preload", daemon=True).start()

    def _build_skills_tab(self) -> QWidget:
        """Скиллы Claude Agent Skills: включение, список, папка на диске."""
        self._skill_checks: dict[str, QCheckBox] = {}
        self._skill_rows: dict[str, _SkillRow] = {}
        self._skills_loaded = False
        self._skills_all = 0

        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.chk_skills_enabled = ToggleSwitch(i18n.tr("skills.enable"))
        self.chk_skills_enabled.setToolTip(i18n.tr("skills.enable_tip"))
        top.addWidget(self.chk_skills_enabled)
        top.addStretch(1)
        btn_refresh = QPushButton(i18n.tr("skills.refresh"))
        btn_refresh.setProperty("variant", "ghost")
        btn_refresh.clicked.connect(self._skills_refresh_forced)
        top.addWidget(btn_refresh)
        btn_open = QPushButton(i18n.tr("skills.open_folder"))
        btn_open.setProperty("variant", "ghost")
        btn_open.setToolTip(i18n.tr("skills.open_folder_tip"))
        btn_open.clicked.connect(self._skills_open_folder)
        top.addWidget(btn_open)
        v.addLayout(top)

        hint = QLabel(i18n.tr("skills.hint"))
        hint.setWordWrap(True)
        hint.setStyleSheet(_HINT)
        v.addWidget(hint)

        self.lbl_skills_path = QLabel("")
        self.lbl_skills_path.setWordWrap(True)
        self.lbl_skills_path.setStyleSheet(_HINT)
        v.addWidget(self.lbl_skills_path)

        self.skills_search = QLineEdit()
        self.skills_search.setObjectName("SkillsSearch")
        self.skills_search.setPlaceholderText(i18n.tr("skills.search"))
        self.skills_search.setClearButtonEnabled(True)
        self.skills_search.setAccessibleName(i18n.tr("skills.search"))
        self.skills_search.textChanged.connect(self._skills_apply_filter)
        v.addWidget(self.skills_search)

        self._skills_list_box = QWidget()
        self._skills_list = QVBoxLayout(self._skills_list_box)
        self._skills_list.setSpacing(6)
        self._skills_list.setContentsMargins(0, 0, 0, 0)
        v.addWidget(self._skills_list_box)

        self.lbl_skills_empty = QLabel(i18n.tr("skills.empty"))
        self.lbl_skills_empty.setWordWrap(True)
        self.lbl_skills_empty.setStyleSheet(_HINT)
        self.lbl_skills_empty.setVisible(False)
        v.addWidget(self.lbl_skills_empty)

        self.lbl_skills_status = QLabel("")
        self.lbl_skills_status.setWordWrap(True)
        self.lbl_skills_status.setStyleSheet(_HINT)
        v.addWidget(self.lbl_skills_status)
        v.addStretch(1)
        # список читается с диска при первом открытии вкладки (см. _on_tab_changed)
        return w

    def _skills_root_path(self) -> Path:
        """Папка со скиллами из конфига (относительный путь — от корня проекта)."""
        return skills_root(getattr(self.config.skills, "dir", None))

    def _skills_refresh_forced(self) -> None:
        """Кнопка «Обновить»: перечитывает скиллы с диска, не беря кэш."""
        with self._skills_cache_lock:
            self._skills_cache = (Path(), None)
        self._skills_refresh()

    def _skills_refresh(self) -> None:
        """Перечитывает скиллы с диска и перерисовывает список галочек."""
        if not hasattr(self, "_skills_list"):
            return
        self._skills_list_box.setUpdatesEnabled(False)
        while self._skills_list.count():
            item = self._skills_list.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._skill_checks.clear()
        self._skill_rows.clear()
        self._skills_loaded = False

        root = self._skills_root_path()
        self.lbl_skills_path.setText(f"{i18n.tr('skills.folder')}: {root.as_posix()}")
        with self._skills_cache_lock:
            cache_root, cached = self._skills_cache
        skills = cached if cache_root == root and cached is not None else None
        if skills is None:
            try:
                # команды плагинов — не скиллы: их выключают/включают вместе с плагином
                skills = [
                    skill for skill in load_skills(root) if skill.kind != "command"
                ]
            except OSError as exc:
                self._skills_list_box.setUpdatesEnabled(True)
                self._skills_all = 0
                self.lbl_skills_empty.setText(i18n.tr("skills.load_fail", msg=str(exc)))
                self.lbl_skills_empty.setVisible(True)
                return
            with self._skills_cache_lock:
                self._skills_cache = (root, skills)

        disabled = {d.strip().lower() for d in self.config.skills.disabled}
        for skill in sorted(skills, key=lambda s: s.name.lower()):
            row = _SkillRow(
                name=skill.name,
                description=skill.description or "",
                path=skill.skill_file.as_posix(),
                skill=skill,
                checked=(
                    skill.name.lower() not in disabled
                    and skill.path.name.lower() not in disabled
                ),
            )
            self._skill_checks[skill.name] = row.box
            self._skill_rows[skill.name] = row
            self._skills_list.addWidget(row)
        self._skills_all = len(skills)
        self._skills_loaded = True
        self._skills_list_box.setUpdatesEnabled(True)
        self.lbl_skills_empty.setVisible(not skills)
        self._skills_apply_filter(self.skills_search.text())

    def _skills_apply_filter(self, query: str = "") -> None:
        """Скрывает строки, не подходящие под поиск по имени и описанию."""
        needle = str(query or "").strip().lower()
        shown = 0
        for name, row in self._skill_rows.items():
            haystack = f"{name} {row._description}".lower()
            match = not needle or needle in haystack
            row.setVisible(match)
            if match:
                shown += 1
        if not self._skills_all:
            self.lbl_skills_status.setText("")
        elif needle:
            self.lbl_skills_status.setText(
                i18n.tr("skills.count_filtered", shown=shown, total=self._skills_all)
            )
        else:
            self.lbl_skills_status.setText(
                i18n.tr("skills.count", n=self._skills_all)
            )

    def _skills_open_folder(self) -> None:
        """Открывает папку со скиллами в проводнике (создав её при необходимости)."""
        root = self._skills_root_path()
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.lbl_skills_status.setText(i18n.tr("skills.open_fail", msg=str(exc)))
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(root.as_posix()))

    def _load(self) -> None:
        cfg = self.config
        self.name_input.setText(cfg.assistant.name)
        ch = cfg.character
        self.chk_character_enabled.setChecked(bool(ch.enabled))
        for attr, spin in self._character_spins.items():
            spin.setValue(int(getattr(ch, attr)))
        for attr, spin in self._character_feelings.items():
            spin.setValue(int(getattr(ch, attr)))
        self.chk_character_proactive.setChecked(bool(ch.proactive_enabled))
        self.edit_character_quiet_start.setText(ch.quiet_hours_start)
        self.edit_character_quiet_end.setText(ch.quiet_hours_end)
        mode_index = self.cb_character_mode.findData(
            "advanced" if ch.advanced else "basic"
        )
        self.cb_character_mode.setCurrentIndex(max(0, mode_index))
        self._character_stack.setCurrentIndex(max(0, mode_index))
        self.edit_character_prompt.setPlainText(ch.custom_prompt)
        self._refresh_character_state()
        av = cfg.avatar
        self.chk_avatar_enabled.setChecked(bool(av.enabled))
        self._select_by_data(self.cb_avatar_mode, str(av.mode or "sprites"))
        self.spin_avatar_size.setValue(int(av.size or 280))
        opacity = max(0.2, min(1.0, float(av.opacity or 1.0)))
        self.spin_avatar_opacity.setValue(int(round(opacity * 100)))
        self.edit_avatar_model.setText(av.model_path or "")
        self.edit_avatar_sprites.setText(av.sprites_dir or "")
        self.cb_provider.setCurrentText(cfg.llm.default_provider)
        self._update_provider_visibility()
        self._fill_models(cfg.llm.default_provider, keep=cfg.llm.default_model)
        self.edit_temp.setText(str(cfg.llm.temperature))
        self.edit_max_tokens.setValue(cfg.llm.max_tokens)
        self.chk_auto_free.setChecked(
            bool(getattr(cfg.llm, "auto_free_fallback", True))
        )
        for name, le in self.key_edits.items():
            pc = cfg.llm.providers.get(name)
            le.setText(pc.api_key if pc else "")
        lc = cfg.llm.llama_cpp
        self.edit_lc_path.setText(lc.model_path)
        self.edit_lc_host.setText(lc.host)
        self.spin_lc_port.setValue(int(lc.port or 8081))
        self.spin_lc_ctx.setValue(int(lc.n_ctx or 8192))
        self.spin_lc_gpu.setValue(int(lc.n_gpu_layers))
        self.spin_lc_threads.setValue(int(lc.n_threads))
        self.chk_lc_autostart.setChecked(bool(lc.auto_start))
        self._select_by_data(
            self.cb_reply_lang,
            normalize_lang(getattr(cfg.assistant, "reply_language", REPLY_AUTO)),
        )
        self._select_by_data(self.cb_ui_lang, normalize_lang(cfg.gui.language) or "ru")
        self._select_by_data(
            self.cb_os_family,
            str(getattr(cfg.assistant, "os_family", "auto") or "auto"),
        )
        self.edit_os_details.setText(
            str(getattr(cfg.assistant, "os_details", "") or "")
        )
        self.chk_wake.setChecked(cfg.voice.wake_word.enabled)
        self.cb_wake_engine.setCurrentText(cfg.voice.wake_word.engine)
        self.edit_wake_words.setText(", ".join(cfg.voice.wake_word.words))
        self._select_by_data(self.cb_stt_engine, str(cfg.voice.stt.engine or "auto").lower())
        self.chk_voiceid.setChecked(bool(cfg.voice.voice_id.enabled))
        self._refresh_voiceid_status()
        rt = cfg.voice.realtime
        self.chk_realtime.setChecked(rt.enabled)
        self.cb_rt_provider.setCurrentText(rt.provider)
        self.edit_rt_gemini.setText(rt.gemini_model)
        self.edit_rt_openai.setText(rt.openai_model)
        self.edit_rt_voice.setText(rt.openai_voice)
        self.chk_rt_audio.setChecked(rt.audio)
        self.chk_rt_aec.setChecked(rt.aec)
        self.chk_rt_wake.setChecked(rt.wake_activates)
        self.chk_rt_fallback.setChecked(rt.offline_fallback)
        self.chk_barge.setChecked(cfg.voice.barge_in)
        gm = cfg.game_mode
        self.edit_game_toggle.setText(gm.toggle_hotkey)
        self.edit_game_translate.setText(gm.translate_hotkey)
        self._select_by_data(self.cb_game_lang, str(gm.translate_to or "auto"))
        self.chk_game_boost.setChecked(bool(gm.boost))
        self.chk_game_avatar.setChecked(bool(gm.stop_avatar))
        self.chk_game_live.setChecked(bool(gm.live_translate))
        self.chk_game_refine.setChecked(bool(getattr(gm, "ai_refine", True)))
        try:
            from nemus.core import game_mode as game_state

            game_active = game_state.is_active()
        except Exception:  # noqa: BLE001
            game_active = False
        self.lbl_game_state.setText(
            i18n.tr("game.state_on" if game_active else "game.state_off")
        )
        self.cb_perm.setCurrentText(cfg.tools.permission_mode)
        self.edit_auto_allow.setText(", ".join(cfg.tools.auto_allow))
        self.edit_workspace.setText(cfg.tools.workspace)
        self.spin_max_steps.setValue(
            int(getattr(cfg.tools, "max_steps", 100) or 100)
        )
        self.spin_time_budget.setValue(
            int(getattr(cfg.tools, "run_budget_seconds", 600) or 600)
        )
        tg = cfg.telegram
        self.chk_tg_enabled.setChecked(tg.enabled)
        self.edit_tg_token.setText(tg.token)
        self.edit_tg_users.setText(", ".join(str(uid) for uid in tg.allowed_users))
        self.edit_tg_admin.setText(str(tg.admin_user_id or ""))
        self.chk_tg_groups.setChecked(tg.allow_groups)
        self.chk_tg_voice.setChecked(tg.transcribe_voice)
        self.chk_tg_hints.setChecked(tg.hints_enabled)
        self.chk_tg_advanced_ui.setChecked(tg.advanced_ui)
        self.spin_tg_size.setValue(max(1, int(tg.max_download_mb or 20)))
        self.lbl_tg_status.setText(self._telegram_status_text())

        # Автозапуск демона: не хранится в YAML, читается из задачи и ярлыка.
        self._tg_autostart_loading = True
        try:
            if telegram_autostart.supported():
                enabled, error = telegram_autostart.status()
                self._tg_autostart_initial = enabled
                self.chk_tg_autostart.setChecked(enabled)
                self.chk_tg_autostart.setEnabled(True)
                self.btn_tg_daemon_start.setEnabled(True)
                if error:
                    self.lbl_tg_autostart.setText(
                        i18n.tr("tg.autostart_fail", msg=error)
                    )
                else:
                    self.lbl_tg_autostart.setText(
                        i18n.tr(
                            "tg.autostart_on" if enabled else "tg.autostart_off"
                        )
                    )
            else:
                self.chk_tg_autostart.setChecked(False)
                self.chk_tg_autostart.setEnabled(False)
                self.btn_tg_daemon_start.setEnabled(False)
                self.lbl_tg_autostart.setText(i18n.tr("tg.autostart_unsupported"))
        finally:
            self._tg_autostart_loading = False

        sp = cfg.spotify
        self.chk_sp_enabled.setChecked(sp.enabled)
        self.edit_sp_id.setText(sp.client_id)
        self.edit_sp_secret.setText(sp.client_secret)
        self.edit_sp_device.setText(sp.default_device)
        self.edit_sp_market.setText(sp.market)
        self.edit_sp_redirect.setText(sp.redirect_uri)

        # TTS: голос озвучки
        tts = cfg.voice.tts
        self._tts_desired_voice = tts.voice
        self._tts_desired_engine = tts.engine or "edge-tts"
        # смена движка сама заполняет список голосов (если он изменился)
        self._select_by_data(self.cb_tts_engine, tts.engine or "edge-tts")
        self._select_by_data(self.cb_tts_lang, _voice_parts(tts.voice)[1])
        self._fill_tts_voices()
        self._select_by_data(self.cb_tts_voice, tts.voice)
        self.spin_tts_rate.setValue(_pct_value(tts.rate))
        self.spin_tts_volume.setValue(_pct_value(tts.volume))

        # MCP: серверы и общий режим
        self.chk_mcp_enabled.setChecked(cfg.mcp.enabled)
        self.slider_mcp_refresh.setValue(
            self._mcp_refresh_index(max(5, int(cfg.mcp.refresh_seconds)))
        )
        self._mcp_rebuild_cards(
            [s.model_copy(deep=True) for s in cfg.mcp.servers]
        )
        self._update_mcp_status()

        # Скиллы: общий тумблер; список с диска читается при первом открытии вкладки
        self.chk_skills_enabled.setChecked(cfg.skills.enabled)
        self._skills_loaded = False

        # Модули: общий тумблер и галочки
        self.chk_modules_enabled.setChecked(cfg.modules.enabled)
        for module_id, box in self._module_checks.items():
            item = cfg.modules.items.get(module_id)
            box.setChecked(bool(item and item.enabled))

    def _save(self) -> None:
        if self._lc_install_running:
            self.lbl_lc_pkg.setText(i18n.tr("llm.local_install_wait"))
            return
        cfg = self.config
        name = self.name_input.text().strip()
        if name:
            cfg.assistant.name = name
        ch = cfg.character
        ch.enabled = self.chk_character_enabled.isChecked()
        for attr, spin in self._character_spins.items():
            setattr(ch, attr, spin.value())
        for attr, spin in self._character_feelings.items():
            setattr(ch, attr, spin.value())
        ch.proactive_enabled = self.chk_character_proactive.isChecked()
        ch.quiet_hours_start = (
            self.edit_character_quiet_start.text().strip() or "23:00"
        )
        ch.quiet_hours_end = self.edit_character_quiet_end.text().strip() or "08:00"
        ch.advanced = self.cb_character_mode.currentData() == "advanced"
        ch.custom_prompt = self.edit_character_prompt.toPlainText().strip()[:4000]
        av = cfg.avatar
        av.enabled = self.chk_avatar_enabled.isChecked()
        av.mode = str(self.cb_avatar_mode.currentData() or "sprites")
        av.size = self.spin_avatar_size.value()
        av.opacity = self.spin_avatar_opacity.value() / 100.0
        av.model_path = self.edit_avatar_model.text().strip()
        av.sprites_dir = (
            self.edit_avatar_sprites.text().strip() or "data/avatar/sprites"
        )
        cfg.llm.default_provider = self.cb_provider.currentText()
        cfg.llm.default_model = self._current_model() or cfg.llm.default_model
        cfg.llm.auto_free_fallback = self.chk_auto_free.isChecked()
        try:
            cfg.llm.temperature = float(self.edit_temp.text())
        except ValueError:
            pass
        cfg.llm.max_tokens = self.edit_max_tokens.value()
        cfg.assistant.reply_language = str(self.cb_reply_lang.currentData() or REPLY_AUTO)
        cfg.gui.language = str(self.cb_ui_lang.currentData() or "ru")
        cfg.assistant.os_family = str(self.cb_os_family.currentData() or "auto")
        cfg.assistant.os_details = self.edit_os_details.text().strip()
        for name, le in self.key_edits.items():
            v = le.text().strip()
            if not cfg.llm.providers.get(name):
                cfg.llm.providers[name] = ProviderConfig()
            if v:
                cfg.llm.providers[name].api_key = v
            set_secret(f"llm/{name}/api_key", v)
        lc = cfg.llm.llama_cpp
        lc.model_path = self.edit_lc_path.text().strip()
        lc.host = self.edit_lc_host.text().strip() or "127.0.0.1"
        lc.port = self.spin_lc_port.value()
        lc.n_ctx = self.spin_lc_ctx.value()
        lc.n_gpu_layers = self.spin_lc_gpu.value()
        lc.n_threads = self.spin_lc_threads.value()
        lc.auto_start = self.chk_lc_autostart.isChecked()
        cfg.voice.wake_word.enabled = self.chk_wake.isChecked()
        cfg.voice.wake_word.engine = self.cb_wake_engine.currentText()
        words = [
            w.strip().lower()
            for w in self.edit_wake_words.text().split(",")
            if w.strip()
        ]
        if words:
            cfg.voice.wake_word.words = words
        cfg.voice.stt.engine = str(self.cb_stt_engine.currentData() or "auto")
        cfg.voice.voice_id.enabled = self.chk_voiceid.isChecked()
        rt = cfg.voice.realtime
        rt.enabled = self.chk_realtime.isChecked()
        rt.provider = self.cb_rt_provider.currentText()
        rt.gemini_model = self.edit_rt_gemini.text().strip() or rt.gemini_model
        rt.openai_model = self.edit_rt_openai.text().strip() or rt.openai_model
        rt.openai_voice = self.edit_rt_voice.text().strip() or rt.openai_voice
        rt.audio = self.chk_rt_audio.isChecked()
        rt.aec = self.chk_rt_aec.isChecked()
        rt.wake_activates = self.chk_rt_wake.isChecked()
        rt.offline_fallback = self.chk_rt_fallback.isChecked()
        cfg.voice.barge_in = self.chk_barge.isChecked()
        gm = cfg.game_mode
        gm.toggle_hotkey = self.edit_game_toggle.text().strip() or gm.toggle_hotkey
        gm.translate_hotkey = (
            self.edit_game_translate.text().strip() or gm.translate_hotkey
        )
        gm.translate_to = str(self.cb_game_lang.currentData() or "auto")
        if hasattr(cfg, "translate"):
            cfg.translate.hotkey = gm.translate_hotkey
            cfg.translate.target_lang = gm.translate_to
        gm.boost = self.chk_game_boost.isChecked()
        gm.stop_avatar = self.chk_game_avatar.isChecked()
        gm.live_translate = self.chk_game_live.isChecked()
        gm.ai_refine = self.chk_game_refine.isChecked()
        cfg.tools.permission_mode = self.cb_perm.currentText()
        auto = [w.strip() for w in self.edit_auto_allow.text().split(",") if w.strip()]
        cfg.tools.auto_allow = auto
        ws = self.edit_workspace.text().strip()
        if ws:
            cfg.tools.workspace = _resolve_path(ws)
        cfg.tools.max_steps = self.spin_max_steps.value()
        cfg.tools.run_budget_seconds = self.spin_time_budget.value()
        tg = cfg.telegram
        tg.enabled = self.chk_tg_enabled.isChecked()
        tg.token = self.edit_tg_token.text().strip()
        tg.allowed_users = _parse_user_ids(self.edit_tg_users.text())
        admin_ids = _parse_user_ids(self.edit_tg_admin.text())
        tg.admin_user_id = admin_ids[0] if admin_ids else 0
        tg.allow_groups = self.chk_tg_groups.isChecked()
        tg.transcribe_voice = self.chk_tg_voice.isChecked()
        tg.hints_enabled = self.chk_tg_hints.isChecked()
        tg.advanced_ui = self.chk_tg_advanced_ui.isChecked()
        tg.max_download_mb = self.spin_tg_size.value()
        set_secret("telegram/token", tg.token)

        # Автозапуск демона — состояние Task Scheduler, а не поле YAML.
        if not self._apply_tg_autostart():
            return

        sp = cfg.spotify
        sp.enabled = self.chk_sp_enabled.isChecked()
        sp.client_id = self.edit_sp_id.text().strip()
        sp.client_secret = self.edit_sp_secret.text().strip()
        sp.default_device = self.edit_sp_device.text().strip()
        sp.market = self.edit_sp_market.text().strip() or sp.market
        sp.redirect_uri = self.edit_sp_redirect.text().strip() or sp.redirect_uri
        if sp.client_secret:
            set_secret("spotify/client_secret", sp.client_secret)

        # TTS: голос озвучки
        cfg.voice.tts.engine = self._tts_engine_id()
        selected_voice = str(self.cb_tts_voice.currentData() or "")
        if selected_voice:
            cfg.voice.tts.voice = selected_voice
        cfg.voice.tts.rate = _pct(self.spin_tts_rate.value())
        cfg.voice.tts.volume = _pct(self.spin_tts_volume.value())

        # MCP: общий режим + список серверов
        self._mcp_push()
        cfg.mcp.enabled = self.chk_mcp_enabled.isChecked()
        cfg.mcp.refresh_seconds = _REFRESH_STEPS[self.slider_mcp_refresh.value()]
        cfg.mcp.servers = [s.model_copy(deep=True) for s in self._mcp_servers]

        # Скиллы: общий режим и список отключённых. Если вкладку не открывали,
        # список не читался — прежний disabled не трогаем.
        cfg.skills.enabled = self.chk_skills_enabled.isChecked()
        if self._skills_loaded:
            cfg.skills.disabled = [
                name for name, box in self._skill_checks.items() if not box.isChecked()
            ]

        # Модули: общий режим и включение по id
        cfg.modules.enabled = self.chk_modules_enabled.isChecked()
        for module_id, box in self._module_checks.items():
            if box.isChecked() and module_id not in cfg.modules.items:
                cfg.modules.items[module_id] = ModuleItemConfig(enabled=True)
            elif module_id in cfg.modules.items:
                cfg.modules.items[module_id].enabled = box.isChecked()

        # Сохраняем только отличия от снимка: так правки, сделанные
        # Telegram-демоном параллельно, не затираются.
        changes = config_changes(self._baseline, cfg)
        fresh = load_config()
        apply_config_changes(fresh, changes)
        self._write_yaml(fresh)
        get_config(reload=True)
        self.accept()

    def done(self, r: int) -> None:
        """Перед закрытием гасит/дожидается фоновых воркеров.

        Работающий QThread, чей Python-объект уничтожен, роняет Qt — поэтому
        не успевшие завершиться воркеры переезжают в модульный реестр и живут
        до завершения, а их сигналы на уже закрытый диалог отключаются сами.
        """
        preview = getattr(self, "_preview_worker", None)
        if preview is not None and preview.isRunning():
            preview.cancel()
        voiceid = getattr(self, "_voiceid_worker", None)
        if voiceid is not None and voiceid.isRunning():
            voiceid.cancel()
        names = (
            "_voiceid_worker",
            "_voices_worker",
            "_preview_worker",
            "_mcp_probe_worker",
            "_mcp_refresh_worker",
            "_tg_check_worker",
            "_lc_install_worker",
            "_update_worker",
            "_apply_worker",
            "_diagnostics_worker",
        )
        workers = [getattr(self, name, None) for name in names]
        workers.extend(self._models_workers)
        seen: set[int] = set()
        for worker in workers:
            if worker is None or id(worker) in seen or not worker.isRunning():
                continue
            seen.add(id(worker))
            if not worker.wait(3000):
                worker.finished.connect(lambda w=worker: _DETACHED.discard(w))
                _DETACHED.add(worker)
        super().done(r)

    @staticmethod
    def _select_by_data(combo: QComboBox, data: str) -> None:
        """Выбирает пункт выпадающего списка по хранимому значению."""
        for i in range(combo.count()):
            if combo.itemData(i) == data:
                combo.setCurrentIndex(i)
                return
        combo.setCurrentIndex(0)

    @staticmethod
    def _write_yaml(cfg) -> None:
        # Сериализуем весь конфиг целиком: так в файле сохраняются и секции,
        # которые пока не редактируются в GUI (например, mcp), и новые поля.
        save_config(cfg)


class ConfirmDialog(QDialog):
    """Диалог подтверждения действия (принимает Tool или имя инструмента)."""

    def __init__(
        self, tool: Tool | str, args: dict[str, Any], parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(i18n.tr("confirm.window"))
        self.setStyleSheet(qss())
        self.setMinimumWidth(480)
        self.result_value = False

        name = tool if isinstance(tool, str) else tool.name

        layout = QVBoxLayout(self)
        layout.setSpacing(16)
        layout.setContentsMargins(28, 24, 28, 24)

        head = QVBoxLayout()
        head.setSpacing(3)
        title = QLabel(i18n.tr("confirm.title"))
        title.setObjectName("HeaderLabel")
        sub = QLabel(i18n.tr("confirm.tool", name=html.escape(name)))
        sub.setObjectName("SubLabel")
        head.addWidget(title)
        head.addWidget(sub)
        layout.addLayout(head)

        if isinstance(tool, Tool):
            risk_key, risk_color = _RISK_KEYS.get(tool.risk, ("—", TEXT_DIM))
            risk_text = i18n.tr(risk_key) if risk_key != "—" else "—"
            risk = QLabel(i18n.tr("confirm.risk", risk=risk_text))
            risk.setStyleSheet(f"color:{risk_color};font-size:12px;font-weight:600;")
            layout.addWidget(risk)

            desc = QLabel(tool.description)
            desc.setWordWrap(True)
            desc.setStyleSheet(_HINT)
            layout.addWidget(desc)

        card = QFrame()
        card.setObjectName("Card")
        card_box = QVBoxLayout(card)
        card_box.setContentsMargins(16, 14, 16, 14)
        card_box.setSpacing(6)

        if isinstance(args, dict) and args:
            for k, v in args.items():
                row = QHBoxLayout()
                row.setSpacing(10)
                # значения показываем как есть (PlainText): иначе HTML-сущности
                # ломают перенос по невидимым пробелам в длинных токенах
                raw_key, raw_value = str(k), str(v)
                key_lbl = QLabel(_soft_wrap(raw_key, 24))
                key_lbl.setTextFormat(Qt.TextFormat.PlainText)
                key_lbl.setWordWrap(True)
                key_lbl.setToolTip(raw_key)
                key_lbl.setStyleSheet(
                    f"color:{TEXT_DIM};font-size:12px;font-family:monospace;"
                )
                val_lbl = QLabel(_soft_wrap(raw_value))
                val_lbl.setTextFormat(Qt.TextFormat.PlainText)
                val_lbl.setWordWrap(True)
                val_lbl.setToolTip(raw_value)
                val_lbl.setStyleSheet(
                    f"color:{TEXT};font-size:12px;font-family:monospace;"
                )
                row.addWidget(key_lbl, 0)
                row.addWidget(val_lbl, 1)
                card_box.addLayout(row)
        else:
            try:
                args_text = json.dumps(args, ensure_ascii=False, indent=2)
            except Exception:  # noqa: BLE001
                args_text = str(args)
            val_lbl = QLabel(_soft_wrap(args_text))
            val_lbl.setTextFormat(Qt.TextFormat.PlainText)
            val_lbl.setWordWrap(True)
            val_lbl.setToolTip(args_text)
            val_lbl.setStyleSheet(
                f"color:{TEXT};font-size:12px;font-family:monospace;"
            )
            card_box.addWidget(val_lbl)

        card_head = QLabel(i18n.tr("confirm.params"))
        card_head.setObjectName("SectionLabel")
        layout.addWidget(card_head)

        # параметры могут быть огромными (содержимое файла, длинная команда):
        # ограничиваем высоту и прокручиваем, иначе кнопки уезжают за экран
        card_scroll = QScrollArea()
        card_scroll.setWidgetResizable(True)
        card_scroll.setFrameShape(QFrame.Shape.NoFrame)
        card_scroll.setWidget(card)
        card_scroll.setMaximumHeight(320)
        layout.addWidget(card_scroll)

        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        yes_btn = QPushButton(i18n.tr("confirm.allow"))
        yes_btn.setProperty("variant", "primary")
        no_btn = QPushButton(i18n.tr("confirm.deny"))
        no_btn.setProperty("variant", "ghost")
        yes_btn.clicked.connect(lambda: self._accept_with_result(True))
        no_btn.clicked.connect(lambda: self._accept_with_result(False))
        buttons.addStretch(1)
        buttons.addWidget(no_btn)
        buttons.addWidget(yes_btn)
        layout.addLayout(buttons)

    def _accept_with_result(self, value: bool) -> None:
        self.result_value = value
        self.accept()

    @staticmethod
    def ask(
        tool: Tool | str, args: dict[str, Any], parent: QWidget | None = None
    ) -> bool:
        """Показывает диалог и возвращает решение пользователя."""
        import gc

        dialog = ConfirmDialog(tool, args, parent)
        gc.disable()
        dialog.exec()
        return bool(dialog.result_value)


__all__ = ["PROVIDER_OPTIONS", "SettingsDialog", "ConfirmDialog"]
