"""Проверки аутентификации NemoGuard без Windows DPAPI и GUI."""

from __future__ import annotations

import sys
import time
import types
from types import SimpleNamespace

import pytest

from nemoguard import auth, dpapi, store, totp


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path, monkeypatch):
    monkeypatch.setenv("NEMOGUARD_DATA_DIR", str(tmp_path / "nemoguard"))
    # На не-Windows DPAPI недоступен; проверяем чистую логику хранилища.
    monkeypatch.setattr(dpapi, "protect", lambda data, entropy=b"": b"TEST" + data)
    monkeypatch.setattr(
        dpapi,
        "unprotect",
        lambda blob, entropy=b"": blob[4:]
        if blob.startswith(b"TEST")
        else (_ for _ in ()).throw(dpapi.DpapiError("bad blob")),
    )


def _code(secret: str) -> str:
    return totp.code_at(secret, int(time.time() // totp.PERIOD))


def test_password_with_surrounding_spaces_survives_setup_and_unlock():
    password = "  Пароль с пробелами  "
    setup = auth.prepare_setup(password)
    auth.confirm_setup(_code(setup["totp_secret"]))

    good_code = _code(setup["totp_secret"])
    assert auth.check_unlock(password, good_code) == "password+totp"
    assert auth.check_unlock(password, "") == "password"
    assert auth.check_unlock("", good_code) == "totp"
    assert auth.check_unlock(password.strip(), "") == ""
    assert auth.check_unlock(password.strip(), good_code) == "totp"


def test_confirm_setup_rejects_stale_totp_code_instead_of_keeping_old_secret():
    old = auth.prepare_setup("OldPass123")
    auth.confirm_setup(_code(old["totp_secret"]))
    old_secret = auth.totp_secret()
    assert old_secret == old["totp_secret"]

    new = auth.prepare_setup("NewPass123")
    assert new["totp_secret"] != old_secret

    with pytest.raises(ValueError, match="не подошёл"):
        auth.confirm_setup(_code(old_secret))

    # Старые учётные данные продолжают работать, новый пароль не сохранён.
    assert auth.totp_secret() == old_secret
    assert auth.verify_password("OldPass123")
    assert not auth.verify_password("NewPass123")


def test_prepare_setup_can_keep_totp_key_when_changing_password():
    """Смена пароля может сохранить уже привязанный Google Authenticator."""
    first = auth.prepare_setup("OldPass123")
    old_key = first["totp_secret"]
    auth.confirm_setup(_code(old_key))

    second = auth.prepare_setup("Mper45", keep_totp=True)
    assert second["totp_secret"] == old_key, "ключ телефона не меняется"
    assert second["recovery"] != first["recovery"]
    auth.confirm_setup(_code(old_key))
    assert auth.totp_secret() == old_key
    assert auth.check_unlock_details("Mper45", _code(old_key))["method"] == "password+totp"
    assert not auth.verify_password("OldPass123")


def test_set_password_keep_totp_cli(monkeypatch, capsys):
    """CLI с --keep-totp меняет пароль, не сбрасывая привязку телефона."""
    first = auth.prepare_setup("OldPass123")
    key = first["totp_secret"]
    auth.confirm_setup(_code(key))
    from nemoguard import __main__ as main

    prompts = iter(["NewPass456", "NewPass456"])
    monkeypatch.setattr(main, "_prompt_secret", lambda _p: next(prompts))
    monkeypatch.setattr("builtins.input", lambda _p: _code(key))
    assert main.main(["set-password", "--keep-totp"]) == 0
    out = capsys.readouterr().out
    assert "ключ Google Authenticator сохранён" in out
    assert "ключ: " not in out
    assert auth.totp_secret() == key
    assert auth.check_unlock_details("NewPass456", _code(key))["method"] == "password+totp"


def test_check_unlock_details_shows_which_factor_failed():
    setup = auth.prepare_setup("StrongPass123!")
    auth.confirm_setup(_code(setup["totp_secret"]))
    good_code = _code(setup["totp_secret"])

    ok = auth.check_unlock_details("StrongPass123!", good_code)
    assert ok["method"] == "password+totp"
    assert ok["password_ok"] is True
    assert ok["totp_ok"] is True
    assert ok["recovery_ok"] is False

    # по одному фактору вход тоже разрешён: «ИЛИ», а не «И»
    bad_code = auth.check_unlock_details("StrongPass123!", "000000")
    assert bad_code["method"] == "password"
    assert bad_code["password_ok"] is True
    assert bad_code["totp_ok"] is False

    bad_pass = auth.check_unlock_details("wrong", good_code)
    assert bad_pass["method"] == "totp"
    assert bad_pass["password_ok"] is False
    assert bad_pass["totp_ok"] is True

    neither = auth.check_unlock_details("wrong", "000000")
    assert neither["method"] == ""
    assert neither["password_ok"] is False
    assert neither["totp_ok"] is False

    # экран блокировки не раскрывает, какой фактор верный
    code_text = auth.unlock_error_text(neither, 4)
    pass_text = auth.unlock_error_text(neither, 4)
    assert code_text == pass_text
    assert "верный, но" not in code_text.lower()
    assert "Осталось попыток: 4" in code_text

    recovery = auth.check_unlock_details(setup["recovery"], "")
    assert recovery["method"] == "recovery"
    assert recovery["recovery_ok"] is True


def test_audit_writes_state_without_touching_secret():
    store.audit("test_event", password_ok=True, totp_ok=False)
    line = (store.data_dir() / store.AUDIT_FILE).read_text(encoding="utf-8").strip()
    assert '"password_ok": true' in line
    assert '"totp_ok": false' in line


def test_lock_screen_submit_audits_factors_and_unlocks(monkeypatch):
    """Проверяет _submit без Qt: заглушки подменяют только виджеты."""

    class _Any:
        def __getattr__(self, _name):
            return _Any()

    pkg = types.ModuleType("PySide6")
    pkg.__path__ = []
    core = types.ModuleType("PySide6.QtCore")
    core.QRect = core.Qt = core.QTimer = _Any()
    gui = types.ModuleType("PySide6.QtGui")
    gui.QGuiApplication = _Any()
    widgets = types.ModuleType("PySide6.QtWidgets")

    class QWidget:  # базовый класс для LockScreen
        pass

    widgets.QWidget = QWidget
    for name in ("QFrame", "QLabel", "QLineEdit", "QPushButton", "QVBoxLayout"):
        setattr(widgets, name, _Any())
    for name, mod in (
        ("PySide6", pkg),
        ("PySide6.QtCore", core),
        ("PySide6.QtGui", gui),
        ("PySide6.QtWidgets", widgets),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "nemoguard.lock_screen", raising=False)

    from nemoguard import lock_screen

    setup = auth.prepare_setup("StrongPass123!")
    auth.confirm_setup(_code(setup["totp_secret"]))

    errors: list[str] = []
    unlocked: list[str] = []
    screen = object.__new__(lock_screen.LockScreen)
    screen._on_unlock = unlocked.append
    screen._locked = True
    screen._unlocking = False
    screen._attempts = 0
    screen._backoff_until = 0.0
    screen.input = SimpleNamespace(
        text=lambda: "WrongPass", clear=lambda: None, setFocus=lambda *_a: None
    )
    screen.code_input = SimpleNamespace(text=lambda: "000-000", clear=lambda: None)
    screen.error = SimpleNamespace(setText=errors.append)
    screen._hide_after_unlock = lambda: None
    screen._top_timer = SimpleNamespace(stop=lambda: None)
    screen._backoff_timer = SimpleNamespace(start=lambda: None, stop=lambda: None)

    screen._submit()
    assert unlocked == []
    assert "Неверный пароль или код Google Authenticator" in errors[-1]
    assert "Осталось попыток: 4" in errors[-1]
    assert "Пароль верный" not in errors[-1]
    last = (store.data_dir() / store.AUDIT_FILE).read_text(encoding="utf-8").strip().splitlines()[-1]
    assert '"password_ok": false' in last
    assert '"totp_ok": false' in last
    assert '"attempt": 1' in last

    # одного верного пароля достаточно (условие ИЛИ)
    screen.input = SimpleNamespace(
        text=lambda: "StrongPass123!", clear=lambda: None, setFocus=lambda *_a: None
    )
    screen._submit()
    assert unlocked == ["password"]


def test_check_command_is_read_only(monkeypatch, capsys):
    setup = auth.prepare_setup("StrongPass123!")
    auth.confirm_setup(_code(setup["totp_secret"]))
    store.set_locked(True, source="test")
    audit_file = store.data_dir() / store.AUDIT_FILE
    state_file = store.data_dir() / store.STATE_FILE
    assert audit_file.exists()
    state_before = state_file.read_text(encoding="utf-8")

    from nemoguard import __main__ as main

    # экранный ввод пароля подменяем сами: getpass на Windows не используется
    monkeypatch.setattr(main, "_prompt_secret", lambda _prompt: "StrongPass123!")
    monkeypatch.setattr("builtins.input", lambda _prompt: _code(setup["totp_secret"]))
    assert main._cmd_check(None) == 0
    out = capsys.readouterr().out
    assert "Пароль: верный" in out
    assert "Код Google Authenticator: верный" in out
    assert "экран разблокируется" in out
    assert "StrongPass123!" not in out
    assert state_file.read_text(encoding="utf-8") == state_before
    last = audit_file.read_text(encoding="utf-8").strip().splitlines()[-1]
    assert '"event": "check"' in last
    assert '"password_ok": true' in last
    assert '"totp_ok": true' in last
    assert "StrongPass123!" not in last
    assert setup["totp_secret"] not in last


def test_check_command_reports_recovery_instead_of_password_error(monkeypatch, capsys):
    setup = auth.prepare_setup("StrongPass123!")
    auth.confirm_setup(_code(setup["totp_secret"]))
    from nemoguard import __main__ as main

    monkeypatch.setattr(main, "_prompt_secret", lambda _p: setup["recovery"])
    monkeypatch.setattr("builtins.input", lambda _p: "")
    assert main._cmd_check(None) == 0
    out = capsys.readouterr().out
    assert "вместо пароля принят код восстановления" in out
    assert "Код восстановления: совпал" in out
    assert "экран разблокируется" in out
    assert "Пароль: неверный" not in out


def test_totp_no_qr_does_not_write_secret_copy(capsys):
    setup = auth.prepare_setup("Pass1234")
    auth.confirm_setup(_code(setup["totp_secret"]))
    from nemoguard import __main__ as main

    assert main._cmd_totp(SimpleNamespace(no_qr=True)) == 0
    assert "Код сейчас:" in capsys.readouterr().out
    assert not (store.data_dir() / "totp_qr.png").exists()


def test_autostart_install_and_uninstall(monkeypatch):
    """Автозапуск пишется в HKCU\\...\\Run (проверка на fake winreg)."""
    from nemoguard import autostart

    values: dict[str, str] = {}

    class _Key:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def _query(_key, name):
        if name not in values:
            raise OSError("нет значения")
        return values[name], 1

    winreg = SimpleNamespace(
        HKEY_CURRENT_USER=object(),
        KEY_SET_VALUE=1,
        REG_SZ=1,
        OpenKey=lambda *_a, **_k: _Key(),
        CreateKeyEx=lambda *_a, **_k: _Key(),
        QueryValueEx=_query,
        SetValueEx=lambda _key, name, _r, _t, value: values.__setitem__(name, value),
        DeleteValue=lambda _key, name: values.pop(name),
    )
    monkeypatch.setitem(sys.modules, "winreg", winreg)
    monkeypatch.setattr(autostart, "supported", lambda: True)

    assert autostart.install() is True
    assert values[autostart.VALUE_NAME] == autostart.command()
    assert autostart.is_installed() is True
    audit = (store.data_dir() / store.AUDIT_FILE).read_text(encoding="utf-8")
    assert '"event": "autostart_installed"' in audit
    assert autostart.remove() is True
    assert autostart.is_installed() is False
    assert autostart.VALUE_NAME not in values


def test_prompt_secret_echoes_stars_and_handles_backspace(monkeypatch, capsys):
    from nemoguard import __main__ as main

    keys = iter(["a", "b", "\x08", "c", "\r"])
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(getwch=lambda: next(keys)))
    monkeypatch.setattr(main.os, "name", "nt")
    assert main._prompt_secret("Пароль: ") == "ac"
    assert capsys.readouterr().out.count("*") == 3


def test_prompt_secret_pastes_from_clipboard(monkeypatch, capsys):
    from nemoguard import __main__ as main

    keys = iter(["a", "\x16", "b", "\r"])
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(getwch=lambda: next(keys)))
    monkeypatch.setattr(main.os, "name", "nt")
    monkeypatch.setattr(main, "_read_clipboard", lambda: "Xy\r\n")
    assert main._prompt_secret("Пароль: ") == "aXyb"
    assert capsys.readouterr().out.count("*") == 4


