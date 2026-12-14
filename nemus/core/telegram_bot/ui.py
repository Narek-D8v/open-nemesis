"""Подсказки, клавиатуры и брейншторм."""

from __future__ import annotations

from html import escape
from typing import Any

from nemus.core.brainstorm import ChoiceGroup, ChoiceOption, build_answers, choice_lines
from nemus.core.telegram_format import strip_html
from nemus.core.telegram_ux import (
    HINT_MUTED_PREFIX,
    HINT_SHOWN_PREFIX,
    error_rows,
    first_hint_rows,
    first_hint_text,
)
from nemus.utils.logger import logger

from . import progress


class UIMixin:
    @property
    def _hints_enabled(self) -> bool:
        """Включены ли подсказки глобально."""
        return bool(getattr(self.cfg, "hints_enabled", True))


    def _hint_shown(self, chat_id: int) -> bool:
        """Показывали ли уже первую подсказку в этом чате."""
        memory = getattr(self, "memory", None)
        if memory is not None:
            return memory.get_meta(HINT_SHOWN_PREFIX + str(chat_id)) == "1"
        return chat_id in self._hints_shown


    def _mark_hint_shown(self, chat_id: int) -> None:
        """Запоминает факт показа первой подсказки."""
        self._hints_shown.add(chat_id)
        memory = getattr(self, "memory", None)
        if memory is not None:
            memory.set_meta(HINT_SHOWN_PREFIX + str(chat_id), "1")


    def _hint_muted(self, chat_id: int) -> bool:
        """Отключил ли пользователь подсказки в этом чате."""
        memory = getattr(self, "memory", None)
        if memory is not None:
            return memory.get_meta(HINT_MUTED_PREFIX + str(chat_id)) == "1"
        return chat_id in self._hints_muted


    def _set_hint_muted(self, chat_id: int, muted: bool) -> None:
        """Включает или выключает подсказки для одного чата."""
        if muted:
            self._hints_muted.add(chat_id)
        else:
            self._hints_muted.discard(chat_id)
        memory = getattr(self, "memory", None)
        if memory is not None:
            memory.set_meta(
                HINT_MUTED_PREFIX + str(chat_id), "1" if muted else "0"
            )


    def _hints_active(self, chat_id: int) -> bool:
        """Глобальные подсказки включены и чат не нажал «Больше не показывать»."""
        return self._hints_enabled and not self._hint_muted(chat_id)


    def _keyboard(self, rows: list[list[tuple[str, str]]]) -> Any | None:
        """Собирает inline-клавиатуру из пар «подпись, callback»."""
        if not rows:
            return None
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup


        def short(label: str) -> str:
            """Telegram ограничивает подпись кнопки 64 байтами UTF-8."""
            text = str(label)
            while len(text.encode("utf-8")) > 60 and len(text) > 1:
                text = text[:-1]
            return text


        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(short(label), callback_data=data)
                    for label, data in row
                ]
                for row in rows
            ]
        )


    def _error_keyboard(self, chat_id: int) -> Any | None:
        """Кнопки восстановления; «Повторить» — только если есть что повторять."""
        return self._keyboard(error_rows(chat_id in self._last_tasks))


    def _brainstorm_markup(
        self, group: ChoiceGroup, group_index: int
    ) -> Any | None:
        """Inline-кнопки одного вопроса: по кнопке на каждый вариант."""
        rows: list[list[tuple[str, str]]] = []
        for option_index, option in enumerate(group.options):
            label = (
                f"{option.label}) Свой вариант"
                if option.custom
                else f"{option.label}) {option.text}"
            )
            rows.append([(label, f"bs:{group_index}:{option_index}")])
        rows.append([("✖ Отмена", "bs:cancel")])
        return self._keyboard(rows)


    def _brainstorm_text(self, state: dict[str, Any], note: str = "") -> str:
        """Текст текущего вопроса с вариантами и подсказкой про свой ответ."""
        groups: list[ChoiceGroup] = state["groups"]
        index = int(state["index"])
        group = groups[index]
        lines: list[str] = []
        if note:
            lines.extend([note, ""])
        lines.extend(
            [
                f"<b>Вопрос {index + 1} из {len(groups)}</b>",
                f"<b>{escape(group.title)}</b>",
                "",
            ]
        )
        for option in group.options:
            lines.append(f"<b>{option.label})</b> {escape(option.text)}")
        if state.get("awaiting_custom"):
            lines.extend(["", "✍️ Напишите свой вариант одним сообщением."])
        return "\n".join(lines)


    def _brainstorm_note(
        self,
        group: ChoiceGroup,
        group_index: int,
        option: ChoiceOption,
        custom_text: str = "",
    ) -> str:
        """Короткая строка «что выбрано» над следующим вопросом."""
        value = custom_text.strip() if option.custom else option.text
        return (
            f"✅ <b>{group_index + 1}. {escape(group.title)}</b>\n"
            f"{escape(value)}"
        )


    async def _edit_brainstorm_message(
        self,
        chat_id: int,
        message_id: int | None,
        text: str,
        reply_markup: Any | None,
    ) -> bool:
        """Правит сообщение вопроса; при сбое HTML пробует обычный текст."""
        if not message_id:
            return False
        for body, mode in ((text, "HTML"), (strip_html(text), None)):
            try:
                await self._app.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=body,
                    parse_mode=mode,
                    reply_markup=reply_markup,
                )
                return True
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"Telegram: не удалось обновить вопрос: {exc}")
        return False


    async def _send_brainstorm(
        self,
        chat_id: int,
        message_id: int | None,
        groups: list[ChoiceGroup],
        *,
        user_id: int | None = None,
        chat_type: str | None = None,
    ) -> None:
        """Начинает опрос: первое сообщение содержит только первый вопрос."""
        state: dict[str, Any] = {
            "groups": groups,
            "selected": {},
            "custom": {},
            "index": 0,
            "awaiting_custom": False,
            "source_message_id": message_id,
            "prompt_message_id": None,
            "user_id": user_id,
            "chat_type": chat_type,
        }
        self._brainstorm[chat_id] = state
        prompt_id = await progress.start_message(
            self._app.bot,
            chat_id,
            self._brainstorm_text(state),
            reply_to=message_id,
            reply_markup=self._brainstorm_markup(groups[0], 0),
            return_message_id=True,
            raw_html=True,
        )
        state["prompt_message_id"] = prompt_id


    async def _advance_brainstorm(
        self,
        chat_id: int,
        state: dict[str, Any],
        *,
        note: str = "",
        message_id: int | None = None,
    ) -> None:
        """Показывает следующий вопрос или завершает опрос и запускает задачу."""
        groups: list[ChoiceGroup] = state["groups"]
        index = int(state["index"])
        if index >= len(groups):
            await self._finish_brainstorm(chat_id, state, message_id=message_id)
            return
        text = self._brainstorm_text(state, note)
        markup = self._brainstorm_markup(groups[index], index)
        if await self._edit_brainstorm_message(chat_id, message_id, text, markup):
            return
        state["prompt_message_id"] = await progress.start_message(
            self._app.bot,
            chat_id,
            text,
            reply_markup=markup,
            return_message_id=True,
            raw_html=True,
        )


    async def _finish_brainstorm(
        self,
        chat_id: int,
        state: dict[str, Any],
        *,
        message_id: int | None = None,
    ) -> None:
        """Показывает сводку, отправляет ответы агенту и запускает работу."""
        groups: list[ChoiceGroup] = state["groups"]
        selected: dict[int, int] = state["selected"]
        custom: dict[int, str] = state["custom"]
        summary = "✅ Все ответы получены:\n\n" + "\n".join(
            choice_lines(groups, selected, custom)
        )
        summary += "\n\nПриступаю."
        if not await self._edit_brainstorm_message(
            chat_id, message_id, summary, None
        ):
            await progress.start_message(self._app.bot, chat_id, summary)
        answers = build_answers(groups, selected, custom)
        source = state.get("source_message_id")
        self._brainstorm.pop(chat_id, None)
        await self._run_task_for(
            chat_id=chat_id,
            user_id=state.get("user_id"),
            message_id=source,
            text=answers,
            chat_type=state.get("chat_type"),
        )


    async def _on_brainstorm_callback(self, query: Any) -> None:
        """Ответ на текущий вопрос: отметить вариант и открыть следующий."""
        data = query.data or ""
        message = getattr(query, "message", None)
        chat_id = getattr(message, "chat_id", None) or getattr(
            getattr(message, "chat", None), "id", None
        )
        if chat_id is None:
            await query.answer("Кнопка устарела", show_alert=True)
            return
        chat_id = int(chat_id)
        state = self._brainstorm.get(chat_id)
        if state is None:
            await query.answer("Кнопка устарела", show_alert=True)
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
            return
        groups: list[ChoiceGroup] = state["groups"]
        selected: dict[int, int] = state["selected"]
        message_id = getattr(message, "message_id", None)


        if data == "bs:cancel":
            self._brainstorm.pop(chat_id, None)
            # Если задача всё-таки успела стартовать — останавливаем и её.
            self._request_stop(chat_id)
            cancelled = (
                "⏹ Брейншторм отменён. Можете сразу написать новую задачу."
            )
            # Если правка не удалась, старое сообщение с кнопками осталось
            # бы живым: пишем подтверждение отдельно.
            if not await self._edit_brainstorm_message(
                chat_id,
                message_id or state.get("prompt_message_id"),
                cancelled,
                None,
            ):
                await progress.start_message(self._app.bot, chat_id, cancelled)
            await query.answer("Отменено")
            return


        parts = data.split(":")
        if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
            await query.answer("Кнопка устарела")
            return
        group_index = int(parts[1])
        option_index = int(parts[2])
        index = int(state["index"])
        if group_index != index:
            await query.answer("Этот вопрос уже пройден", show_alert=True)
            return
        if not (0 <= group_index < len(groups)):
            await query.answer("Кнопка устарела")
            return
        group = groups[group_index]
        if not (0 <= option_index < len(group.options)):
            await query.answer("Кнопка устарела")
            return
        option = group.options[option_index]
        selected[group_index] = option_index
        state["user_id"] = getattr(query.from_user, "id", state.get("user_id"))
        state["chat_type"] = getattr(
            getattr(message, "chat", None), "type", state.get("chat_type")
        )
        state["awaiting_custom"] = option.custom
        if option.custom:
            state["prompt_message_id"] = message_id or state.get(
                "prompt_message_id"
            )
            await self._edit_brainstorm_message(
                chat_id,
                state["prompt_message_id"],
                self._brainstorm_text(state),
                self._keyboard([[("✖ Отмена", "bs:cancel")]]),
            )
            await query.answer("Напишите свой вариант")
            return
        state["custom"].pop(group_index, None)
        # обычный ответ снимает режим ввода своего варианта, иначе текст
        # следующего сообщения был бы проглочен как ответ на прошлый вопрос
        state["awaiting_custom"] = False
        state["index"] = group_index + 1
        await query.answer(option.text[:180])
        await self._advance_brainstorm(
            chat_id,
            state,
            note=self._brainstorm_note(group, group_index, option),
            message_id=message_id,
        )


    async def _handle_brainstorm_text(self, update: Any, text: str) -> bool:
        """Принимает свой вариант ответа и сразу показывает следующий вопрос."""
        chat_id = update.effective_chat.id
        state = getattr(self, "_brainstorm", {}).get(chat_id)
        if state is None or not state.get("awaiting_custom"):
            return False
        user_id = getattr(getattr(update, "effective_user", None), "id", None)
        if state.get("user_id") not in (None, user_id):
            return False
        if text.startswith("/"):
            self._brainstorm.pop(chat_id, None)
            return False
        index = int(state["index"])
        groups: list[ChoiceGroup] = state["groups"]
        if not (0 <= index < len(groups)):
            self._brainstorm.pop(chat_id, None)
            return False
        group = groups[index]
        option_index = next(
            (
                position
                for position, option in enumerate(group.options)
                if option.custom
            ),
            None,
        )
        if option_index is None:
            self._brainstorm.pop(chat_id, None)
            return False
        option = group.options[option_index]
        state["selected"][index] = option_index
        state["custom"][index] = text
        state["awaiting_custom"] = False
        state["index"] = index + 1
        await self._advance_brainstorm(
            chat_id,
            state,
            note=self._brainstorm_note(group, index, option, text),
            message_id=state.get("prompt_message_id"),
        )
        return True


    async def _maybe_show_first_hint(self, chat_id: int) -> None:
        """Один раз на чат показывает, что бот умеет ещё и файлы/медиа."""
        if not self._hints_active(chat_id) or self._hint_shown(chat_id):
            return
        self._mark_hint_shown(chat_id)
        await progress.start_message(
            self._app.bot,
            chat_id,
            first_hint_text(),
            reply_markup=self._keyboard(first_hint_rows()),
        )

