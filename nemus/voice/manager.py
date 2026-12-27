"""Оркестратор голосового ввода: wake word → запись → STT → колбэк."""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

import numpy as np

from nemus.config import Config
from nemus.core.state import AssistState
from nemus.utils.logger import logger
from nemus.voice.audio import AudioConfig, EnergyVAD, Recorder, block_rms
from nemus.voice.audio_dsp import AudioCleaner  # noqa: F401 (реэкспорт)
from nemus.voice.noise import create_noise_reducer
from nemus.voice.params import SAMPLE_RATE, VAD_SILENCE_MS, VAD_THRESHOLD
from nemus.voice.stt import STTChain
from nemus.voice.tts import TTSEngine, resolve_openai_key
from nemus.voice.wakeword import (
    VoskWakeWord,
    download_model,
    model_available,
    normalize_words,
    strip_wake_prefix,
)

OnText = Callable[[str], None]
OnState = Callable[[AssistState], None]
OnAmplitude = Callable[[float], None] | None
OnWake = Callable[[], None] | None
OnBusy = Callable[[], bool] | None

#: порог нормализованного RMS для перебивания речи ассистента
_BARGE_RMS = 0.12
#: сколько блоков подряд нужно превысить порог (защита от щелчков/эха)
_BARGE_HOLD_BLOCKS = 3
#: сколько секунд после окончания TTS не слушать — дать эху затихнуть
_TTS_SETTLE_S = 0.3
#: сколько секунд ждать начала речи после слова активации
_WAIT_SPEECH_S = 6.0


def _tts_busy(tts: Any) -> bool:
    """Занят ли синтез/воспроизведением (терпимо к заглушкам в тестах)."""
    busy = getattr(tts, "busy", None)
    if busy is not None:
        return bool(busy)
    return bool(getattr(tts, "is_speaking", False))


