"""Тесты новых функций Telegram: голос, доступ, опросы, ритуалы, стикеры.

Без сети и реального Telegram: проверяется то, что легко сломать — очистка
речи, интонация, расписание ритуалов, лимиты опроса, имя стикерпака и
преобразование картинки.

Запуск:  venv\\Scripts\\python.exe scripts/test_telegram_features.py
"""

from __future__ import annotations

import sys
import tempfile
import threading
import time
from datetime import datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nemus.config import Config  # noqa: E402
from nemus.core.polls import validate_poll  # noqa: E402
from nemus.core.rituals import (  # noqa: E402
    RitualScheduler,
    in_night,
    night_key,
)
from nemus.core.stickers import (  # noqa: E402
    STICKER_SIZE,
    build_sticker_prompt,
    normalize_sticker,
    pack_name_for,
)
from nemus.core.telegram_voice import (  # noqa: E402
    asks_for_voice,
    clip_for_speech,
    speech_style,
    strip_for_speech,
)
from nemus.core.telegram_webapp import WebAppSettings  # noqa: E402


def test_config_new_defaults() -> None:
    cfg = Config()
    assert cfg.telegram.voice_replies is False
    assert cfg.telegram.voice_reply_max_chars == 2000
    assert cfg.rituals.enabled is True
    assert cfg.rituals.morning == "09:30"
    assert cfg.rituals.dreams is True
    assert cfg.stickers.enabled is False
    assert cfg.stickers.reference == "Nemo.jpg"


def test_speech_cleaning() -> None:
    text = (
        "## Итог\n\n**Готово**: файл `report.pdf` лежит [тут](https://x.y/z).\n"
        "```python\nprint('код не читаем')\n```\n"
        "| a | b |\n| - | - |\n"
        "Ссылка: https://example.com/very/long\n\n- пункт один\n- пункт два"
    )
    speech = strip_for_speech(text)
    for junk in ("```", "https://", "|", "##", "**", "`"):
        assert junk not in speech, (junk, speech)
    assert "Готово" in speech and "report.pdf" in speech
    assert "код не читаем" not in speech


def test_speech_clip_and_style() -> None:
    long = "Первое предложение. " * 80
    clipped = clip_for_speech(long, 100)
    assert len(clipped) <= 100
    assert clipped.endswith(".")
    rate_low, volume_low, pitch_low = speech_style(-80, 20, 60)
    rate_high, volume_high, pitch_high = speech_style(80, 90, 0)
    assert rate_low.startswith("-") and rate_high.startswith("+")
    assert int(pitch_low.rstrip("Hz")) < int(pitch_high.rstrip("Hz"))
    assert int(volume_low.rstrip("%")) < int(volume_high.rstrip("%"))
    # просьба озвучить узнаётся в живых формулировках
    for phrase in (
        "скажи что-нибудь голосом",
        "ответь своим голосом",
        "скажи голосовым сообщением",
        "произнеси вслух",
        "пришли гс",
    ):
        assert asks_for_voice(phrase), phrase
    assert not asks_for_voice("включи музыку")


def test_poll_validation() -> None:
    ok, _ = validate_poll("Куда идём?", ["в кино", "гулять"])
    assert ok
    assert not validate_poll("ок", ["a", "b"])[0]
    assert not validate_poll("Куда идём?", ["a"])[0]
    assert not validate_poll("Куда идём?", ["a", "a"])[0]
    assert not validate_poll("Куда идём?", ["a" * 101, "b"])[0]


def test_night_window_and_key() -> None:
    assert in_night("23:30", "07:30", datetime(2026, 11, 26, 23, 45))
    assert in_night("23:30", "07:30", datetime(2026, 11, 27, 3, 0))
    assert not in_night("23:30", "07:30", datetime(2026, 11, 27, 12, 0))
    assert night_key(datetime(2026, 11, 27, 3, 0), "23:30").isoformat() == (
        "2026-11-26"
    )
    assert night_key(datetime(2026, 11, 26, 23, 45), "23:30").isoformat() == (
        "2026-11-26"
    )


class _FakeLLM:
    def complete(self, *args, **kwargs):
        return SimpleNamespace(content="Живой текст ритуала.")


class _FakeDiary:
    def __init__(self) -> None:
        self.entries: list[str] = []

    def add(self, text: str, *, at: float | None = None) -> None:
        self.entries.append(text)

    def format_for_prompt(self, limit: int = 3, max_chars: int = 1600) -> str:
        return "\n".join(self.entries[-limit:])


