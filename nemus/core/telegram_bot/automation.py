"""Команды модулей, автопилота и самовосстановления."""

from __future__ import annotations

import asyncio
from typing import Any

from . import progress


class AutomationMixin:
    async def _cmd_modules(self, update: Any, context: Any) -> None:
        """Список модулей без запуска тяжёлых процессов."""
        if not self._authorized(update):
            await self._deny(update)
            return
        manager = getattr(getattr(self, "core", None), "modules", None)
        if manager is None:
            await update.message.reply_text("Менеджер модулей не подключён.")
            return
        rows = manager.status()
        if not rows:
            await update.message.reply_text(
                "Модулей нет. Положи модуль в modules/<id>/module.yaml."
            )
            return
        lines = ["Модули:"]
        for row in rows:
            mark = "✅" if row["enabled"] else "⚪"
            lines.append(
                f"{mark} {row['id']} — {row['name']} {row['version']}: "
                f"{row['state']}, инструментов {len(row['tools'])}"
            )
        lines += [
            "",
            "Управление: `/module <id> on|off|start|stop|restart`",
            "После `/module <id> start` модуль сам шлёт события и инструменты.",
        ]
        await update.message.reply_text("\n".join(lines))


    async def _cmd_module(self, update: Any, context: Any) -> None:
        """Включение, выключение и lifecycle одного модуля."""
        if not self._authorized(update):
            await self._deny(update)
            return
        manager = getattr(getattr(self, "core", None), "modules", None)
        if manager is None:
            await update.message.reply_text("Менеджер модулей не подключён.")
            return
        args = list(getattr(context, "args", None) or [])
        if not args:
            await update.message.reply_text(
                "Формат: `/module <id> on|off|start|stop|restart`"
            )
            return
        module_id = str(args[0]).strip()
        action = str(args[1]).strip().lower() if len(args) > 1 else "status"
        row = next(
            (item for item in manager.status() if item["id"] == module_id),
            None,
        )
        if row is None:
            await update.message.reply_text(
                f"Модуль {module_id!r} не найден. Открой /modules."
            )
            return
        if action in {"on", "off"}:
            from nemus.config import ModuleItemConfig, save_config
            from nemus.core.factory import _sync_modules


            item = self.config.modules.items.get(module_id)
            if item is None:
                item = ModuleItemConfig()
                self.config.modules.items[module_id] = item
            item.enabled = action == "on"
            save_config(self.config.model_copy(deep=True))
            _sync_modules(self.core.registry, self.config, manager)
            await update.message.reply_text(
                f"Модуль {module_id}: {'включён' if item.enabled else 'выключен'}."
            )
            return
        if action == "start":
            ok = await asyncio.to_thread(manager.start, module_id)
            await update.message.reply_text(
                f"Модуль {module_id}: "
                + ("запущен." if ok else "не запустился, смотри /modules.")
            )
            return
        if action == "stop":
            ok = await asyncio.to_thread(manager.stop, module_id)
            await update.message.reply_text(
                f"Модуль {module_id}: "
                + ("остановлен." if ok else "не найден.")
            )
            return
        if action == "restart":
            await asyncio.to_thread(manager.stop, module_id)
            ok = await asyncio.to_thread(manager.start, module_id)
            await update.message.reply_text(
                f"Модуль {module_id}: "
                + ("перезапущен." if ok else "не перезапустился.")
            )
            return
        tools = ", ".join(row["tools"]) or "—"
        await update.message.reply_text(
            f"{row['id']} — {row['name']} {row['version']}\n"
            f"enabled: {row['enabled']}\n"
            f"state: {row['state']}\n"
            f"error: {row['error'] or '—'}\n"
            f"tools: {tools}"
        )


    async def _cmd_auto(self, update: Any, context: Any) -> None:
        """Управление проактивным автопилотом."""
        if not self._authorized(update):
            await self._deny(update)
            return
        if self._autopilot is None:
            await update.message.reply_text("Автопилот не инициализирован.")
            return
        args = [part.lower() for part in (context.args or [])]
        try:
            if args and args[0] in ("on", "off", "вкл", "выкл"):
                value = args[0] in ("on", "вкл")
                self._autopilot.set_enabled(value)
                await update.message.reply_text(
                    "Автопилот включён." if value else "Автопилот выключен."
                )
                return
            if args and args[0] in (
                "idle",
                "boredom",
                "autonomy",
                "скука",
                "самостоятельность",
            ):
                # «Сообщения от скуки» — самостоятельные реплики по активности
                # за ПК. Их можно гасить отдельно, не выключая правила
                # автопилота (лог, диск, батарея).
                autonomy = self.config.autopilot.autonomy
                if len(args) > 1 and args[1] in ("on", "off", "вкл", "выкл"):
                    value = args[1] in ("on", "вкл")
                else:
                    value = not autonomy.enabled
                autonomy.enabled = value
                from nemus.config import save_config

                save_config(self.config.model_copy(deep=True))
                await update.message.reply_text(
                    "Сообщения от скуки включены."
                    if value
                    else "Сообщения от скуки выключены — писать первой не буду."
                )
                return
            if args and args[0] in ("check", "проверить"):
                sent = await asyncio.to_thread(self._autopilot.check_now)
                await update.message.reply_text(
                    f"Проверка завершена, новых событий: {sent}."
                )
                return
            if args and args[0] in ("events", "события"):
                text = self._autopilot.events_text()
            elif args and args[0] in ("rules", "правила"):
                text = self._autopilot.rules_text()
            else:
                text = self._autopilot.status_text()
        except Exception as exc:  # noqa: BLE001
            await update.message.reply_text(f"Автопилот: {exc}")
            return
        await progress.start_message(
            self._app.bot,
            update.effective_chat.id,
            text,
            reply_to=update.message.message_id,
        )


    async def _cmd_heal(self, update: Any, context: Any) -> None:
        """Список инцидентов, диагноз, применение и откат патча."""
        if not self._authorized(update):
            await self._deny(update)
            return
        manager = self._healing
        if manager is None:
            await update.message.reply_text("Self-healing не инициализирован.")
            return
        args = [part for part in (context.args or [])]
        command = args[0].lower() if args else ""
        if command in ("on", "вкл"):
            self.config.healing.enabled = True
            manager.start()
            await update.message.reply_text("Self-healing включён.")
            return
        if command in ("off", "выкл"):
            self.config.healing.enabled = False
            manager.stop()
            await update.message.reply_text("Self-healing выключен.")
            return
        if command in ("scan", "скан"):
            count = await asyncio.to_thread(manager.scan_now)
            await update.message.reply_text(f"Новых инцидентов: {count}.")
            return
        if command in ("show", "показать") and len(args) > 1:
            text = manager.incident_text(args[1])
        elif command in ("apply", "применить") and len(args) > 1:
            ok, text = await asyncio.to_thread(manager.apply, args[1])
            if ok:
                await update.message.reply_text(f"✅ {text}")
                return
            await update.message.reply_text(f"❌ {text}")
            return
        elif command in ("reject", "отклонить") and len(args) > 1:
            ok, text = await asyncio.to_thread(manager.reject, args[1])
            await update.message.reply_text(("✅ " if ok else "❌ ") + text)
            return
        elif command in ("rollback", "откат") and len(args) > 1:
            ok, text = await asyncio.to_thread(manager.rollback, args[1])
            await update.message.reply_text(("✅ " if ok else "❌ ") + text)
            return
        elif command in ("list", "список") or not command:
            text = manager.status_text() + "\n\n" + manager.list_text()
        else:
            text = "Формат: `/heal`, `/heal show ID`, `/heal apply ID`, "
            "`/heal reject ID`, `/heal rollback ID`, `/heal scan`."
        await progress.start_message(
            self._app.bot,
            update.effective_chat.id,
            text,
            reply_to=update.message.message_id,
        )

