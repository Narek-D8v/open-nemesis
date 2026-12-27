"""CLI NemoGuard: ``python -m nemoguard <команда>``."""

from __future__ import annotations

import argparse
import getpass
import sys
import time

from . import auth, client, qr, store, totp


def _cmd_set_password(_args: argparse.Namespace) -> int:
    while True:
        first = getpass.getpass("Новый пароль NemoGuard: ")
        if len(first.strip()) < auth.MIN_PASSWORD_LEN:
            print(f"Пароль слишком короткий: нужно минимум {auth.MIN_PASSWORD_LEN} символа.")
            continue
        second = getpass.getpass("Повтори пароль: ")
        if first != second:
            print("Пароли не совпали. Попробуй ещё раз.")
            continue
        break
    result = auth.prepare_setup(first)
    recovery = result["recovery"]
    totp_secret = result["totp_secret"]
    print()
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
    print("Пароль NemoGuard задан.")
    print(f"Код восстановления (показывается один раз, сохрани его): {recovery}")
    print()
    print("На экране блокировки вводи пароль и 6-значный код из приложения.")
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


def _cmd_totp(_args: argparse.Namespace) -> int:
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
    qr_path = _save_qr(totp.provisioning_uri(secret))
    if qr_path:
        print(f"QR-код для сканирования: {qr_path}")
    print(f"Код сейчас: {totp.code_at(secret, int(time.time() // totp.PERIOD))}")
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


def _cmd_status(_args: argparse.Namespace) -> int:
    info = client.status()
    print(f"Настроен: {'да' if info['configured'] else 'нет'}")
    print(f"Заблокирован: {'да' if info['locked'] else 'нет'}")
    if info["locked_at"]:
        print(f"С момента: {info['locked_at']}")
    print(f"Сторож: {'PID ' + str(info['daemon_pid']) if info['daemon_pid'] else 'не запущен'}")
    print(f"Папка данных: {store.data_dir()}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m nemoguard",
        description="NemoGuard — отдельный экранный замок Немуси.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("set-password", help="задать пароль и получить код восстановления")
    sub.add_parser("run", help="запустить сторож NemoGuard")
    sub.add_parser("lock", help="заблокировать экран NemoGuard")
    sub.add_parser("totp", help="показать ключ Google Authenticator")
    sub.add_parser("status", help="показать состояние")
    args = parser.parse_args(argv)
    handlers = {
        "set-password": _cmd_set_password,
        "run": _cmd_run,
        "lock": _cmd_lock,
        "totp": _cmd_totp,
        "status": _cmd_status,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
