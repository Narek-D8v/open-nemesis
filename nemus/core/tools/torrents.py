"""Торрент — отдельный инструмент последней инстанции.

Принимает только то, что прямо дал пользователь: magnet-ссылку или HTTPS-ссылку
на ``.torrent``. Сам инструмент ничего не ищет. ``libtorrent`` подключается
лениво: без пакета возвращается честная ошибка с подсказкой по установке, а не
падение агента и не «тихий успех».

Прогресс идёт по общей шине ``DownloadEvent(kind="torrent")`` с одним
``task_id``; файл, лимит, имя и SHA-256-манифест устроены так же, как в
``download_file``.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

from nemus.config import PROJECT_ROOT
from nemus.core.download_events import DownloadEvent, new_download_id, publish_download
from nemus.core.tools.base import RiskLevel, Tool, ToolResult
from nemus.core.tools.downloads import (
    DEFAULT_MAX_MB,
    HARD_MAX_MB,
    TIMEOUT,
    DownloadControls,
    _safe_name,
    _write_manifest,
    download_controls,
)

#: подсказка для честной ошибки, когда пакет не установлен
LIBTORRENT_INSTALL_HINT = (
    "Установите python-libtorrent: pip install python-libtorrent"
)
#: как часто опрашиваем состояние торрента, секунд
POLL_INTERVAL = 0.5
#: предел ожидания одной загрузки; после него — ошибка, а не вечный progress
MAX_WAIT_SECONDS = 3 * 60 * 60
#: сколько ждём прогресса, прежде чем признать, что сидов нет, сек
STALL_SECONDS = 180
#: локальный Node.js-движок запасной загрузки и его библиотека
WEBTORRENT_DIR = PROJECT_ROOT / "data" / "webtorrent"
WEBTORRENT_LIB = WEBTORRENT_DIR / "node_modules" / "webtorrent" / "index.js"
WEBTORRENT_WORKER = Path(__file__).with_name("webtorrent_worker.mjs")
#: максимум для файла метаданных .torrent, МБ
MAX_METADATA_MB = 4
#: размер чанка при чтении докачанного файла
_HASH_CHUNK_SIZE = 64 * 1024


class _TooLarge(Exception):
    """Торрент или метаданные превысили лимит."""


class _Cancelled(Exception):
    """Загрузка отменена через ``DownloadControls``."""


#: одноразовые токены, выданные ботом/GUI после нажатия кнопки согласия
_CONSENT: dict[str, str] = {}
_CONSENT_LOCK = threading.Lock()


def issue_torrent_consent(source: str = "") -> str:
    """Выдаёт токен после реального пользовательского согласия."""
    token = secrets.token_urlsafe(24)
    with _CONSENT_LOCK:
        _CONSENT[token] = str(source or "")
    return token


def consume_torrent_consent(token: str, source: str = "") -> bool:
    """Проверяет и сразу сжигает токен; источник должен совпадать."""
    key = str(token or "")
    with _CONSENT_LOCK:
        expected = _CONSENT.pop(key, None)
    if expected is None:
        return False
    return not source or expected == source


def grant_torrent_consent(
    tool: Any, args: dict[str, Any], allowed: bool
) -> dict[str, Any]:
    """Дополнительные аргументы агента после одобрения торрента в UI."""
    if not allowed or getattr(tool, "name", "") != "torrent_download":
        return {}
    source = str(args.get("magnet") or args.get("torrent_url") or "").strip()
    return {"consent_token": issue_torrent_consent(source)}


def _libtorrent() -> Any:
    """Ленивый импорт libtorrent; отсутствие пакета — понятная ошибка."""
    try:
        import libtorrent  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError(
            f"libtorrent недоступен: {exc}. {LIBTORRENT_INSTALL_HINT}"
        ) from exc
    return libtorrent


def _local_torrent(value: str) -> Path:
    """Путь к ``.torrent``-файлу, который пользователь прислал в чат."""
    raw = str(value or "").strip()
    if raw.lower().startswith("file://"):
        raw = unquote(urlsplit(raw).path)
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    path = path.resolve()
    if not path.is_file():
        raise ValueError(f"Файл .torrent не найден: {path}")
    if path.suffix.lower() != ".torrent":
        raise ValueError("Нужен файл с расширением .torrent.")
    return path


def _source(value: str, expected: str) -> tuple[str, str]:
    """Проверяет источник: только переданный magnet или HTTPS ``.torrent``."""
    raw = str(value or "").strip()
    parts = urlsplit(raw)
    if expected == "magnet":
        if parts.scheme != "magnet" or not any(
            key.lower() == "xt" for key in parse_qs(parts.query)
        ):
            raise ValueError("Нужна полная magnet-ссылка, которую дал пользователь.")
        return expected, raw
    if (
        parts.scheme != "https"
        or not parts.hostname
        or not parts.path.lower().endswith(".torrent")
    ):
        raise ValueError("Нужна HTTPS-ссылка на .torrent, которую дал пользователь.")
    return expected, raw


def _hash_file(path: Path) -> tuple[int, str]:
    """Возвращает размер и SHA-256 докачанного файла."""
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as source:
        while chunk := source.read(_HASH_CHUNK_SIZE):
            digest.update(chunk)
            total += len(chunk)
    return total, digest.hexdigest()


class TorrentDownloadTool(Tool):
    """Скачивает один файл по user-supplied magnet/HTTPS ``.torrent``."""

    name = "torrent_download"
    description = (
        "Скачивает файл через торрент в data/downloads как последний fallback, "
        "когда обычная загрузка и браузер не помогли. Принимает только magnet "
        "или HTTPS-ссылку на .torrent, которую прямо прислал пользователь: "
        "сам торренты не ищет. Требует явного согласия пользователя (в Telegram "
        "— инлайн-кнопка, в GUI — ConfirmDialog). Без токена согласия, выданного "
        "ботом или GUI, не запускается. Возвращает путь, размер и SHA-256; "
        "публикует прогресс с kind=torrent."
    )
    parameters = {
        "type": "object",
        "properties": {
            "magnet": {
                "type": "string",
                "description": "Magnet-ссылка, которую прислал пользователь.",
            },
            "torrent_url": {
                "type": "string",
                "description": "HTTPS-ссылка на .torrent от пользователя.",
            },
            "torrent_path": {
                "type": "string",
                "description": (
                    "Путь к .torrent-файлу, который пользователь прислал в чат "
                    "(например, из папки вложений)."
                ),
            },
            "filename": {
                "type": "string",
                "description": "Имя файла; пути и '..' отбрасываются.",
            },
            "max_mb": {
                "type": "integer",
                "description": (
                    f"Максимальный размер в МБ (по умолчанию {DEFAULT_MAX_MB}, "
                    f"не больше {HARD_MAX_MB})."
                ),
            },
        },
        "required": [],
    }
    risk = RiskLevel.DANGEROUS

    #: папка загрузок; фабрика и тесты оставляют значение по умолчанию
    root: Path = PROJECT_ROOT / "data" / "downloads"
    #: реестр отмены; тесты и UI могут подменить свой
    controls: DownloadControls = download_controls
    #: одноразовый токен, который выдают бот/GUI после нажатия пользователем
    #: кнопки согласия. Не входит в JSON-схему: модель не может выдать его сама.
    consent_token: str = ""
    #: внешний task_id; пустой → генерируется сам
    task_id: str = ""
    #: task_id последнего вызова, чтобы UI мог показать/отменить задачу
    last_task_id: str = ""

    def execute(
        self,
        magnet: str = "",
        torrent_url: str = "",
        torrent_path: str = "",
        filename: str = "",
        max_mb: int = DEFAULT_MAX_MB,
        consent_token: str = "",
        **_: object,
    ) -> ToolResult:
        raw_magnet = str(magnet or "").strip()
        raw_url = str(torrent_url or "").strip()
        raw_path = str(torrent_path or "").strip()
        given = [bool(raw_magnet), bool(raw_url), bool(raw_path)]
        if sum(given) > 1:
            return ToolResult.failure(
                "Укажите что-то одно: magnet, HTTPS-ссылку на .torrent "
                "или путь к .torrent-файлу."
            )
        try:
            if raw_magnet:
                kind, source = _source(raw_magnet, "magnet")
            elif raw_url:
                kind, source = _source(raw_url, "torrent")
            elif raw_path:
                kind = "file"
                source = str(_local_torrent(raw_path))
            else:
                return ToolResult.failure(
                    "Нужна magnet-ссылка, HTTPS-ссылка на .torrent или путь "
                    "к .torrent-файлу, который прислал пользователь."
                )
        except ValueError as exc:
            return ToolResult.failure(str(exc))

        if not consume_torrent_consent(consent_token, source):
            return ToolResult.failure(
                "Торрент не запущен: нужно согласие пользователя через "
                "инлайн-кнопку в Telegram или ConfirmDialog в GUI."
            )

        try:
            limit_mb = max(1, min(int(max_mb or DEFAULT_MAX_MB), HARD_MAX_MB))
        except (TypeError, ValueError):
            limit_mb = DEFAULT_MAX_MB
        limit = limit_mb * 1024 * 1024

        if kind == "torrent":
            fallback = urlsplit(source).path
        elif kind == "file":
            fallback = Path(source).stem
        else:
            fallback = ""
        name = _safe_name(filename or fallback)
        root = Path(self.root).expanduser().resolve()
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return ToolResult.failure(f"Не удалось создать папку загрузок: {exc}")

        task_id = str(self.task_id or new_download_id())
        self.last_task_id = task_id
        cancel_event = self.controls.register(task_id)

        def emit(
            phase: str, *, done: int = 0, total: int = 0, message: str = ""
        ) -> None:
            publish_download(
                DownloadEvent(
                    kind="torrent",
                    phase=phase,
                    name=name,
                    done=done,
                    total=total,
                    path=str(root / name),
                    message=message,
                    task_id=task_id,
                )
            )

        no_libtorrent = ""
        try:
            lt = _libtorrent()
        except ImportError as exc:
            # На Windows с Python 3.13 нет колеса python-libtorrent, и раньше
            # задача просто висела на попытках его собрать. Теперь сразу
            # пробуем запасной движок (webtorrent через npx).
            no_libtorrent = str(exc)
            lt = None

        try:
            emit("start")
            if lt is None:
                started = time.time()
                total = self._webtorrent(
                    kind, source, root, cancel_event, emit, limit
                )
                target = self._downloaded_file(root, started, name)
            else:
                session = lt.session()
                handle = self._add(session, lt, kind, source, root, limit)
                total = self._wait(handle, cancel_event, emit, limit)
                target = root / _safe_name(self._name(handle, name))
            if not target.is_file():
                raise OSError("Торрент завершён, но файл не найден в папке загрузок")
            size, digest = _hash_file(target)
            if size > limit:
                raise _TooLarge
            _write_manifest(target, digest)
            emit("done", done=size, total=total or size, message="Скачано")
        except _Cancelled:
            emit("cancelled", message="Торрент отменён")
            return ToolResult.failure("Торрент-загрузка отменена.")
        except _TooLarge:
            message = (
                f"Торрент больше лимита {limit_mb} МБ — загрузка прервана."
            )
            emit("error", message=message)
            return ToolResult.failure(message)
        except (httpx.HTTPError, OSError, ValueError, TimeoutError) as exc:
            emit("error", message=str(exc))
            hint = f" ({no_libtorrent})" if no_libtorrent else ""
            return ToolResult.failure(f"Торрент-загрузка не удалась: {exc}{hint}")
        except Exception as exc:  # noqa: BLE001
            emit("error", message=str(exc))
            return ToolResult.failure(f"Ошибка libtorrent: {exc}")
        finally:
            self.controls.forget(task_id)

        extra = ""
        if target.parent != root:
            # Мультифайловый торрент: манифест — по самому крупному файлу,
            # но пользователю полезно знать папку и полный объём.
            extra = (
                f"\nПапка: {target.parent}"
                f"\nВсего в торренте: {total} байт"
            )
        return ToolResult.success(
            f"Скачано через торрент: {target.name}\n"
            f"Путь: {target}\n"
            f"Размер: {size} байт\n"
            f"SHA-256: {digest}\n"
            f"Источник: {source}{extra}"
        )

    @staticmethod
    def _add(
        session: Any,
        lt: Any,
        kind: str,
        source: str,
        root: Path,
        limit: int,
    ) -> Any:
        """Добавляет magnet или локально загруженный ``.torrent`` в сессию."""
        if kind == "magnet":
            params = lt.parse_magnet_uri(source)
            return session.add_torrent(
                TorrentDownloadTool._set_save_path(params, root)
            )
        if kind == "file":
            # Пользователь прислал .torrent в чат — берём его как есть.
            info = lt.torrent_info(str(source))
            return session.add_torrent(
                TorrentDownloadTool._params_with_info(lt, info, root)
            )
        metadata = TorrentDownloadTool._fetch_metadata(source, limit)
        info = lt.torrent_info(metadata)
        return session.add_torrent(
            TorrentDownloadTool._params_with_info(lt, info, root)
        )

    @staticmethod
    def _set_save_path(params: Any, root: Path) -> Any:
        """Пишет save_path атрибутом (2.x) или ключом dict (1.x)."""
        try:
            params.save_path = str(root)
        except AttributeError:
            if not isinstance(params, dict):
                raise
            params["save_path"] = str(root)
        return params

    @staticmethod
    def _params_with_info(lt: Any, info: Any, root: Path) -> Any:
        """Собирает add_torrent_params 2.x, при отсутствии — dict 1.x."""
        factory = getattr(lt, "add_torrent_params", None)
        if callable(factory):
            try:
                params = factory()
                params.ti = info
                params.save_path = str(root)
                return params
            except (AttributeError, TypeError):
                pass
        return {"ti": info, "save_path": str(root)}

    @staticmethod
    def _fetch_metadata(url: str, limit: int) -> bytes:
        """Скачивает только ``.torrent``; это не поиск и не сам файл."""
        ceiling = min(limit, MAX_METADATA_MB * 1024 * 1024)
        with httpx.Client(follow_redirects=True, timeout=httpx.Timeout(TIMEOUT)) as client:
            with client.stream("GET", url) as response:
                response.raise_for_status()
                declared = response.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > ceiling:
                    raise _TooLarge
                data = bytearray()
                for chunk in response.iter_bytes(_HASH_CHUNK_SIZE):
                    data.extend(chunk)
                    if len(data) > ceiling:
                        raise _TooLarge
                return bytes(data)

    @staticmethod
    def _name(handle: Any, fallback: str) -> str:
        """Имя одного файла из торрента; multi-file не поддерживается."""
        getter = getattr(handle, "name", None)
        if not callable(getter):
            return fallback
        return str(getter() or fallback)

    @staticmethod
    def _wait(
        handle: Any,
        cancel_event: Any,
        emit: Callable[..., None],
        limit: int,
    ) -> int:
        """Ждёт завершения, публикуя прогресс; возвращает последний total."""
        deadline = time.monotonic() + MAX_WAIT_SECONDS
        total = 0
        last_done = -1
        last_change = time.monotonic()
        while True:
            if cancel_event.is_set():
                raise _Cancelled
            status = handle.status()
            done = int(getattr(status, "total_done", 0) or 0)
            want = int(getattr(status, "total_want", 0) or 0)
            size = int(getattr(status, "total_size", 0) or 0)
            total = want or size or total
            if done > limit or total > limit:
                raise _TooLarge
            if done != last_done:
                last_done = done
                last_change = time.monotonic()
            if done or total:
                emit("progress", done=done, total=total)
            if handle.is_seed():
                return total
            now = time.monotonic()
            if now - last_change > STALL_SECONDS:
                raise TimeoutError(
                    f"За {int(STALL_SECONDS)} с ни одного байта — похоже, "
                    "у торрента нет сидов"
                )
            if now >= deadline:
                raise TimeoutError(
                    f"Торрент не завершился за {MAX_WAIT_SECONDS // 3600} ч"
                )
            time.sleep(POLL_INTERVAL)

    @staticmethod
    def _downloaded_file(root: Path, started: float, fallback: str) -> Path:
        """Самый крупный файл, появившийся в папке после старта загрузки."""
        best: Path | None = None
        best_size = -1
        for path in root.rglob("*"):
            try:
                if not path.is_file():
                    continue
                stat = path.stat()
            except OSError:
                continue
            if stat.st_mtime < started - 2 or not stat.st_size:
                continue
            if stat.st_size > best_size:
                best, best_size = path, stat.st_size
        if best is None:
            target = root / _safe_name(fallback)
            if target.is_file():
                return target
            raise OSError("Загрузка завершилась, но файлов в папке нет")
        return best

    @staticmethod
    def _webtorrent_worker(
        node: str,
        source: str,
        root: Path,
        cancel_event: Any,
        emit: Callable[..., None],
        limit: int,
    ) -> int:
        """Точный прогресс: Node-воркер печатает JSON-строки байтами."""
        import json
        import queue

        started_wall = time.time()
        process = subprocess.Popen(
            [
                node,
                str(WEBTORRENT_WORKER),
                str(WEBTORRENT_LIB),
                source,
                str(root),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(WEBTORRENT_DIR),
        )
        lines: queue.Queue[str] = queue.Queue()

        def pump() -> None:
            assert process.stdout is not None
            for line in process.stdout:
                lines.put(line)
            lines.put("")

        threading.Thread(target=pump, daemon=True).start()
        started = time.monotonic()
        last_change = started
        last_done = -1
        total = 0
        try:
            while True:
                if cancel_event.is_set():
                    process.terminate()
                    raise _Cancelled
                try:
                    line = lines.get(timeout=POLL_INTERVAL)
                except queue.Empty:
                    line = None
                if line == "":
                    break  # поток закрылся: процесс закончился
                if line:
                    try:
                        data = json.loads(line)
                    except ValueError:
                        continue
                    event = str(data.get("type") or "")
                    if event == "meta":
                        total = int(data.get("total") or 0)
                        emit("progress", done=0, total=total)
                    elif event == "progress":
                        done = int(data.get("done") or 0)
                        total = int(data.get("total") or total)
                        if done != last_done:
                            last_done = done
                            last_change = time.monotonic()
                            if done > limit or total > limit:
                                process.terminate()
                                raise _TooLarge
                            emit("progress", done=done, total=total)
                    elif event == "error":
                        process.terminate()
                        raise RuntimeError(
                            str(data.get("message") or "webtorrent: ошибка")
                        )
                    elif event == "done":
                        total = int(data.get("total") or total)
                        break
                now = time.monotonic()
                if now - last_change > STALL_SECONDS:
                    process.terminate()
                    raise TimeoutError(
                        f"За {int(STALL_SECONDS)} с ни одного байта — "
                        "похоже, у торрента нет сидов"
                    )
                if now - started > MAX_WAIT_SECONDS:
                    process.terminate()
                    raise TimeoutError(
                        f"Торрент не завершился за {MAX_WAIT_SECONDS // 3600} ч"
                    )
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
        if process.returncode not in (0, None) and last_done < 0:
            raise RuntimeError(
                f"webtorrent завершился с кодом {process.returncode}"
            )
        return max(total, _tree_size(root, started_wall))

    @staticmethod
    def _webtorrent(
        kind: str,
        source: str,
        root: Path,
        cancel_event: Any,
        emit: Callable[..., None],
        limit: int,
    ) -> int:
        """Запасной движок без libtorrent: webtorrent через ``npx``.

        На Windows с Python 3.13 колеса python-libtorrent нет. Раньше агент
        пытался его собрать и выглядел зависшим; вместо этого используем
        Node.js, который уже есть на машине. Ошибки и отсутствие сидов
        возвращаются сразу, а не через сутки.
        """
        node = shutil.which("node")
        if node and WEBTORRENT_LIB.is_file() and WEBTORRENT_WORKER.is_file():
            return TorrentDownloadTool._webtorrent_worker(
                node, source, root, cancel_event, emit, limit
            )
        npx = shutil.which("npx")
        if not npx:
            raise RuntimeError(
                "Нет libtorrent и не найден npx (Node.js) — запасной "
                "торрент-движок недоступен"
            )
        if any(ch in source for ch in '"\n\r'):
            raise ValueError("Некорректный источник торрента.")
        command = (
            f'"{npx}" --yes webtorrent-cli download "{source}" '
            f'--out "{root}"'
        )
        started = time.time()
        log = root / ".webtorrent.log"
        with log.open("w", encoding="utf-8", errors="replace") as output:
            process = subprocess.Popen(
                command,
                shell=True,
                stdout=output,
                stderr=subprocess.STDOUT,
                env={**os.environ, "NO_UPDATE_NOTIFIER": "1"},
            )
            last_size = -1
            last_change = time.monotonic()
            deadline = last_change + MAX_WAIT_SECONDS
            try:
                while process.poll() is None:
                    if cancel_event.is_set():
                        process.terminate()
                        raise _Cancelled
                    now = time.monotonic()
                    size = _tree_size(root, started)
                    if size != last_size:
                        last_size = size
                        last_change = now
                        if size > limit:
                            process.terminate()
                            raise _TooLarge
                        if size:
                            emit("progress", done=size, total=0)
                    elif now - last_change > STALL_SECONDS:
                        process.terminate()
                        raise TimeoutError(
                            f"За {int(STALL_SECONDS)} с ни одного байта — "
                            "похоже, у торрента нет сидов"
                        )
                    if now >= deadline:
                        process.terminate()
                        raise TimeoutError(
                            f"Торрент не завершился за "
                            f"{MAX_WAIT_SECONDS // 3600} ч"
                        )
                    time.sleep(POLL_INTERVAL)
            finally:
                if process.poll() is None:
                    process.terminate()
        if process.returncode != 0:
            tail = ""
            try:
                tail = log.read_text(encoding="utf-8", errors="replace")[-400:]
            except OSError:
                pass
            raise RuntimeError(
                f"webtorrent завершился с кодом {process.returncode}. "
                f"{tail.strip()}"
            )
        return _tree_size(root, started)


def _tree_size(root: Path, since: float) -> int:
    """Сумма файлов, появившихся в папке после старта загрузки."""
    total = 0
    for path in root.rglob("*"):
        try:
            if not path.is_file():
                continue
            stat = path.stat()
        except OSError:
            continue
        if stat.st_mtime >= since - 2:
            total += stat.st_size
    return total


def torrent_tools() -> list[Tool]:
    return [TorrentDownloadTool()]


__all__ = [
    "LIBTORRENT_INSTALL_HINT",
    "TorrentDownloadTool",
    "grant_torrent_consent",
    "issue_torrent_consent",
    "torrent_tools",
]
