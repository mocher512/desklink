# DeskLink Windows Installer / Autostart Setup (no Python required!)
param(
    [switch]$WithAdminAutostart
)

$ErrorActionPreference = "Stop"
$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ExePath = Join-Path $AppDir "DeskLink.exe"
$CfgPath = Join-Path $AppDir "config.json"
$ExampleCfg = Join-Path $AppDir "config.example.json"

if (-not (Test-Path $CfgPath) -and (Test-Path $ExampleCfg)) {
    Copy-Item $ExampleCfg $CfgPath
    Write-Host "Utworzono config.json z szablonu. Uzupelnij dane MQTT w pliku $CfgPath lub w Ustawieniach." -ForegroundColor Yellow
}

if ($WithAdminAutostart) {
    # Scheduled Task z HighestAvailable — brak okna UAC przy starcie, wymagane tylko jesli wlaczysz czujniki LHM
    $Action = New-ScheduledTaskAction -Execute $ExePath -WorkingDirectory $AppDir
    $Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest
    $Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0
    Register-ScheduledTask -TaskName "DeskLink" -Action $Action -Trigger $Trigger -Principal $Principal -Settings $Settings -Force | Out-Null
    Write-Host "Zarejestrowano autostart DeskLink (Harmonogram Zadan - HighestAvailable)." -ForegroundColor Green
} else {
    $Startup = [Environment]::GetFolderPath("Startup")
    $Lnk = Join-Path $Startup "DeskLink.lnk"
    $Wsh = New-Object -ComObject WScript.Shell
    $Sc = $Wsh.CreateShortcut($Lnk)
    $Sc.TargetPath = $ExePath
    $Sc.WorkingDirectory = $AppDir
    $Sc.Description = "DeskLink Home Assistant & Tray Agent"
    $Sc.Save()
    Write-Host "Dodano skrot autostartu: $Lnk" -ForegroundColor Green
}

Start-Process -FilePath $ExePath -WorkingDirectory $AppDir
Write-Host "DeskLink uruchomiony!" -ForegroundColor Green
