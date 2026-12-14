"""Системный слой безопасности: согласия, санитайзер команд, аудит, песочница.

Точечные проверки «спросить перед установкой» перестают масштабироваться,
когда у агента есть шелл, файлы и браузер. Этот модуль добавляет три уровня
поверх :class:`~nemus.core.permissions.PermissionManager`:

* **ApprovalStore** — реестр однажды выданных согласий: повтор того же
  действия (тот же инструмент, те же аргументы) в пределах TTL не спрашивает
  человека заново, а после истечения — спрашивает;
* **CommandGuard** — санитайзер команд: необратимо разрушительные операции
  (форматирование диска, ``rm -rf /``, ``del /f /s /q``, ``diskpart``,
  скачивание-и-запуск, ``shutdown``) блокируются целиком, а не подлежат
  подтверждению — модель не должна уметь их даже предлагать;
* **audit + sanitize_env** — журнал событий безопасности и вычистка ключей
  из окружения дочерних процессов, чтобы секреты не утекали в команды,
  скрипты и вывод модели.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nemus.config import PROJECT_ROOT
from nemus.utils.logger import logger

DEFAULT_APPROVALS = PROJECT_ROOT / "data" / "approvals.json"
DEFAULT_AUDIT = PROJECT_ROOT / "data" / "security.log"

#: разрушительные команды: подтверждением не лечатся, только отказ
_DESTRUCTIVE: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\brm\s+(?:-[a-z]+\s+)+/\S*"), "рекурсивное удаление системного пути"),
    (re.compile(r"(?i)\brm\s+-[a-z]*r[a-z]*f?[a-z]*\s+[a-z]:[\\/]"), "рекурсивное удаление диска"),
    (re.compile(r"(?i)\bdel\s+(?:/[a-z]+\s+)+[a-z]:[\\/]"), "удаление содержимого диска"),
    (re.compile(r"(?i)\bformat\s+[a-z]:"), "форматирование диска"),
    (re.compile(r"(?i)\bdiskpart\b"), "разметка дисков (diskpart)"),
    (re.compile(r"(?i)\bmkfs(\.\w+)?\b"), "создание файловой системы (mkfs)"),
    (re.compile(r"(?i)\bdd\b[^\n]*\bof=/dev/"), "запись образа на устройство"),
    (re.compile(r"(?i)\bshutdown\s+(/s|/r|-h|-r|-p)\b"), "завершение работы"),
    (re.compile(r"(?i)\breboot\b"), "перезагрузка"),
    (re.compile(r"(?i)\bpoweroff\b"), "выключение"),
    (re.compile(r"(?i)\breg(\.exe)?\s+delete\s+hklm"), "удаление ветки HKLM"),
    (re.compile(r"(?i)\bbcdedit\b.*\b(delete|set)\b"), "правка загрузчика"),
    (re.compile(r"(?i)\bvssadmin\s+delete\b"), "удаление теневых копий"),
    (re.compile(r"(?i)\b(curl|wget)\b[^\n|]*\|\s*(sudo\s+)?(bash|sh|python|powershell)"),
     "скачивание и запуск кода"),
    (re.compile(r"(?i)\bpowershell(\.exe)?\b[^\n]*\s-enc(odedcommand)?\s"),
     "скрытая PowerShell-команда"),
    (re.compile(r":\(\)\s*\{\s*:\|:&\s*\};:"), "fork-бомба"),
)

#: переменные окружения, похожие на секреты — не отдаём дочерним процессам
_SECRET_ENV_RE = re.compile(r"(?i)(API[_-]?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)")
_SECRET_ENV_ALLOW = frozenset({"PYTHONIOENCODING", "NEMUS_LOG_LEVEL"})


class SecurityBlocked(PermissionError):
    """Действие запрещено политикой безопасности."""


def fingerprint(tool: str, args: dict[str, Any] | None) -> str:
    """Стабильный отпечаток действия для реестра согласий."""
    payload = json.dumps(args or {}, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(f"{tool}\n{payload}".encode("utf-8")).hexdigest()[:20]


@dataclass
class ApprovalStore:
    """Однажды выданные согласия с истечением срока."""

    path: Path = DEFAULT_APPROVALS
    ttl_seconds: int = 7200
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.path, Path):
            self.path = Path(self.path)
        if not self.path.is_absolute():
            self.path = PROJECT_ROOT / self.path

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _save(self, entries: dict[str, dict[str, Any]]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            logger.warning(f"Безопасность: не удалось сохранить согласия: {exc}")

    def allows(self, tool: str, args: dict[str, Any] | None, now: float | None = None) -> bool:
        if self.ttl_seconds <= 0:
            return False
        key = fingerprint(tool, args)
        with self._lock:
            entry = self._load().get(key)
        if not entry:
            return False
        expires = float(entry.get("expires") or 0)
        return (now if now is not None else time.time()) < expires

    def remember(self, tool: str, args: dict[str, Any] | None) -> None:
        if self.ttl_seconds <= 0:
            return
        key = fingerprint(tool, args)
        now = time.time()
        with self._lock:
            entries = self._load()
            entries = {
                name: value
                for name, value in entries.items()
                if float(value.get("expires") or 0) > now
            }
            entries[key] = {
                "tool": tool,
                "args": _short_args(args),
                "approved_at": now,
                "expires": now + self.ttl_seconds,
            }
            self._save(entries)

    def forget(self, tool: str | None = None) -> int:
        """Забыть согласия: все или по имени инструмента."""
        with self._lock:
            entries = self._load()
            if tool is None:
                removed = len(entries)
                entries = {}
            else:
                keep = {
                    key: value
                    for key, value in entries.items()
                    if value.get("tool") != tool
                }
                removed = len(entries) - len(keep)
                entries = keep
            self._save(entries)
        return removed


def _short_args(args: dict[str, Any] | None) -> str:
    try:
        text = json.dumps(args or {}, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(args)
    return text[:300]


def check_command(command: str) -> str:
    """Причина блокировки команды или пустая строка.

    Проверяются только необратимо разрушительные операции. Всё остальное
    (в том числе установки) остаётся делом подтверждения человеком.
    """
    text = (command or "").strip()
    if not text:
        return ""
    for pattern, reason in _DESTRUCTIVE:
        if pattern.search(text):
            return reason
    return ""


def sanitize_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Копия окружения без ключей и токенов."""
    source = dict(env if env is not None else os.environ)
    cleaned: dict[str, str] = {}
    for name, value in source.items():
        if name in _SECRET_ENV_ALLOW or not _SECRET_ENV_RE.search(name):
            cleaned[name] = value
    return cleaned


