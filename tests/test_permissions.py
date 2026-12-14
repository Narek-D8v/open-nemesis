"""Матрица решений менеджера разрешений: режимы, установки, кеш согласий."""

from __future__ import annotations

import pytest

from nemus.config import Config
from nemus.core import security
from nemus.core.permissions import Decision, PermissionManager, is_install_command
from nemus.core.tools.base import RiskLevel, Tool, ToolResult


class _Tool(Tool):
    def __init__(self, name: str, risk: RiskLevel) -> None:
        self.name = name
        self.risk = risk

    def execute(self, **kwargs: object) -> ToolResult:
        return ToolResult.success("ok")


@pytest.fixture
def make_manager(tmp_path, monkeypatch):
    """Менеджер на чистых файлах согласий, без общего состояния процесса."""

    def build(*, mode: str = "smart", auto_allow: list[str] | None = None) -> PermissionManager:
        config = Config()
        config.tools.permission_mode = mode
        config.tools.auto_allow = list(auto_allow or [])
        config.tools.deny = []
        config.tools.confirm_installs = True
        config.security.approvals_file = str(tmp_path / "approvals.json")
        config.security.approval_ttl_minutes = 60
        config.security.audit_file = str(tmp_path / "security.log")
        monkeypatch.setattr(security, "LAYER", security.SecurityLayer())
        return PermissionManager(config)

    return build


@pytest.mark.parametrize(
    ("mode", "risk", "expected"),
    [
        ("smart", RiskLevel.SAFE, Decision.ALLOW),
        ("smart", RiskLevel.MEDIUM, Decision.ASK),
        ("smart", RiskLevel.DANGEROUS, Decision.ASK),
        ("confirm-all", RiskLevel.SAFE, Decision.ASK),
        ("full-auto", RiskLevel.DANGEROUS, Decision.ALLOW),
    ],
)
def test_mode_matrix(make_manager, mode, risk, expected):
    manager = make_manager(mode=mode)
    assert manager.check(_Tool("demo_tool", risk)) == expected


def test_auto_allow_overrides_confirm_all(make_manager):
    manager = make_manager(mode="confirm-all", auto_allow=["read_file"])
    assert manager.check(_Tool("read_file", RiskLevel.SAFE)) == Decision.ALLOW
    assert manager.check(_Tool("write_file", RiskLevel.DANGEROUS)) == Decision.ASK


def test_deny_wins_over_every_mode(tmp_path, monkeypatch):
    config = Config()
    config.tools.permission_mode = "full-auto"
    config.tools.deny = ["torrent_download"]
    config.security.approvals_file = str(tmp_path / "approvals.json")
    config.security.audit_file = str(tmp_path / "security.log")
    monkeypatch.setattr(security, "LAYER", security.SecurityLayer())
    manager = PermissionManager(config)
    assert manager.check(_Tool("torrent_download", RiskLevel.SAFE)) == Decision.DENY


def test_install_is_asked_even_in_full_auto(make_manager):
    manager = make_manager(mode="full-auto")
    shell = _Tool("run_shell", RiskLevel.DANGEROUS)
    assert manager.check(shell, {"command": "echo привет"}) == Decision.ALLOW
    assert manager.check(shell, {"command": "winget install --id Foo.Bar"}) == Decision.ASK
    assert (
        manager.check(_Tool("download_file", RiskLevel.MEDIUM), {"url": "https://x"})
        == Decision.ASK
    )


def test_confirm_installs_can_be_disabled(tmp_path, monkeypatch):
    config = Config()
    config.tools.permission_mode = "full-auto"
    config.tools.confirm_installs = False
    config.security.approvals_file = str(tmp_path / "approvals.json")
    config.security.audit_file = str(tmp_path / "security.log")
    monkeypatch.setattr(security, "LAYER", security.SecurityLayer())
    manager = PermissionManager(config)
    args = {"command": "winget install --id Foo.Bar"}
    assert manager.check(_Tool("run_shell", RiskLevel.DANGEROUS), args) == Decision.ALLOW


def test_approval_cache_reused_for_same_args(make_manager):
    manager = make_manager()
    shell = _Tool("run_shell", RiskLevel.DANGEROUS)
    args = {"command": "echo привет"}
    assert manager.check(shell, args) == Decision.ASK
    security.LAYER.approve(shell.name, args)
    assert manager.check(shell, args) == Decision.ALLOW
    assert manager.check(shell, {"command": "echo другое"}) == Decision.ASK


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"command": "winget install --id Git.Git"}, True),
        ({"command": "pip install requests"}, True),
        ({"code": "subprocess.run(['msiexec', '/i', 'a.msi'])"}, True),
        ({"command": "npm i left-pad"}, True),
        ({"input": "scoop install ripgrep"}, True),
        ({"command": "python --version"}, False),
        ({"command": "git status"}, False),
        ({}, False),
        (None, False),
    ],
)
def test_is_install_command(args, expected):
    assert is_install_command(args) is expected


def test_describe_covers_all_decisions(make_manager):
    manager = make_manager()
    for decision in Decision:
        assert manager.describe(decision)
