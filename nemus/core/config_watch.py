"""Общая горячая перезагрузка config.yaml для GUI и Telegram-демона.

GUI и демон — разные процессы, но файл настроек один. Каждый следит за его
mtime и применяет изменения на месте (см. ``config.reload_config``), поэтому
переключатель, сохранённый в любом месте, работает без перезапуска.

Модуль намеренно не зависит от Qt и Telegram.
"""

from __future__ import annotations

from pathlib import Path

from nemus.config import CONFIG_DIR, Config, reload_config

#: стандартный файл, в который пишет ``save_config``
CONFIG_PATH = CONFIG_DIR / "config.yaml"
#: как часто проверять изменения, секунды
WATCH_SECONDS = 5.0


def config_stamp(path: Path | None = None) -> tuple[int, int]:
    """Отпечаток файла: время изменения и размер (0, 0) — файла нет."""
    try:
        stat = (path or CONFIG_PATH).stat()
    except OSError:
        return (0, 0)
    return (int(stat.st_mtime_ns), stat.st_size)


def reload_if_changed(
    target: Config,
    stamp: tuple[int, int],
    path: Path | None = None,
) -> tuple[list[str], tuple[int, int]]:
    """Перечитывает файл, если отпечаток изменился.

    Возвращает ``(изменённые поля, новый отпечаток)``. Ошибку разбора YAML
    пробрасывает наверх: вызывающий решает, когда сдвигать отпечаток, чтобы
    повторная попытка прочитала полузаписанный файл.
    """
    fresh = config_stamp(path)
    if fresh == stamp or fresh == (0, 0):
        return [], stamp
    changed = reload_config(target, path)
    return changed, fresh
