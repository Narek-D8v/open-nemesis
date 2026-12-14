"""Адаптер инструмента модуля: тонкая обёртка над менеджером."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from nemus.core.modules.manifest import ModuleToolSpec
from nemus.core.tools.base import Tool, ToolResult

if TYPE_CHECKING:
    from nemus.core.modules.manager import ModuleManager


class ModuleToolAdapter(Tool):
    """Инструмент из ``module.yaml``, выполняемый средой модуля.

    Решения о риске, подтверждениях и таймаутах остаются за ядром:
    ``PermissionManager`` видит ``risk`` из манифеста, а менеджер — лимиты.
    """

    def __init__(
        self,
        manager: "ModuleManager",
        module_id: str,
        spec: ModuleToolSpec,
    ) -> None:
        self.manager = manager
        self.module_id = module_id
        self.name = spec.name
        self.description = spec.description
        self.parameters = spec.parameters
        self.risk = spec.risk
        self.timeout = spec.timeout

    def execute(self, **kwargs: Any) -> ToolResult:
        return self.manager.invoke(self.module_id, self.name, kwargs)


__all__ = ["ModuleToolAdapter"]
