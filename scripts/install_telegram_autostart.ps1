# Автозапуск headless-бота Немуси в Telegram при входе в Windows.
# Запуск: powershell -ExecutionPolicy Bypass -File scripts\install_telegram_autostart.ps1
# Удаление: ... -Uninstall
#
# Задача работает от текущего пользователя и не требует прав администратора.
# Бот поднимается без консольного окна (pythonw) под надзирателем, который
# поднимает его после сбоя и возвращает после закрытия GUI.

param(
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$TaskName = "NemusTelegram"
$ShortcutName = "Немуся Telegram.lnk"
$StartupDir = [Environment]::GetFolderPath("Startup")
$ShortcutPath = Join-Path $StartupDir $ShortcutName

if ($Uninstall) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $ShortcutPath -Force -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Автозапуск '$TaskName' удалён (задача, демон и ярлык)."
    exit 0
}

$Root = Split-Path -Parent $PSScriptRoot
$Pythonw = Join-Path $Root "venv\Scripts\pythonw.exe"
$Launcher = Join-Path $PSScriptRoot "run_telegram_task.vbs"
if (-not (Test-Path $Pythonw)) {
    throw "Не найден $Pythonw. Запусти скрипт из папки проекта с созданным venv."
}
if (-not (Test-Path $Launcher)) {
    throw "Не найден $Launcher. Обнови папку scripts из репозитория."
}

# --supervise держит одного долгоживущего надзирателя: он перезапускает
# бота после сбоя и возвращает его, когда закрывается GUI.
$Action = New-ScheduledTaskAction `
    -Execute $Pythonw `
    -Argument "-m nemus --telegram --supervise" `
    -WorkingDirectory $Root

# Запуск при входе + страховка каждые 5 минут: Планировщик не перезапускает
# задачу, если процесс убили извне (0x40010004) или он завершился с кодом 0,
# уступив GUI. IgnoreNew не даёт поднять второй экземпляр.
$AtLogon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Every5Min = New-ScheduledTaskTrigger `
    -Once -At (Get-Date).AddSeconds(-10) `
    -RepetitionInterval (New-TimeSpan -Minutes 5) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger @($AtLogon, $Every5Min) `
    -Settings $Settings `
    -Description "Немуся: Telegram-бот без GUI (python -m nemus --telegram --supervise)" `
    -Force | Out-Null

# Ярлык в Startup: именно его показывает «Автозагрузка» Windows.
# Запускает не сам Python, а скрытый VBS, который стартует задачу.
$Shell = New-Object -ComObject WScript.Shell
$Shortcut = $Shell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = Join-Path $env:SystemRoot "System32\wscript.exe"
$Shortcut.Arguments = '"' + $Launcher + '"'
$Shortcut.WorkingDirectory = $Root
$Shortcut.WindowStyle = 7
$Shortcut.IconLocation = "$Pythonw,0"
$Shortcut.Description = "Немуся: Telegram-бот без GUI"
$Shortcut.Save()

Write-Host "Готово: '$ShortcutName' добавлен в автозагрузку Windows."
Write-Host "Задача '$TaskName' запускается при входе и перезапускается при падении."
Write-Host "Проверить:  Get-ScheduledTask -TaskName '$TaskName'"
Write-Host "Запустить:  Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "Логи:       data\nemus.log (путь из logging.file в config.yaml)"
