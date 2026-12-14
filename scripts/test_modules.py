"""Тесты каркаса модулей: манифест, менеджер, адаптеры и единый sync.

Запуск:  python scripts/test_modules.py
Проверяются in-process и stdio JSON-RPC: вызов, ошибка, таймаут,
входящее событие с дебаунсом и остановка процесса.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import textwrap
import threading
import time
from pathlib import Path
from unittest import mock

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nemus.config import (  # noqa: E402
    Config,
    ModuleItemConfig,
    ModulesConfig,
    load_config,
)
from nemus.core.agent import Agent  # noqa: E402
from nemus.core.factory import _sync_modules  # noqa: E402
from nemus.core.modules import (  # noqa: E402
    EventBus,
    ModuleEvent,
    ModuleManager,
    ModuleState,
    load_manifest,
)
from nemus.core.modules.manager import ModuleEntry  # noqa: E402
from nemus.core.modules.manifest import ModuleEventSpec  # noqa: E402
from nemus.core.permissions import PermissionManager  # noqa: E402
from nemus.core.tools.base import RiskLevel, Tool, ToolResult  # noqa: E402
from nemus.core.tools.registry import ToolRegistry  # noqa: E402

WORKER_CODE = textwrap.dedent(
    """
    class Worker:
        def __init__(self):
            self.closed = False

        def invoke(self, tool, args):
            if tool == "echo_say":
                return {"ok": True, "content": "echo: " + str(args.get("text", ""))}
            if tool == "echo_status":
                return {"ok": True, "content": "ok"}
            return {"ok": False, "content": "unknown tool"}

        def close(self):
            self.closed = True

    def create_worker(manifest, config):
        return Worker()
    """
)


PROCESS_WORKER = textwrap.dedent(
    '''
    import json
    import os
    import sys
    import time

    def send(payload):
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\\n")
        sys.stdout.flush()

    def main():
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            method = message.get("method")
            request_id = message.get("id")
            params = message.get("params") or {}
            if method == "initialize":
                send({"jsonrpc": "2.0", "id": request_id, "result": {"ok": True}})
            elif method == "ping":
                send({"jsonrpc": "2.0", "id": request_id, "result": {"ok": True}})
            elif method == "shutdown":
                send({"jsonrpc": "2.0", "id": request_id, "result": {"ok": True}})
                break
            elif method != "invoke":
                send({
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": "unknown method"},
                })
            else:
                tool = params.get("tool")
                args = params.get("args") or {}
                if tool == "mock_echo":
                    send({
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "ok": True,
                            "content": "echo: " + str(args.get("text", "")),
                        },
                    })
                elif tool == "mock_fail":
                    send({
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {"ok": False, "content": "boom"},
                    })
                elif tool == "mock_slow":
                    time.sleep(1.0)
                    send({
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {"ok": True, "content": "late"},
                    })
                elif tool == "mock_event":
                    send({
                        "jsonrpc": "2.0",
                        "method": "event",
                        "params": {
                            "name": "chat_message",
                            "data": {"text": "hello", "player": "Steve"},
                        },
                    })
                    send({
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {"ok": True, "content": "sent"},
                    })
                elif tool == "mock_env":
                    send({
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "ok": True,
                            "content": json.dumps({
                                "PATH": os.environ.get("PATH", ""),
                                "secret": os.environ.get(
                                    "NEMUS_TEST_SECRET_LEAK", ""
                                ),
                                "explicit": os.environ.get("MOCK_EXPLICIT", ""),
                                "proxy": os.environ.get("HTTPS_PROXY", ""),
                            }),
                        },
                    })
                elif tool == "mock_flood":
                    for index in range(3):
                        send({
                            "jsonrpc": "2.0",
                            "method": "event",
                            "params": {
                                "name": "chat_message",
                                "data": {"text": f"e{index + 1}"},
                            },
                        })
                    send({
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {"ok": True, "content": "flooded"},
                    })
                else:
                    send({
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {"ok": False, "content": "unknown tool"},
                    })

    if __name__ == "__main__":
        main()
    '''
)


def _write_module(
    root: Path,
    module_id: str,
    *,
    tool_name: str | None = None,
    runtime: str = "in_process",
) -> Path:
    """Создаёт минимальный модуль; tool_name по умолчанию ``<id>_say``."""
    module_dir = root / module_id
    module_dir.mkdir(parents=True)
    tool_name = tool_name or f"{module_id}_say"
    (module_dir / "module.yaml").write_text(
        textwrap.dedent(
            f"""
            id: {module_id}
            name: Модуль {module_id}
            version: 0.1.0
            runtime:
              type: {runtime}
              command: ["node", "worker.js"]
            transport:
              type: in-process
            lifecycle:
              auto_start: false
              lazy_start_on_tool: true
            tools:
              - name: {tool_name}
                description: Тестовый инструмент
                risk: medium
                rate_limit: 2
                window_seconds: 60
              - name: {module_id}_status
                description: Состояние
                risk: safe
            events:
              - name: chat_message
            """
        ),
        encoding="utf-8",
    )
    (module_dir / "entry.py").write_text(WORKER_CODE, encoding="utf-8")
    return module_dir


def _config(root: Path, module_id: str, *, enabled: bool, auto: bool | None = None) -> Config:
    return Config(
        modules=ModulesConfig(
            dir=str(root),
            items={module_id: ModuleItemConfig(enabled=enabled, auto_start=auto)},
        )
    )


def _write_process_module(root: Path) -> Path:
    """Модуль с отдельным python-воркером по stdio JSON-RPC."""
    module_dir = root / "mock"
    module_dir.mkdir(parents=True)
    (module_dir / "module.yaml").write_text(
        textwrap.dedent(
            """
            id: mock
            name: Process mock
            version: 0.1.0
            runtime:
              type: python_worker
              command: ["worker.py"]
              env:
                MOCK_EXPLICIT: "yes"
            transport:
              type: stdio-jsonrpc
              request_timeout: 5
              startup_timeout: 10
              shutdown_timeout: 3
            lifecycle:
              auto_start: false
              lazy_start_on_tool: true
            tools:
              - name: mock_echo
                risk: safe
                timeout: 5
              - name: mock_fail
                risk: safe
                timeout: 5
              - name: mock_slow
                risk: safe
                timeout: 0.2
              - name: mock_event
                risk: safe
                timeout: 5
              - name: mock_flood
                risk: safe
                timeout: 5
              - name: mock_env
                risk: safe
                timeout: 5
            events:
              - name: chat_message
                debounce_ms: 80
                max_per_minute: 100
            """
        ),
        encoding="utf-8",
    )
    (module_dir / "worker.py").write_text(PROCESS_WORKER, encoding="utf-8")
    return module_dir


def test_manifest_validation() -> None:
    with tempfile.TemporaryDirectory(prefix="nemus_modules_manifest_") as raw:
        root = Path(raw)
        module_dir = _write_module(root, "echo")
        manifest = load_manifest(module_dir)
        assert manifest.id == "echo"
        assert manifest.tool_names() == {"echo_say", "echo_status"}
        assert manifest.tool_spec("echo_say").risk is RiskLevel.MEDIUM

        bad = root / "bad"
        bad.mkdir()
        (bad / "module.yaml").write_text(
            "id: Bad-ID\nname: x\nruntime: {type: in_process}\n",
            encoding="utf-8",
        )
        try:
            load_manifest(bad)
        except Exception:
            pass
        else:
            raise AssertionError("недопустимый id должен отклоняться")

        prefix = root / "prefix"
        prefix.mkdir()
        (prefix / "module.yaml").write_text(
            "id: echo\nname: x\nruntime: {type: in_process}\n"
            "tools: [{name: other_tool}]\n",
            encoding="utf-8",
        )
        try:
            load_manifest(prefix)
        except Exception:
            pass
        else:
            raise AssertionError("чужой префикс инструмента должен отклоняться")

        process = root / "process"
        process.mkdir()
        (process / "module.yaml").write_text(
            "id: proc\nname: x\nruntime: {type: node_worker}\n",
            encoding="utf-8",
        )
        try:
            load_manifest(process)
        except Exception:
            pass
        else:
            raise AssertionError("процессный модуль без command должен отклоняться")
    print("ok  манифест: id, префикс инструментов и command проверяются")


def test_manager_lazy_rate_and_disable() -> None:
    with tempfile.TemporaryDirectory(prefix="nemus_modules_manager_") as raw:
        root = Path(raw)
        _write_module(root, "echo")
        config = _config(root, "echo", enabled=True)
        manager = ModuleManager(config)
        registry = ToolRegistry()

        _sync_modules(registry, config, manager)
        assert "echo_say" in registry, "инструмент не зарегистрирован"
        assert manager.status()[0]["state"] == ModuleState.DISCOVERED.value

        result = registry.execute("echo_say", {"text": "привет"})
        assert result.ok and result.content == "echo: привет", result.content
        assert manager.status()[0]["state"] == ModuleState.RUNNING.value

        assert registry.execute("echo_say", {"text": "ещё"}).ok
        blocked = registry.execute("echo_say", {"text": "третье"})
        assert not blocked.ok and "лимит" in blocked.content, blocked.content

        # повторный sync не дублирует и не ломает реестр
        before = len(registry)
        _sync_modules(registry, config, manager)
        assert len(registry) == before

        disabled = _config(root, "echo", enabled=False)
        _sync_modules(registry, disabled, manager)
        assert "echo_say" not in registry, "инструмент должен быть снят"
        assert "echo_status" not in registry
        assert manager.status()[0]["state"] == ModuleState.DISABLED.value
    print("ok  менеджер: lazy start, rate limit, повторный sync и выключение")


def test_auto_start() -> None:
    with tempfile.TemporaryDirectory(prefix="nemus_modules_auto_") as raw:
        root = Path(raw)
        _write_module(root, "echo")
        config = _config(root, "echo", enabled=True, auto=True)
        manager = ModuleManager(config)
        registry = ToolRegistry()
        _sync_modules(registry, config, manager)
        assert manager.status()[0]["state"] == ModuleState.RUNNING.value
        assert registry.execute("echo_status", {}).content == "ok"
    print("ok  менеджер: auto_start поднимает модуль сразу")


def test_builtin_ownership() -> None:
    class FakeBuiltin(Tool):
        name = "run_shell"
        description = "встроенный"
        parameters = {"type": "object", "properties": {}}
        risk = RiskLevel.SAFE

        def execute(self, **kwargs):  # noqa: ANN003
            return ToolResult.success("builtin")

    with tempfile.TemporaryDirectory(prefix="nemus_modules_owner_") as raw:
        root = Path(raw)
        _write_module(root, "run", tool_name="run_shell")
        config = _config(root, "run", enabled=True)
        manager = ModuleManager(config)
        registry = ToolRegistry()
        registry.register(FakeBuiltin())

        _sync_modules(registry, config, manager)
        assert registry.execute("run_shell", {}).content == "builtin", (
            "модуль не должен перезаписывать чужой инструмент"
        )

        _sync_modules(registry, _config(root, "run", enabled=False), manager)
        assert "run_shell" in registry, (
            "при выключении модуля чужой инструмент не должен исчезать"
        )
    print("ok  менеджер: имена вне модуля не перезаписываются и не снимаются")


def test_env_and_paths() -> None:
    with tempfile.TemporaryDirectory(prefix="nemus_modules_env_") as raw:
        root = Path(raw)
        _write_module(root, "echo")
        env_key = "NEMUS_MODULES__ITEMS__ECHO__ENABLED"
        dir_key = "NEMUS_MODULES__DIR"
        old = {key: os.environ.get(key) for key in (env_key, dir_key)}
        os.environ[env_key] = "true"
        os.environ[dir_key] = str(root)
        try:
            config = load_config(root / "missing.yaml")
            assert config.modules.dir == str(root)
            assert config.modules.items["echo"].enabled is True
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
    print("ok  конфиг: NEMUS_MODULES__* и путь модулей читаются")


def test_invalid_manifest_is_skipped() -> None:
    with tempfile.TemporaryDirectory(prefix="nemus_modules_bad_") as raw:
        root = Path(raw)
        bad = root / "broken"
        bad.mkdir()
        (bad / "module.yaml").write_text("id: broken\nname: x\n", encoding="utf-8")
        config = Config(modules=ModulesConfig(dir=str(root)))
        manager = ModuleManager(config)
        assert manager.status() == [], "невалидный модуль не должен попадать в список"
        assert "broken_say" not in manager.known_tool_names()
    print("ok  менеджер: невалидный манифест пропускается")


def test_event_bus_limits() -> None:
    bus = EventBus(maxlen=2)
    try:
        spec = ModuleEventSpec(name="tick", max_per_minute=0)
        for index in range(3):
            bus.submit(
                ModuleEvent("m", "tick", {"i": index}, time.time()), spec
            )
        recent = bus.recent()
        assert len(recent) == 2, "буфер должен быть ограничен"
        assert recent[-1].data["i"] == 2
        drop = ModuleEventSpec(name="tick", max_per_minute=0, drop_self=True)
        bus.submit(ModuleEvent("m", "tick", {"self": True}, time.time()), drop)
        assert len(bus.recent()) == 2, "эхо собственного действия не проходит"
    finally:
        bus.close()
    print("ok  события: ограниченный буфер и drop_self")


def test_process_transport() -> None:
    with tempfile.TemporaryDirectory(prefix="nemus_modules_proc_") as raw:
        root = Path(raw)
        _write_process_module(root)
        config = _config(root, "mock", enabled=True)
        manager = ModuleManager(config)
        registry = ToolRegistry()
        try:
            _sync_modules(registry, config, manager)
            assert "mock_echo" in registry, "адаптер не зарегистрирован"

            echo = registry.execute("mock_echo", {"text": "hi"})
            assert echo.ok and echo.content == "echo: hi", echo.content
            pid = manager.pid("mock")
            assert pid and psutil.pid_exists(pid), "процесс воркера не поднялся"

            failed = registry.execute("mock_fail", {})
            assert not failed.ok and "boom" in failed.content, failed.content

            slow = registry.execute("mock_slow", {})
            assert not slow.ok and "таймаут" in slow.content.lower(), slow.content

            assert manager.stop("mock")
            deadline = time.time() + 3.0
            while time.time() < deadline and psutil.pid_exists(pid):
                time.sleep(0.05)
            assert not psutil.pid_exists(pid), "процесс не завершился"
        finally:
            manager.close()
    print("ok  stdio: invoke, ошибка, таймаут и остановка процесса")


def test_worker_env_filtered() -> None:
    keys = ("NEMUS_TEST_SECRET_LEAK", "HTTPS_PROXY")
    old = {key: os.environ.get(key) for key in keys}
    os.environ["NEMUS_TEST_SECRET_LEAK"] = "must-not-leak"
    os.environ["HTTPS_PROXY"] = "http://user:password@proxy:8080"
    try:
        with tempfile.TemporaryDirectory(prefix="nemus_modules_envproc_") as raw:
            root = Path(raw)
            _write_process_module(root)
            config = _config(root, "mock", enabled=True)
            manager = ModuleManager(config)
            registry = ToolRegistry()
            try:
                _sync_modules(registry, config, manager)
                result = registry.execute("mock_env", {})
                assert result.ok, result.content
                env = json.loads(result.content)
                assert env["secret"] == "", "секрет родителя утёк в воркер"
                assert env["proxy"] == "", "прокси с паролем не должен наследоваться"
                assert env["explicit"] == "yes", "runtime.env не дошёл до воркера"
                assert env["PATH"], "PATH должен остаться для запуска процессов"
            finally:
                manager.close()
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    print("ok  stdio: env воркера фильтруется, runtime.env проходит")


def test_agent_event_injection() -> None:
    class FakeModules:
        def __init__(self) -> None:
            self.calls: list[tuple[int, int]] = []

        def event_context_since(
            self, since_seq: int, limit: int = 5
        ) -> tuple[str, int]:
            self.calls.append((since_seq, limit))
            if since_seq == 0:
                return ("СОБЫТИЯ МОДУЛЕЙ\n- mock/chat_message: hi", 3)
            return ("", 3)

    fake = FakeModules()
    agent = Agent(
        Config(),
        None,  # type: ignore[arg-type]
        ToolRegistry(),
        PermissionManager(Config()),
        modules=fake,  # type: ignore[arg-type]
    )
    agent._apply_module_events()
    system = agent.history[0].content
    assert isinstance(system, str) and "mock/chat_message" in system
    agent._apply_module_events()
    system = agent.history[0].content
    assert isinstance(system, str) and "mock/chat_message" not in system
    assert fake.calls == [(0, 5), (3, 5)], fake.calls
    print("ok  агент: события модулей добавляются один раз и не копятся")


def test_process_restart_after_crash() -> None:
    with tempfile.TemporaryDirectory(prefix="nemus_modules_restart_") as raw:
        root = Path(raw)
        module_dir = _write_process_module(root)
        manifest_path = module_dir / "module.yaml"
        text = manifest_path.read_text(encoding="utf-8")
        text = text.replace("backoff_seconds: 2", "backoff_seconds: 0.1")
        text = text.replace("healthcheck_interval: 30", "healthcheck_interval: 0.1")
        manifest_path.write_text(text, encoding="utf-8")
        config = _config(root, "mock", enabled=True, auto=True)
        manager = ModuleManager(config)
        registry = ToolRegistry()
        try:
            _sync_modules(registry, config, manager)
            first = manager.pid("mock")
            assert first and psutil.pid_exists(first)
            psutil.Process(first).kill()
            second = None
            deadline = time.time() + 8.0
            while time.time() < deadline:
                second = manager.pid("mock")
                row = manager.status()[0]
                if second and second != first and row["state"] == "running":
                    break
                time.sleep(0.1)
            assert second and second != first, "модуль не перезапустился"
            assert manager.status()[0]["state"] == "running"
            assert registry.execute("mock_echo", {"text": "ok"}).ok
            manager.stop("mock")
            deadline = time.time() + 3.0
            while time.time() < deadline and psutil.pid_exists(second):
                time.sleep(0.05)
            assert not psutil.pid_exists(second)
        finally:
            manager.close()
    print("ok  lifecycle: падение процесса и backoff-рестарт")


def test_process_events() -> None:
    with tempfile.TemporaryDirectory(prefix="nemus_modules_events_") as raw:
        root = Path(raw)
        _write_process_module(root)
        config = _config(root, "mock", enabled=True)
        manager = ModuleManager(config)
        registry = ToolRegistry()
        received: list[ModuleEvent] = []
        gate = threading.Event()

        def on_event(event: ModuleEvent) -> None:
            received.append(event)
            gate.set()

        unsubscribe = manager.subscribe(on_event)
        try:
            _sync_modules(registry, config, manager)
            assert registry.execute("mock_event", {}).ok
            assert gate.wait(2.0), "входящее событие не дошло"
            assert received[0].name == "chat_message"
            assert received[0].data["text"] == "hello"
            assert received[0].data["player"] == "Steve"

            block, seq = manager.event_context_since(0)
            assert "mock/chat_message" in block and "hello" in block
            empty, same_seq = manager.event_context_since(seq)
            assert empty == "" and same_seq == seq, "событие не должно повторяться"

            received.clear()
            gate.clear()
            assert registry.execute("mock_flood", {}).ok
            assert gate.wait(2.0), "серия событий не дошла"
            time.sleep(0.25)
            assert len(received) == 1, f"дебаунс не склеил серию: {received}"
            assert received[0].data["text"] == "e3"
            block, later_seq = manager.event_context_since(seq)
            assert "e3" in block and later_seq > seq
        finally:
            unsubscribe()
            manager.close()
    print("ok  stdio: входящее событие и дебаунс серии")


def test_worker_command_and_cwd_are_absolute() -> None:
    """Путь к node и cwd воркера не должны зависеть от PATH/CWD бота."""
    with tempfile.TemporaryDirectory(prefix="nemus_modules_paths_") as raw:
        root = Path(raw)
        module_dir = _write_module(root, "node_mod", runtime="node_worker")
        manifest = load_manifest(module_dir)
        entry = ModuleEntry(manifest=manifest, path=module_dir)
        manager = ModuleManager(_config(root, "node_mod", enabled=True))

        bin_dir = root / "bin"
        bin_dir.mkdir()
        node = bin_dir / ("node.exe" if os.name == "nt" else "node")
        node.write_text("", encoding="utf-8")
        if os.name == "nt":
            # shutil.which на Windows ищет по PATHEXT
            node.with_suffix(".exe").write_text("", encoding="utf-8")

        with mock.patch.dict(
            os.environ, {"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")}
        ):
            command = manager._command(entry)
        assert Path(command[0]).is_absolute(), command
        assert Path(command[0]).resolve() == node.resolve(), command

        # относительный путь модуля не должен уходить в Popen как есть
        entry.path = Path("modules/example")
        cwd = manager._cwd(entry)
        assert cwd.is_absolute(), cwd

        # в ошибке сразу видны команда и cwd — иначе диагноз невозможно понять
        from nemus.core.modules.transport import StdioJsonRpcTransport

        transport = StdioJsonRpcTransport(
            module_id="node_mod", command=command, cwd=cwd
        )
        with mock.patch(
            "nemus.core.modules.transport.subprocess.Popen",
            side_effect=FileNotFoundError("нет файла"),
        ):
            try:
                transport.start()
            except RuntimeError as exc:
                message = str(exc)
            else:
                raise AssertionError("ожидался RuntimeError")
        assert str(cwd) in message, message
        assert command[0] in message, message
    print("ok  воркер: абсолютные node и cwd, понятная ошибка запуска")


if __name__ == "__main__":
    test_manifest_validation()
    test_manager_lazy_rate_and_disable()
    test_auto_start()
    test_builtin_ownership()
    test_env_and_paths()
    test_invalid_manifest_is_skipped()
    test_event_bus_limits()
    test_process_transport()
    test_worker_command_and_cwd_are_absolute()
    test_worker_env_filtered()
    test_agent_event_injection()
    test_process_restart_after_crash()
    test_process_events()
    print("\nMODULES TESTS PASSED")
