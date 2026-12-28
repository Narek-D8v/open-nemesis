"""CLI NemoGuard: ``python -m nemoguard <команда>``."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import time

from . import auth, client, qr, store, totp

_NO_CONSOLE_HINT = (
    "Не получилось прочитать ввод с клавиатуры. Запусти в обычном окне "
    "CMD или PowerShell: venv\\Scripts\\python.exe -m nemoguard check "
    "(не pythonw.exe и не из фонового запуска)."
)


def _read_clipboard() -> str:
    """Текст из буфера обмена Windows (через ctypes, без новых библиотек)."""
    if os.name != "nt":
        return ""
    try:
        import ctypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        user32.GetClipboardData.restype = ctypes.c_void_p
        if not user32.OpenClipboard(None):
            return ""
        try:
            handle = user32.GetClipboardData(13)  # CF_UNICODETEXT
            if not handle:
                return ""
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                return str(ctypes.wstring_at(ptr))
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()
    except Exception:  # noqa: BLE001
        return ""


def _prompt_secret(prompt: str) -> str:
    """Скрытый ввод пароля со звёздочками; Ctrl+V вставляет из буфера."""
    if os.name != "nt":
        return getpass.getpass(prompt)
    import msvcrt

    sys.stdout.write(prompt)
    sys.stdout.flush()
    chars: list[str] = []
    while True:
        ch = msvcrt.getwch()
        if ch in ("\r", "\n"):
            sys.stdout.write("\n")
            sys.stdout.flush()
            break
        if ch == "\x03":  # Ctrl+C
            raise KeyboardInterrupt
        if ch == "\x08":  # Backspace
            if chars:
                chars.pop()
                sys.stdout.write("\b \b")
                sys.stdout.flush()
            continue
        if ch == "\x16":  # Ctrl+V — вставка из буфера
            pasted = _read_clipboard().replace("\r", "").replace("\n", "\t")
            for char in pasted:
                if char in ("\t", "\x00"):
                    continue
                chars.append(char)
                sys.stdout.write("*")
            sys.stdout.flush()
            continue
        if ch in ("\x00", "\xe0"):  # служебная клавиша
            msvcrt.getwch()
            continue
        chars.append(ch)
        sys.stdout.write("*")
        sys.stdout.flush()
    return "".join(chars)


def _cmd_set_password(args: argparse.Namespace) -> int:
    while True:
        first = _prompt_secret("Новый пароль NemoGuard: ")
        if len(first.strip()) < auth.MIN_PASSWORD_LEN:
            print(f"Пароль слишком короткий: нужно минимум {auth.MIN_PASSWORD_LEN} символа.")
            continue
        second = _prompt_secret("Повтори пароль: ")
        if first != second:
            print("Пароли не совпали. Попробуй ещё раз.")
            continue
        break
    keep_totp = bool(getattr(args, "keep_totp", False))
    result = auth.prepare_setup(first, keep_totp=keep_totp)
    recovery = result["recovery"]
    totp_secret = result["totp_secret"]
    kept = keep_totp and result["totp_secret"] == auth.totp_secret()
    print()
    if kept:
        print(
            "Ключ Google Authenticator не меняется — подтверди текущий код "
            "из приложения:"
        )
    else:
        print("Google Authenticator обязателен — добавь аккаунт и подтверди его код:")
        print(f"  ключ:  {totp.pretty_secret(totp_secret)}")
        qr_path = _save_qr(totp.provisioning_uri(totp_secret))
        if qr_path:
            print(f"  QR:    {qr_path}")
    while True:
        code = input("6-значный код из Google Authenticator: ").strip()
        try:
            auth.confirm_setup(code)
        except ValueError as exc:
            print(f"{exc} Попробуй ещё раз.")
            continue
        break
    print()
    print("Пароль NemoGuard задан" + (" (ключ Google Authenticator сохранён)." if kept else "."))
    print(f"Код восстановления (показывается один раз, сохрани его): {recovery}")
    print()
    print("На экране блокировки введи пароль или 6-значный код из приложения (любой один).")
    print("Ключ можно повторить: python -m nemoguard totp")
    try:
        from . import autostart

        if autostart.install():
            print("Автозапуск при входе в Windows включён.")
    except Exception:  # noqa: BLE001
        pass
    print()
    print("Важно:")
    print("- NemoGuard — защита от любопытного взгляда, а не замена пароля Windows.")
    print("- Ctrl+Alt+Del, Диспетчер задач и перезагрузка его обходят.")
    print("- Хочешь настоящую защиту — задай пароль Windows и включи BitLocker.")
    print("- Экран блокируется командой «заблокируй ноут» в Telegram или:")
    print("  python -m nemoguard lock")
    return 0


def _cmd_totp(args: argparse.Namespace) -> int:
    if not auth.is_configured():
        print("NemoGuard не настроен: сначала python -m nemoguard set-password")
        return 1
    secret = auth.totp_secret()
    if not secret:
        print("Для этого пароля Google Authenticator не задан — перезадай пароль:")
        print("python -m nemoguard set-password")
        return 1
    print("Ключ Google Authenticator:")
    print(f"  {totp.pretty_secret(secret)}")
    qr_path = "" if getattr(args, "no_qr", False) else _save_qr(totp.provisioning_uri(secret))
    if qr_path:
        print(f"QR-код для сканирования: {qr_path}")
    print(f"Код сейчас: {totp.code_at(secret, int(time.time() // totp.PERIOD))}")
    return 0


def _cmd_check(_args: argparse.Namespace) -> int:
    """Проверка факторов; состояние не меняется, попытка пишется в аудит.

    Ни пароль, ни код, ни секрет не печатаются и никуда не сохраняются —
    только булевы ответы по каждому фактору.
    """
    if not auth.is_configured():
        print("NemoGuard не настроен: сначала python -m nemoguard set-password")
        return 1
    print("Пароль не попадёт в экран, лог и историю; при вводе видны звёздочки.")
    try:
        password = _prompt_secret("Пароль или код восстановления: ")
        code = input("Код Google Authenticator (можно оставить пустым): ").strip()
    except (EOFError, KeyboardInterrupt, OSError):
        print()
        print(_NO_CONSOLE_HINT)
        return 1
    details = auth.check_unlock_details(password, code)
    store.audit(
        "check",
        password_ok=bool(details["password_ok"]),
        totp_ok=bool(details["totp_ok"]),
        recovery_ok=bool(details["recovery_ok"]),
        method=str(details["method"]),
    )
    if details["recovery_ok"]:
        print("Пароль: вместо пароля принят код восстановления")
    else:
        print(f"Пароль: {'верный' if details['password_ok'] else 'неверный'}")
    print(f"Код Google Authenticator: {'верный' if details['totp_ok'] else 'неверный'}")
    print(f"Код восстановления: {'совпал' if details['recovery_ok'] else 'не совпал'}")
    print("Правило: достаточно пароля ИЛИ кода Google Authenticator (или кода восстановления).")
    print(
        "Итог: "
        + ("экран разблокируется" if details["method"] else "разблокировка не пройдёт")
    )
    return 0


def _save_qr(uri: str) -> str:
    """Кладёт QR-код рядом с данными NemoGuard и возвращает путь."""
    try:
        path = store.ensure_dir() / "totp_qr.png"
        return qr.save_png(uri, str(path))
    except Exception as exc:  # noqa: BLE001
        print(f"  QR не получился: {exc}")
        return ""


def _cmd_run(_args: argparse.Namespace) -> int:
    from . import daemon

    return daemon.run()


def _cmd_lock(_args: argparse.Namespace) -> int:
    ok, message = client.request_lock("cli", "ручная команда")
    print(message)
    return 0 if ok else 1


def _cmd_integrity(args: argparse.Namespace) -> int:
    from . import integrity

    if getattr(args, "update", False):
        count = integrity.update_baseline()
        print(f"Эталон обновлён: {count} файлов.")
        return 0
    events = integrity.check_once()
    if not events:
        print("Файлы не изменялись.")
        return 0
    for event, fields in events:
        name = fields.get("file") or fields.get("count") or ""
        print(f"{event}: {name}")
    return 0


def _cmd_status(_args: argparse.Namespace) -> int:
    info = client.status()
    print(f"Настроен: {'да' if info['configured'] else 'нет'}")
    print(f"Заблокирован: {'да' if info['locked'] else 'нет'}")
    if info["locked_at"]:
        print(f"С момента: {info['locked_at']}")
    print(f"Сторож: {'PID ' + str(info['daemon_pid']) if info['daemon_pid'] else 'не запущен'}")
    print(f"Папка данных: {store.data_dir()}")
    schema = info.get("secret_schema") or {}
    print(
        "Схема секрета: "
        f"version={schema.get('version')}, "
        f"password_keys={','.join(schema.get('password_keys') or []) or '—'}, "
        f"totp={'да' if schema.get('totp_present') else 'нет'}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m nemoguard",
        description="NemoGuard — отдельный экранный замок Немуси.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p_set = sub.add_parser("set-password", help="задать пароль и получить код восстановления")
    p_set.add_argument(
        "--keep-totp",
        action="store_true",
        help="при смене пароля оставить текущий ключ Google Authenticator",
    )
    sub.add_parser("run", help="запустить сторож NemoGuard")
    sub.add_parser("lock", help="заблокировать экран NemoGuard")
    p_totp = sub.add_parser("totp", help="показать ключ Google Authenticator")
    p_totp.add_argument(
        "--no-qr", action="store_true", help="не сохранять QR-код (копию секрета) на диск"
    )
    sub.add_parser("check", help="проверить пароль и код (состояние не меняется, попытка в аудит)")
    p_integrity = sub.add_parser(
        "integrity", help="проверить целостность файлов NemoGuard и hosts"
    )
    p_integrity.add_argument(
        "--update",
        action="store_true",
        help="запомнить текущие файлы как новый эталон",
    )
    sub.add_parser("status", help="показать состояние")
    args = parser.parse_args(argv)
    handlers = {
        "set-password": _cmd_set_password,
        "run": _cmd_run,
        "lock": _cmd_lock,
        "totp": _cmd_totp,
        "check": _cmd_check,
        "integrity": _cmd_integrity,
        "status": _cmd_status,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
