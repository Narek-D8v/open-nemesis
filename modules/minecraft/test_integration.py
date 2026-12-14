"""Интеграционные тесты Minecraft-модуля (воркер, манифест, агентский мост).

Запуск:  python modules/minecraft/test_integration.py

Файл живёт внутри модуля: ядро не должно зависеть от конкретного мира.
Node-тесты запускаются, только если установлены ``node_modules``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any
from unittest import mock

MODULE_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = MODULE_ROOT.parents[1]

sys.path.insert(0, str(PROJECT_ROOT))

from nemus.config import (  # noqa: E402
    Config,
    ModuleItemConfig,
    ModulesConfig,
    load_config,
)
from nemus.core.factory import _sync_modules  # noqa: E402
from nemus.core.modules import (  # noqa: E402
    ModuleManager,
    load_manifest,
)
from nemus.core.tools.registry import ToolRegistry  # noqa: E402


def _node() -> str | None:
    node = shutil.which("node") or shutil.which("node.exe")
    if node is None:
        fallback = Path(r"D:\Program Files\nodejs\node.EXE")
        if fallback.exists():
            node = str(fallback)
    return node


def _run_node(script: str, *, marker: str, label: str) -> None:
    if not (MODULE_ROOT / "node_modules").is_dir():
        print(f"skip Minecraft {label}: node_modules не установлены")
        return
    node = _node()
    if node is None:
        print(f"skip Minecraft {label}: node не найден")
        return
    completed = subprocess.run(
        [node, script],
        cwd=MODULE_ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
        timeout=60,
    )
    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, output
    assert marker in completed.stdout, output


def test_blueprint() -> None:
    code = textwrap.dedent(
        """
        const { buildBlueprint } = require('./blueprint');
        const house = buildBlueprint({
          shape: 'house', width: 5, depth: 5, height: 3,
          origin: { x: 0, y: 64, z: 0 }, yaw: 0,
          material: 'oak_planks', roofMaterial: 'oak_planks',
        });
        if (house.cellCount !== 96) throw new Error('house cells ' + house.cellCount);
        if (house.materials.oak_planks !== 96) throw new Error('materials');
        // Пол — 25 блоков на уровне origin.
        if (house.cells.filter(c => c.kind === 'floor' && c.y === 64).length !== 25) {
          throw new Error('floor');
        }
        // Дверной проём: yaw=0, local x=2,z=0 → world x=-2,z=0. Два блока
        // пусты, над ними перемычка.
        if (house.cells.some(c => c.kind === 'wall' && c.x === -2 && c.z === 0 &&
            (c.y === 65 || c.y === 66))) {
          throw new Error('doorway');
        }
        if (!house.cells.some(c => c.kind === 'wall' && c.x === -2 && c.z === 0 && c.y === 67)) {
          throw new Error('door lintel');
        }
        if (house.cells.filter(c => c.y === 68).length !== 25) throw new Error('roof');
        const west = buildBlueprint({
          shape: 'wall', width: 3, depth: 1, height: 2,
          origin: { x: 0, y: 64, z: 0 }, yaw: Math.PI / 2, material: 'stone',
        });
        if (!west.cells.every(c => c.x === 0) || west.cellCount !== 6) {
          throw new Error('west direction');
        }
        console.log('BLUEPRINT_OK');
        """
    )
    completed = subprocess.run(
        ["node", "-e", code],
        cwd=MODULE_ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    assert "BLUEPRINT_OK" in completed.stdout
    print("ok  Minecraft: 3D-план дома, дверной проём, крыша и направление")


def test_module_smoke() -> None:
    if not (MODULE_ROOT / "node_modules").is_dir():
        print("skip Minecraft: node_modules не установлены")
        return
    package = json.loads((MODULE_ROOT / "package.json").read_text(encoding="utf-8"))
    assert "@wp2508/mineflayer" in package.get("dependencies", {}), (
        "нужен форк mineflayer с поддержкой протокола 777 (MC 26.3)"
    )
    worker_source = (MODULE_ROOT / "worker.js").read_text(encoding="utf-8")
    assert "require('@wp2508/mineflayer')" in worker_source, (
        "воркер должен использовать форк с поддержкой MC 26.3"
    )
    assert "pingVersion(host, port" in worker_source, (
        "версию сервера нужно узнавать ping'ом до createBot"
    )
    # Живое поведение в игре: бот не должен стоять столбом и молчать.
    for marker in (
        "function lifeTick",
        "function startLife",
        "HOSTILE_MOBS",
        "instance.chat(",
        "idle roam",
    ):
        assert marker in worker_source, f"в воркере нет живого поведения: {marker}"
    # Смерть не должна означать «ушла с сервера»: возрождение + автопереподключение.
    for marker in (
        "function scheduleReconnect",
        "instance.on('respawn'",
        "instance.respawn()",
        "intentionalDisconnect",
        "auto_reconnect",
    ):
        assert marker in worker_source, f"нет защиты от выхода после смерти: {marker}"
    # autonomy.token — счётчик поколений; проверка «=== 0» навсегда выключала
    # осматривание и прогулку после первой же команды.
    assert "function botIdle()" in worker_source
    assert "return !autonomy.label" in worker_source
    assert "autonomy.token === 0" not in worker_source
    assert "autonomy.token !== 0" not in worker_source
    assert "убегаю от" in worker_source, "при низком здоровье бот должен убегать"
    # После перезапуска сама возвращается в последний мир и отвечает в чате,
    # даже если её не назвали по имени.
    for marker in (
        "function rememberServer",
        "function lastServer",
        "auto_connect",
        "Отвечаем и на обычную реплику в чате",
    ):
        assert marker in worker_source, f"нет возврата/ответа в чате: {marker}"
    assert "if (!mentioned) return;" not in worker_source
    # Шаблонный ответ воркера отключаем: иначе игрок получает «Я здесь…»
    # вместо живого ответа основной модели (или два ответа сразу).
    assert "canned_chat: false" in worker_source
    config_files = [PROJECT_ROOT / "config" / "config.example.yaml"]
    live_file = PROJECT_ROOT / "config" / "config.yaml"
    if live_file.exists():
        config_files.append(live_file)
    for config_file in config_files:
        loaded = load_config(config_file)
        mc_item = loaded.modules.items.get("mc")
        assert mc_item is not None and mc_item.config.get("canned_chat") is False, (
            f"{config_file.name}: нужно отключить шаблонный ответ Minecraft"
        )
        assert mc_item is not None and mc_item.auto_start is True, (
            f"{config_file.name}: воркер должен стартовать с ботом, "
            "иначе некому слушать чат"
        )
    config = Config(
        modules=ModulesConfig(
            dir=str(MODULE_ROOT.parent),
            items={
                "mc": ModuleItemConfig(
                    enabled=True,
                    auto_start=True,
                    config={"username": "TestBot"},
                )
            },
        )
    )
    manager = ModuleManager(config)
    registry = ToolRegistry()
    try:
        _sync_modules(registry, config, manager)
        assert "mc_status" in registry
        assert "mc_build" in registry and "mc_request_resources" in registry
        status = registry.execute("mc_status", {})
        assert status.ok and "Подключения нет" in status.content, status.content
        discover = registry.execute("mc_discover", {"timeout_ms": 500})
        assert discover.ok, discover.content
        assert manager.pid("mc")
    finally:
        manager.close()
    print("ok  Minecraft: Node-воркер, mc_status и LAN-дискавери")


def test_agent_chat_and_isolation() -> None:
    """Агент модуля отвечает и не видит ничего, кроме своей среды."""
    from types import SimpleNamespace

    from nemus.core.modules.agent_worker import (
        ModuleAgentWorker,
        ModuleToolPermissions,
    )
    from nemus.core.permissions import Decision

    manifest = load_manifest(MODULE_ROOT)

    class FakeParent:
        def __init__(self) -> None:
            self.replies: list[str] = []

        def request(
            self, method: str, params: dict[str, Any], timeout: float = 30.0
        ) -> Any:
            if method == "reply":
                self.replies.append(str(params.get("text") or ""))
                return {"ok": True}
            if method == "tool.invoke":
                if params.get("tool") == "mc_status":
                    return {"ok": True, "content": "здоровье 18, инвентарь: bread"}
                return {"ok": True, "content": ""}
            raise AssertionError(method)

    class FakeLLM:
        def __init__(self) -> None:
            self.messages: list[Any] = []

        def complete(self, messages: list[Any], **overrides: Any) -> Any:
            del overrides
            self.messages = messages
            return SimpleNamespace(content="Нарик, я гляну.")

    parent = FakeParent()
    worker = ModuleAgentWorker(parent)
    worker.initialize(
        {
            "module_id": "mc",
            "agent": manifest.agent.model_dump(mode="json"),
            "module_config": {
                "command_players": ["Assembly_1"],
                "command_secret": "owner-code",
            },
            "config": Config().model_dump(mode="json"),
            "tools": [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                    "timeout": tool.timeout,
                }
                for tool in manifest.tools
            ],
        }
    )
    worker._llm = FakeLLM()  # type: ignore[assignment]

    # Чужому — только публичный промпт, без статуса, истории и заметок.
    worker._run_public("Stranger", "привет")
    assert parent.replies == ["Нарик, я гляну."]
    system = str(worker._llm.messages[0].content)  # type: ignore[attr-defined]
    assert "Немуся" in system
    assert "здоровье" not in system
    assert "owner-code" not in system

    # Ник хозяина без !auth не даёт команд, после кода — даёт.
    assert worker._is_owner_name("Assembly_1")
    assert not worker._can_command("Assembly_1")
    worker.handle_event(
        {
            "name": "chat_message",
            "data": {"player": "Assembly_1", "text": "!auth owner-code"},
        }
    )
    assert worker._can_command("Assembly_1")
    worker.handle_event(
        {"name": "connection_status", "data": {"state": "disconnected"}}
    )
    assert not worker._can_command("Assembly_1")

    permissions = ModuleToolPermissions("mc_", {"mc_status", "mc_build"})
    assert permissions.check(SimpleNamespace(name="mc_build")) == Decision.ALLOW
    assert permissions.check(SimpleNamespace(name="run_shell")) == Decision.DENY
    assert permissions.check(SimpleNamespace(name="mc_other")) == Decision.DENY
    print("ok  модуль: агент отвечает, auth работает, чужие инструменты запрещены")


def test_agent_host_denies_foreign_tools() -> None:
    """Ядро разрешает агентскому процессу только объявленные инструменты."""
    from types import SimpleNamespace

    from nemus.core.modules.agent_host import ModuleAgentHost

    manifest = load_manifest(MODULE_ROOT)

    class FakeRegistry:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def execute(self, name: str, arguments: dict[str, Any]) -> Any:
            self.calls.append((name, dict(arguments)))
            return SimpleNamespace(ok=True, content="ok")

    class FakeManager:
        def __init__(self) -> None:
            self.registry = FakeRegistry()
            self.config = Config()

        def subscribe(self, callback: Any) -> Any:
            del callback
            return lambda: None

        def manifest(self, module_id: str) -> Any:
            return manifest if module_id == "mc" else None

        def enabled(self, module_id: str) -> bool:
            return module_id == "mc"

        def module_config(self, module_id: str) -> dict[str, Any]:
            del module_id
            return {"command_players": ["Assembly_1"]}

    manager = FakeManager()
    host = ModuleAgentHost(manager)  # type: ignore[arg-type]
    try:
        allowed = host._handle_request(
            "mc", "tool.invoke", {"tool": "mc_status", "args": {}}
        )
        assert allowed["ok"]
        denied = host._handle_request(
            "mc", "tool.invoke", {"tool": "run_shell", "args": {"cmd": "whoami"}}
        )
        assert not denied["ok"]
        assert all(name != "run_shell" for name, _ in manager.registry.calls)
        reply = host._handle_request("mc", "reply", {"text": "привет"})
        assert reply["ok"]
        assert ("mc_send_chat", {"text": "привет"}) in manager.registry.calls
    finally:
        host.close()
    print("ok  модуль: агентский процесс получает только mc_-инструменты")


def test_agent_owner_agent() -> None:
    """Хозяин идёт в агента с инструментами, финал уходит через reply_tool."""
    from types import SimpleNamespace

    from nemus.core.modules import agent_worker as aw

    manifest = load_manifest(MODULE_ROOT)
    replies: list[str] = []

    class FakeParent:
        def request(
            self, method: str, params: dict[str, Any], timeout: float = 30.0
        ) -> Any:
            del timeout
            if method == "reply":
                replies.append(str(params.get("text") or ""))
                return {"ok": True}
            if method == "tool.invoke" and params.get("tool") == "mc_status":
                return {"ok": True, "content": "здоровье 18, инвентарь: oak_planks"}
            return {"ok": True, "content": ""}

    class FakeAgent:
        instances: list["FakeAgent"] = []

        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.text = ""
            FakeAgent.instances.append(self)

        def run(self, text: str) -> Any:
            self.text = text
            yield SimpleNamespace(kind="tool_call", tool_name="mc_build")
            yield SimpleNamespace(kind="final", text="Готово, Нарик.", error="")

    worker = aw.ModuleAgentWorker(FakeParent())
    worker.initialize(
        {
            "module_id": "mc",
            "agent": manifest.agent.model_dump(mode="json"),
            "module_config": {"command_players": ["Assembly_1"]},
            "config": Config().model_dump(mode="json"),
            "tools": [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                    "timeout": tool.timeout,
                }
                for tool in manifest.tools
            ],
        }
    )
    worker._llm = SimpleNamespace()  # type: ignore[assignment]
    with mock.patch.object(aw, "Agent", FakeAgent):
        worker._run_owner("Assembly_1", "построй дом")

    assert len(FakeAgent.instances) == 1
    instance = FakeAgent.instances[0]
    assert instance.text == "построй дом", "фраза не должна переписываться"
    assert set(instance.kwargs["registry"].names) <= manifest.tool_names()
    assert instance.kwargs["permissions"].prefix == "mc_"
    assert instance.kwargs["ask"] is None
    assert instance.kwargs["confirm"] is None
    suffix = instance.kwargs["system_suffix"]
    assert "здоровье 18, инвентарь: oak_planks" in suffix
    assert "СЕЙЧАС ПИШЕТ: Assembly_1" in suffix
    assert replies == ["Готово, Нарик."]
    print("ok  модуль: агент хозяина решает инструментами и отвечает в среду")


def test_perception_and_commands() -> None:
    """Воркер видит мир, а вся агентская политика — в манифесте модуля."""
    worker = (MODULE_ROOT / "worker.js").read_text(encoding="utf-8")
    for marker in (
        "instance.on('playerCollect'",
        "instance.on('entityHurt'",
        "case 'mc_give'",
        "inventory:",
        "GoalFollow(player",
        "life.ticking",
    ):
        assert marker in worker, f"нет восприятия/реакции в воркере: {marker}"
    for marker in (
        "let goalOwner = null;",
        "if (!force && goalOwner !== owner) return;",
        "life.follow.commanded",
        "autonomy.label === `follow:${life.follow.name}`",
        "setBotGoal(new goals.GoalFollow(player, followDistance), owner, true)",
        "commanded ? 'follow' : 'life'",
    ):
        assert marker in worker, f"follow не защищён от тиков: {marker}"
    assert "if (life.follow !== nearest.name)" not in worker
    for marker in (
        "case 'mc_equip'",
        "case 'mc_door'",
        "function isDoorBlock",
        "function doorPositions",
        "function useDoor",
        "instance.pathfinder.movements.canOpenDoors = true",
        "function handleChatCommand",
        "chat:!home:",
        "function combatTick",
        "function allMobs",
        "function blockSummary",
        "function rememberHome",
        "home: homeInfo(bot)",
        "startCombat();",
        "if (!wanted && !isHostileEntity(candidate)) return false;",
        "if (!canUseChatCommand(entity.username)) return;",
        "case 'mc_resume'",
        "life.paused = true;",
        "RETREAT_MOBS",
        "if (!intentionalDisconnect) {",
    ):
        assert marker in worker, f"нет экипировки/боя/восприятия: {marker}"
    assert "player.name === 'Assembly_1'" not in worker
    assert "function commandPlayerNames" in worker

    manifest_text = (MODULE_ROOT / "module.yaml").read_text(encoding="utf-8")
    for marker in (
        "name: item_received",
        "name: attacked",
        "name: mc_give",
        "agent:",
        "system_prompt:",
        "public_prompt:",
        "reply_tool: mc_send_chat",
        "owner_players_key: command_players",
    ):
        assert marker in manifest_text, f"нет политики модуля в манифесте: {marker}"

    from types import SimpleNamespace

    from nemus.core.modules.agent_worker import ModuleAgentWorker

    manifest = load_manifest(MODULE_ROOT)
    parent = SimpleNamespace(
        request=lambda *args, **kwargs: {"ok": True, "content": ""}
    )
    sample = ModuleAgentWorker(parent)
    sample.agent = manifest.agent
    sample.module_config = {"command_players": ["Assembly_1"]}
    sample.config = Config()
    suffix = sample._suffix(
        "Assembly_1", "инвентарь: bread", "Нарик: привет"
    )
    for marker in (
        "ОБСТАНОВКА СЕЙЧАС",
        "инвентарь: bread",
        "Assembly_1",
        "Нарек",
    ):
        assert marker in suffix, marker
    assert "сам иди" in suffix, "жёсткий запрет должен доезжать до модели"
    print("ok  Minecraft: восприятие в воркере, агентская политика — в модуле")


def test_follow_keeps_goal() -> None:
    _run_node(
        "test_follow.js",
        marker="FOLLOW_OK",
        label="follow",
    )
    print("ok  Minecraft: follow держит цель и смотрит на игрока")


def test_combat_and_equip() -> None:
    _run_node(
        "test_combat.js",
        marker="COMBAT_OK",
        label="combat",
    )
    print("ok  Minecraft: экипировка, бой/бегство и восприятие мира")


def test_door_and_home_chat() -> None:
    _run_node(
        "test_door.js",
        marker="DOOR_OK",
        label="door",
    )
    print("ok  Minecraft: !home и открывание дверей")


def test_security_scope() -> None:
    """Агент модуля ограничен префиксом, а хозяин — кодом !auth."""
    from types import SimpleNamespace

    from nemus.core.modules.agent_worker import (
        ModuleAgentWorker,
        ModuleToolPermissions,
    )
    from nemus.core.permissions import Decision

    permissions = ModuleToolPermissions("mc_", {"mc_build", "mc_status"})
    assert permissions.check(SimpleNamespace(name="mc_build")) == Decision.ALLOW
    assert permissions.check(SimpleNamespace(name="run_shell")) == Decision.DENY
    assert permissions.check(SimpleNamespace(name="mc_unknown")) == Decision.DENY

    manifest = load_manifest(MODULE_ROOT)
    parent = SimpleNamespace(
        request=lambda *args, **kwargs: {"ok": True, "content": ""}
    )
    worker = ModuleAgentWorker(parent)
    worker.agent = manifest.agent
    worker.config = Config()
    worker.module_config = {
        "command_players": ["Assembly_1"],
        "command_secret": "owner-code",
    }
    assert worker._is_owner_name("assembly_1")
    assert not worker._can_command("Assembly_1")
    worker.handle_event(
        {"name": "player_authenticated", "data": {"player": "Assembly_1"}}
    )
    assert worker._can_command("Assembly_1")
    assert not worker._can_command("Stranger")
    print("ok  Minecraft: агент ограничен mc-инструментами и защищён кодом")


def test_behavior_regressions() -> None:
    _run_node(
        "test_behavior.js",
        marker="BEHAVIOR_OK",
        label="behavior",
    )
    print("ok  Minecraft: auth, mc_stop/resume, мобы и follow")


if __name__ == "__main__":
    test_blueprint()
    test_module_smoke()
    test_agent_chat_and_isolation()
    test_agent_host_denies_foreign_tools()
    test_agent_owner_agent()
    test_perception_and_commands()
    test_follow_keeps_goal()
    test_combat_and_equip()
    test_door_and_home_chat()
    test_security_scope()
    test_behavior_regressions()
    print("\nMINECRAFT TESTS PASSED")
