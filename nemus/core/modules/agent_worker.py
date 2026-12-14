"""Агентский процесс одного модуля.

Запускается ядром как ``python -m nemus.core.modules.agent_worker`` и говорит
с ним построчным JSON-RPC 2.0 через stdin/stdout. Здесь живёт всё, что раньше
было в ядре: промпт, история игрового чата, подтверждение хозяина и вызов
инструментов. Ядро даёт процессу только конфиг, объявленные инструменты и
право отправить ответ через ``reply_tool`` — не больше.

Протокол:

- ядро → процесс: ``initialize``, ``event`` (уведомление), ``ping``,
  ``shutdown``;
- процесс → ядро: ``tool.invoke``, ``reply``, ``status``.
"""

from __future__ import annotations

import hmac
import json
import os
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from nemus.config import Config
from nemus.core.agent import Agent
from nemus.core.llm import LLMClient
from nemus.core.memory import Memory
from nemus.core.modules.manifest import ModuleAgentSpec
from nemus.core.permissions import Decision
from nemus.core.providers.base import Message
from nemus.core.tools.base import Tool, ToolResult
from nemus.core.tools.registry import ToolRegistry
from nemus.utils.logger import logger
from nemus.utils.redact import redact_secrets

#: как часто один и тот же игровой чат может будить агента, сек
CHAT_COOLDOWN = 3.0
#: не чаще одного !auth за столько секунд
AUTH_COOLDOWN = 2.0
#: сколько реплик диалога помнить
HISTORY_LIMIT = 12
#: служебные реплики по умолчанию; модуль переопределяет их в манифесте
DEFAULT_MESSAGES = {
    "auth_ok": "Код принят. Теперь команды разрешены.",
    "auth_fail": "Неверный код. Попробуй ещё раз.",
    "auth_required": "Сначала подтверди хозяина: {auth} <код>.",
    "busy": "Дай доделать прошлую команду.",
    "failed": "Не вышло: {error}",
}


class _Pending:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.error: Any = None


