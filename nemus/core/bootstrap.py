"""Первый запуск и обновление сборки: папки и файлы рядом с ``Nemesis.exe``.

Задача — не трогать пользовательские данные. Обновление exe заменяет только
код; ``config/config.yaml``, ``data/``, ``plugins/`` и ``.agents/skills``
остаются как были. Здесь создаётся только то, чего ещё нет: папки, пример
конфига и запись о версии в ``data/install.json``.
"""

from __future__ import annotations

import json
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from nemus import __version__
from nemus.config import PROJECT_ROOT
from nemus.utils.logger import logger

#: имя примера конфига, который едет рядом со сборкой
SAMPLE_NAME = "config.example.yaml"
#: запись об установке: версия, первый запуск, когда обновлялись
STATE_NAME = "install.json"

#: папки, без которых приложение и инструменты работают хуже
LAYOUT_DIRS: tuple[str, ...] = (
    "config",
    "data",
    "data/workspace",
    "data/models",
    "plugins",
    "modules",
    ".agents/skills",
)

#: миграции по версиям: ключ — версия, с которой обновляемся
#: (пока нет ломающих изменений в формате данных; сюда добавляются шаги)
MIGRATIONS: dict[str, str] = {}


def is_frozen() -> bool:
    """Собранный exe, а не запуск из исходников."""
    return bool(getattr(sys, "frozen", False))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sample_candidates(root: Path) -> list[Path]:
    """Где искать пример конфига: рядом с exe, в config/ и в распакованных данных."""
    roots = [root]
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        roots.append(Path(meipass))
    found: list[Path] = []
    for base in roots:
        found.extend([base / "config" / SAMPLE_NAME, base / SAMPLE_NAME])
    return found


@dataclass
class LayoutResult:
    """Что сделал запуск: видно в логе и в диагностике."""

    first_run: bool = False
    previous_version: str = ""
    created_dirs: list[str] = field(default_factory=list)
    copied_files: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def changed(self) -> bool:
        return bool(self.created_dirs or self.copied_files)

    def summary(self) -> str:
        parts: list[str] = []
        if self.first_run:
            parts.append("первый запуск")
        elif self.previous_version and self.previous_version != __version__:
            parts.append(f"обновление {self.previous_version} → {__version__}")
        if self.created_dirs:
            parts.append(f"создано папок: {len(self.created_dirs)}")
        if self.copied_files:
            parts.append(f"скопировано файлов: {len(self.copied_files)}")
        return ", ".join(parts) or "изменений нет"


def _read_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(path: Path, state: dict) -> None:
    """Пишет состояние атомарно: недописанный JSON хуже отсутствия файла."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    tmp.replace(path)


def ensure_layout(
    root: Path | None = None, *, frozen_only: bool = True
) -> LayoutResult:
    """Достраивает рабочую папку, не перезаписывая ничего пользовательского.

    ``frozen_only`` защищает исходники: при запуске из репозитория нельзя
    подменять ``config/config.yaml`` примером или заводить ``data/``.
    """
    base = Path(root or PROJECT_ROOT)
    result = LayoutResult()
    if frozen_only and not is_frozen():
        result.notes.append("запуск из исходников — раскладка не нужна")
        return result

    base.mkdir(parents=True, exist_ok=True)
    for relative in LAYOUT_DIRS:
        target = base / relative
        if not target.exists():
            try:
                target.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                logger.warning(f"Раскладка: не удалось создать {target}: {exc}")
                continue
            result.created_dirs.append(relative)

    bundle = next((path for path in sample_candidates(base) if path.is_file()), None)
    config_dir = base / "config"
    config_path = config_dir / "config.yaml"
    if bundle is not None:
        reference = config_dir / SAMPLE_NAME
        if not reference.exists():
            try:
                shutil.copy2(bundle, reference)
            except OSError as exc:
                logger.warning(f"Раскладка: пример конфига не скопирован: {exc}")
            else:
                result.copied_files.append(f"config/{SAMPLE_NAME}")
        # первый запуск: пусть будет редактируемый config.yaml, а не только
        # значения по умолчанию в коде. Существующий файл не трогаем никогда.
        if not config_path.exists():
            try:
                shutil.copy2(bundle, config_path)
            except OSError as exc:
                logger.warning(f"Раскладка: config.yaml не создан: {exc}")
            else:
                result.copied_files.append("config/config.yaml")
                result.notes.append(
                    "config/config.yaml создан из примера — впиши свои ключи"
                )

    state_path = base / "data" / STATE_NAME
    state = _read_state(state_path)
    result.previous_version = str(state.get("app_version") or "")
    result.first_run = not state_path.exists()
    if result.first_run:
        result.notes.append("первый запуск: данные создаются с нуля")
    elif result.previous_version and result.previous_version != __version__:
        result.notes.append(
            f"обновление с {result.previous_version} на {__version__}: "
            "конфиг и данные оставлены как есть"
        )
        if result.previous_version in MIGRATIONS:
            result.notes.append(MIGRATIONS[result.previous_version])

    state.update(
        {
            "app_version": __version__,
            "updated_at": _now(),
        }
    )
    state.setdefault("first_install", _now())
    try:
        _write_state(state_path, state)
    except OSError as exc:
        logger.warning(f"Раскладка: не удалось записать {state_path}: {exc}")

    if result.changed() or result.first_run:
        logger.info(f"Раскладка данных: {result.summary()}")
    return result


__all__ = [
    "LAYOUT_DIRS",
    "MIGRATIONS",
    "SAMPLE_NAME",
    "STATE_NAME",
    "LayoutResult",
    "ensure_layout",
    "is_frozen",
    "sample_candidates",
]
