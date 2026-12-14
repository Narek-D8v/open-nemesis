"""Живой тест торрент-загрузки через webtorrent: настоящий файл и прогресс.

Скачивает публичный торрент Creative Commons (The WIRED CD, 53 МБ) и
проверяет, что инструмент возвращает файл, SHA-256 и события прогресса с
реальным общим размером (то, что рисует интерфейс).

Запуск (нужны Node.js и установленный движок, см. README):
    venv\\Scripts\\python.exe scripts\\test_torrent_live.py

Опции:
    --keep      не удалять скачанное после проверки
    --magnet X  проверить другой magnet (по умолчанию — WIRED CD)
"""

from __future__ import annotations

import shutil
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from nemus.core.download_events import subscribe_download, unsubscribe_download  # noqa: E402
from nemus.core.tools import torrents as torrent_mod  # noqa: E402

TORRENT_URL = "https://webtorrent.io/torrents/wired-cd.torrent"
TORRENT_NAME = "wired-cd.torrent"
#: явный потолок, чтобы тест не выкачал что-то огромное
MAX_MB = 200


def _fetch_torrent(folder: Path) -> Path:
    target = folder / TORRENT_NAME
    if target.is_file():
        return target
    print(f"Скачиваю метаданные: {TORRENT_URL}")
    with urllib.request.urlopen(TORRENT_URL, timeout=60) as response:
        target.write_bytes(response.read())
    return target


def _check_engine() -> str:
    """Почему живой тест невозможен, или пустая строка."""
    if shutil.which("node") is None:
        return "не найден Node.js (node)"
    if not torrent_mod.WEBTORRENT_LIB.is_file():
        return (
            "нет движка webtorrent: "
            f"{torrent_mod.WEBTORRENT_LIB}\n"
            "  установите: cd data/webtorrent && npm install webtorrent"
        )
    if not torrent_mod.WEBTORRENT_WORKER.is_file():
        return f"нет воркера {torrent_mod.WEBTORRENT_WORKER}"
    return ""


def test_live_download(keep: bool = False, magnet: str = "") -> None:
    reason = _check_engine()
    if reason:
        print(f"SKIP живой тест торрента: {reason}")
        return

    folder = ROOT / "data" / "tmp" / "torrent-live"
    folder.mkdir(parents=True, exist_ok=True)
    downloads = ROOT / "data" / "tmp" / "torrent-live" / "downloads"

    source = magnet
    if not source:
        source = str(_fetch_torrent(folder))

    tool = torrent_mod.TorrentDownloadTool()
    tool.root = downloads
    seen: list[tuple[str, int, int]] = []
    token = subscribe_download(
        lambda event: seen.append((event.phase, event.done, event.total))
    )
    started = time.time()
    try:
        result = tool.execute(
            magnet=source if magnet else "",
            torrent_path="" if magnet else source,
            max_mb=MAX_MB,
            consent_token=torrent_mod.issue_torrent_consent(source),
        )
    finally:
        unsubscribe_download(token)

    elapsed = time.time() - started
    assert result.ok, f"загрузка не удалась: {result.content}"

    progress = [item for item in seen if item[0] == "progress"]
    assert progress, "не было ни одного события прогресса"
    with_total = [item for item in progress if item[2] > 0]
    assert with_total, "прогресс без общего размера — интерфейс не покажет процент"
    assert with_total[-1][1] > 0, "прогресс не двигался"
    assert any(item[0] == "done" for item in seen), "нет события завершения"
    assert "SHA-256:" in result.content, result.content

    downloaded = torrent_mod._tree_size(downloads, time.time() - elapsed - 5)
    assert downloaded > 0, "в папке загрузок нет файлов"

    print(
        f"ok  живой торрент: {len(progress)} событий прогресса, "
        f"{with_total[0][1]} → {with_total[-1][1]} из {with_total[-1][2]} байт"
    )
    print(f"ok  скачано {downloaded} байт за {elapsed:.1f} с")
    print(result.content.splitlines()[0])

    if not keep:
        for path in (downloads,):
            shutil.rmtree(path, ignore_errors=True)
    else:
        print(f"Файлы оставлены: {downloads}")


def main() -> None:
    keep = "--keep" in sys.argv
    magnet = ""
    if "--magnet" in sys.argv:
        index = sys.argv.index("--magnet")
        try:
            magnet = sys.argv[index + 1]
        except IndexError:
            raise SystemExit("--magnet требует ссылку") from None
    test_live_download(keep=keep, magnet=magnet)
    print("\nTORRENT LIVE TEST PASSED")


if __name__ == "__main__":
    main()
