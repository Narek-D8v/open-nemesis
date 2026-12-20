"""Проверка обновлений по GitHub Releases.

Немуся не обновляет себя молча: она спрашивает GitHub о последнем релизе,
сравнивает версии и показывает человеку, что нового. Скачивание и замена
exe — отдельный шаг, его делает пользователь (на Windows нельзя заменить
запущенный файл), поэтому в ответе всегда есть ссылка на страницу релиза
и на архив сборки.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from nemus import __version__

#: репозиторий, из которого приходят сборки
REPO = "Narek-D8v/open-nemesis"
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


@dataclass(frozen=True)
class UpdateApplyResult:
    """Итог установки обновления: текст для человека и нужно ли перезапускать."""

    ok: bool
    message: str
    restart_needed: bool = False
    script: str = ""
    download_url: str = ""


ProgressFn = Callable[[int, int], None]


def _run(cmd: list[str], cwd: Path, timeout: float = 600.0) -> tuple[int, str]:
    """Запускает команду без окна консоли и отдаёт код возврата и вывод."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=flags,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    output = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, output.strip()


def _tail(text: str, limit: int = 400) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[-limit:]


def source_checkout(root: Path | None = None) -> bool:
    """Немуся запущена из git-копии репозитория, а не из exe."""
    if getattr(sys, "frozen", False):
        return False
    if root is None:
        from nemus.config import PROJECT_ROOT

        root = PROJECT_ROOT
    return (Path(root) / ".git").exists()


def update_source(root: Path | None = None) -> UpdateApplyResult:
    """Обновляет исходники через ``git pull`` и ставит новые зависимости."""
    if root is None:
        from nemus.config import PROJECT_ROOT

        root = PROJECT_ROOT
    base = Path(root)
    git = shutil.which("git")
    if not git:
        return UpdateApplyResult(
            False,
            "Git не установлен. Скачай новую версию вручную со страницы релизов.",
            download_url=RELEASES_URL,
        )
    code, out = _run([git, "rev-parse", "--is-inside-work-tree"], base, 30)
    if code != 0 or out.strip().lower() != "true":
        return UpdateApplyResult(
            False, "Папка Немуси — не git-репозиторий. Скачай обновление вручную.",
            download_url=RELEASES_URL,
        )
    code, out = _run([git, "pull", "--ff-only"], base, 300)
    if code != 0:
        return UpdateApplyResult(
            False,
            "Не удалось обновить через git: " + (_tail(out) or "неизвестная ошибка")
            + ". Возможно, в папке есть локальные изменения.",
            download_url=RELEASES_URL,
        )
    already = "already up to date" in out.lower() or "уже обновлено" in out.lower()
    if already:
        return UpdateApplyResult(True, "У тебя уже свежая версия.")
    requirements = base / "requirements.txt"
    note = ""
    if requirements.is_file():
        code, pip_out = _run(
            [sys.executable, "-m", "pip", "install", "-r", str(requirements), "--quiet"],
            base,
            600,
        )
        if code != 0:
            note = (
                "\nЗависимости не установились: " + _tail(pip_out)
                + "\nЗапусти run.bat, чтобы доустановить их."
            )
    return UpdateApplyResult(
        True,
        "Исходники обновлены. Перезапусти Немусю, чтобы запустить новую версию." + note,
        restart_needed=True,
    )