class _Parent:
    """Запросы от процесса к ядру и ответы ядра."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._pending: dict[int, _Pending] = {}
        self._next_id = 1

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def request(
        self, method: str, params: dict[str, Any], timeout: float = 30.0
    ) -> Any:
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
            pending = _Pending()
            self._pending[request_id] = pending
        try:
            self._write(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params,
                }
            )
        except Exception:
            with self._lock:
                self._pending.pop(request_id, None)
            raise
        if not pending.event.wait(max(0.05, timeout)):
            with self._lock:
                self._pending.pop(request_id, None)
            raise TimeoutError(f"ядро не ответило на {method} за {timeout:g} с")
        if pending.error is not None:
            raise RuntimeError(str(pending.error))
        return pending.result

    def respond(self, request_id: Any, result: Any = None) -> None:
        self._write({"jsonrpc": "2.0", "id": request_id, "result": result})

    def respond_error(self, request_id: Any, code: int, message: str) -> None:
        self._write(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": code, "message": message},
            }
        )

    def resolve(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        if not isinstance(request_id, int):
            return
        with self._lock:
            pending = self._pending.pop(request_id, None)
        if pending is None:
            return
        if "error" in message:
            pending.error = message.get("error")
        else:
            pending.result = message.get("result")
        pending.event.set()

    def _write(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._write_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()


class _RemoteTool(Tool):
    """Инструмент модуля: реально исполняется ядром через RPC."""

    def __init__(self, spec: dict[str, Any], parent: _Parent) -> None:
        self.name = str(spec.get("name") or "")
        self.description = str(spec.get("description") or "")
        parameters = spec.get("parameters")
        self.parameters = parameters if isinstance(parameters, dict) else {
            "type": "object",
            "properties": {},
        }
        self.timeout = float(spec.get("timeout") or 30.0)
        self._parent = parent

    def execute(self, **kwargs: Any) -> ToolResult:
        try:
            result = self._parent.request(
                "tool.invoke",
                {"tool": self.name, "args": kwargs},
                timeout=self.timeout + 30.0,
            )
        except Exception as exc:  # noqa: BLE001
            return ToolResult.failure(f"{self.name}: {exc}")
        if not isinstance(result, dict):
            return ToolResult.failure(
                f"{self.name}: ядро вернуло {type(result).__name__}"
            )
        return ToolResult(
            bool(result.get("ok", True)),
            str(result.get("content") or ""),
        )


class ModuleToolPermissions:
    """Разрешает только инструменты модуля, даже если агент попросит другое."""

    def __init__(self, prefix: str, allowed: set[str]) -> None:
        self.prefix = prefix
        self.allowed = set(allowed)

    def check(self, tool: Any, args: dict[str, Any] | None = None) -> Decision:
        del args
        name = str(getattr(tool, "name", ""))
        if self.prefix and name.startswith(self.prefix) and name in self.allowed:
            return Decision.ALLOW
        return Decision.DENY

    def describe(self, decision: Decision) -> str:
        return {
            Decision.ALLOW: "разрешено",
            Decision.ASK: "требует подтверждения",
            Decision.DENY: "запрещено",
        }[decision]


class ModuleAgentWorker:
    """Состояние агентского процесса: конфиг, память, auth и история."""

    def __init__(self, parent: _Parent) -> None:
        self._parent = parent
        self.module_id = ""
        self.agent = ModuleAgentSpec()
        self.config: Config | None = None
        self.module_config: dict[str, Any] = {}
        self.messages: dict[str, str] = dict(DEFAULT_MESSAGES)
        self._registry = ToolRegistry()
        self._llm: LLMClient | None = None
        self._memory: Memory | None = None
        self._memory_ready = False
        self._auth: set[str] = set()
        self._auth_last = 0.0
        self._last = 0.0
        self._chat_lock = threading.Lock()
        self._history: deque[str] = deque(maxlen=HISTORY_LIMIT)

    # ------------------------------------------------------------ запуск
    def initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        self.module_id = str(params.get("module_id") or "")
        self.agent = ModuleAgentSpec.model_validate(params.get("agent") or {})
        config = params.get("config")
        if not isinstance(config, dict):
            raise ValueError("initialize: нет конфига ядра")
        self.config = Config.model_validate(config)
        module_config = params.get("module_config")
        self.module_config = (
            dict(module_config) if isinstance(module_config, dict) else {}
        )
        self.messages.update(
            {
                str(key): str(value)
                for key, value in (self.agent.messages or {}).items()
            }
        )
        tools = params.get("tools")
        if isinstance(tools, list):
            for spec in tools:
                if isinstance(spec, dict) and spec.get("name"):
                    self._registry.register(_RemoteTool(spec, self._parent))
        return {"ok": True, "module_id": self.module_id}

    @property
    def llm(self) -> LLMClient:
        if self._llm is None:
            if self.config is None:
                raise RuntimeError("агент не инициализирован")
            self._llm = LLMClient(self.config)
        return self._llm

    @property
    def memory(self) -> Memory | None:
        if not self._memory_ready:
            self._memory_ready = True
            if self.config is not None:
                name = self.agent.memory or f"{self.module_id}-agent.db"
                try:
                    path = Path(self.config.memory.database).with_name(name)
                    self._memory = Memory(path)
                except Exception:  # noqa: BLE001
                    logger.debug(
                        f"Модуль {self.module_id}: память агента недоступна",
                        exc_info=True,
                    )
        return self._memory

    # ------------------------------------------------------------ события
    def handle_event(self, params: dict[str, Any]) -> None:
        name = str(params.get("name") or "")
        data = params.get("data")
        if not isinstance(data, dict):
            data = {}

        if name == self.agent.auth_event:
            player = self._player(data)
            if player and self._is_owner_name(player):
                self._auth.add(player.lower())
            return

        if self.agent.reset_event and name == self.agent.reset_event:
            marker = str(data.get(self.agent.reset_key) or "")
            if not self.agent.reset_value or marker == self.agent.reset_value:
                self._auth.clear()
            return

        if name not in self.agent.chat_events:
            return
        if data.get("self") or data.get("own"):
            return

        player = self._player(data)
        text = str(data.get("text") or "").strip()
        if not player or not text or text.startswith("/") or len(text) > 500:
            return

        secret = self._secret()
        owner_name = self._is_owner_name(player)
        if owner_name:
            # Источник правды — воркер модуля: он знает TTL и смену мира.
            # Флаг приходит с каждым сообщением, поэтому здесь только
            # повторяем его, а не держим отдельный независимый срок.
            if data.get("authenticated"):
                self._auth.add(player.lower())
            else:
                self._auth.discard(player.lower())

        if secret and text.lower().startswith(self.agent.auth_command.lower()):
            self._handle_auth(player, text, secret, owner_name)
            return
        if owner_name and secret and player.lower() not in self._auth:
            self._reply(self._message("auth_required").format(
                auth=self.agent.auth_command
            ))
            return

        now = time.monotonic()
        if now - self._last < CHAT_COOLDOWN:
            return
        self._last = now

        owner = self._can_command(player)
        if owner and not self._chat_lock.acquire(blocking=False):
            self._reply(self._message("busy"))
            return
        try:
            if owner:
                self._run_owner(player, text)
            else:
                self._run_public(player, text)
        except Exception:  # noqa: BLE001
            logger.exception(f"Модуль {self.module_id}: агент упал")
        finally:
            if owner:
                self._chat_lock.release()

    def _handle_auth(
        self, player: str, text: str, secret: str, owner_name: bool
    ) -> None:
        if not owner_name:
            return
        now = time.monotonic()
        if now - self._auth_last < AUTH_COOLDOWN:
            return
        self._auth_last = now
        code = text[len(self.agent.auth_command) :].strip()
        if hmac.compare_digest(code, secret):
            self._auth.add(player.lower())
            self._reply(self._message("auth_ok"))
        else:
            self._reply(self._message("auth_fail"))

    # ------------------------------------------------------------- ответы
    def _run_owner(self, player: str, text: str) -> None:
        if self.config is None:
            return
        status = self._status()
        history = "\n".join(self._history)
        suffix = self._suffix(player, status, history)
        permissions = ModuleToolPermissions(
            self.agent.tool_prefix, set(self._registry.names)
        )
        # Свой базовый промпт вместо общего: агенту в игре не нужны правила
        # про установку программ, план todo и скиллы — это 12k токенов на
        # каждый шаг, из-за них ответ приходил минутами. Вся игровая политика
        # лежит в module.yaml (agent.system_prompt) и уходит в suffix.
        base = (
            f"Ты — {self._name()}, живёшь в Minecraft и отвечаешь в игровом чате. "
            "Отвечай по-русски, коротко и живым языком, без шаблонов. "
            "Не выдумывай результаты: отчитывайся только о том, что подтверждено "
            "инструментом. Если умеешь сделать сам — не проси человека сделать за тебя."
        )
        agent = Agent(
            config=self.config,
            llm=self.llm,
            registry=self._registry,
            permissions=permissions,
            confirm=None,
            memory=self.memory,
            system_suffix=suffix,
            ask=None,
            modules=None,
            max_steps=self.agent.max_steps,
            system_base=base,
        )
        final_text = ""
        error_text = ""
        sent = False
        try:
            for event in agent.run(text):
                if (
                    event.kind == "tool_call"
                    and event.tool_name == self.agent.reply_tool
                ):
                    sent = True
                elif event.kind == "final":
                    final_text = event.text or ""
                elif event.kind == "error":
                    error_text = event.error or ""
        except Exception as exc:  # noqa: BLE001
            logger.exception(f"Модуль {self.module_id}: агент упал")
            error_text = str(exc)[:200]

        reply = _clean(final_text, self.agent.max_reply_chars)
        if not reply and error_text:
            reply = _clean(
                self._message("failed").format(error=error_text),
                self.agent.max_reply_chars,
            )
        if reply and not sent:
            self._reply(reply)
        self._history.append(f"{player}: {text}")
        if reply:
            self._history.append(f"{self._name()}: {reply}")

    def _run_public(self, player: str, text: str) -> None:
        prompt = (self.agent.public_prompt or "").strip()
        if not prompt:
            return
        system = prompt.replace("{name}", self._name())
        user = (
            f"Игрок {player} написал: «{text}». "
            "Ответь живым языком, без шаблонов."
        )
        try:
            response = self.llm.complete(
                [
                    Message(role="system", content=system),
                    Message(role="user", content=user),
                ],
                attempts=2,
                budget=20.0,
                fallback=True,
                temperature=0.85,
            )
            reply = redact_secrets(str(response.content or "")).strip()
        except Exception:  # noqa: BLE001
            logger.debug(
                f"Модуль {self.module_id}: чужому не ответила", exc_info=True
            )
            return
        reply = _clean(reply, self.agent.max_reply_chars)
        if reply:
            self._reply(reply)

    def _suffix(self, player: str, status: str, history: str) -> str:
        parts: list[str] = [
            (self.agent.system_prompt or "").replace("{name}", self._name())
        ]
        personal = self._personal_context()
        if personal:
            parts.append(personal)
        if status:
            parts.append("ОБСТАНОВКА СЕЙЧАС:\n" + status[:2000])
        if history:
            parts.append("ПОСЛЕДНИЙ ДИАЛОГ:\n" + history[:600])
        parts.append("СЕЙЧАС ПИШЕТ: " + player)
        return "\n\n".join(part for part in parts if part)

    def _personal_context(self) -> str:
        """Заметки о хозяине и характер — только для его собственных реплик."""
        parts: list[str] = []
        try:
            from nemus.core.proactive import _notes_excerpt

            notes = _notes_excerpt(self.config)
            if notes:
                parts.append(f"Что ты знаешь о нём (факты, не выдумывай):\n{notes}")
        except Exception:  # noqa: BLE001
            pass
        try:
            from nemus.core.agent import _character_prompt_block

            character = _character_prompt_block(self.config)
            if character:
                parts.append(character)
        except Exception:  # noqa: BLE001
            pass
        return "\n\n".join(parts)

    def _status(self) -> str:
        if not self.agent.status_tool:
            return ""
        try:
            result = self._parent.request(
                "tool.invoke",
                {"tool": self.agent.status_tool, "args": {}},
                timeout=20.0,
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                f"Модуль {self.module_id}: снимок недоступен", exc_info=True
            )
            return ""
        if not isinstance(result, dict) or not result.get("ok"):
            return ""
        return str(result.get("content") or "")[:1200]

    def _reply(self, text: str) -> None:
        text = str(text or "").strip()
        if not text:
            return
        try:
            self._parent.request(
                "reply", {"text": text}, timeout=30.0
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                f"Модуль {self.module_id}: ответ не ушёл", exc_info=True
            )

    # -------------------------------------------------------------- утилиты
    def _name(self) -> str:
        if self.config is None:
            return "Немуся"
        return getattr(self.config.assistant, "name", "") or "Немуся"

    def _player(self, data: dict[str, Any]) -> str:
        return str(data.get("player") or "").strip()

    def _players(self) -> set[str]:
        raw = self.module_config.get(self.agent.owner_players_key) or []
        if isinstance(raw, str):
            raw = [raw]
        return {
            str(name).strip().lower()
            for name in raw
            if str(name).strip()
        }

    def _secret(self) -> str:
        return str(
            self.module_config.get(self.agent.owner_secret_key) or ""
        ).strip()

    def _is_owner_name(self, player: str) -> bool:
        return str(player or "").strip().lower() in self._players()

    def _can_command(self, player: str) -> bool:
        nickname = str(player or "").strip().lower()
        if nickname not in self._players():
            return False
        if not self._secret():
            return True
        return nickname in self._auth

    def _message(self, key: str) -> str:
        return self.messages.get(key) or DEFAULT_MESSAGES.get(key, "")


def _clean(text: Any, limit: int) -> str:
    return str(text or "").replace("\n", " ").strip()[:limit]


def main() -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parent = _Parent()
    worker = ModuleAgentWorker(parent)

    def serve(request_id: Any, method: str, params: dict[str, Any]) -> None:
        if method == "initialize":
            try:
                result = worker.initialize(params)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Агент модуля: initialize упал")
                parent.respond_error(request_id, -32602, str(exc)[:500])
                return
            parent.respond(request_id, result)
        elif method == "ping":
            parent.respond(request_id, {"pong": True})
        elif method == "shutdown":
            parent.respond(request_id, {"ok": True})
            time.sleep(0.05)
            os._exit(0)
        elif method == "event":
            parent.respond(request_id, {"ok": True})
            worker.handle_event(params)
        else:
            parent.respond_error(request_id, -32601, f"метод {method!r}")

    def serve_notification(method: str, params: dict[str, Any]) -> None:
        if method == "event":
            worker.handle_event(params)

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            logger.warning("Агент модуля: не JSON во входе")
            continue
        if not isinstance(message, dict):
            continue
        if "method" in message and "id" in message:
            params = message.get("params")
            threading.Thread(
                target=serve,
                args=(
                    message.get("id"),
                    str(message.get("method")),
                    params if isinstance(params, dict) else {},
                ),
                name="module-agent-request",
                daemon=True,
            ).start()
            continue
        if "method" in message:
            params = message.get("params")
            threading.Thread(
                target=serve_notification,
                args=(
                    str(message.get("method")),
                    params if isinstance(params, dict) else {},
                ),
                name="module-agent-event",
                daemon=True,
            ).start()
            continue
        parent.resolve(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ModuleAgentWorker",
    "ModuleToolPermissions",
    "DEFAULT_MESSAGES",
    "CHAT_COOLDOWN",
    "AUTH_COOLDOWN",
    "main",
]
