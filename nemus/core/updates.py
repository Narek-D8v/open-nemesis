"""Проверка обновлений по GitHub Releases.

Немуся не обновляет себя молча: она спрашивает GitHub о последнем релизе,
сравнивает версии и показывает человеку, что нового. Скачивание и замена
exe — отдельный шаг, его делает пользователь (на Windows нельзя заменить
запущенный файл), поэтому в ответе всегда есть ссылка на страницу релиза
и на архив сборки.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from nemus import __version__

#: репозиторий, из которого приходят сборки
REPO = "Narek-D8v/Nemesis-desktop"
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_URL = f"https://github.com/{REPO}/releases"
USER_AGENT = "Nemusya-update-check"

#: как искать сборку среди вложений релиза
_ASSET_HINTS = (".zip", ".exe", ".msi")


@dataclass(frozen=True)
class ReleaseInfo:
    """Последний опубликованный релиз."""

    version: str
    tag: str
    url: str
    notes: str
    published_at: str
    asset_name: str = ""
    asset_url: str = ""


@dataclass(frozen=True)
class UpdateCheck:
    """Результат проверки: без исключений, с человеческим текстом."""

    ok: bool
    current: str
    release: ReleaseInfo | None = None
    error: str = ""

    @property
    def newer(self) -> bool:
        return bool(self.ok and self.release and is_newer(self.release.version, self.current))

    def summary(self) -> str:
        """Короткий текст для чата/диалога."""
        if not self.ok:
            return f"Не удалось проверить обновления: {self.error}"
        if self.release is None:
            return "GitHub не вернул ни одного релиза."
        if not self.newer:
            return f"У тебя свежая версия: {self.current}."
        return (
            f"Вышла версия {self.release.version} (у тебя {self.current}).\n"
            f"{self.release.url}"
        )


def parse_version(text: str) -> tuple[int, ...]:
    """``v1.2.3`` / ``1.2.3-beta`` → ``(1, 2, 3)``; мусор → ``()``."""
    numbers = re.findall(r"\d+", str(text or "").split("-")[0])
    return tuple(int(item) for item in numbers[:4])


def is_newer(latest: str, current: str) -> bool:
    """Сравнивает версии по числам, а не по строкам (0.10 > 0.9)."""
    left, right = parse_version(latest), parse_version(current)
    if not left or not right:
        return False
    width = max(len(left), len(right))
    left += (0,) * (width - len(left))
    right += (0,) * (width - len(right))
    return left > right


def _release_from_payload(data: dict[str, Any]) -> ReleaseInfo:
    assets = data.get("assets") or []
    asset_name = ""
    asset_url = ""
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        if not name.lower().endswith(_ASSET_HINTS):
            continue
        asset_name = name
        asset_url = str(asset.get("browser_download_url") or "")
        break
    tag = str(data.get("tag_name") or "").strip()
    return ReleaseInfo(
        version=tag.lstrip("vV") or "0",
        tag=tag,
        url=str(data.get("html_url") or RELEASES_URL),
        notes=str(data.get("body") or ""),
        published_at=str(data.get("published_at") or ""),
        asset_name=asset_name,
        asset_url=asset_url,
    )


def check_for_update(current: str = __version__, timeout: float = 6.0) -> UpdateCheck:
    """Спрашивает GitHub Releases; сетевые ошибки не поднимаются наружу."""
    request = urllib.request.Request(
        API_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return UpdateCheck(False, current, error="релизов пока нет")
        if exc.code in (403, 429):
            return UpdateCheck(
                False, current, error="GitHub ограничил частоту запросов, попробуй позже"
            )
        return UpdateCheck(False, current, error=f"GitHub ответил {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return UpdateCheck(False, current, error=f"нет связи с GitHub ({reason})")
    except ValueError:
        return UpdateCheck(False, current, error="GitHub вернул не JSON")
    if not isinstance(payload, dict):
        return UpdateCheck(False, current, error="неожиданный ответ GitHub")
    return UpdateCheck(True, current, release=_release_from_payload(payload))


__all__ = [
    "API_URL",
    "REPO",
    "RELEASES_URL",
    "ReleaseInfo",
    "UpdateCheck",
    "check_for_update",
    "is_newer",
    "parse_version",
]
