"""Установка скиллов и плагинов командами Claude/npx.

Поддерживается привычный синтаксис CLI ``skills``::

    npx -y skills add serejaris/kimi-skills --skill fanfiction \\
        --agent claude-code -g

Внешний процесс не запускается: репозиторий и нужный скилл находятся через
GitHub API и ставятся в папку скиллов Немуси. Поэтому Node и сам CLI не нужны,
а ``--agent``/``-g`` не меняют место установки — скилл всё равно виден модели
со следующего сообщения. Понимаются и короткие формы: ``owner/repo --skill
имя``, ``skills add owner/repo -s имя``, ссылка на GitHub.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from nemus.core.skill_store import (
    GitHubClient,
    StoreError,
    install,
    install_plugin,
    is_installed,
    is_plugin_installed,
    repo_plugins,
    repo_skills,
)
from nemus.core.skills import Skill
from nemus.utils.logger import logger

#: один репозиторий может содержать много скиллов: для поиска по имени
#: читаем дерево с запасом, а ставим без явного имени не больше этого числа
MAX_SKILLS = 200
MAX_AUTO_INSTALL = 40

#: опции с значением: как в CLI ``skills`` и в обиходных коротких записях
_VALUE_OPTIONS: dict[str, str] = {
    "--skill": "skills",
    "-s": "skills",
    "--skills": "skills",
    "--plugin": "plugin",
    "--ref": "ref",
    "--branch": "ref",
    "--revision": "ref",
    "--path": "path",
    "--subdir": "path",
    # установкой в другой агент и глобальный профиль мы не пользуемся,
    # но значения нужно съесть, чтобы они не попали в имена скиллов
    "--agent": "agent",
    "-a": "agent",
    "--target": "agent",
    "--dest": "agent",
}

#: запускаторы npm-пакетов: их самих и их флаги пропускаем
_RUNNERS = {"npx", "bunx", "pnpx", "npm", "pnpm", "yarn", "node"}

#: команды CLI, которые стоят между запускатором и источником
_ACTIONS = {"add", "install", "i", "a"}


@dataclass(frozen=True)
class InstallRequest:
    """Разобранная команда установки."""

    #: репозиторий в виде ``owner/name``
    repo: str
    #: ветка/тег (``--ref``), пусто — ветка по умолчанию
    ref: str = ""
    #: подпапка репозитория (из ссылки ``/tree/<ref>/<path>`` или ``--path``)
    path: str = ""
    #: нужные скиллы; пусто — все скиллы репозитория
    skills: tuple[str, ...] = ()
    #: имя плагина, если ставится плагин целиком
    plugin: str = ""
    #: исходная строка команды (для логов и сообщений)
    raw: str = ""

    @property
    def source(self) -> str:
        """Человеческое описание источника без длинной команды."""
        text = self.repo
        if self.path:
            text += f" ({self.path})"
        if self.ref:
            text += f"@{self.ref}"
        return text


@dataclass
class InstallResult:
    """Что получилось: установленные скиллы, плагины, пропуски и ошибки."""

    request: InstallRequest
    skills: list[Skill] = field(default_factory=list)
    plugins: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def installed(self) -> bool:
        return bool(self.skills or self.plugins)


def _parse_source(token: str) -> tuple[str, str, str]:
    """Разбирает источник: ``owner/repo``, ссылку GitHub, ``repo@ref``."""
    value = token.strip().strip("'\"")
    if not value:
        raise ValueError("Не указан репозиторий со скиллами.")

    if (
        re.match(r"^[a-z][a-z0-9+.-]*://", value, re.IGNORECASE)
        or value.startswith("git@")
        or "github.com" in value.lower()
    ):
        match = re.search(
            r"github\.com[/:]([^/]+)/([^/]+?)(?:\.git)?"
            r"(?:/tree/([^/]+)(/.*)?)?/?$",
            value,
            re.IGNORECASE,
        )
        if match is None:
            raise ValueError(f"Непонятная ссылка на репозиторий: {value}")
        repo = f"{match.group(1)}/{match.group(2)}"
        ref = (match.group(3) or "").strip()
        path = (match.group(4) or "").strip("/")
        return repo, ref, path

    value = value.strip("/")
    if value.endswith(".git"):
        value = value[:-4]
    ref = ""
    if "@" in value:
        value, ref = value.rsplit("@", 1)
        ref = ref.strip()
    parts = value.split("/")
    if len(parts) < 2 or not parts[0] or not parts[1]:
        raise ValueError(
            "Нужен репозиторий в виде owner/repo или ссылка на GitHub."
        )
    owner, name = parts[0], parts[1]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+", name
    ):
        raise ValueError(f"Неподходящее имя репозитория: {owner}/{name}")
    return f"{owner}/{name}", ref, "/".join(parts[2:])


def _command_tokens(raw: str) -> list[str]:
    """Токены команды: кавычки снимаются, запускатор и его флаги — прочь."""
    try:
        tokens = shlex.split(raw, posix=False)
    except ValueError:
        tokens = raw.split()
    tokens = [token.strip().strip("'\"") for token in tokens if token.strip()]
    if tokens and tokens[0].startswith("/"):
        tokens[0] = tokens[0].lstrip("/")

    while tokens and tokens[0].lower() in _RUNNERS:
        tokens.pop(0)
        # ``npx -y skills add``: флаги запускатора стоят до имени пакета
        while tokens and (
            tokens[0].startswith("-")
            or tokens[0].lower() in {"exec", "dlx", "run", "x"}
        ):
            tokens.pop(0)

    if tokens and tokens[0].lower() in {"skills", "skill", "skills.sh"}:
        tokens.pop(0)
        if tokens and tokens[0].lower() in _ACTIONS:
            tokens.pop(0)
    elif (
        len(tokens) > 1
        and tokens[0].lower() in _ACTIONS
        and ("/" in tokens[1] or "github.com" in tokens[1].lower())
    ):
        # короткая форма «add owner/repo»
        tokens.pop(0)
    return tokens


#: сообщение целиком является командой установки: запускатор + skills add
_INSTALL_COMMAND_RE = re.compile(
    r"^\s*/?(?:"
    r"(?:npx|bunx|pnpx|npm|pnpm|yarn)\b[^\n]*?\bskills?\s+(?:add|install)\b"
    r"|skills?\s+(?:add|install)\b"
    r")",
    re.IGNORECASE,
)


def looks_like_install_command(text: str) -> bool:
    """Похоже ли сообщение на команду установки скилла/плагина.

    Нужна явная форма (``npx … skills add`` или ``skills add``), чтобы обычная
    просьба «поставь скилл для фанфиков» шла модели, а не выполнялась вслепую.
    """
    return bool(_INSTALL_COMMAND_RE.search(text or ""))


def parse_install_command(text: str) -> InstallRequest:
    """Разбирает команду установки в запрос к магазину.

    Понимает ``npx -y skills add owner/repo --skill имя --agent claude-code
    -g``, ``skills add owner/repo``, ``owner/repo --skill имя`` и ссылку на
    GitHub. Неизвестные флаги игнорируются: главное — репозиторий и имена.
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("Пустая команда установки.")
    tokens = _command_tokens(raw)

    positionals: list[str] = []
    skills: list[str] = []
    plugin = ""
    ref = ""
    path = ""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            positionals.extend(tokens[index + 1 :])
            break
        name, equal, value = token.partition("=")
        key = _VALUE_OPTIONS.get(name.lower())
        if key and not equal:
            if index + 1 >= len(tokens):
                raise ValueError(f"У опции {name} нет значения.")
            value = tokens[index + 1]
            index += 2
        else:
            index += 1

        if key:
            value = value.strip()
            if key == "skills":
                skills.extend(
                    part.strip()
                    for part in re.split(r"[,;]", value)
                    if part.strip()
                )
            elif key == "plugin":
                plugin = value
            elif key == "ref":
                ref = value
            elif key == "path":
                path = value.strip("/").removeprefix("./")
            continue

        lowered = token.lower()
        if lowered.startswith("-"):
            continue
        positionals.append(token)

    if not positionals:
        raise ValueError(
            "Не указан репозиторий: напиши команду вида "
            "«npx -y skills add owner/repo --skill имя»."
        )
    repo, source_ref, source_path = _parse_source(positionals[0])
    # имена скиллов можно перечислить и позиционно после репозитория
    skills.extend(item for item in positionals[1:] if item)
    # уникальные, в порядке появления
    unique_skills = tuple(dict.fromkeys(skills))
    return InstallRequest(
        repo=repo,
        ref=ref or source_ref,
        path=path or source_path,
        skills=unique_skills,
        plugin=plugin,
        raw=raw,
    )


