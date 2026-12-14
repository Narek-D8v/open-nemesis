"""Фоновые команды: /run, /jobs, /log, /kill, расписание."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from . import progress


class JobsMixin:
    async def _cmd_run(self, update: Any, context: Any) -> None:
        """Запускает долгую команду в фоне и присылает уведомление."""
        if not self._authorized(update):
            await self._deny(update)
            return
        raw = (update.message.text or "").strip()
        parts = raw.split(maxsplit=1)
        command = parts[1].strip() if len(parts) > 1 else ""
        if not command:
            await update.message.reply_text(
                "Формат: `/run команда`\n"
                "Например: `/run python -m http.server 8000`\n"
                "Команда выполняется в рабочей папке; `/jobs` — список, "
                "`/log ID` — вывод, `/kill ID` — остановить.",
                parse_mode="Markdown",
            )
            return
        chat_id = update.effective_chat.id
        try:
            job = await asyncio.to_thread(self._jobs.start, command, chat_id)
        except Exception as exc:  # noqa: BLE001
            await update.message.reply_text(f"Не удалось запустить: {exc}")
            return
        await update.message.reply_text(
            f"▶️ Фоновая команда #{job.job_id} запущена.\n"
            f"Узнать вывод: /log {job.job_id}\n"
            f"Остановить: /kill {job.job_id}"
        )


    def _run_scheduled(self, task: Any) -> str:
        """Выполняет задачу по расписанию тем же путём, что и сообщение в чате.

        Так задача идёт через обычную очередь задач: получает прогресс,
        стриминг и финальный ответ в том же диалоге, а не пишет в чат из
        обходных путей.
        """
        if self._loop is None or self._app is None:
            raise RuntimeError("Telegram-бот не запущен")
        chat_id = int(task.chat_id or self._notify_chat_id or 0)
        if not chat_id:
            raise RuntimeError("не известен чат для задачи расписания")
        cfg = getattr(self.config, "scheduler", None)
        minutes = int(getattr(cfg, "max_minutes", 30) or 0)
        future = asyncio.run_coroutine_threadsafe(
            self._run_task_for(
                chat_id=chat_id,
                user_id=None,
                message_id=None,
                text=task.prompt,
                observe=False,
                source_text=task.prompt,
            ),
            self._loop,
        )
        # Ждём завершения, чтобы планировщик знал результат и мог повторить.
        future.result(timeout=minutes * 60 if minutes else None)
        return ""


    async def _cmd_schedule(self, update: Any, context: Any) -> None:
        """`/schedule` — фоновые задачи по расписанию."""
        if not self._authorized(update):
            await self._deny(update)
            return
        if self._scheduler is None:
            await update.message.reply_text(
                "Планировщик выключен или не запустился (scheduler.enabled)."
            )
            return
        raw = (update.message.text or "").strip()
        args = raw.split(maxsplit=1)
        rest = args[1].strip() if len(args) > 1 else ""
        chat_id = update.effective_chat.id
        reply = ""
        parts = rest.split(maxsplit=2)
        try:
            if not rest:
                reply = self._scheduler.describe()
            elif parts[0] == "del" and len(parts) > 1:
                ok = self._scheduler.cancel(parts[1])
                reply = "Задача удалена." if ok else "Такой задачи нет."
            elif parts[0] == "run" and len(parts) > 1:
                ok = self._scheduler.run_now(parts[1])
                reply = "Запускаю." if ok else "Такой задачи нет."
            elif parts[0] in ("daily", "at") and len(parts) > 2:
                task = self._scheduler.add(
                    parts[2], at=parts[1], chat_id=chat_id
                )
                reply = f"Добавлено: {task.id} — ежедневно в {parts[1]}."
            elif parts[0] == "every" and len(parts) > 2:
                task = self._scheduler.add(
                    parts[2], interval_minutes=int(parts[1]), chat_id=chat_id
                )
                reply = f"Добавлено: {task.id} — каждые {parts[1]} мин."
            elif parts[0] == "once" and len(parts) > 1:
                task = self._scheduler.add(parts[1], chat_id=chat_id)
                reply = f"Добавлено: {task.id} — один раз, скоро."
            elif parts[0].isdigit() and len(parts) > 1:
                task = self._scheduler.add(
                    parts[1], interval_minutes=int(parts[0]), chat_id=chat_id
                )
                reply = f"Добавлено: {task.id} — каждые {parts[0]} мин."
            else:
                reply = (
                    "Формат:\n"
                    "`/schedule` — список\n"
                    "`/schedule 30 проверь сайт` — каждые 30 минут\n"
                    "`/schedule daily 09:30 сводка дня` — каждый день\n"
                    "`/schedule once напомни о встрече` — один раз\n"
                    "`/schedule run ID` и `/schedule del ID`"
                )
        except (ValueError, TypeError) as exc:
            reply = f"Не получилось: {exc}"
        await progress.start_message(
            self._app.bot, chat_id, reply, reply_to=update.message.message_id
        )


    async def _cmd_jobs(self, update: Any, context: Any) -> None:
        """Список фоновых команд."""
        if not self._authorized(update):
            await self._deny(update)
            return
        jobs = self._jobs.list(limit=15)
        if not jobs:
            await update.message.reply_text(
                "Фоновых команд нет. Запустить: `/run команда`.",
                parse_mode="Markdown",
            )
            return
        lines = ["**Фоновые команды**"]
        for job in jobs:
            snap = job.snapshot()
            if snap.running:
                state = "▶️ выполняется"
            elif snap.exit_code == 0:
                state = "✅ готово"
            else:
                state = f"❌ код {snap.exit_code}"
            started = time.strftime("%d.%m %H:%M", time.localtime(snap.started_at))
            short = job.command.replace("`", "'")
            if len(short) > 90:
                short = short[:87] + "…"
            lines.append(f"• #{snap.job_id} — {state}, {started}\n  `{short}`")
        lines.append("\n`/log ID` — вывод, `/kill ID` — остановить")
        await progress.start_message(
            self._app.bot,
            update.effective_chat.id,
            "\n".join(lines),
            reply_to=update.message.message_id,
        )


    async def _cmd_log(self, update: Any, context: Any) -> None:
        """Хвост вывода фоновой команды."""
        if not self._authorized(update):
            await self._deny(update)
            return
        parts = (update.message.text or "").split()
        if len(parts) < 2 or not parts[1].isdigit():
            await update.message.reply_text("Формат: `/log ID [строк]`.")
            return
        job = self._jobs.get(int(parts[1]))
        if job is None:
            await update.message.reply_text("Такой фоновой команды нет. Список: /jobs")
            return
        lines = 60
        if len(parts) > 2 and parts[2].isdigit():
            lines = max(1, min(200, int(parts[2])))
        snap = job.snapshot()
        state = "выполняется" if snap.running else f"завершена (код {snap.exit_code})"
        text = f"**Команда #{snap.job_id}** — {state}\n```\n{job.tail(lines)}\n```"
        await progress.start_message(
            self._app.bot,
            update.effective_chat.id,
            text,
            reply_to=update.message.message_id,
        )


    async def _cmd_kill(self, update: Any, context: Any) -> None:
        """Останавливает фоновую команду."""
        if not self._authorized(update):
            await self._deny(update)
            return
        parts = (update.message.text or "").split()
        if len(parts) < 2 or not parts[1].isdigit():
            await update.message.reply_text("Формат: `/kill ID`. Список: /jobs")
            return
        stopped = await asyncio.to_thread(self._jobs.stop, int(parts[1]))
        if stopped:
            await update.message.reply_text(
                f"🛑 Команда #{parts[1]} остановлена."
            )
        else:
            await update.message.reply_text(
                "Не нашла такую команду или она уже завершилась. Список: /jobs"
            )

