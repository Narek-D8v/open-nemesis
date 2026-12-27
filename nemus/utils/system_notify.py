"""Системные уведомления Windows (тост) для фоновых событий.

Нужны headless-демону: у него нет окна и трея, а сообщать о переключении
игрового режима пользователю надо. Тост показывается через встроенный
Windows.UI.Notifications (PowerShell, без установки пакетов).
"""

from __future__ import annotations

import base64
import html
import platform
import subprocess

_WINDOWS = platform.system() == "Windows"

_PS_SCRIPT = r"""
$ErrorActionPreference = "Stop"
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml('<toast><visual><binding template="ToastGeneric"><text>__TITLE__</text><text>__MESSAGE__</text></binding></visual></toast>')
$toast = New-Object Windows.UI.Notifications.ToastNotification $xml
$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
"""


def notify(title: str, message: str, timeout: float = 8.0) -> bool:
    """Показывает системное уведомление Windows. True — если отправили."""
    if not _WINDOWS:
        return False
    title = html.escape(str(title or "Немуся"), quote=False)[:120]
    message = html.escape(str(message or ""), quote=False)[:250]
    script = _PS_SCRIPT.replace("__TITLE__", title).replace(
        "__MESSAGE__", message
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-EncodedCommand",
                encoded,
            ],
            capture_output=True,
            timeout=timeout,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
        )
        return result.returncode == 0
    except Exception:  # noqa: BLE001
        return False


__all__ = ["notify"]