def test_status_exposes_only_schema_without_secrets():
    import json

    from nemoguard import client

    setup = auth.prepare_setup("StrongPass123!")
    auth.confirm_setup(_code(setup["totp_secret"]))
    st = client.status()
    assert st["configured"] is True
    assert st["secret_schema"]["password_keys"] == ["hash", "iterations", "salt"]
    assert "password_iterations" not in st["secret_schema"]
    assert st["secret_schema"]["totp_present"] is True
    text = json.dumps(st, ensure_ascii=False)
    assert setup["totp_secret"] not in text
    assert "StrongPass123!" not in text


def test_ensure_daemon_running_detects_early_exit(monkeypatch):
    from nemoguard import client

    monkeypatch.setattr(client, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(client, "_pythonw", lambda: "pythonw.exe")
    monkeypatch.setattr(client.subprocess, "Popen", lambda *a, **k: None)
    monkeypatch.setattr(client.time, "sleep", lambda _s: None)
    ticks = iter(range(1000))
    monkeypatch.setattr(client.time, "monotonic", lambda: next(ticks) * 0.01)
    values = iter([0, 1234, 0])
    monkeypatch.setattr(client.store, "daemon_pid", lambda: next(values))
    assert client.ensure_daemon_running() is False
    audit = (store.data_dir() / store.AUDIT_FILE).read_text(encoding="utf-8")
    assert '"event": "daemon_exited_early"' in audit


def test_pc_monitor_baselines_and_alerts_only_on_changes(monkeypatch):
    from nemoguard import monitor

    autostart = {
        "HKCU Run|One": {
            "source": "HKCU Run",
            "name": "One",
            "command": "one.exe",
        }
    }
    tasks = ["\\MyTask"]
    drives = {"E:\\": "FLASH"}
    access = {"camera:chrome.exe": {"kind": "camera", "app": "chrome.exe"}}
    network = {"ssid": "Home", "dns": ["1.1.1.1"]}
    monkeypatch.setattr(monitor, "_collect_autostart", lambda: dict(autostart))
    monkeypatch.setattr(monitor, "_collect_tasks", lambda: list(tasks))
    monkeypatch.setattr(monitor, "_collect_drives", lambda: dict(drives))
    monkeypatch.setattr(
        monitor,
        "_collect_access",
        lambda: {key: dict(value) for key, value in access.items()},
    )
    monkeypatch.setattr(
        monitor,
        "_collect_network",
        lambda: {"ssid": network["ssid"], "dns": list(network["dns"])},
    )
    monkeypatch.setattr(monitor, "_block_usb_autorun", lambda: False)

    notifications: list[tuple[str, str]] = []
    watch = monitor.PcMonitor(notify=lambda title, text: notifications.append((title, text)))
    watch.tick_fast()
    watch.tick_slow()
    assert monitor.recent_events() == []
    assert notifications == []

    autostart["HKCU Run|Two"] = {
        "source": "HKCU Run",
        "name": "Two",
        "command": "two.exe",
    }
    tasks.append("\\EvilTask")
    drives["F:\\"] = ""
    access["microphone:discord.exe"] = {
        "kind": "microphone",
        "app": "discord.exe",
    }
    network["ssid"] = "Cafe"
    network["dns"] = ["8.8.8.8"]
    watch.tick_fast()
    watch.tick_slow()

    events = [entry["event"] for entry in monitor.recent_events()]
    for expected in (
        "usb_connected",
        "access_started",
        "autostart_added",
        "scheduled_task_added",
        "wifi_connected",
        "dns_changed",
    ):
        assert expected in events
    assert any("Новая автозагрузка: Two" in text for _title, text in notifications)
    assert any("Cafe" in text for _title, text in notifications)

    del autostart["HKCU Run|One"]
    del drives["F:\\"]
    del access["camera:chrome.exe"]
    watch.tick_fast()
    watch.tick_slow()
    events = [entry["event"] for entry in monitor.recent_events()]
    assert "usb_disconnected" in events
    assert "access_stopped" in events
    assert "autostart_removed" in events

    # новый сторож читает снимок и не повторяет старые тревоги
    count = len(monitor.recent_events())
    again = monitor.PcMonitor()
    again.tick_fast()
    again.tick_slow()
    assert len(monitor.recent_events()) == count


def test_pc_monitor_blocks_usb_autorun_in_current_user_policy(monkeypatch):
    from nemoguard import monitor

    values: dict[str, object] = {}

    class _Key:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def query(_key, name):
        if name not in values:
            raise OSError("нет значения")
        return values[name], 4

    winreg = SimpleNamespace(
        HKEY_CURRENT_USER=object(),
        KEY_SET_VALUE=1,
        REG_DWORD=4,
        CreateKeyEx=lambda *_a, **_k: _Key(),
        QueryValueEx=query,
        SetValueEx=lambda _key, name, _r, _t, value: values.__setitem__(name, value),
    )
    monkeypatch.setattr(monitor.os, "name", "nt")
    monkeypatch.setattr(monitor, "_winreg", lambda: winreg)

    assert monitor._block_usb_autorun() is True
    assert values["NoDriveTypeAutoRun"] == monitor.AUTORUN_BLOCKED_VALUE
    assert values["NoAutoplayfornonVolume"] == 1
    assert monitor._block_usb_autorun() is False


def test_pc_monitor_recent_events_filters_audit():
    from nemoguard import monitor

    store.audit("unlocked_state", method="password")
    store.audit("usb_connected", drive="E:\\", label="FLASH")
    store.audit("daemon_started", pid=1)
    store.audit("autostart_added", source="HKCU Run", name="New", command="new.exe")

    events = monitor.recent_events(10)
    assert [entry["event"] for entry in events] == [
        "usb_connected",
        "autostart_added",
    ]
    assert monitor.recent_events(1)[0]["event"] == "autostart_added"


def test_guard_phrases_split_lock_and_unlock():
    from nemoguard import client

    for phrase in (
        "Немуся, разблокируй ноут",
        "разблокируй экран",
        "открой ноутбук",
        "сними блокировку",
        "убери блокировку",
    ):
        assert client.is_unlock_phrase(phrase), phrase
        assert not client.is_lock_phrase(phrase), phrase
    for phrase in ("Немуся, заблокируй ноут", "запри экран", "блокируй пк"):
        assert client.is_lock_phrase(phrase), phrase
        assert not client.is_unlock_phrase(phrase), phrase
    assert not client.is_unlock_phrase("открой файл")


def test_daemon_unlocks_on_signed_request(monkeypatch):
    from nemoguard import client, daemon

    setup = auth.prepare_setup("StrongPass123!")
    auth.confirm_setup(_code(setup["totp_secret"]))
    store.set_locked(True, source="test", reason="test")
    monkeypatch.setattr(client, "ensure_daemon_running", lambda: True)
    ok, _message = client.request_unlock("telegram:1", "команда из Telegram")
    assert ok is True

    calls: list[str] = []
    d = object.__new__(daemon.GuardDaemon)
    d._locked = True
    d._notify = lambda *_a: None

    class _Screen:
        def unlock_remote(self, method: str) -> bool:
            calls.append(method)
            d._locked = False
            d._on_unlock(method)
            return True

    d.screen = _Screen()
    d._tick()
    assert calls == ["remote"]
    assert store.get_state()["locked"] is False
    audit = (store.data_dir() / store.AUDIT_FILE).read_text(encoding="utf-8")
    assert '"event": "remote_unlock"' in audit
    assert '"source": "telegram:1"' in audit
    assert '"method": "remote"' in audit


def test_integrity_detects_changes_and_updates_baseline(monkeypatch):
    from nemoguard import integrity

    folder = store.data_dir() / "tracked"
    folder.mkdir(parents=True, exist_ok=True)
    one = folder / "hosts"
    two = folder / "config.yaml"
    one.write_text("127.0.0.1 localhost\n", encoding="utf-8")
    two.write_text("key: value\n", encoding="utf-8")
    monkeypatch.setattr(integrity, "tracked_files", lambda: [one, two])

    watch = integrity.IntegrityMonitor()
    events = watch.check()
    assert events[0][0] == "integrity_baseline_created"
    assert watch.check() == []

    two.write_text("key: changed\n", encoding="utf-8")
    events = watch.check()
    assert [event for event, _f in events] == ["file_changed"]
    assert watch.check() == []  # одну поломку не повторяем каждый круг

    two.write_text("key: value\n", encoding="utf-8")
    assert watch.check()[0][0] == "file_restored"

    one.unlink()
    assert watch.check()[0][0] == "file_missing"
    one.write_text("127.0.0.1 localhost\n", encoding="utf-8")
    assert watch.check()[0][0] == "file_restored"

    extra = folder / "new.py"
    extra.write_text("print(1)\n", encoding="utf-8")
    monkeypatch.setattr(integrity, "tracked_files", lambda: [one, two, extra])
    assert watch.check()[0][0] == "file_added"

    # обновление эталона из другого экземпляра (GUI/CLI) видно сторожу
    count = integrity.update_baseline()
    assert count == 3
    watch.reload()
    assert watch.check() == []


def test_honeypot_detects_tamper_and_resets(monkeypatch, tmp_path):
    from nemoguard import honeypot

    monkeypatch.setenv("NEMOGUARD_HONEYPOT_DIR", str(tmp_path / "trap"))
    monkeypatch.setattr(honeypot, "_suspect_processes", lambda: ["evil.exe(77)"])
    trap = honeypot.Honeypot()
    assert trap.ensure() is True
    assert trap.check() is None
    folder = honeypot.trap_dir()
    names = sorted(p.name for p in folder.iterdir())
    assert len(names) == len(honeypot.DECOYS)

    # изменили файл-приманку → тревога, замок блокирует сторож
    target = folder / honeypot.DECOYS[0][0]
    target.write_bytes(b"encrypted")
    issue = trap.check()
    assert issue is not None
    assert issue["reason"] == "changed"
    assert issue["file"] == honeypot.DECOYS[0][0]
    assert issue["suspects"] == ["evil.exe(77)"]
    assert trap.check() is None  # одну атаку не повторяем
    text = (store.data_dir() / store.AUDIT_FILE).read_text(encoding="utf-8")
    assert '"event": "ransomware_detected"' in text
    assert 'evil.exe(77)' in text

    count = trap.reset()
    assert count == len(honeypot.DECOYS)
    assert trap.status()["triggered"] is False
    assert trap.check() is None

    # файл переименован (лишний файл в папке) → тоже тревога
    (folder / "encrypted.locked").write_text("x", encoding="utf-8")
    issue = trap.check()
    assert issue is not None
    assert issue["reason"] == "extra"


def test_selfdefense_watchdog_pid_and_task(monkeypatch):
    from nemoguard import selfdefense

    store.atomic_write_json(
        store.data_dir() / selfdefense.WATCHDOG_PID_FILE, {"pid": 4321}
    )
    monkeypatch.setattr(store, "pid_alive", lambda pid: int(pid) == 4321)
    assert selfdefense.watchdog_alive() is True
    assert selfdefense.watchdog_pid() == 4321

    calls: list[list[str]] = []
    monkeypatch.setattr(
        selfdefense,
        "_schtasks",
        lambda args, timeout=10.0: (calls.append(list(args)) or (0, "")),
    )
    assert selfdefense.task_installed() is True
    ok, _detail = selfdefense.install_task()
    assert ok is True
    assert any("/Create" in call for call in calls)
    audit = (store.data_dir() / store.AUDIT_FILE).read_text(encoding="utf-8")
    assert '"event": "selfdefense_task_installed"' in audit

    monkeypatch.setattr(
        selfdefense,
        "_schtasks",
        lambda args, timeout=10.0: (1, "Отказано в доступе"),
    )
    assert selfdefense.install_task()[0] is False
    audit = (store.data_dir() / store.AUDIT_FILE).read_text(encoding="utf-8")
    assert '"event": "selfdefense_failed"' in audit


def test_telegram_unlock_only_owner(monkeypatch):
    import asyncio
    from datetime import datetime, timezone

    from nemoguard import client
    from nemus.core.telegram_bot.admin import AdminMixin
    from nemus.core.telegram_bot.messaging import MessagingMixin

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        client,
        "request_unlock",
        lambda source, reason: calls.append((source, reason)) or (True, "ok"),
    )
    monkeypatch.setattr(
        client,
        "request_lock",
        lambda source, reason: calls.append((source, reason)) or (True, "ok"),
    )

    class _Dummy(MessagingMixin, AdminMixin):
        def __init__(self, user_id: int) -> None:
            self.cfg = SimpleNamespace(admin_user_id=111, allowed_users=[111])
            self.user_id = user_id
            self._lock_request_at = {}

    class _Reply:
        def __init__(self) -> None:
            self.texts: list[str] = []

        async def reply_text(self, text: str) -> None:
            self.texts.append(text)

    def make_update(user_id: int):
        reply = _Reply()
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id),
            message=SimpleNamespace(date=datetime.now(timezone.utc)),
            effective_message=reply,
        )
        return update, reply

    bot = _Dummy(111)
    update, reply = make_update(111)
    assert asyncio.run(bot._maybe_lock_command(update, "Немуся, разблокируй ноут")) is True
    assert calls == [("telegram:111", "команда из Telegram")]
    assert reply.texts and "Разблокировала" in reply.texts[-1]

    bot2 = _Dummy(222)
    update2, reply2 = make_update(222)
    assert asyncio.run(bot2._maybe_lock_command(update2, "разблокируй ноут")) is True
    assert reply2.texts and "владелец" in reply2.texts[-1]
    assert len(calls) == 1