def _norm(value: str) -> str:
    """Сравнимое имя: регистр, подчёркивания и пробелы не важны."""
    return re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")


def _skill_matches(skill: object, wanted: str) -> bool:
    """Совпадает ли скилл с именем из команды (имя, папка или slug)."""
    target = _norm(wanted)
    if not target:
        return False
    names = {
        _norm(str(getattr(skill, "name", ""))),
        _norm(str(getattr(skill, "slug", ""))),
    }
    path = str(getattr(skill, "path", "") or "").rstrip("/")
    if path:
        names.add(_norm(path.split("/")[-1]))
    names.discard("")
    return target in names


def _plugin_matches(plugin: object, wanted: str) -> bool:
    target = _norm(wanted)
    if not target:
        return False
    return target in {
        _norm(str(getattr(plugin, "name", ""))),
        _norm(str(getattr(plugin, "slug", ""))),
    }


def _shared_path(skill_path: str, wanted: str) -> bool:
    """Лежит ли скилл в выбранной подпапке репозитория."""
    skill_path = (skill_path or "").strip("/")
    wanted = (wanted or "").strip("/")
    if not wanted:
        return True
    return skill_path == wanted or skill_path.startswith(wanted + "/")


def _available(names: list[str], limit: int = 40) -> str:
    """Короткий список доступных имён для сообщения об ошибке."""
    if not names:
        return "в репозитории не нашлось скиллов"
    shown = sorted(set(names))[:limit]
    text = ", ".join(shown)
    if len(set(names)) > limit:
        text += ", …"
    return text


