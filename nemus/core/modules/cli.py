"""CLI модулей: ``python -m nemus --modules <action>``.

``start`` держит модуль в текущем процессе до Ctrl+C. ``stop`` завершает
процесс по ``data/module.pid``, ``install`` ставит зависимости модуля,
``logs`` показывает worker.log.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import psutil
import yaml

from nemus.config import (
    CONFIG_DIR,
    Config,
    ModuleItemConfig,
    load_config,
    relativize_paths,
)
from nemus.core.modules.manager import ModuleManager
from nemus.core.modules.manifest import ModuleManifest, load_manifest
from nemus.core.modules.transport import build_worker_env
from nemus.core.tools.registry import ToolRegistry
from nemus.utils.logger import setup_logging


def _module_dir(config: Config, module_id: str) -> Path:
    """Папка модуля по id из манифеста (имя папки может отличаться)."""
    root = Path(config.modules.dir)
    direct = root / module_id
    if (direct / "module.yaml").exists():
        return direct
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            try:
                if load_manifest(child).id == module_id:
                    return child
            except Exception:  # noqa: BLE001
                continue
    return direct


def _manager(config: Config) -> ModuleManager:
    return ModuleManager(config, ToolRegistry())


def _save_config(config: Config, path: Path | None) -> Path:
    target = path or (CONFIG_DIR / "config.yaml")
    copy = config.model_copy(deep=True)
    relativize_paths(copy)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8") as fh:
        yaml.safe_dump(
            copy.model_dump(), fh, allow_unicode=True, sort_keys=False
        )
    return target


def _cmd_list(config: Config) -> int:
    manager = _manager(config)
    rows = manager.status()
    if not rows:
        print(f"Модулей нет: {Path(config.modules.dir)}")
        return 0
    print(f"{'id':<16} {'on':<3} {'state':<12} {'version':<9} tools")
    for row in rows:
        print(
            f"{row['id']:<16} "
            f"{'yes' if row['enabled'] else 'no':<3} "
            f"{row['state']:<12} "
            f"{row['version']:<9} "
            f"{len(row['tools'])}"
        )
    return 0


def _cmd_status(config: Config, module_id: str | None) -> int:
    manager = _manager(config)
    rows = manager.status()
    if module_id is not None:
        rows = [row for row in rows if row["id"] == module_id]
        if not rows:
            print(f"Модуль {module_id!r} не найден в {config.modules.dir}")
            return 1
    if not rows:
        print("Модулей нет.")
        return 0
    for row in rows:
        print(f"Модуль: {row['id']} ({row['name']}) {row['version']}")
        print(f"  enabled: {row['enabled']}")
        print(f"  state:   {row['state']}")
        if row["pid"]:
            print(f"  pid:     {row['pid']}")
        if row["error"]:
            print(f"  error:   {row['error']}")
        print(f"  tools:   {', '.join(row['tools']) or '—'}")
        if row["events"]:
            print(f"  events:  {', '.join(row['events'])}")
    return 0


def _check_manifest(module_dir: Path) -> tuple[ModuleManifest | None, list[str]]:
    try:
        manifest = load_manifest(module_dir)
    except Exception as exc:  # noqa: BLE001
        return None, [str(exc)]
    runtime = manifest.runtime
    problems: list[str] = []
    if runtime.type == "in_process":
        if not (module_dir / "entry.py").exists():
            problems.append("entry.py не найден")
        return manifest, problems

    if manifest.transport.type != "stdio-jsonrpc":
        problems.append(
            f"транспорт {manifest.transport.type!r} не поддерживается "
            "(пока только stdio-jsonrpc)"
        )
    cwd = module_dir / runtime.cwd if runtime.cwd else module_dir
    if runtime.type == "python_worker":
        python = Path(runtime.python) if runtime.python else Path(sys.executable)
        if not python.is_absolute():
            python = module_dir / python
        if not python.exists():
            problems.append(f"python не найден: {python}")
        script = runtime.command[0] if runtime.command else ""
        if script:
            target = Path(script)
            if not target.is_absolute():
                target = cwd / target
            if not target.exists():
                problems.append(f"скрипт воркера не найден: {target}")
    elif runtime.command:
        executable = runtime.command[0]
        local = Path(executable)
        if not local.is_absolute():
            local = cwd / local
        if shutil.which(executable) is None and not local.exists():
            problems.append(f"команда не найдена: {executable}")
        package = cwd / "package.json"
        if package.exists() and not (cwd / "node_modules").is_dir():
            problems.append(
                "зависимости Node не установлены: --modules install <id>"
            )
    return manifest, problems


def _cmd_check(config: Config, module_id: str) -> int:
    module_dir = _module_dir(config, module_id)
    manifest, problems = _check_manifest(module_dir)
    if manifest is None:
        print(f"{module_id}: манифест невалиден")
        for problem in problems:
            print(f"  FAIL: {problem}")
        return 1
    print(f"{manifest.id} {manifest.version} ({manifest.runtime.type})")
    print(f"  tools:  {', '.join(sorted(manifest.tool_names())) or '—'}")
    print(
        f"  events: {', '.join(event.name for event in manifest.events) or '—'}"
    )
    if manifest.runtime.install_command:
        print(f"  install: {' '.join(manifest.runtime.install_command)}")
    if manifest.runtime.requires:
        print(f"  requires: {', '.join(manifest.runtime.requires)}")
    if problems:
        for problem in problems:
            print(f"  FAIL: {problem}")
        return 1
    print("  OK")
    return 0


def _cmd_info(config: Config, module_id: str) -> int:
    module_dir = _module_dir(config, module_id)
    manifest, problems = _check_manifest(module_dir)
    if manifest is None:
        print(f"{module_id}: {problems[0] if problems else 'не найден'}")
        return 1
    item = config.modules.items.get(module_id)
    print(f"{manifest.id} — {manifest.name} {manifest.version}")
    if manifest.description:
        print(manifest.description)
    print(f"  dir:      {module_dir}")
    print(f"  runtime:  {manifest.runtime.type}")
    print(f"  command:  {' '.join(manifest.runtime.command) or '—'}")
    print(f"  transport:{manifest.transport.type}")
    print(f"  enabled:  {bool(item and item.enabled)}")
    print(f"  auto:     {item.auto_start if item else 'manifest'}")
    print(f"  tools:    {', '.join(sorted(manifest.tool_names())) or '—'}")
    print(
        f"  events:   {', '.join(event.name for event in manifest.events) or '—'}"
    )
    if manifest.runtime.requires:
        print(f"  requires: {', '.join(manifest.runtime.requires)}")
    if problems:
        print("  problems:")
        for problem in problems:
            print(f"    - {problem}")
    return 0 if not problems else 1


def _set_enabled(
    config: Config, module_id: str, enabled: bool, path: Path | None
) -> int:
    module_dir = _module_dir(config, module_id)
    if not (module_dir / "module.yaml").exists():
        print(f"Модуль {module_id!r} не найден: {module_dir}")
        return 1
    item = config.modules.items.get(module_id)
    if item is None:
        item = ModuleItemConfig()
        config.modules.items[module_id] = item
    item.enabled = enabled
    target = _save_config(config, path)
    print(
        f"Модуль {module_id}: {'включён' if enabled else 'выключен'}; "
        f"конфиг сохранён в {target}"
    )
    return 0


def _cmd_install(config: Config, module_id: str) -> int:
    module_dir = _module_dir(config, module_id)
    manifest, problems = _check_manifest(module_dir)
    if manifest is None:
        print(f"{module_id}: {problems[0] if problems else 'не найден'}")
        return 1
    command = manifest.runtime.install_command
    if not command:
        print(f"Модуль {module_id}: install_command не задан.")
        return 0
    cwd = module_dir / manifest.runtime.cwd if manifest.runtime.cwd else module_dir
    print(f"Устанавливаю зависимости: {' '.join(command)}")
    try:
        completed = subprocess.run(
            command,
            cwd=str(cwd),
            env=build_worker_env(manifest.runtime.env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=900,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"Установка не удалась: {exc}")
        return 1
    output = (completed.stdout or "") + (completed.stderr or "")
    if output.strip():
        print(output.strip()[-4000:])
    if completed.returncode != 0:
        print(f"Установка завершилась с кодом {completed.returncode}.")
        return 1
    print("Готово.")
    return 0


def _cmd_start(config: Config, module_id: str) -> int:
    module_dir = _module_dir(config, module_id)
    if not module_dir.is_dir():
        print(f"Модуль {module_id!r} не найден: {module_dir}")
        return 1
    item = config.modules.items.get(module_id)
    if item is None:
        item = ModuleItemConfig()
        config.modules.items[module_id] = item
    item.enabled = True
    item.auto_start = True
    config.modules.enabled = True

    manager = _manager(config)
    manager.apply_config(config)
    if not manager.start(module_id):
        row = next(
            (row for row in manager.status() if row["id"] == module_id), {}
        )
        print(f"Модуль {module_id}: не запустился — {row.get('error') or '?'}")
        manager.close()
        return 1
    row = next((row for row in manager.status() if row["id"] == module_id), {})
    pid = f", pid={row['pid']}" if row.get("pid") else ""
    print(f"Модуль {module_id}: {row.get('state')}{pid}")
    print("Ctrl+C — остановить.")
    last_state = row.get("state")
    try:
        while True:
            time.sleep(1.0)
            row = next(
                (row for row in manager.status() if row["id"] == module_id), {}
            )
            state = row.get("state")
            if state != last_state:
                print(f"Модуль {module_id}: {state}")
                last_state = state
            if state == "failed":
                print(f"Модуль {module_id}: {row.get('error') or 'failed'}")
                return 1
    except KeyboardInterrupt:
        print("\nОстанавливаю…")
        return 0
    finally:
        manager.close()


def _stop_pid(config: Config, module_id: str) -> int:
    module_dir = _module_dir(config, module_id)
    pid_file = module_dir / "data" / "module.pid"
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        print(
            f"Модуль {module_id}: нет pid-файла {pid_file}. "
            "Он не запущен этим CLI или уже остановлен."
        )
        return 1

    try:
        process = psutil.Process(pid)
    except psutil.NoSuchProcess:
        pid_file.unlink(missing_ok=True)
        print(f"Модуль {module_id}: процесс {pid} уже завершён.")
        return 0

    try:
        cmdline = " ".join(process.cmdline())
    except (psutil.Error, OSError):
        cmdline = ""
    manifest, _problems = _check_manifest(module_dir)
    needles = [str(module_dir)]
    if manifest is not None:
        needles.extend(manifest.runtime.command)
    if not any(needle and needle in cmdline for needle in needles):
        print(
            f"PID {pid} не похож на процесс модуля {module_id!r} — "
            "останавливаю вручную."
        )
        return 1

    try:
        process.terminate()
        try:
            process.wait(timeout=5.0)
        except psutil.TimeoutExpired:
            process.kill()
            process.wait(timeout=3.0)
    except psutil.Error as exc:
        print(f"Модуль {module_id}: не удалось остановить pid {pid}: {exc}")
        return 1
    pid_file.unlink(missing_ok=True)
    print(f"Модуль {module_id}: остановлен (pid {pid}).")
    return 0


def _cmd_stop(config: Config, module_id: str) -> int:
    return _stop_pid(config, module_id)


def _cmd_restart(config: Config, module_id: str) -> int:
    pid_file = _module_dir(config, module_id) / "data" / "module.pid"
    if pid_file.exists():
        _stop_pid(config, module_id)
    return _cmd_start(config, module_id)


def _cmd_logs(config: Config, module_id: str, tail: int) -> int:
    path = _module_dir(config, module_id) / "data" / "worker.log"
    if not path.exists():
        print(f"Лог не найден: {path}")
        return 1
    try:
        lines = path.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines()
    except OSError as exc:
        print(f"Не удалось прочитать лог: {exc}")
        return 1
    count = max(1, min(int(tail), 2000))
    print("\n".join(lines[-count:]))
    return 0


def main(argv: list[str] | None = None) -> int:
    """Точка входа ``--modules``; возвращает код выхода."""
    parser = argparse.ArgumentParser(
        prog="python -m nemus --modules",
        description="Список, статус, проверка, установка и запуск модулей.",
    )
    parser.add_argument(
        "action",
        choices=[
            "list",
            "status",
            "info",
            "check",
            "enable",
            "disable",
            "install",
            "start",
            "stop",
            "restart",
            "logs",
        ],
    )
    parser.add_argument("module_id", nargs="?")
    parser.add_argument(
        "--config", type=Path, default=None, help="путь к config.yaml"
    )
    parser.add_argument(
        "--tail", type=int, default=100, help="строк лога для logs"
    )
    args = parser.parse_args(argv)
    needed = {
        "info",
        "check",
        "enable",
        "disable",
        "install",
        "start",
        "stop",
        "restart",
        "logs",
    }
    if args.action in needed and not args.module_id:
        parser.error(f"для {args.action} нужен module_id")

    try:
        config = load_config(args.config)
    except Exception as exc:  # noqa: BLE001
        print(f"Не удалось загрузить конфиг: {exc}")
        return 2
    setup_logging(config.logging.level, config.logging.file)

    actions: dict[str, Any] = {
        "list": lambda: _cmd_list(config),
        "status": lambda: _cmd_status(config, args.module_id),
        "info": lambda: _cmd_info(config, str(args.module_id)),
        "check": lambda: _cmd_check(config, str(args.module_id)),
        "enable": lambda: _set_enabled(
            config, str(args.module_id), True, args.config
        ),
        "disable": lambda: _set_enabled(
            config, str(args.module_id), False, args.config
        ),
        "install": lambda: _cmd_install(config, str(args.module_id)),
        "start": lambda: _cmd_start(config, str(args.module_id)),
        "stop": lambda: _cmd_stop(config, str(args.module_id)),
        "restart": lambda: _cmd_restart(config, str(args.module_id)),
        "logs": lambda: _cmd_logs(config, str(args.module_id), args.tail),
    }
    return int(actions[args.action]())


__all__ = ["main"]