class VoiceManager:
    """Управляет микрофоном, wake word, распознаванием и синтезом."""

    def __init__(
        self,
        config: Config,
        on_text: OnText,
        on_state: OnState,
        on_amplitude: OnAmplitude = None,
        on_wake: OnWake = None,
        wake_only: bool = False,
        busy: OnBusy = None,
        owner: str = "",
        respect_manual: bool = False,
        require_wake: bool = False,
    ) -> None:
        self.config = config
        self.on_text = on_text
        self.on_state = on_state
        self.on_amplitude = on_amplitude
        self.on_wake = on_wake
        self._wake_only = wake_only
        #: можно ли перебивать ассистента голосом (раньше атрибута не было,
        #: и _record_command падал с AttributeError при первом wake word)
        self.barge_in = bool(getattr(config.voice, "barge_in", True))
        #: True, пока агент занят/озвучивает ответ — микрофон не записываем,
        #: иначе собственный голос Немуси попадает в STT как новая команда
        self._busy = busy
        #: владелец микрофона для правила «один активный слушатель»
        self._owner = owner or f"voice-{__import__('os').getpid()}"
        #: True у фонового демона: замолкать, пока микрофон занят вручную
        self._respect_manual = respect_manual
        #: True у демона: команду пишем только после слова активации;
        #: False — обычный режим «Слушать», где оно необязательно
        self.require_wake = require_wake
        #: локальный Voice ID: пускает к STT только голос владельца
        self._voiceid: Any = None
        if not wake_only:
            try:
                from nemus.voice.voiceid import VoiceIdGate

                gate = VoiceIdGate(config)
                if gate.active:
                    self._voiceid = gate
                    logger.info(
                        f"Voice ID: проверка голоса включена (порог {gate.threshold:.2f})."
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Voice ID не подключён: {exc}")

        audio_cfg = AudioConfig()
        self.recorder = Recorder(audio_cfg)
        self.cleaner = create_noise_reducer(
            config.voice.noise, sample_rate=audio_cfg.sample_rate, block_ms=audio_cfg.block_ms
        )
        self.vad = EnergyVAD(threshold=VAD_THRESHOLD, silence_ms=VAD_SILENCE_MS)
        self.stt = None
        if not wake_only:
            self.stt = STTChain(config)
            logger.info(f"STT: {self.stt.description}")
        self.tts = None
        if not wake_only:
            tts_cfg = config.voice.tts
            self.tts = TTSEngine(
                voice=tts_cfg.voice,
                rate=tts_cfg.rate,
                volume=tts_cfg.volume,
                engine=tts_cfg.engine,
                model=tts_cfg.openai_model,
                api_key=resolve_openai_key(config.llm.providers),
            )

        self._thread: threading.Thread | None = None
        self._running = False
        self._wakeword: VoskWakeWord | None = None
        #: отдельный STT для проверки слабых совпадений в wake_only
        self._weak_stt: STTChain | None = None
        #: команда, сказанная в одной фразе с именем (забирает приложение)
        self.last_wake_command = ""
        self._last_wake = 0.0
        self._mic_warned = False
        #: ручной запуск записи (push-to-talk), даже без слова активации
        self._manual_wake = threading.Event()

    @property
    def wake_only(self) -> bool:
        """True — менеджер только слушает слово активации (без записи команд)."""
        return self._wake_only

    def trigger_listen(self) -> bool:
        """Push-to-talk: начать запись сразу, не дожидаясь слова активации."""
        if not self._running or self._wake_only:
            return False
        self._manual_wake.set()
        return True

    # ------------------------------------------------------------------- state
    def start(self) -> bool:
        """Запускает фоновый цикл. Возвращает False, если не удалось."""
        if self._running:
            return True
        if not self._init_wakeword():
            return False
        if self._wake_only and self._wakeword is None:
            logger.warning("Wake-слушатель не нужен: модель слова активации недоступна.")
            return False
        if self.require_wake and self._wakeword is None:
            logger.warning(
                "Голосовой режим не запущен: нет модели слова активации "
                "(voice.wake_word)."
            )
            return False
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        # прогрев STT в фоне — первая команда не будет «тормозить»
        if self.stt is not None:
            threading.Thread(target=self.stt.warmup, daemon=True, name="stt-warmup").start()
        logger.info("Голосовой ввод запущен." if not self._wake_only else "Wake-слушатель запущен.")
        return True

    def stop(self) -> None:
        self._running = False
        # сначала закрываем поток — это разблокирует блокирующий read()
        # в фоновом потоке, и join() завершается мгновенно (без зависания UI)
        try:
            self.recorder.close()
        except Exception:  # noqa: BLE001
            pass
        if self.tts is not None:
            self.tts.stop()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
        # Разрываем цикл ссылок VoiceManager <-> Thread: иначе объект никогда
        # не освободится обычным счётчиком ссылок и попадёт под cyclic GC,
        # который может abort'ить процесс при разборе нативных ресурсов.
        self._thread = None
        close = getattr(self.cleaner, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass
        logger.info("Голосовой ввод остановлен.")

    def speak(self, text: str, block: bool = False) -> None:
        """Озвучивает текст (для ответов ассистента)."""
        if self.tts is None:
            return
        self.tts.speak(text, block=block)

    # ---------------------------------------------------------------- wake word
    def _init_wakeword(self) -> bool:
        cfg = self.config.voice.wake_word
        if not cfg.enabled or cfg.engine in ("off", ""):
            self._wakeword = None
            return True
        model_path = cfg.vosk_model_path
        try:
            if not model_available(model_path):
                logger.info("Модель wake word не найдена — скачиваю…")
                from nemus.config import DATA_DIR

                model_path = str(download_model(DATA_DIR / "models"))
                cfg.vosk_model_path = model_path
            if cfg.engine == "vosk":
                cfg.words = normalize_words(cfg.words)
            logger.info(
                f"Wake word слушает: {', '.join(cfg.words)} (модель {model_path})"
            )
            self._wakeword = VoskWakeWord(
                model_path, cfg.words, sample_rate=SAMPLE_RATE
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Wake word недоступен: {exc}. Слушаю без активации.")
            self._wakeword = None
            return True

    # -------------------------------------------------------------------- loop
    def _loop(self) -> None:
        try:
            self.recorder.open()
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Нет доступа к микрофону: {exc}")
            self._running = False
            return

        self.on_state(AssistState.IDLE)
        try:
            while self._running:
                # push-to-talk: ручной запуск записи в обход слова активации
                if self._manual_wake.is_set():
                    self._manual_wake.clear()
                    if self._running and not self._wake_only:
                        if self._busy is None or not self._busy():
                            self._record_command()
                            continue
                if self._wakeword is not None:
                    try:
                        block = self.recorder.read_block()
                    except TimeoutError:
                        if not self._mic_warned:
                            self._mic_warned = True
                            logger.warning(
                                "Микрофон не отдаёт звук — wake word не слышит."
                            )
                        continue
                    except RuntimeError:
                        # Поток закрыли при остановке/перезапуске — штатный выход.
                        if not self._running:
                            break
                        raise
                    self._mic_warned = False
                    # правило «один активный слушатель»: пока микрофон включён
                    # вручную (или идёт пауза после него), фон молчит
                    if self._wake_only or self._respect_manual:
                        from nemus.voice import mic_guard

                        if not mic_guard.wake_allowed(self._owner):
                            continue
                    self._report_amplitude(block)
                    # ответ ещё готовится/звучит: не слушаем собственный голос
                    if not self._wake_only and (
                        (self._busy is not None and self._busy())
                        or (self.tts is not None and _tts_busy(self.tts))
                    ):
                        continue
                    clean = self.cleaner.clean(block)
                    pcm = clean.astype(np.int16).tobytes()
                    triggered = self._wakeword.feed(pcm)
                    weak_text = ""
                    if not triggered:
                        weak_pcm = b""
                        take_weak = getattr(
                            self._wakeword, "take_weak_utterance", None
                        )
                        if callable(take_weak):
                            try:
                                weak_pcm = take_weak() or b""
                            except Exception:  # noqa: BLE001
                                weak_pcm = b""
                        if weak_pcm:
                            weak_text = self._verify_weak_wake(weak_pcm) or ""
                            triggered = bool(weak_text)
                    if self._wake_only:
                        # в wake_only после срабатывания app сам запустит Realtime
                        if triggered:
                            command = ""
                            if weak_text:
                                command = strip_wake_prefix(
                                    weak_text, self._wake_words()
                                ).strip()
                            else:
                                wake = self._wakeword
                                if not bool(
                                    getattr(wake, "last_wake_only", False)
                                ):
                                    command = self._transcribe_wake_utterance(wake)
                            self.last_wake_command = command
                            if not self._handle_wake():
                                self.last_wake_command = ""
                        continue
                    if self.require_wake:
                        # фоновая служба: без слова активации команду не пишем
                        if triggered:
                            # «Немуся, сверни окна» одной фразой: звук фразы
                            # уже сохранён, распознаем его точным STT
                            wake = self._wakeword
                            command = ""
                            wake_only = False
                            pcm = b""
                            if weak_text:
                                command = strip_wake_prefix(
                                    weak_text, self._wake_words()
                                ).strip()
                                wake_only = not command
                            else:
                                command = str(
                                    getattr(wake, "last_command", "") or ""
                                ).strip()
                                wake_only = bool(
                                    getattr(wake, "last_wake_only", False)
                                )
                                take = getattr(wake, "take_utterance", None)
                                if (
                                    not command
                                    and not wake_only
                                    and callable(take)
                                ):
                                    try:
                                        pcm = take() or b""
                                    except Exception:  # noqa: BLE001
                                        pcm = b""
                            if command or pcm:
                                # команда уже есть или её надо распознать из
                                # той же фразы — подтверждение не нужно
                                if not self._handle_wake(ack=False) or not self._running:
                                    continue
                                if command:
                                    self._dispatch_command(command)
                                else:
                                    self._dispatch_audio(
                                        pcm, ack_if_wake_only=True
                                    )
                            else:
                                # только слово активации: отвечаем случайным
                                # «Слушаю» и затем записываем команду
                                if self._handle_wake(ack=True) and self._running:
                                    self._record_command()
                        continue
                    # обычный режим «Слушать»: слово активации необязательно
                    if triggered:
                        self._handle_wake()
                    self._record_command()
                # В wake_only режиме без wakeword нечего делать — просто ждём
                if self._wake_only:
                    continue
                # ответ ещё готовится/звучит: не записываем собственный голос
                if (self._busy is not None and self._busy()) or (
                    self.tts is not None and _tts_busy(self.tts)
                ):
                    time.sleep(0.1)
                    continue
                self._record_command()
        except Exception as exc:  # noqa: BLE001
            # закрытие потока при остановке — не авария
            if self._running:
                logger.exception("Сбой голосового цикла")
            else:
                logger.debug(f"Голосовой цикл завершён: {exc}")
        finally:
            self.recorder.close()
            try:
                self.cleaner.close()
            except Exception:  # noqa: BLE001
                pass
            self._running = False

    def _handle_wake(self, ack: bool = True) -> bool:
        """Реакция на слово активации. True — сработало (не дребезг).

        ``ack=False`` — команда уже сказана вместе со словом активации,
        лишнее «Слушаю» не нужно.
        """
        now = time.monotonic()
        if now - self._last_wake < 1.5:  # антидребезг
            return False
        self._last_wake = now
        logger.info("Wake word: сработало слово активации")
        if self._wakeword is not None:
            self._wakeword.reset()
        if ack and self.on_wake is not None:
            # приложение само решит: облачный Realtime или локальный диалог
            try:
                self.on_wake()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Ошибка обработки слова активации: {exc}")
        return True

    def _dispatch_command(self, text: str) -> None:
        """Отдаёт команду, распознанную вместе со словом активации."""
        text = (text or "").strip()
        if not text:
            return
        self.on_state(AssistState.THINKING)
        logger.info(f"Команда вместе со словом активации: {text}")
        try:
            self.on_text(text)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Ошибка обработки голосовой команды: {exc}")
        finally:
            self.on_state(AssistState.IDLE)

    def _wake_words(self) -> list[str]:
        return list(
            getattr(getattr(self.config.voice, "wake_word", None), "words", None)
            or []
        )

    def take_wake_command(self) -> str:
        """Забирает команду, сказанную вместе с именем (для приложения)."""
        command = self.last_wake_command
        self.last_wake_command = ""
        return command

    def _stt_for_wake_check(self) -> STTChain | None:
        """STT для проверки слабого совпадения и команды в одной фразе."""
        if self.stt is not None:
            return self.stt
        if self._weak_stt is None:
            try:
                self._weak_stt = STTChain(self.config)
                logger.info(
                    f"Wake word: STT для проверки: {self._weak_stt.description}"
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Wake word: STT для проверки недоступен: {exc}")
                return None
        return self._weak_stt

    def _verify_weak_wake(self, pcm: bytes) -> str | None:
        """Подтверждает шёпот/слабое совпадение точным STT.

        Грамматика Vosk ловит шёпот, но полная расшифровка Vosk часто пишет
        «у себя» вместо «Немуся». Тогда звук уходит в STT: если текст
        начинается с имени активации, срабатывание принято.
        """
        if not pcm or len(pcm) < SAMPLE_RATE * 2 * 0.25:
            return None
        stt = self._stt_for_wake_check()
        if stt is None:
            return None
        try:
            audio = np.frombuffer(pcm, dtype=np.int16)
            raw = (stt.transcribe(audio) or "").strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Wake word: проверка STT не удалась: {exc}")
            return None
        cleaned = strip_wake_prefix(raw, self._wake_words()).strip() if raw else ""
        if raw and cleaned != raw:
            logger.info(
                f"Wake word: слабое совпадение подтверждено STT: «{raw}»"
            )
            return raw
        logger.info(
            f"Wake word: слабое совпадение отклонено STT: «{raw or '—'}»"
        )
        return None

    def _transcribe_wake_utterance(self, wake: Any) -> str:
        """Распознаёт команду, сказанную в одной фразе с именем."""
        take = getattr(wake, "take_utterance", None)
        if not callable(take):
            return ""
        try:
            pcm = take() or b""
        except Exception:  # noqa: BLE001
            pcm = b""
        if not pcm:
            return ""
        stt = self._stt_for_wake_check()
        if stt is None:
            return ""
        try:
            audio = np.frombuffer(pcm, dtype=np.int16)
            raw = (stt.transcribe(audio) or "").strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Wake word: команда не распознана: {exc}")
            return ""
        if not raw:
            return ""
        cleaned = strip_wake_prefix(raw, self._wake_words()).strip()
        if cleaned == raw:
            return ""
        logger.info(f"Wake word: команда вместе с именем: «{raw}»")
        return cleaned

    def _clean_command(self, text: str) -> str:
        """Снимает слово активации с начала фразы."""
        from nemus.voice.wakeword import strip_wake_prefix

        raw = (text or "").strip()
        if not raw:
            return ""
        cleaned = strip_wake_prefix(raw, self._wake_words()).strip()
        return cleaned if cleaned != raw else raw

    def _fire_wake_ack(self) -> None:
        """Сообщает наружу, что прозвучало только слово активации."""
        if self.on_wake is None:
            return
        try:
            self.on_wake()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Ошибка обработки слова активации: {exc}")

    def _dispatch_audio(
        self, pcm: bytes, ack_if_wake_only: bool = False
    ) -> None:
        """Команда, сказанная вместе со словом активации: точный STT по звуку."""
        audio = np.frombuffer(pcm, dtype=np.int16)
        if audio.size < SAMPLE_RATE * 0.3 or self.stt is None:
            if ack_if_wake_only:
                self._fire_wake_ack()
            self._record_command()
            return
        gate = self._voiceid
        if gate is not None and not gate.accept(audio):
            logger.info("Voice ID: голос не владельца — команда пропущена.")
            return
        self.on_state(AssistState.LISTENING)
        started = time.monotonic()
        text = ""
        try:
            text = self.stt.transcribe(audio) or ""
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Ошибка распознавания речи: {exc}")
        text = self._clean_command(text)
        if text and not any("а" <= ch.lower() <= "я" or ch.lower() == "ё" for ch in text):
            # чужой язык (хинди, английский и т.п.) — это не команда, а
            # случайное срабатывание на чужую речь
            logger.info(f"Распознано не по-русски: «{text}» — пропускаю.")
            self.on_state(AssistState.IDLE)
            return
        if not text:
            # услышали только слово активации — отвечаем «Слушаю» и
            # ждём команду отдельно
            self.on_state(AssistState.IDLE)
            logger.info("Слово активации без команды — слушаю дальше.")
            if ack_if_wake_only:
                self._fire_wake_ack()
            self._record_command()
            return
        logger.info(
            f"Распознано за {time.monotonic() - started:.2f} с: {text} (вместе со словом активации)"
        )
        self.on_state(AssistState.THINKING)
        try:
            self.on_text(text)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Ошибка обработки голосовой команды: {exc}")
        finally:
            self.on_state(AssistState.IDLE)

    def _record_command(self) -> None:
        """Записывает речь до паузы, распознаёт и отдаёт текст."""
        # если ассистент ещё говорит, не начинаем запись и не сбрасываем VAD:
        # иначе начало команды попадёт под эхо озвучки
        wait_until = time.monotonic() + 20.0
        while (
            self._running
            and self.tts is not None
            and _tts_busy(self.tts)
            and time.monotonic() < wait_until
        ):
            time.sleep(0.05)
        if not self._running:
            return
        self.on_state(AssistState.LISTENING)
        self.vad.reset()
        audio_blocks: list[np.ndarray] = []
        block_ms = self.recorder.config.block_ms
        max_wait_blocks = max(1, int(_WAIT_SPEECH_S * 1000 / block_ms))
        # общий предел записи: зависший TTS/микрофон не должен навсегда оставить «слушаю»
        deadline = time.monotonic() + 30.0
        completed = False
        aborted_busy = False
        barge_blocks = 0
        barge_audio: list[np.ndarray] = []
        barged_in = False
        seen_tts = False
        settle_until = 0.0
        try:
            while self._running:
                if time.monotonic() > deadline:
                    break
                # ассистент снова занят (или заговорил) — не пишем его голос
                if self._busy is not None and self._busy():
                    aborted_busy = True
                    audio_blocks = []
                    break
                try:
                    block = self.recorder.read_block()
                except TimeoutError:
                    continue
                except RuntimeError:
                    if not self._running:
                        break
                    raise
                self._report_amplitude(block)
                block = self.cleaner.clean(block)
                # пока ассистент говорит — только следим за перебиванием
                if self.tts is not None and _tts_busy(self.tts):
                    seen_tts = True
                    settle_until = 0.0
                    if not barged_in and self.barge_in and block_rms(block) >= _BARGE_RMS:
                        barge_blocks += 1
                        barge_audio.append(block)
                        if barge_blocks >= _BARGE_HOLD_BLOCKS:
                            self.tts.stop()
                            self.vad.reset()
                            # не теряем начало команды, которое перебило ответ
                            audio_blocks = list(barge_audio)
                            for blk in audio_blocks:
                                self.vad.feed(blk, block_ms)
                            barge_audio = []
                            barge_blocks = 0
                            barged_in = True
                            seen_tts = False
                            settle_until = 0.0
                    elif not barged_in:
                        barge_blocks = 0
                        barge_audio = []
                    continue
                # после barge-in эхо не ждём: команда уже пошла
                if barged_in:
                    barged_in = False
                    seen_tts = False
                    settle_until = 0.0
                # только что закончили озвучку: хвост эха в STT не берём
                if seen_tts:
                    if settle_until == 0.0:
                        settle_until = time.monotonic() + _TTS_SETTLE_S
                    if time.monotonic() < settle_until:
                        continue
                    seen_tts = False
                audio_blocks.append(block)
                if self.vad.feed(block, block_ms) == "end":
                    break
                # не дождались речи (ложное срабатывание) — выходим
                if not self.vad.speaking and len(audio_blocks) > max_wait_blocks:
                    audio_blocks = []
                    break
                # защита от «зависшего» звука
                if len(audio_blocks) > 1000:
                    break
            completed = True
        finally:
            # THINKING ставим только если действительно поймали речь и ещё не остановлены
            if aborted_busy:
                # прервано речью ассистента: «слушаю» не должно залипнуть
                self.on_state(AssistState.IDLE)
            elif completed and self._running and audio_blocks:
                self.on_state(AssistState.THINKING)
            else:
                self.on_state(AssistState.IDLE)

        # остановили во время записи (кнопка «Стоп») — ничего не распознаём
        if not self._running or not audio_blocks:
            return
        audio = np.concatenate(audio_blocks)
        gate = self._voiceid
        if gate is not None and not gate.accept(audio):
            # чужой голос (ТВ, видео, другой человек) не уходит в STT
            self.on_state(AssistState.IDLE)
            return
        started = time.monotonic()
        try:
            text = self.stt.transcribe(audio) if self.stt is not None else ""
            if text:
                # STT иногда повторяет в команде слово активации («Нимус,
                # сверни окна») — снимаем его, чтобы агент видел чистую команду
                try:
                    cleaned = strip_wake_prefix(text, self._wake_words()).strip()
                    text = cleaned
                except Exception:  # noqa: BLE001
                    pass
            if text:
                lang = str(getattr(self.stt, "language", "ru") or "").lower()
                if lang == "ru" and not any(
                    "а" <= ch.lower() <= "я" or ch.lower() == "ё" for ch in text
                ):
                    # облачный STT иногда отвечает чужим алфавитом — не
                    # отдаём такое агенту
                    logger.info(
                        f"Распознано не по-русски: «{text[:60]}» — пропускаю."
                    )
                    text = ""
            if text:
                logger.info(
                    f"Распознано за {time.monotonic() - started:.2f} с: {text}"
                )
                self.on_text(text)
            else:
                logger.info("Пустая расшифровка.")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Ошибка распознавания речи: {exc}")
        finally:
            # сбой STT или обработчика текста также снимает «Думаю…»
            self.on_state(AssistState.IDLE)

    def _report_amplitude(self, block: np.ndarray) -> None:
        if self.on_amplitude is None:
            return
        self.on_amplitude(min(1.0, block_rms(block) * 8.0))