def test_ritual_schedule_once_per_day() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Config()
        cfg.rituals.state_file = str(Path(tmp) / "rituals.json")
        sent: list[str] = []
        diary = _FakeDiary()
        scheduler = RitualScheduler(
            cfg,
            llm=_FakeLLM(),
            send=lambda text: sent.append(text) or True,
            history=lambda: "Пользователь: привет\nНемуся: привет",
            state=lambda: SimpleNamespace(mood=10, energy=60, hurt=0, warmth=50),
            diary=diary,
        )
        fired = scheduler.tick(datetime(2026, 11, 26, 9, 31))
        assert "morning" in fired
        assert len(sent) == 1
        # второй тик в то же утро — тишина
        assert scheduler.tick(datetime(2026, 11, 26, 10, 0)) == {}
        # вечер — один раз
        assert "evening" in scheduler.tick(datetime(2026, 11, 26, 22, 40))
        assert len(sent) == 2
        assert scheduler.tick(datetime(2026, 11, 26, 22, 50)) == {}
        # вечерний итог больше не усыпляет: сон — по night_start
        assert not scheduler.is_asleep(datetime(2026, 11, 26, 22, 45))
        assert scheduler.is_asleep(datetime(2026, 11, 26, 23, 50))
        # явное «спокойной ночи» по-прежнему усыпляет и будится /wake
        scheduler.go_to_sleep(datetime(2026, 11, 26, 22, 45))
        assert scheduler.is_asleep(datetime(2026, 11, 26, 22, 45))
        scheduler.wake_up()
        assert not scheduler.is_asleep(datetime(2026, 11, 26, 22, 45))
        # ночью — сон в дневник, пользователю ничего
        fired = scheduler.tick(datetime(2026, 11, 26, 23, 50))
        assert fired.get("dream") == "written"
        assert diary.entries == ["Живой текст ритуала."]
        assert len(sent) == 2
        # та же ночь, второй раз не пишем
        assert "dream" not in scheduler.tick(datetime(2026, 11, 27, 3, 0))


def test_config_hot_reload() -> None:
    """Правка config.yaml применяется к живому боту, объекты те же."""
    from nemus.core.telegram_bot import TelegramBot

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "config.yaml"
        path.write_text(
            "character:\n  proactive_enabled: false\n", encoding="utf-8"
        )
        cfg = Config()
        cfg.character.proactive_enabled = True
        character = cfg.character
        bot = TelegramBot.__new__(TelegramBot)
        bot.config = cfg
        bot.cfg = cfg.telegram
        bot._config_watch_stop = threading.Event()
        bot._config_reload_lock = threading.Lock()
        bot._config_stamp = (0, 0)
        bot._skill_names = {"старое"}
        bot.agent = SimpleNamespace(config=None)
        changed = bot._reload_config_if_changed(path)
        assert "character.proactive_enabled" in changed, changed
        assert cfg.character.proactive_enabled is False
        # вложенные модели не подменяются: иначе ритуалы/автопилот
        # продолжат видеть старый объект
        assert cfg.character is character
        assert bot._skill_names is None
        assert bot.agent.config is cfg
        # без изменений в файле — ничего не делаем
        assert bot._reload_config_if_changed(path) == []
        # файл переписали ещё раз — значение вернулось
        time.sleep(0.01)
        path.write_text(
            "character:\n  proactive_enabled: true\n", encoding="utf-8"
        )
        assert bot._reload_config_if_changed(path)
        assert cfg.character.proactive_enabled is True
    print("ok  config.yaml перечитывается на лету и без подмены объектов")


def test_restart_command_keeps_arguments() -> None:
    """Новая копия запускается так же, как текущая (GUI или демон)."""
    from nemus.core import restart as restart_mod

    old_argv = sys.argv
    try:
        sys.argv = ["nemus", "--telegram"]
        command = restart_mod.launch_command()
        sys.argv = ["nemus"]
        gui_command = restart_mod.launch_command()
    finally:
        sys.argv = old_argv
    assert command[-1] == "--telegram"
    assert "-m" in command and "nemus" in command
    assert command[0].lower().endswith(("python.exe", "pythonw.exe"))
    # окно перезапускается без лишних флагов
    assert gui_command[-1] == "nemus"
    print("ok  перезапуск сохраняет аргументы запуска")


def test_gui_save_does_not_clobber_daemon_changes() -> None:
    """Сохранение из GUI пишет только правки диалога, не весь снимок."""
    from nemus.config import apply_config_changes, config_changes

    baseline = Config()
    edited = baseline.model_copy(deep=True)
    edited.character.proactive_enabled = False
    # пока диалог был открыт, демон выключил самостоятельность
    fresh = Config()
    fresh.autopilot.autonomy.enabled = False
    changes = config_changes(baseline, edited)
    paths = [path for path, _ in changes]
    assert paths == ["character.proactive_enabled"], paths
    apply_config_changes(fresh, changes)
    assert fresh.character.proactive_enabled is False
    # правка демона не затёрта
    assert fresh.autopilot.autonomy.enabled is False
    # непотронутые поля тоже остались как были
    assert fresh.character.playfulness == baseline.character.playfulness
    print("ok  GUI-сохранение не затирает параллельные правки демона")