def _download_file(
    url: str,
    target: Path,
    progress: ProgressFn | None = None,
    timeout: float = 30.0,
) -> None:
    """Скачивает файл по ссылке и сообщает прогресс (получено, всего)."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        with target.open("wb") as handle:
            while True:
                chunk = response.read(1024 * 256)
                if not chunk:
                    break
                handle.write(chunk)
                done += len(chunk)
                if progress is not None:
                    progress(done, total)


def _extract_update_zip(zip_path: Path, dest: Path) -> Path:
    """Распаковывает архив обновления и возвращает папку с ``Nemesis.exe``."""
    root = dest.resolve()
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            member = Path(info.filename)
            if member.is_absolute() or ".." in member.parts:
                raise ValueError("в архиве обновления недопустимый путь")
        archive.extractall(root)
    for candidate in root.rglob("Nemesis.exe"):
        if candidate.is_file():
            return candidate.parent
    for candidate in root.rglob("*.exe"):
        if candidate.is_file() and "nemesis" in candidate.name.lower():
            return candidate.parent
    raise ValueError("в архиве обновления нет Nemesis.exe")


def _write_update_script(staging: Path, app_dir: Path, exe_path: Path) -> Path:
    """Пишет bat-скрипт: ждёт выхода Немуси, заменяет файлы и запускает заново."""
    pid = os.getpid()
    script = staging.parent / "apply_nemus_update.bat"
    content = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "setlocal\r\n"
        ":wait\r\n"
        f'tasklist /FI "PID eq {pid}" /NH 2>nul | find "{pid}" >nul\r\n'
        "if not errorlevel 1 (\r\n"
        "  timeout /t 1 /nobreak >nul\r\n"
        "  goto wait\r\n"
        ")\r\n"
        f'robocopy "{staging}" "{app_dir}" /E /R:5 /W:1 /XF config.yaml /NFL /NDL /NJH /NJS /NP >nul\r\n'
        f'rmdir /S /Q "{staging}" >nul 2>&1\r\n'
        f'start "" "{exe_path}"\r\n'
        "endlocal\r\n"
    )
    script.write_text(content, encoding="utf-8")
    return script


def prepare_frozen_update(
    release: ReleaseInfo,
    *,
    app_dir: Path | None = None,
    progress: ProgressFn | None = None,
) -> UpdateApplyResult:
    """Качает архив релиза и готовит замену exe (применится после выхода)."""
    if not release.asset_url:
        return UpdateApplyResult(
            False,
            "В релизе нет готового архива. Открой страницу релиза и скачай вручную.",
            download_url=release.url or RELEASES_URL,
        )
    target_dir = Path(app_dir or Path(sys.executable).resolve().parent)
    work = Path(tempfile.mkdtemp(prefix="nemus_update_"))
    archive = work / (release.asset_name or "Nemesis-Windows.zip")
    try:
        if progress is not None:
            progress(0, 0)
        _download_file(release.asset_url, archive, progress)
        staging = work / "staging"
        staging.mkdir()
        extracted = _extract_update_zip(archive, staging)
        exe_path = target_dir / "Nemesis.exe"
        if not exe_path.exists():
            exe_path = extracted / "Nemesis.exe"
        script = _write_update_script(extracted, target_dir, exe_path)
    except (OSError, ValueError, urllib.error.URLError, zipfile.BadZipFile) as exc:
        shutil.rmtree(work, ignore_errors=True)
        return UpdateApplyResult(
            False,
            f"Не удалось скачать обновление: {exc}",
            download_url=release.url or RELEASES_URL,
        )
    return UpdateApplyResult(
        True,
        "Обновление скачано. Немуся закроется, файлы заменятся и она запустится снова.",
        restart_needed=True,
        script=str(script),
    )


def apply_update(
    release: ReleaseInfo,
    *,
    root: Path | None = None,
    progress: ProgressFn | None = None,
) -> UpdateApplyResult:
    """Устанавливает релиз: ``git pull`` для исходников, архив для exe."""
    if getattr(sys, "frozen", False):
        return prepare_frozen_update(release, progress=progress)
    if source_checkout(root):
        return update_source(root)
    return UpdateApplyResult(
        False,
        "Обновление из приложения работает для exe-сборки или git-копии репозитория. "
        "Скачай новую версию вручную.",
        download_url=release.url or RELEASES_URL,
    )


def launch_update_script(script: str) -> bool:
    """Запускает bat-скрипт замены отдельно от процесса Немуси."""
    path = Path(script)
    if not path.is_file():
        return False
    try:
        subprocess.Popen(
            ["cmd.exe", "/c", str(path)],
            cwd=str(path.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=(
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            ),
        )
    except OSError:
        return False
    return True


__all__ = [
    "API_URL",
    "REPO",
    "RELEASES_URL",
    "ReleaseInfo",
    "UpdateApplyResult",
    "UpdateCheck",
    "apply_update",
    "check_for_update",
    "is_newer",
    "launch_update_script",
    "parse_version",
    "prepare_frozen_update",
    "source_checkout",
    "update_source",
]