def _unmatched(request: InstallRequest, skills: list) -> list[str]:
    """Запрошенные имена, которых нет в репозитории."""
    return [
        wanted
        for wanted in request.skills
        if not any(_skill_matches(skill, wanted) for skill in skills)
    ]


def install_from_command(
    text: str,
    directory: str | Path | None = None,
    client: GitHubClient | None = None,
) -> InstallResult:
    """Ставит скилл или плагин по команде Claude/npx.

    Команда разбирается, репозиторий читается через GitHub, найденные
    скиллы скачиваются в папку скиллов. Уже установленное не перезаписывается
    и попадает в ``skipped``. ``StoreError`` — репозиторий/скилл не найден,
    сеть недоступна или скачивание не удалось.
    """
    request = parse_install_command(text)
    client = client or GitHubClient()
    result = InstallResult(request=request)

    if request.plugin:
        plugins = repo_plugins(client, request.repo, request.ref, limit=60)
        matched_plugins = [
            plugin for plugin in plugins if _plugin_matches(plugin, request.plugin)
        ]
        if not matched_plugins:
            raise StoreError(
                f"Плагин «{request.plugin}» не найден в {request.repo}. "
                f"Доступны: {_available([plugin.name for plugin in plugins])}."
            )
        for plugin in matched_plugins:
            if is_plugin_installed(plugin, directory):
                result.skipped.append(plugin.name)
                continue
            folder = install_plugin(plugin, directory, client)
            result.plugins.append(folder)
            logger.info(f"Скиллы: плагин «{folder}» установлен из {plugin.repo}")
        return result

    skills = repo_skills(client, request.repo, request.ref, limit=MAX_SKILLS)
    if request.path:
        # подпапку ищем и по точному пути: ссылка может указывать на скилл
        skills = [skill for skill in skills if _shared_path(skill.path, request.path)]
    if request.skills:
        matched = [
            skill
            for skill in skills
            if any(_skill_matches(skill, wanted) for wanted in request.skills)
        ]
        missing = _unmatched(request, skills)
        if missing:
            result.errors.append(
                f"Не найдено в {request.repo}: {', '.join(missing)}. "
                f"Доступны: {_available([skill.name for skill in skills])}."
            )
        if not matched:
            raise StoreError(result.errors[-1])
    else:
        matched = list(skills)

    if not matched:
        raise StoreError(
            f"В {request.repo} не нашлось скиллов. Проверь имя репозитория."
        )
    # явный --skill ставим целиком: это осознанный выбор пользователя
    if not request.skills and len(matched) > MAX_AUTO_INSTALL:
        result.errors.append(
            f"В репозитории {len(matched)} скиллов — ставлю первые "
            f"{MAX_AUTO_INSTALL}. Уточнить нужный: --skill имя."
        )
        matched = matched[:MAX_AUTO_INSTALL]

    for skill in matched:
        if is_installed(skill, directory):
            result.skipped.append(skill.name)
            continue
        try:
            installed = install(skill, directory, client)
        except StoreError as exc:
            if len(matched) == 1:
                raise
            result.errors.append(f"{skill.name}: {exc}")
            continue
        result.skills.append(installed)
        logger.info(
            f"Скиллы: «{installed.name}» установлен из {skill.repo}:{skill.path}"
        )
    return result


def format_install_result(result: InstallResult) -> str:
    """Короткий отчёт для чата и инструмента."""
    lines: list[str] = []
    for skill in result.skills:
        description = (skill.description or "без описания").strip()
        lines.append(f"✅ Скилл «{skill.name}» — {description}")
    for folder in result.plugins:
        lines.append(f"✅ Плагин «{folder}» установлен вместе со скиллами и командами.")
    for name in result.skipped:
        lines.append(f"• «{name}» уже установлен — оставил как есть.")
    for error in result.errors:
        lines.append(f"⚠️ {error}")
    if result.skills:
        names = ", ".join(f"«{skill.name}»" for skill in result.skills)
        lines.append(
            f"\nГотово: {names} в папке скиллов и уже в системном промпте. "
            "Чтобы применить прямо сейчас, загрузи его через load_skill."
        )
    if result.plugins:
        lines.append(
            "\nСкиллы и команды плагина подхватятся со следующего сообщения; "
            "загрузить нужный скилл можно через load_skill."
        )
    if not lines:
        lines.append("Ничего не установлено.")
    return "\n".join(lines)


__all__ = [
    "InstallRequest",
    "InstallResult",
    "format_install_result",
    "install_from_command",
    "looks_like_install_command",
    "parse_install_command",
]