def test_rituals_respect_proactive_switch() -> None:
    """«Писать первой» выключено — ритуалы молчат, а не шлют утреннее."""
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Config()
        cfg.rituals.state_file = str(Path(tmp) / "rituals.json")
        cfg.character.proactive_enabled = False
        sent: list[str] = []
        diary = _FakeDiary()
        scheduler = RitualScheduler(
            cfg,
            llm=_FakeLLM(),
            send=lambda text: sent.append(text) or True,
            diary=diary,
        )
        assert scheduler.tick(datetime(2026, 12, 5, 9, 31)) == {}
        assert sent == []
        # включили среди дня — запоздалого «доброе утро» быть не должно
        cfg.character.proactive_enabled = True
        assert scheduler.tick(datetime(2026, 12, 5, 14, 0)) == {}
        assert sent == []
        # вечер тоже молчит, когда выключено
        cfg.character.proactive_enabled = False
        assert scheduler.tick(datetime(2026, 12, 5, 22, 40)) == {}
        assert sent == []
        # сны в дневник пишутся и без права писать первой
        fired = scheduler.tick(datetime(2026, 12, 5, 23, 50))
        assert fired.get("dream") == "written"
        assert diary.entries
        assert sent == []
    print("ok  ритуалы уважают выключатель «Писать первой»")


def test_ritual_skips_missed_window() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Config()
        cfg.rituals.state_file = str(Path(tmp) / "rituals.json")
        sent: list[str] = []
        scheduler = RitualScheduler(
            cfg,
            llm=_FakeLLM(),
            send=lambda text: sent.append(text) or True,
        )
        assert scheduler.tick(datetime(2026, 11, 26, 15, 0)) == {}
        assert sent == []


def test_sticker_names_and_prompt() -> None:
    name = pack_name_for("Nemo Pack!", "@my_bot")
    assert name.endswith("_by_my_bot")
    assert name == "nemo_pack_by_my_bot"
    assert len(pack_name_for("x" * 100, "bot")) <= 64
    assert name == pack_name_for("Nemo Pack!", "my_bot")
    prompt = build_sticker_prompt("Немуся машет рукой")
    assert "Немуся машет рукой" in prompt
    assert "прозрачный" in prompt


def test_sticker_normalization() -> None:
    from PIL import Image

    source = Image.new("RGB", (800, 400), (200, 100, 50))
    buffer = BytesIO()
    source.save(buffer, "JPEG")
    png = normalize_sticker(buffer.getvalue())
    assert png.startswith(b"\x89PNG")
    with Image.open(BytesIO(png)) as image:
        assert image.size == (STICKER_SIZE, STICKER_SIZE)
        assert image.mode == "RGBA"
    assert len(png) < 512 * 1024


def test_call_turn_round_trip() -> None:
    import base64
    import tempfile as _tempfile

    from nemus.core.telegram_bot import TelegramBot

    bot = TelegramBot.__new__(TelegramBot)
    bot._thread = SimpleNamespace(is_alive=lambda: True)
    bot._app = object()
    bot._agent_lock = __import__("threading").Lock()
    bot._transcribe = lambda path: "включи свет"
    bot._agent_final = lambda text: f"ответ на {text}"
    audio_path = Path(_tempfile.gettempdir()) / "nemus_test_call.mp3"
    audio_path.write_bytes(b"fake-mp3")
    bot._synthesize_voice = lambda speech: audio_path
    try:
        result = bot.call_turn(base64.b64encode(b"fake-audio").decode(), "audio/webm")
    finally:
        audio_path.unlink(missing_ok=True)
    assert result["heard"] == "включи свет"
    assert result["reply"] == "ответ на включи свет"
    assert base64.b64decode(result["audio"]) == b"fake-mp3"
    assert result["mime"] == "audio/mpeg"

    try:
        bot.call_turn("", "audio/webm")
    except ValueError as exc:
        assert "Пустая" in str(exc)
    else:
        raise AssertionError("пустая запись должна отклоняться")


def test_whitelist_updates() -> None:
    cfg = Config()
    cfg.telegram.allowed_users = [111]
    service = WebAppSettings(cfg, save_func=lambda _cfg: None)
    ok, message = service.update_whitelist("add", 222, actor_id=111)
    assert ok, message
    assert cfg.telegram.allowed_users == [111, 222]
    assert 222 in service.snapshot()["whitelist"]
    # свой ID убрать нельзя
    ok, message = service.update_whitelist("remove", 111, actor_id=111)
    assert not ok and "свой" in message.lower()
    ok, _ = service.update_whitelist("remove", 222, actor_id=111)
    assert ok
    assert cfg.telegram.allowed_users == [111]
    ok, _ = service.update_whitelist("add", 0, actor_id=111)
    assert not ok
    # повторное добавление не дублирует
    ok, _ = service.update_whitelist("add", 111, actor_id=111)
    assert ok
    assert cfg.telegram.allowed_users == [111]


