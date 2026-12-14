"""Диагностика сборки: почему не работает компонент, воркер или обновление.

Проверки намеренно не бросают исключений: если PowerShell недоступен или
модуль не установлен, строка помечается «пропущено», а не роняет отчёт.
Отчёт читается человеком: статус, что именно не так и что с этим делать.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nemus import __version__
from nemus.config import PROJECT_ROOT
from nemus.core.bootstrap import SAMPLE_NAME, STATE_NAME, is_frozen
from nemus.utils.logger import logger

OK = "ok"
WARN = "warn"
FAIL = "fail"
SKIP = "skip"

_CREATE_NO_WINDOW = 0x08000000


@dataclass(frozen=True)
class Check:
    """Один пункт отчёта."""

    title: str
    status: str = OK
    detail: str = ""
    hint: str = ""


@dataclass
class Report:
    """Набор проверок для окна диагностики."""

    checks: list[Check] = field(default_factory=list)
    root: str = ""

    def add(self, check: Check) -> None:
        self.checks.append(check)

    def count(self, status: str) -> int:
        return sum(1 for item in self.checks if item.status == status)

    @property
    def failed(self) -> bool:
        return self.count(FAIL) > 0

    def render(self) -> str:
        """Текст отчёта: его видно в диалоге и копируют в поддержку."""
        build = "сборка exe" if is_frozen() else "запуск из исходников"
        lines = [
            f"Немуся v{__version__} · {build}",
            f"Папка: {self.root}",
            "",
        ]
        marks = {OK: "[ OK ]", WARN: "[WARN]", FAIL: "[FAIL]", SKIP: "[ -- ]"}
        for item in self.checks:
            head = f"{marks.get(item.status, '[????]')} {item.title}"
            if item.detail:
                head += f": {item.detail}"
            lines.append(head)
            if item.hint:
                lines.append(f"       → {item.hint}")
        lines.append("")
        lines.append(
            f"Итог: ошибок {self.count(FAIL)}, предупреждений {self.count(WARN)}, "
            f"пропущено {self.count(SKIP)}."
        )
        return "\n".join(lines)


def _tail(path: Path, lines: int = 40) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def _powershell(script: str, timeout: float = 10.0) -> tuple[int, str]:
    """Запускает локальный PowerShell без окна; на других ОС — никак."""
    if not sys.platform.startswith("win"):
        return 130, ""
    try:
        done = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return 131, ""
    raw = (done.stdout or b"") + (done.stderr or b"")
    return done.returncode, raw.decode("utf-8", errors="replace").strip()


def has_zone_identifier(path: Path) -> bool:
    """Есть ли у файла метка «скачано из интернета» (SmartScreen/MOTW)."""
    if not sys.platform.startswith("win") or not path.is_file():
        return False
    try:
        with open(f"{path}:Zone.Identifier", encoding="utf-8", errors="replace") as fh:
            return "ZoneId" in fh.read()
    except OSError:
        return False


def _resource_roots() -> list[Path]:
    roots = [Path(__file__).resolve().parent.parent]
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        roots.append(Path(meipass))
    return roots


def check_build(report: Report, root: Path) -> None:
    exe = Path(sys.executable).resolve() if is_frozen() else Path(sys.argv[0])
    report.add(Check("Версия", detail=f"{__version__} · {exe}"))
    state = root / "data" / STATE_NAME
    if state.is_file():
        try:
            data = json.loads(state.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if isinstance(data, dict) and data:
            report.add(
                Check(
                    "Установка",
                    detail=(
                        f"версия {data.get('app_version') or '?'}, "
                        f"обновлено {data.get('updated_at') or '?'}"
                    ),
                )
            )
    else:
        report.add(
            Check(
                "Установка",
                WARN,
                "нет data/install.json",
                "первый запуск: файл появится сам",
            )
        )

    sample = root / "config" / SAMPLE_NAME
    if not sample.is_file() and not (root / SAMPLE_NAME).is_file():
        report.add(
            Check(
                "Пример конфига",
                WARN,
                "config.example.yaml не найден",
                "он едет рядом с exe; без него новая установка начинается с "
                "встроенных значений",
            )
        )

    writable = root / "data" / ".write-test"
    try:
        writable.parent.mkdir(parents=True, exist_ok=True)
        writable.write_text("ok", encoding="utf-8")
        writable.unlink()
    except OSError as exc:
        report.add(
            Check(
                "Запись данных",
                FAIL,
                f"{root / 'data'}: {exc}",
                "папка только для чтения или защищена антивирусом: перенеси "
                "Немусю в папку пользователя",
            )
        )
    else:
        report.add(Check("Запись данных", detail="data/ доступна на запись"))


def check_smartscreen(report: Report, root: Path) -> None:
    targets: list[Path] = []
    if is_frozen():
        targets.append(Path(sys.executable).resolve())
    for base in _resource_roots():
        targets.append(base / "voice" / "_rnnoise" / "rnnoise.dll")
    modules = root / "modules"
    if modules.is_dir():
        targets.extend(modules.glob("*/worker.*"))

    blocked = [path for path in targets if has_zone_identifier(path)]
    if blocked:
        names = ", ".join(path.name for path in blocked[:4])
        report.add(
            Check(
                "SmartScreen",
                WARN,
                f"метка загрузки у {names}",
                "правый клик по файлу → Свойства → «Разблокировать», иначе "
                "Windows может молча не запускать воркеры",
            )
        )
    elif sys.platform.startswith("win"):
        report.add(Check("SmartScreen", detail="меток «скачано из интернета» нет"))
    else:
        report.add(Check("SmartScreen", SKIP, "только Windows"))


def check_defender(report: Report, root: Path) -> None:
    if not sys.platform.startswith("win"):
        report.add(Check("Антивирус", SKIP, "только Windows"))
        return
    script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "Get-MpThreatDetection | Sort-Object -Property InitialDetectionTime "
        "-Descending | Select-Object -First 5 | ForEach-Object { "
        '"$($_.InitialDetectionTime)|$($_.ThreatName)|$($_.Resources -join ";")" }'
    )
    code, text = _powershell(script)
    if code != 0:
        report.add(
            Check(
                "Антивирус",
                SKIP,
                "Windows Defender не отвечает",
                "проверь вручную: Безопасность Windows → Журнал защиты",
            )
        )
        return
    if not text:
        report.add(Check("Антивирус", detail="Defender не находил угроз"))
        return
    marker = str(root).casefold()
    relevant = [
        line for line in text.splitlines() if marker in line.casefold() or "nemes" in line.casefold()
    ]
    if relevant:
        report.add(
            Check(
                "Антивирус",
                FAIL,
                relevant[0][:200],
                "Defender удалил или заблокировал файл Немуси: восстанови из "
                "карантина (Безопасность Windows → Защита от вирусов → Журнал "
                "защиты) и добавь папку в исключения, затем распакуй сборку заново",
            )
        )
    else:
        report.add(
            Check(
                "Антивирус",
                WARN,
                "в журнале Defender есть обнаружения, но не в папке Немуси",
                "если воркер не стартует, проверь карантин по имени файла",
            )
        )


def _find_module_dir(base: Path, module_id: str) -> Path | None:
    direct = base / module_id
    if (direct / "module.yaml").is_file():
        return direct
    if not base.is_dir():
        return None
    for child in sorted(base.iterdir()):
        if not child.is_dir() or not (child / "module.yaml").is_file():
            continue
        try:
            from nemus.core.modules.manifest import load_manifest

            if load_manifest(child).id == module_id:
                return child
        except Exception:  # noqa: BLE001
            continue
    return None


def check_modules(report: Report, root: Path, config: Any = None) -> None:
    items = getattr(getattr(config, "modules", None), "items", {}) or {}
    enabled = bool(getattr(getattr(config, "modules", None), "enabled", False))
    if not enabled:
        report.add(Check("Модули", SKIP, "выключены в конфиге"))
        return
    base = Path(getattr(config.modules, "dir", root / "modules"))
    if not base.is_absolute():
        base = root / base
    wanted = {key: value for key, value in items.items() if getattr(value, "enabled", False)}
    if not wanted:
        report.add(Check("Модули", detail="ни один модуль не включён"))
        return

    for module_id in sorted(wanted):
        folder = _find_module_dir(base, module_id)
        if folder is None:
            report.add(
                Check(
                    f"Модуль {module_id}",
                    FAIL,
                    f"папка не найдена в {base}",
                    "модуль включён в config.yaml, но его файлов нет: распакуй "
                    "папку modules/ рядом с exe или выключи модуль",
                )
            )
            continue
        try:
            from nemus.core.modules.manifest import load_manifest

            manifest = load_manifest(folder)
        except Exception as exc:  # noqa: BLE001
            report.add(
                Check(
                    f"Модуль {module_id}",
                    FAIL,
                    f"module.yaml не читается: {exc}",
                    "файл повреждён или это не модуль Немуси",
                )
            )
            continue

        command = list(getattr(manifest.runtime, "command", []) or [])
        worker = folder / command[-1] if command else None
        if worker is not None and not worker.is_file():
            report.add(
                Check(
                    f"Модуль {module_id}",
                    FAIL,
                    f"нет файла воркера {worker.name}",
                    "сборка распакована не полностью или антивирус удалил файл",
                )
            )
            continue

        runtime = command[0] if command else ""
        if runtime in {"node", "node.exe"} and shutil.which("node") is None:
            report.add(
                Check(
                    f"Модуль {module_id}",
                    FAIL,
                    "Node.js не найден в PATH",
                    "поставь Node.js 18+ и перезапусти Немусю",
                )
            )
            continue

        log = _tail(folder / "data" / "worker.log")
        if log and ("Traceback" in log or "Error" in log):
            last = next(
                (line for line in reversed(log.splitlines()) if line.strip()), ""
            )
            report.add(
                Check(
                    f"Модуль {module_id}",
                    WARN,
                    f"в логе ошибка: {last[:160]}",
                    f"полный лог: {folder / 'data' / 'worker.log'}",
                )
            )
        else:
            report.add(Check(f"Модуль {module_id}", detail="файлы на месте"))


def check_tools(report: Report) -> None:
    rnnoise = next(
        (
            base / "voice" / "_rnnoise" / "rnnoise.dll"
            for base in _resource_roots()
            if (base / "voice" / "_rnnoise" / "rnnoise.dll").is_file()
        ),
        None,
    )
    if rnnoise is None:
        report.add(
            Check(
                "Шумодав",
                WARN,
                "rnnoise.dll не найден",
                "шумы будут давиться встроенным фильтром; переустанови сборку, "
                "если нужен RNNoise",
            )
        )
    else:
        report.add(Check("Шумодав", detail="rnnoise.dll на месте"))

    ffmpeg = shutil.which("ffmpeg")
    report.add(
        Check(
            "ffmpeg",
            detail=f"{ffmpeg}" if ffmpeg else "не найден в PATH",
            status=OK if ffmpeg else WARN,
            hint="" if ffmpeg else "видео и кружки не соберутся без ffmpeg",
        )
    )


def build_report(
    config: Any = None, root: Path | None = None, *, fast: bool = False
) -> Report:
    """Собирает отчёт; ``fast`` пропускает медленные проверки (PowerShell)."""
    base = Path(root or PROJECT_ROOT)
    report = Report(root=str(base))
    try:
        check_build(report, base)
        if not fast:
            check_smartscreen(report, base)
            check_defender(report, base)
        check_modules(report, base, config)
        check_tools(report)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Диагностика не собралась")
        report.add(Check("Диагностика", FAIL, f"внутренняя ошибка: {exc}"))
    return report


def log_startup_warnings(config: Any = None) -> None:
    """Пишет в лог только проблемы: не засоряет журнал на каждом запуске."""
    report = build_report(config, fast=True)
    for item in report.checks:
        if item.status in (FAIL, WARN):
            line = f"Диагностика: {item.title} — {item.detail}"
            if item.hint:
                line += f" ({item.hint})"
            (logger.warning if item.status == FAIL else logger.info)(line)


__all__ = [
    "Check",
    "FAIL",
    "OK",
    "Report",
    "SKIP",
    "WARN",
    "build_report",
    "check_defender",
    "check_modules",
    "check_smartscreen",
    "has_zone_identifier",
    "log_startup_warnings",
]