@dataclass
class SecurityLayer:
    """Фасад: согласия, блокировки и аудит."""

    approvals: ApprovalStore = field(default_factory=ApprovalStore)
    audit_path: Path = DEFAULT_AUDIT
    strip_env: bool = True
    enabled: bool = True

    def blocked_reason(self, tool: str, args: dict[str, Any] | None) -> str:
        if not self.enabled:
            return ""
        args = args or {}
        text = " ".join(
            str(args.get(key) or "") for key in ("command", "code", "input")
        )
        reason = check_command(text)
        if reason:
            self.audit("blocked", tool=tool, reason=reason, args=args)
            logger.warning(f"Безопасность: заблокирована команда ({reason}) — {tool}")
        return reason

    def approved(self, tool: str, args: dict[str, Any] | None) -> bool:
        return self.enabled and self.approvals.allows(tool, args)

    def approve(self, tool: str, args: dict[str, Any] | None) -> None:
        if not self.enabled:
            return
        self.approvals.remember(tool, args)
        self.audit("approved", tool=tool, args=args)

    def env(self, env: dict[str, str] | None = None) -> dict[str, str]:
        if not self.enabled or not self.strip_env:
            return dict(env if env is not None else os.environ)
        return sanitize_env(env)

    def audit(self, event: str, **fields: Any) -> None:
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            record = {"at": time.time(), "event": event, **fields}
            with self.audit_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass


#: слой по умолчанию: работает и без явной настройки (в тестах, плагинах)
LAYER = SecurityLayer()


def configure(config: Any) -> None:
    """Применяет секцию ``security`` из конфига."""
    cfg = getattr(config, "security", None)
    if cfg is None:
        return
    LAYER.enabled = bool(getattr(cfg, "enabled", True))
    LAYER.strip_env = bool(getattr(cfg, "strip_env_secrets", True))
    LAYER.approvals = ApprovalStore(
        path=Path(str(getattr(cfg, "approvals_file", DEFAULT_APPROVALS))),
        ttl_seconds=int(getattr(cfg, "approval_ttl_minutes", 120) or 0) * 60,
    )
    LAYER.audit_path = Path(str(getattr(cfg, "audit_file", DEFAULT_AUDIT)))
    if not LAYER.audit_path.is_absolute():
        LAYER.audit_path = PROJECT_ROOT / LAYER.audit_path
