"""Манифест модуля Немуси: ``modules/<id>/module.yaml``.

Модуль — тяжёлая опциональная подсистема (отдельный процесс/рантайм), а не
плагин и не скилл. Манифест описывает, как её запускать, как с ней
разговаривать и какие инструменты она даёт агенту. Здесь только модели и
загрузка: никакой логики процессов и реестра.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from nemus.core.tools.base import RiskLevel

#: идентификатор модуля — префикс его инструментов (``demo_ping`` → ``demo``)
MODULE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
#: инструменты и события — snake_case латиницей
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
#: ключ настройки: ``sources.chat``, ``privacy.skip_patterns``
_SETTING_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")

MANIFEST_NAME = "module.yaml"


class ModuleRuntime(BaseModel):
    """Как запускается модуль."""

    type: Literal["subprocess", "python_worker", "node_worker", "in_process"]
    #: команда запуска; для in_process не нужна
    command: list[str] = Field(default_factory=list)
    #: рабочая директория относительно папки модуля
    cwd: str = ""
    #: переменные окружения воркера (секреты ядра сюда не попадают)
    env: dict[str, str] = Field(default_factory=dict)
    #: путь к изолированному python модуля (venv), если нужен
    python: str = ""
    #: явная установка зависимостей в окружение модуля
    install_command: list[str] | None = None
    #: человекочитаемые требования, показываются в ``--modules check``
    requires: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _command_required(self) -> "ModuleRuntime":
        if self.type != "in_process" and not self.command:
            raise ValueError("runtime.command обязателен для процессных модулей")
        return self


class ModuleTransport(BaseModel):
    """Способ связи ядра с воркером."""

    type: Literal["stdio-jsonrpc", "tcp-socket", "in-process"] = "stdio-jsonrpc"
    #: host:port для tcp-socket
    address: str = ""
    request_timeout: float = Field(default=30.0, gt=0)
    startup_timeout: float = Field(default=20.0, gt=0)
    shutdown_timeout: float = Field(default=10.0, gt=0)
    max_frame_bytes: int = Field(default=1_000_000, ge=1024)

    @model_validator(mode="after")
    def _address_required(self) -> "ModuleTransport":
        if self.type == "tcp-socket" and not self.address:
            raise ValueError("transport.address обязателен для tcp-socket")
        return self


class ModuleLifecycle(BaseModel):
    """Политика запуска, перезапуска и проверки живости."""

    auto_start: bool = False
    lazy_start_on_tool: bool = True
    restart_policy: Literal["none", "on_failure"] = "on_failure"
    max_restarts: int = Field(default=3, ge=0)
    backoff_seconds: float = Field(default=2.0, ge=0)
    backoff_max_seconds: float = Field(default=60.0, ge=0)
    healthcheck_interval: float = Field(default=30.0, ge=0)


class ModuleToolSpec(BaseModel):
    """Инструмент, который модуль отдаёт агенту."""

    name: str
    description: str = ""
    parameters: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )
    #: активные действия наружу по умолчанию требуют подтверждения
    risk: RiskLevel = RiskLevel.DANGEROUS
    timeout: float = Field(default=30.0, gt=0)
    #: вызовов за window_seconds; 0 — без ограничения
    rate_limit: int = Field(default=0, ge=0)
    window_seconds: float = Field(default=60.0, gt=0)

    @model_validator(mode="after")
    def _valid_name(self) -> "ModuleToolSpec":
        if not _NAME_RE.match(self.name):
            raise ValueError(f"недопустимое имя инструмента: {self.name!r}")
        return self


class ModuleSettingOption(BaseModel):
    """Вариант выбора для настройки ``select``."""

    value: Any
    label: str = ""


class ModuleSettingGroup(BaseModel):
    """Тема настроек: GUI собирает настройки в сворачиваемые секции.

    Порядок групп в ``settings_groups`` задаёт порядок секций в диалоге.
    """

    id: str
    label: str = ""

    @model_validator(mode="after")
    def _valid_group(self) -> "ModuleSettingGroup":
        if not _SETTING_KEY_RE.match(self.id):
            raise ValueError(f"недопустимый id темы настроек: {self.id!r}")
        return self

    def widget_label(self) -> str:
        return self.label or self.id


class ModuleSettingSpec(BaseModel):
    """Настройка модуля, которую GUI рисует без знания о конкретном модуле.

    ``key`` — путь в ``modules.items.<id>.config``: ``sources.chat`` создаст
    вложенный словарь. Тип задаёт виджет и приведение значения. ``group`` —
    id темы из ``settings_groups``; пусто — секция «Основные».
    """

    key: str
    label: str = ""
    group: str = ""
    type: Literal[
        "bool",
        "int",
        "float",
        "str",
        "text",
        "select",
        "list",
        #: выбор одного файла через диалог
        "file",
        #: выбор нескольких файлов (значение — список путей)
        "files",
    ] = "str"
    default: Any = None
    description: str = ""
    options: list[ModuleSettingOption] = Field(default_factory=list)
    min: float | None = None
    max: float | None = None
    step: float | None = None
    placeholder: str = ""
    #: скрывать ввод в GUI (токены, коды подтверждения)
    secret: bool = False

    @field_validator("options", mode="before")
    @classmethod
    def _plain_options(cls, value: Any) -> Any:
        """Разрешает короткую запись ``options: [hash, local]``."""
        if not isinstance(value, list):
            return value
        result: list[Any] = []
        for item in value:
            if isinstance(item, dict):
                result.append(item)
            else:
                result.append({"value": item, "label": str(item)})
        return result

    @model_validator(mode="after")
    def _valid_setting(self) -> "ModuleSettingSpec":
        if not _SETTING_KEY_RE.match(self.key):
            raise ValueError(f"недопустимый ключ настройки: {self.key!r}")
        if self.type == "select" and not self.options:
            raise ValueError(f"настройка {self.key!r}: select без options")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError(f"настройка {self.key!r}: min больше max")
        return self

    def widget_label(self) -> str:
        return self.label or self.key


class ModuleAgentSpec(BaseModel):
    """Агентский контур модуля: отдельный процесс, свои инструменты и память.

    Ядро не знает, что именно за модуль: оно запускает процесс, передаёт ему
    события из ``events``, разрешает вызывать только объявленные инструменты
    с префиксом ``tool_prefix`` и умеет отправить ответ через ``reply_tool``.
    Вся политика (промпты, auth, память) описана здесь, в папке модуля.
    """

    enabled: bool = False
    #: события, которые получает агентский процесс (включая auth/reset)
    events: list[str] = Field(default_factory=list)
    #: события, на которые агент отвечает репликой
    chat_events: list[str] = Field(
        default_factory=lambda: ["chat_message", "player_mention"]
    )
    #: события, которые дополнительно уходят в Telegram. По умолчанию пусто:
    #: игровой чат/лог должны оставаться в файле модуля, а не спамить в чат.
    telegram_events: list[str] = Field(default_factory=list)
    #: инструменты вне этого префикса агенту недоступны
    tool_prefix: str = ""
    #: инструмент отправки ответа в среду
    reply_tool: str = ""
    #: инструмент снимка обстановки (необязателен)
    status_tool: str = ""
    #: отдельная БД памяти агента (имя файла рядом с основной БД)
    memory: str = ""
    max_steps: int = Field(default=14, ge=1, le=50)
    max_reply_chars: int = Field(default=260, ge=20, le=4000)
    #: системный промпт хозяина; ``{name}`` заменяется именем ассистента
    system_prompt: str = ""
    #: промпт для чужих участников среды (без личных данных)
    public_prompt: str = ""
    #: ключи модульного конфига, где лежат ники хозяев и код подтверждения
    owner_players_key: str = "command_players"
    owner_secret_key: str = "command_secret"
    auth_command: str = "!auth"
    auth_event: str = "player_authenticated"
    #: событие сброса сессии (например, переподключение) и его маркер
    reset_event: str = ""
    reset_key: str = "state"
    reset_value: str = ""
    #: служебные реплики; модуль может переопределить их в манифесте
    messages: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _valid_memory(self) -> "ModuleAgentSpec":
        if self.memory and ("/" in self.memory or "\\" in self.memory):
            raise ValueError("agent.memory — только имя файла, без путей")
        if self.memory and not re.match(r"^[A-Za-z0-9._-]+$", self.memory):
            raise ValueError(f"недопустимое имя файла памяти: {self.memory!r}")
        return self


class ModuleEventSpec(BaseModel):
    """Событие среды, которое модуль умеет присылать ядру."""

    name: str
    #: склеивать серию быстрых событий
    debounce_ms: int = Field(default=0, ge=0)
    min_interval_ms: int = Field(default=0, ge=0)
    max_per_minute: int = Field(default=60, ge=0)
    #: не пропускать эхо собственных сообщений
    drop_self: bool = True

    @model_validator(mode="after")
    def _valid_name(self) -> "ModuleEventSpec":
        if not _NAME_RE.match(self.name):
            raise ValueError(f"недопустимое имя события: {self.name!r}")
        return self


class ModulePromptHint(BaseModel):
    """Правило для общего агента, которое включает сам модуль.

    Ядро не знает, о чём модуль: оно лишь подставляет ``text`` в системный
    промпт, когда запрос пользователя совпал с одним из ``when``. Так вся
    предметная инструкция остаётся в папке модуля.
    """

    when: list[str]
    text: str

    @model_validator(mode="after")
    def _valid_hint(self) -> "ModulePromptHint":
        self.when = [
            word.strip().lower().replace("ё", "е")
            for word in self.when
            if word and word.strip()
        ]
        if not self.when:
            raise ValueError("prompt_hints.when не может быть пустым")
        if not self.text.strip():
            raise ValueError("prompt_hints.text не может быть пустым")
        return self


class ModuleManifest(BaseModel):
    """Полное описание модуля из ``module.yaml``."""

    id: str
    name: str
    version: str = "0.1.0"
    description: str = ""
    runtime: ModuleRuntime
    transport: ModuleTransport = Field(default_factory=ModuleTransport)
    lifecycle: ModuleLifecycle = Field(default_factory=ModuleLifecycle)
    tools: list[ModuleToolSpec] = Field(default_factory=list)
    events: list[ModuleEventSpec] = Field(default_factory=list)
    settings_groups: list[ModuleSettingGroup] = Field(default_factory=list)
    settings: list[ModuleSettingSpec] = Field(default_factory=list)
    agent: ModuleAgentSpec = Field(default_factory=ModuleAgentSpec)
    #: правила для общего агента, включаемые по теме запроса
    prompt_hints: list[ModulePromptHint] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_id_and_names(self) -> "ModuleManifest":
        if not MODULE_ID_RE.match(self.id):
            raise ValueError(f"недопустимый id модуля: {self.id!r}")
        prefix = f"{self.id}_"
        seen_tools: set[str] = set()
        for tool in self.tools:
            if not tool.name.startswith(prefix):
                raise ValueError(
                    f"инструмент {tool.name!r} должен начинаться с {prefix!r}"
                )
            if tool.name in seen_tools:
                raise ValueError(f"инструмент объявлен дважды: {tool.name!r}")
            seen_tools.add(tool.name)
        seen_events: set[str] = set()
        for event in self.events:
            if event.name in seen_events:
                raise ValueError(f"событие объявлено дважды: {event.name!r}")
            seen_events.add(event.name)
        seen_settings: set[str] = set()
        seen_groups: set[str] = set()
        for group in self.settings_groups:
            if group.id in seen_groups:
                raise ValueError(f"тема настроек объявлена дважды: {group.id!r}")
            seen_groups.add(group.id)
        for setting in self.settings:
            if setting.key in seen_settings:
                raise ValueError(
                    f"настройка объявлена дважды: {setting.key!r}"
                )
            seen_settings.add(setting.key)
            if setting.group and setting.group not in seen_groups:
                raise ValueError(
                    f"настройка {setting.key!r}: неизвестная тема "
                    f"{setting.group!r}"
                )
        if self.agent.enabled:
            if self.agent.tool_prefix != prefix:
                raise ValueError(
                    f"agent.tool_prefix должен быть {prefix!r}, "
                    f"а не {self.agent.tool_prefix!r}"
                )
            unknown = set(self.agent.events) - seen_events
            if unknown:
                raise ValueError(
                    f"agent.events не объявлены в events: {sorted(unknown)}"
                )
            unknown = set(self.agent.chat_events) - set(self.agent.events)
            if unknown:
                raise ValueError(
                    f"agent.chat_events не входят в agent.events: {sorted(unknown)}"
                )
            unknown = set(self.agent.telegram_events) - set(self.agent.events)
            if unknown:
                raise ValueError(
                    "agent.telegram_events не входят в agent.events: "
                    f"{sorted(unknown)}"
                )
            for label, tool_name in (
                ("reply_tool", self.agent.reply_tool),
                ("status_tool", self.agent.status_tool),
            ):
                if tool_name and tool_name not in seen_tools:
                    raise ValueError(
                        f"agent.{label} не объявлен в tools: {tool_name!r}"
                    )
            if not self.agent.reply_tool:
                raise ValueError("agent.reply_tool обязателен")
        return self

    def default_config(self) -> dict[str, Any]:
        """Конфиг из defaults всех объявленных настроек."""
        result: dict[str, Any] = {}
        for setting in self.settings:
            if setting.default is not None:
                setting_set(result, setting.key, copy.deepcopy(setting.default))
        return result

    def effective_config(self, raw: dict[str, Any] | None) -> dict[str, Any]:
        """Defaults манифеста + явный конфиг модуля (последний важнее)."""
        return _deep_merge(self.default_config(), raw or {})

    def tool_names(self) -> set[str]:
        return {tool.name for tool in self.tools}

    def tool_spec(self, name: str) -> ModuleToolSpec | None:
        for tool in self.tools:
            if tool.name == name:
                return tool
        return None

    def fingerprint(self) -> str:
        """Хеш запускаемого описания: меняется — модуль нужно перезапустить."""
        import hashlib
        import json

        raw = json.dumps(
            {
                "runtime": self.runtime.model_dump(mode="json"),
                "transport": self.transport.model_dump(mode="json"),
                "lifecycle": self.lifecycle.model_dump(mode="json"),
                "settings": [
                    setting.model_dump(mode="json") for setting in self.settings
                ],
                "agent": self.agent.model_dump(mode="json"),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def setting_get(config: dict[str, Any], key: str, default: Any = None) -> Any:
    """Читает значение по точечному пути, не падая на не-словарях."""
    node: Any = config
    for part in str(key or "").split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def setting_set(config: dict[str, Any], key: str, value: Any) -> None:
    """Пишет значение по точечному пути, создавая вложенные словари."""
    parts = str(key or "").split(".")
    node = config
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = value


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def manifest_file(module_dir: str | Path) -> Path:
    return Path(module_dir) / MANIFEST_NAME


def load_manifest(module_dir: str | Path) -> ModuleManifest:
    """Читает и валидирует манифест. Ошибки — исключениями наружу."""
    path = manifest_file(module_dir)
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: ожидался YAML-объект")
    return ModuleManifest.model_validate(data)


__all__ = [
    "MANIFEST_NAME",
    "MODULE_ID_RE",
    "ModuleAgentSpec",
    "ModuleEventSpec",
    "ModuleLifecycle",
    "ModuleManifest",
    "ModulePromptHint",
    "ModuleRuntime",
    "ModuleSettingGroup",
    "ModuleSettingOption",
    "ModuleSettingSpec",
    "ModuleToolSpec",
    "ModuleTransport",
    "load_manifest",
    "manifest_file",
    "setting_get",
    "setting_set",
]
