"""Каркас модулей Немуси: тяжёлых опциональных подсистем.

Модуль отличается от плагина и скилла: у него свой манифест, изолированное
окружение, собственный агентский процесс и управляемый жизненный цикл.
Ядро видит только инструменты-адаптеры, события и декларативный agent-
контракт, а не код конкретной подсистемы.
"""

from nemus.core.modules.adapter import ModuleToolAdapter
from nemus.core.modules.agent_host import ModuleAgentHost
from nemus.core.modules.events import EventBus, ModuleEvent
from nemus.core.modules.manager import ModuleManager, ModuleState
from nemus.core.modules.manifest import (
    ModuleAgentSpec,
    ModuleEventSpec,
    ModuleLifecycle,
    ModuleManifest,
    ModuleRuntime,
    ModuleToolSpec,
    ModuleTransport,
    load_manifest,
    manifest_file,
)
from nemus.core.modules.transport import (
    InProcessTransport,
    ModuleRpcError,
    StdioJsonRpcTransport,
    Transport,
)

__all__ = [
    "EventBus",
    "InProcessTransport",
    "ModuleAgentHost",
    "ModuleAgentSpec",
    "ModuleEvent",
    "ModuleEventSpec",
    "ModuleLifecycle",
    "ModuleManager",
    "ModuleManifest",
    "ModuleRpcError",
    "ModuleRuntime",
    "ModuleState",
    "ModuleToolAdapter",
    "ModuleToolSpec",
    "ModuleTransport",
    "StdioJsonRpcTransport",
    "Transport",
    "load_manifest",
    "manifest_file",
]