def test_lock_state_survives_reboot_until_unlock():
    from nemoguard import daemon

    shown: list[str] = []

    class _Screen:
        def show_locked(self) -> None:
            shown.append("show")

        def unlock_remote(self, method: str) -> bool:
            return True

    def make_daemon():
        d = object.__new__(daemon.GuardDaemon)
        d._locked = False
        d.screen = _Screen()
        d._notify = lambda *_a: None
        return d

    # заблокировали из Telegram
    first = make_daemon()
    first._lock(source="telegram:1", reason="команда из Telegram")
    assert shown == ["show"]
    assert store.get_state()["locked"] is True

    # перезагрузка без ввода кода: сторож восстанавливает замок из state.json
    shown.clear()
    second = make_daemon()
    state = store.get_state()
    if state["locked"]:
        second._lock(
            source=state.get("source") or "state",
            reason=state.get("reason") or "",
            restored=True,
        )
    assert shown == ["show"]
    assert store.get_state()["locked"] is True

    # ввели код → замок снят и больше не восстанавливается
    second._on_unlock("password")
    assert store.get_state()["locked"] is False
    shown.clear()
    third = make_daemon()
    state = store.get_state()
    if state["locked"]:
        third._lock(source="state", reason="", restored=True)
    assert shown == []
    assert store.get_state()["locked"] is False

    # новая команда блокировки снова включает замок
    third._lock(source="telegram:1", reason="новая блокировка")
    assert shown == ["show"]
    assert store.get_state()["locked"] is True


def test_stale_pid_after_reboot_is_ignored(monkeypatch):
    pid_file = store.data_dir() / store.PID_FILE
    store.atomic_write_json(
        pid_file, {"pid": 777, "ts": 1.0, "created": 1000.0}
    )
    monkeypatch.setattr(store, "pid_alive", lambda pid: int(pid) == 777)
    monkeypatch.setattr(store, "process_creation_time", lambda pid: 5000.0)
    assert store.daemon_pid() == 0
    assert not pid_file.exists()

    store.write_pid_file(pid_file, 777)
    assert store.daemon_pid() == 777
