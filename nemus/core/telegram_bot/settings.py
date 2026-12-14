"""Панель настроек и Telegram Mini App."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

from nemus.config import Config
from nemus.core import telegram_settings as settings_ui
from nemus.core.telegram_format import strip_html
from nemus.utils.logger import logger


class SettingsMixin:
    # ---------------------------------------------------------- настройки
    def _autostart_state(self, *, force: bool = False) -> bool | None:
        """Состояние автозапуска демона; None — платформа не поддерживает."""
        now = time.monotonic()
        if not force and now - self._autostart_cached_at < 10.0:
            return self._autostart_cached
        try:
            from nemus import telegram_autostart


            if not telegram_autostart.supported():
                value = None
            else:
                value = telegram_autostart.status()[0]
        except Exception:  # noqa: BLE001
            value = None
        self._autostart_cached = value
        self._autostart_cached_at = now
        return value


    def _settings_markup(
        self,
        section_id: str,
        *,
        page: int = 0,
        pending: bool = False,
    ) -> Any | None:
        if section_id == "root":
            return self._keyboard(settings_ui.root_keyboard())
        return self._keyboard(
            settings_ui.section_keyboard(
                self.config,
                section_id,
                page=page,
                skills=(
                    settings_ui.skills_entries(self.config)
                    if section_id == "skills"
                    else None
                ),
                pending=pending,
                autostart=(
                    self._autostart_state()
                    if section_id == "telegram"
                    else None
                ),
            )
        )


    def _settings_text(
        self,
        section_id: str,
        *,
        page: int = 0,
        pending: tuple[str, str] | None = None,
    ) -> str:
        return settings_ui.render(
            self.config,
            section_id,
            page=page,
            skills=(
                settings_ui.skills_entries(self.config)
                if section_id == "skills"
                else None
            ),
            pending=pending,
            autostart=(
                self._autostart_state() if section_id == "telegram" else None
            ),
        )


    async def _show_settings(
        self,
        chat_id: int,
        section_id: str,
        *,
        page: int = 0,
        query: Any | None = None,
        message_id: int | None = None,
        pending: tuple[str, str] | None = None,
        toast: str = "",
    ) -> None:
        """Рисует страницу настроек, по возможности редактируя то же сообщение."""
        text = self._settings_text(section_id, page=page, pending=pending)
        markup = self._settings_markup(section_id, page=page, pending=bool(pending))
        if query is not None:
            # Сначала гасим «часики» на кнопке, потом редактируем сообщение:
            # иначе ответ Telegram ждёт сети и кнопка кажется зависшей.
            await query.answer(toast[:200])
            message_id = getattr(getattr(query, "message", None), "message_id", None)
            try:
                await query.edit_message_text(
                    text, parse_mode="HTML", reply_markup=markup
                )
            except Exception:  # noqa: BLE001
                # Старое сообщение могло исчезнуть/устареть: присылаем новое,
                # иначе кнопка выглядит «мёртвой».
                await self._show_settings(
                    chat_id, section_id, page=page, pending=pending
                )
                return
            if message_id is not None:
                self._settings_message[chat_id] = int(message_id)
            return
        if message_id is not None:
            try:
                await self._app.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=markup,
                )
                self._settings_message[chat_id] = message_id
                return
            except Exception:  # noqa: BLE001
                pass
        try:
            sent = await self._app.bot.send_message(
                chat_id, text, parse_mode="HTML", reply_markup=markup
            )
        except Exception:  # noqa: BLE001
            sent = await self._app.bot.send_message(
                chat_id, strip_html(text), reply_markup=markup
            )
        if sent is not None and getattr(sent, "message_id", None) is not None:
            self._settings_message[chat_id] = int(sent.message_id)


    async def _show_edit_prompt(
        self,
        chat_id: int,
        section_id: str,
        field_id: str,
        *,
        index: int | None = None,
        page: int = 0,
        label: str,
        query: Any | None = None,
    ) -> None:
        """Переводит панель в режим ожидания текстового значения."""
        # Живой опрос брейншторма не должен перехватить значение настройки.
        self._brainstorm.pop(chat_id, None)
        self._settings_pending[chat_id] = (section_id, field_id, index, page)
        text = (
            f"<b>✏️ {label}</b>\n\n"
            "Отправь новое значение одним сообщением.\n"
            "Отмена — /cancel или кнопка ниже."
        )
        markup = self._keyboard([[("✖️ Отменить ввод", "pn:x")]])
        if query is not None:
            await query.answer("Жду значение")
            try:
                await query.edit_message_text(
                    text, parse_mode="HTML", reply_markup=markup
                )
            except Exception:  # noqa: BLE001
                await self._app.bot.send_message(
                    chat_id, text, parse_mode="HTML", reply_markup=markup
                )
            return
        await self._app.bot.send_message(
            chat_id, text, parse_mode="HTML", reply_markup=markup
        )


    def _save_settings(self, mutate: Any) -> tuple[bool, str]:
        """Применяет изменение к живому конфигу и сразу пишет копию в YAML.


        Без ``get_config(reload=True)``: перечитывание файла, keyring и
        переменных окружения на каждое нажатие кнопки было заметно медленным.
        """
        before = self.config.model_copy(deep=True)
        try:
            ok, message = mutate(self.config)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Telegram: изменение настроек упало")
            self.config = before
            self.cfg = before.telegram
            if hasattr(self, "agent"):
                self.agent.config = before
            return False, f"Не удалось изменить настройку: {exc}"
        if not ok:
            return False, message
        disk = self.config.model_copy(deep=True)
        try:
            settings_ui.save(disk)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Telegram: не удалось сохранить настройки")
            self.config = before
            self.cfg = before.telegram
            if hasattr(self, "agent"):
                self.agent.config = before
            return False, f"Не удалось сохранить: {exc}"
        self.cfg = self.config.telegram
        if hasattr(self, "agent"):
            self.agent.config = self.config
        self._skill_names = None
        return True, message


    def _start_webapp_tunnel(self) -> None:
        """Поднимает публичный туннель выбранного провайдера."""
        if self._webapp is None:
            return
        if not bool(getattr(self.cfg, "web_app_tunnel", True)):
            return
        provider = str(
            getattr(self.cfg, "web_app_tunnel_provider", "cloudflared")
            or "cloudflared"
        ).strip().lower()
        manual_url = (getattr(self.cfg, "web_app_url", "") or "").strip()
        if provider != "ngrok" and manual_url:
            return
        ngrok_token = str(
            getattr(self.cfg, "web_app_ngrok_authtoken", "") or ""
        ).strip()
        if provider == "ngrok" and not ngrok_token:
            logger.warning(
                "ngrok: не задан authtoken — туннель не запущен. "
                "Укажи telegram.web_app_ngrok_authtoken."
            )
            return
        try:
            from nemus.core.webapp_tunnel import CloudflaredTunnel, NgrokTunnel


            local_url = f"http://127.0.0.1:{self._webapp.bound_port}"
            timeout = float(
                getattr(self.cfg, "web_app_tunnel_timeout", 45) or 45
            )
            download = bool(getattr(self.cfg, "web_app_tunnel_download", True))


            def make_tunnel() -> Any:
                if provider == "ngrok":
                    return NgrokTunnel(
                        local_url,
                        expected_url=manual_url,
                        authtoken=ngrok_token,
                        binary=str(
                            getattr(self.cfg, "web_app_ngrok_bin", "ngrok")
                            or "ngrok"
                        ),
                        download=download,
                        timeout=timeout,
                    )
                return CloudflaredTunnel(
                    local_url,
                    binary=str(
                        getattr(self.cfg, "web_app_tunnel_bin", "cloudflared")
                        or "cloudflared"
                    ),
                    download=download,
                    timeout=timeout,
                )


            tunnel = make_tunnel()
            self._tunnel = tunnel


            def _bring_up() -> None:
                nonlocal tunnel
                attempt = 0
                while not self._stopping.is_set():
                    attempt += 1
                    if attempt > 1:
                        time.sleep(10)
                    if self._stopping.is_set() or self._tunnel is not tunnel:
                        return
                    try:
                        if not tunnel.start():
                            time.sleep(20)
                            continue
                        deadline = time.monotonic() + timeout
                        while (
                            time.monotonic() < deadline
                            and not self._stopping.is_set()
                            and self._tunnel is tunnel
                        ):
                            if tunnel.public_url or tunnel.failed:
                                break
                            time.sleep(1)
                        if tunnel.public_url:
                            self._schedule_webapp_menu(tunnel.public_url)
                        last_health = time.monotonic()
                        unhealthy = 0
                        while (
                            not self._stopping.is_set()
                            and self._tunnel is tunnel
                            and tunnel.public_url
                            and not tunnel.failed
                        ):
                            now = time.monotonic()
                            if now - last_health >= 30.0:
                                last_health = now
                                if tunnel.check_health():
                                    unhealthy = 0
                                else:
                                    unhealthy += 1
                                    if unhealthy >= 2:
                                        logger.warning(
                                            "Туннель: публичный адрес не отвечает — "
                                            "перезапускаю."
                                        )
                                        tunnel.stop()
                                        break
                            time.sleep(2)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(f"Туннель: не удалось запустить: {exc}")
                    if self._stopping.is_set() or self._tunnel is not tunnel:
                        return
                    logger.warning("Туннель: перезапускаю через 10 секунд.")
                    tunnel.stop()
                    tunnel = make_tunnel()
                    self._tunnel = tunnel


            self._tunnel_thread = threading.Thread(
                target=_bring_up, name="webapp-tunnel", daemon=True
            )
            self._tunnel_thread.start()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Туннель: не удалось создать: {exc}")


    def _schedule_webapp_menu(self, url: str) -> None:
        """Обновляет кнопку меню из фонового потока туннеля."""
        loop = self._loop
        if loop is None or loop.is_closed() or self._app is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._sync_webapp_menu(url), loop)
        except RuntimeError:
            pass


    async def _sync_webapp_menu(self, url: str) -> None:
        """Ставит актуальный URL в Web App-кнопку меню Telegram.


        Quick Tunnel меняет адрес при каждом перезапуске. Старая кнопка
        остаётся в чате и даёт ERR_NAME_NOT_RESOLVED, поэтому обновляем её,
        но только если пользователь уже выбрал именно Web App-меню.
        """
        target = (url or "").strip()
        if not target or target == self._menu_url_synced:
            return
        from telegram import MenuButtonWebApp, WebAppInfo


        updated = 0
        # Кнопка может быть задана как общая, так и отдельно для владельца.
        targets: list[int | None] = [None, *self.cfg.allowed_users]
        for chat_id in targets:
            try:
                current = await self._app.bot.get_chat_menu_button(chat_id=chat_id)
                if not isinstance(current, MenuButtonWebApp):
                    continue
                if current.web_app.url == target:
                    continue
                await self._app.bot.set_chat_menu_button(
                    chat_id=chat_id,
                    menu_button=MenuButtonWebApp(
                        text=current.text or "Настройки",
                        web_app=WebAppInfo(url=target),
                    ),
                )
                updated += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Telegram: не удалось обновить кнопку Web App: "
                    f"{self._mask(str(exc))}"
                )
        if updated:
            self._menu_url_synced = target
            logger.info(f"Telegram: кнопка Web App обновлена на {target}")


    def _web_app_url(self) -> str:
        """Публичный HTTPS-адрес Mini App: конфиг или авттуннель."""
        url = (getattr(self.cfg, "web_app_url", "") or "").strip()
        if url.lower().startswith(("https://", "http://")):
            return url
        tunnel = getattr(self, "_tunnel", None)
        if tunnel is not None:
            public = getattr(tunnel, "public_url", "") or ""
            if public:
                return public
        return ""


    async def _apply_settings_text(
        self, update: Any, text: str
    ) -> bool:
        """Применяет ответ на «Отправь новое значение»; False — обычная задача."""
        chat = getattr(update, "effective_chat", None)
        if chat is None or getattr(chat, "type", None) != "private":
            return False
        chat_id = chat.id
        pending = self._settings_pending.get(chat_id)
        if pending is None:
            return False
        section_id, field_id, index, page = pending
        user_id = getattr(getattr(update, "effective_user", None), "id", None)


        def mutate(cfg: Config) -> tuple[bool, str]:
            if field_id == "__mcp_add__":
                return settings_ui.add_mcp_server(cfg, text)
            if index is not None:
                return settings_ui.mcp_apply_text(cfg, index, field_id, text)
            item = settings_ui.find_field(section_id, field_id)
            if item is None:
                return False, "Поле не найдено."
            if item.path == ("telegram", "token") and not text.strip():
                return False, "Токен не может быть пустым."
            ok, message = settings_ui.apply_text(cfg, item, text)
            if not ok:
                return False, message
            if item.path == ("telegram", "allowed_users") and user_id not in cfg.telegram.allowed_users:
                return False, "Нельзя убрать свой ID — потеряешь доступ к боту."
            return True, message


        ok, message = self._save_settings(mutate)
        if not ok:
            await update.message.reply_text(f"❌ {message}")
            return True


        self._settings_pending.pop(chat_id, None)
        if field_id == "__mcp_add__":
            await self._show_settings(chat_id, "mcp", message_id=self._settings_message.get(chat_id))
        elif index is not None:
            await self._show_settings(
                chat_id, "mcp", message_id=self._settings_message.get(chat_id)
            )
        else:
            await self._show_settings(
                chat_id,
                section_id,
                page=page,
                message_id=self._settings_message.get(chat_id),
            )
        return True


    async def _on_settings_callback(self, query: Any) -> None:
        """Кнопки панели настроек: обычные callback-запросы, без виджетов."""
        message = getattr(query, "message", None)
        chat = getattr(message, "chat", None)
        chat_id = getattr(message, "chat_id", None) or getattr(chat, "id", None)
        if chat_id is None or getattr(chat, "type", None) != "private":
            await query.answer("Панель доступна только в личке", show_alert=True)
            return
        chat_id = int(chat_id)
        parts = str(getattr(query, "data", "") or "").split(":")
        action = parts[1] if len(parts) > 1 else ""


        if action == "c":
            self._settings_pending.pop(chat_id, None)
            self._settings_message.pop(chat_id, None)
            await query.answer("Панель закрыта")
            try:
                await message.delete()
            except Exception:  # noqa: BLE001
                pass
            return
        if action == "r":
            self._settings_pending.pop(chat_id, None)
            await self._show_settings(chat_id, "root", query=query)
            return
        if action == "x":
            pending = self._settings_pending.pop(chat_id, None)
            section_id, page = ("root", 0)
            if pending is not None:
                section_id, page = pending[0], pending[3]
            await self._show_settings(
                chat_id, section_id, page=page, query=query, toast="Ввод отменён"
            )
            return
        if action == "s" and len(parts) >= 3:
            section_id = parts[2]
            try:
                page = int(parts[3]) if len(parts) > 3 else 0
            except ValueError:
                page = 0
            await self._show_settings(chat_id, section_id, page=page, query=query)
            return
        if action == "ske":
            def mutate_skills(cfg: Config) -> tuple[bool, str]:
                cfg.skills.enabled = not cfg.skills.enabled
                return True, "Скиллы включены" if cfg.skills.enabled else "Скиллы выключены"


            ok, message = self._save_settings(mutate_skills)
            await self._show_settings(
                chat_id, "skills", query=query, toast=message[:180]
            )
            return
        if action == "cleanup":
            await self._cleanup_preview(
                query, yes="pn:cleanup_yes", back="pn:s:tools:0"
            )
            return
        if action == "cleanup_yes":
            await self._cleanup_run(query, back="pn:s:tools:0")
            return
        if action == "auto":
            state = self._autostart_state(force=True)
            if state is None:
                await query.answer("Автозапуск доступен только в Windows", show_alert=True)
                return
            try:
                from nemus import telegram_autostart


                ok, error = telegram_autostart.set_enabled(not state)
            except Exception as exc:  # noqa: BLE001
                ok, error = False, str(exc)
            self._autostart_cached_at = 0.0
            await self._show_settings(
                chat_id,
                "telegram",
                query=query,
                toast="Автозапуск изменён" if ok else error[:180],
            )
            return
        if action in ("t", "y", "+", "-") and len(parts) >= 4:
            section_id, field_id = parts[2], parts[3]
            item = settings_ui.find_field(section_id, field_id)
            if item is None:
                await query.answer("Поле не найдено", show_alert=True)
                return


            def mutate(cfg: Config) -> tuple[bool, str]:
                if action == "t":
                    return settings_ui.toggle_field(cfg, item)
                if action == "y":
                    return settings_ui.cycle_field(cfg, item)
                return settings_ui.step_field(cfg, item, 1 if action == "+" else -1)


            ok, message = self._save_settings(mutate)
            await self._show_settings(
                chat_id,
                section_id,
                query=query,
                toast=message if ok else message[:180],
            )
            return
        if action == "e" and len(parts) >= 4:
            section_id, field_id = parts[2], parts[3]
            item = settings_ui.find_field(section_id, field_id)
            if item is None:
                await query.answer("Поле не найдено", show_alert=True)
                return
            await self._show_edit_prompt(
                chat_id,
                section_id,
                field_id,
                label=item.label,
                query=query,
            )
            return
        if action == "k" and len(parts) >= 4:
            try:
                page, index = int(parts[2]), int(parts[3])
            except ValueError:
                await query.answer("Кнопка устарела", show_alert=True)
                return
            entries = settings_ui.skills_entries(self.config)
            if not 0 <= index < len(entries):
                await query.answer("Список скиллов изменился", show_alert=True)
                return
            name = entries[index][0]


            def mutate(cfg: Config) -> tuple[bool, str]:
                return settings_ui.toggle_skill(cfg, name)


            ok, message = self._save_settings(mutate)
            await self._show_settings(
                chat_id, "skills", page=page, query=query, toast=message if ok else message[:180]
            )
            return
        if action == "ma":
            await self._show_edit_prompt(
                chat_id,
                "mcp",
                "__mcp_add__",
                label="Команда MCP-сервера (например: npx -y @modelcontextprotocol/server-filesystem .)",
                query=query,
            )
            return
        if action == "m" and len(parts) >= 3:
            try:
                index = int(parts[2])
            except ValueError:
                await query.answer("Кнопка устарела", show_alert=True)
                return
            text = settings_ui.mcp_detail_text(self.config, index)
            if text is None:
                await query.answer("Сервер исчез", show_alert=True)
                return
            await query.answer()
            keyboard = self._keyboard(settings_ui.mcp_detail_keyboard(index))
            try:
                await query.edit_message_text(
                    text, parse_mode="HTML", reply_markup=keyboard
                )
            except Exception:  # noqa: BLE001
                await self._app.bot.send_message(
                    chat_id, text, parse_mode="HTML", reply_markup=keyboard
                )
            return
        if action == "mt" and len(parts) >= 3:
            try:
                index = int(parts[2])
            except ValueError:
                await query.answer("Кнопка устарела", show_alert=True)
                return


            def mutate(cfg: Config) -> tuple[bool, str]:
                if not 0 <= index < len(cfg.mcp.servers):
                    return False, "Сервер исчез."
                cfg.mcp.servers[index].enabled = not cfg.mcp.servers[index].enabled
                return True, "Сохранено."


            ok, message = self._save_settings(mutate)
            await query.answer(message[:180])
            text = settings_ui.mcp_detail_text(self.config, index)
            if text is not None:
                keyboard = self._keyboard(settings_ui.mcp_detail_keyboard(index))
                try:
                    await query.edit_message_text(
                        text, parse_mode="HTML", reply_markup=keyboard
                    )
                except Exception:  # noqa: BLE001
                    await self._app.bot.send_message(
                        chat_id, text, parse_mode="HTML", reply_markup=keyboard
                    )
            return
        if action == "me" and len(parts) >= 4:
            try:
                index = int(parts[2])
            except ValueError:
                await query.answer("Кнопка устарела", show_alert=True)
                return
            labels = {
                "name": "Название сервера",
                "command": "Команда запуска",
                "args": "Аргументы (через пробел)",
                "cwd": "Рабочая папка",
                "env": "Переменные: KEY=значение, KEY2=значение",
            }
            field_id = parts[3]
            await self._show_edit_prompt(
                chat_id,
                "mcp",
                field_id,
                index=index,
                label=labels.get(field_id, field_id),
                query=query,
            )
            return
        if action == "md" and len(parts) >= 3:
            try:
                index = int(parts[2])
            except ValueError:
                await query.answer("Кнопка устарела", show_alert=True)
                return


            def mutate(cfg: Config) -> tuple[bool, str]:
                if not 0 <= index < len(cfg.mcp.servers):
                    return False, "Сервер исчез."
                cfg.mcp.servers.pop(index)
                return True, "Сервер удалён."


            ok, message = self._save_settings(mutate)
            await self._show_settings(
                chat_id, "mcp", query=query, toast=message[:180]
            )
            return
        await query.answer("Кнопка устарела")

