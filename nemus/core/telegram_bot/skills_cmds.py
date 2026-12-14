"""Команды скиллов и макросов."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from nemus.core.telegram_ux import (
    main_menu_rows,
    skill_details_text,
    skill_not_found_text,
    skills_list_text,
)
from nemus.utils.logger import logger

from . import progress


class SkillsMixin:
    def _is_skill_command(self, text: str) -> bool:
        """Первый токен — имя установленного скилла (``/имя``)?"""
        token = text.lstrip().split(maxsplit=1)[0].lstrip("/").strip().lower()
        if not token:
            return False
        if self._skill_names is None:
            try:
                from nemus.core.skills import load_skills


                cfg = getattr(self.config, "skills", None)
                skills = load_skills(
                    getattr(cfg, "dir", ".agents/skills"),
                    disabled=getattr(cfg, "disabled", ()) if cfg else (),
                )
                self._skill_names = {skill.name.lower() for skill in skills}
            except OSError as exc:
                logger.warning(f"Telegram: не удалось прочитать скиллы: {exc}")
                self._skill_names = set()
        return token in self._skill_names


    def _skills(self) -> list[Any]:
        """Установленные скиллы; битая папка не должна ломать /skills."""
        cfg = getattr(self.config, "skills", None)
        try:
            from nemus.core.skills import load_skills


            return load_skills(
                getattr(cfg, "dir", None) if cfg else None,
                disabled=getattr(cfg, "disabled", ()) if cfg else (),
            )
        except OSError as exc:
            logger.warning(f"Telegram: не удалось прочитать скиллы: {exc}")
            return []


    def _skill_plugin_name(self, skill: Any) -> str:
        """Имя плагина скилла или пустая строка."""
        cfg = getattr(self.config, "skills", None)
        try:
            from nemus.core.skills import skill_plugin


            return skill_plugin(
                getattr(skill, "path", Path()),
                getattr(cfg, "dir", None) if cfg else None,
            )
        except OSError:
            return ""


    def _mcp_names(self) -> list[str]:
        """Только включённые MCP-серверы из конфига, без сети."""
        mcp = getattr(self.config, "mcp", None)
        if mcp is None or not getattr(mcp, "enabled", False):
            return []
        names: list[str] = []
        for server in getattr(mcp, "servers", ()):
            if not getattr(server, "enabled", False):
                continue
            name = str(getattr(server, "name", "") or "").strip()
            if not name:
                command = str(getattr(server, "command", "") or "").strip()
                name = Path(command).name if command else ""
            if name:
                names.append(name)
        return names


    def _find_skill(self, name: str) -> Any | None:
        """Точное имя скилла без учёта регистра; ведущий / не мешает."""
        wanted = (name or "").strip().lstrip("/").lower()
        for skill in self._skills():
            if str(getattr(skill, "name", "")).lower() == wanted:
                return skill
        return None


    def _skills_text(self) -> str:
        """Текст списка скиллов — один и тот же для чата и ephemeral."""
        entries = [
            (
                skill.name,
                self._skill_plugin_name(skill),
                getattr(skill, "kind", "skill"),
            )
            for skill in self._skills()
        ]
        return skills_list_text(entries, self._mcp_names())


    async def _send_skills(
        self,
        chat_id: int,
        reply_to: int | None = None,
        reply_markup: Any | None = None,
    ) -> None:
        """Список установленных скиллов и MCP-серверов."""
        await progress.start_message(
            self._app.bot,
            chat_id,
            self._skills_text(),
            reply_to=reply_to,
            reply_markup=reply_markup,
        )


    def _macros_text(self, args: list[str]) -> str:
        """Текст `/macros`: список сохранённых макросов или шаги одного."""
        tool = None
        registry = getattr(self.agent, "registry", None)
        getter = getattr(registry, "get", None)
        if callable(getter):
            try:
                tool = getter("run_macro")
            except Exception:  # noqa: BLE001
                tool = None
        if tool is None:
            return "⚠️ Инструмент макросов в этой сборке недоступен."
        name = " ".join(part for part in args if part).strip()
        try:
            if name:
                result = tool.execute(action="show", name=name)
            else:
                result = tool.execute(action="list")
        except Exception as exc:  # noqa: BLE001 — команда не должна падать
            logger.warning(f"Telegram: /macros: {exc}")
            return "⚠️ Не удалось прочитать макросы."
        if not result.ok:
            return f"⚠️ {result.content}"
        text = result.content
        if not name:
            text += (
                "\n\nПоказать шаги: /macros имя. Удалить или изменить — попроси "
                "словами: «удали макрос трасса» / «поменяй в трассе второй шаг»."
            )
        return text


    async def _cmd_macros(self, update: Any, context: Any) -> None:
        """`/macros` — сохранённые макросы; `/macros имя` — их шаги."""
        if not self._authorized(update):
            await self._deny(update)
            return
        args = [str(arg) for arg in (getattr(context, "args", None) or ())]
        await progress.start_message(
            self._app.bot,
            update.effective_chat.id,
            self._macros_text(args),
            reply_to=update.message.message_id,
        )


    def _install_skill_text(self, spec: str) -> str:
        """Ставит скилл/плагин командой Claude и возвращает отчёт."""
        from nemus.core.skill_install import (
            format_install_result,
            install_from_command,
        )
        from nemus.core.skill_store import StoreError

        if not spec.strip():
            return (
                "Напиши команду установки. Пример:\n"
                "`/skills add npx -y skills add owner/repo --skill имя`\n"
                "Можно прислать и саму команду Claude: «npx -y skills add …»."
            )
        cfg = getattr(self.config, "skills", None)
        directory = getattr(cfg, "dir", None) if cfg else None
        try:
            result = install_from_command(spec, directory)
        except (StoreError, ValueError) as exc:
            return f"⚠️ Не удалось установить: {exc}"
        # состав скиллов изменился — перечитаем при следующем «/имя»
        self._skill_names = None
        return format_install_result(result)


    async def _cmd_skills(self, update: Any, context: Any) -> None:
        """`/skills` — список; `/skills имя` — справка; `/skills add` — установка."""
        if not self._authorized(update):
            await self._deny(update)
            return
        chat_id = update.effective_chat.id
        args = list(getattr(context, "args", None) or ())
        keyboard = self._keyboard(main_menu_rows(self._hints_active(chat_id)))
        if args and str(args[0]).strip().lower() in {
            "add",
            "install",
            "установи",
            "установить",
        }:
            spec = " ".join(str(arg) for arg in args[1:]).strip()
            reply = await asyncio.to_thread(self._install_skill_text, spec)
            await progress.start_message(
                self._app.bot,
                chat_id,
                reply,
                reply_to=update.message.message_id,
                reply_markup=keyboard,
            )
            return
        if not args:
            await self._send_skills(
                chat_id,
                reply_to=update.message.message_id,
                reply_markup=keyboard,
            )
            return
        skill = self._find_skill(str(args[0]))
        if skill is None:
            text = skill_not_found_text()
        else:
            text = skill_details_text(
                skill.name,
                getattr(skill, "description", ""),
                self._skill_plugin_name(skill),
                getattr(skill, "kind", "skill"),
            )
        await progress.start_message(
            self._app.bot,
            chat_id,
            text,
            reply_to=update.message.message_id,
            reply_markup=keyboard,
        )