def test_sticker_packs_updates() -> None:
    cfg = Config()
    cfg.stickers.packs = []
    service = WebAppSettings(cfg, save_func=lambda _cfg: None)
    ok, message = service.update_sticker_packs(
        "add", "https://t.me/addstickers/Morning"
    )
    assert ok, message
    ok, message = service.update_sticker_packs("add", "t.me/addstickers/Cats")
    assert ok, message
    assert cfg.stickers.packs == ["Morning", "Cats"]
    assert service.snapshot()["sticker_packs"] == ["Morning", "Cats"]
    # повтор не дублирует
    ok, _ = service.update_sticker_packs("add", "Morning")
    assert ok and cfg.stickers.packs == ["Morning", "Cats"]
    ok, _ = service.update_sticker_packs("remove", "Morning")
    assert ok and cfg.stickers.packs == ["Cats"]
    # мусор и пустая строка не становятся набором
    assert service.update_sticker_packs("add", "просто текст")[0] is False
    assert service.update_sticker_packs("add", "")[0] is False
    assert cfg.stickers.packs == ["Cats"]


def test_long_voice_helpers() -> None:
    from nemus.core.telegram_bot import (
        _looks_like_speech_audio,
        _transcript_preview,
    )
    from nemus.voice.stt import audio_mime

    # OGG с явным MIME: иначе Gemini принимает голосовое за видео
    assert audio_mime(Path("voice.ogg")) == "audio/ogg"
    assert audio_mime(Path("rec.m4a")) == "audio/mp4"

    speech = SimpleNamespace(
        duration=125, title="", performer="", mime_type="audio/ogg"
    )
    assert _looks_like_speech_audio(speech)
    track = SimpleNamespace(
        duration=125, title="Song", performer="Band", mime_type="audio/mpeg"
    )
    assert not _looks_like_speech_audio(track), "музыку распознавать не нужно"
    lecture = SimpleNamespace(
        duration=3600, title="", performer="", mime_type="audio/ogg"
    )
    assert not _looks_like_speech_audio(lecture)

    short = "Привет! " * 3
    assert _transcript_preview(short) == "Привет! Привет! Привет!"
    body = "Очень длинная фраза для проверки. " * 100
    preview = _transcript_preview(body)
    assert len(preview) < len(body) and "ещё" in preview and "…" in preview


def test_quiet_hours_and_dreams_can_be_disabled() -> None:
    """Тихие часы и сны — отдельные выключатели, а не только время."""
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Config()
        cfg.rituals.state_file = str(Path(tmp) / "rituals.json")
        diary = _FakeDiary()
        scheduler = RitualScheduler(
            cfg,
            llm=_FakeLLM(),
            diary=diary,
        )
        # по умолчанию ночью спит, но сны можно выключить отдельно
        cfg.rituals.dreams = False
        assert scheduler.is_asleep(datetime(2026, 11, 26, 23, 50))
        fired = scheduler.tick(datetime(2026, 11, 26, 23, 50))
        assert "dream" not in fired, fired
        assert diary.entries == [], diary.entries
        # выключенные тихие часы: ночное окно больше не усыпляет
        cfg.rituals.quiet_hours_enabled = False
        assert not scheduler.is_asleep(datetime(2026, 11, 26, 23, 50))
        # явное «спокойной ночи» всё равно усыпляет, пока не разбудят
        scheduler.go_to_sleep(datetime(2026, 11, 26, 23, 50))
        assert scheduler.is_asleep(datetime(2026, 11, 26, 23, 50))
        scheduler.wake_up()
        assert not scheduler.is_asleep(datetime(2026, 11, 26, 23, 50))
    print("ok  тихие часы и сны отключаются независимо")


def main() -> None:
    tests = [
        test_config_new_defaults,
        test_speech_cleaning,
        test_speech_clip_and_style,
        test_poll_validation,
        test_night_window_and_key,
        test_ritual_schedule_once_per_day,
        test_config_hot_reload,
        test_restart_command_keeps_arguments,
        test_gui_save_does_not_clobber_daemon_changes,
        test_rituals_respect_proactive_switch,
        test_ritual_skips_missed_window,
        test_quiet_hours_and_dreams_can_be_disabled,
        test_sticker_names_and_prompt,
        test_sticker_normalization,
        test_call_turn_round_trip,
        test_whitelist_updates,
        test_sticker_packs_updates,
        test_long_voice_helpers,
    ]
    failed = 0
    for test in tests:
        try:
            test()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {test.__name__}: {exc}")
        else:
            print(f"ok   {test.__name__}")
    print(f"\n{len(tests) - failed}/{len(tests)} тестов прошли")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
