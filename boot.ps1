# Starts the camera server when Windows boots, before anyone signs in.
# Needs administrator approval once. Undo: boot.ps1 -Remove
param(
    [string]$User = [Security.Principal.WindowsIdentity]::GetCurrent().Name,
    [switch]$Remove
)
$ErrorActionPreference = 'Stop'
$me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host 'Run this from PowerShell opened with "Run as administrator".'
    exit 1
}
$name = 'HomeView'
if ($Remove) {
    Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
    Write-Host 'Boot start removed. Run setup.ps1 to start at sign-in instead.'
    exit 0
}
$action = New-ScheduledTaskAction -Execute (Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe') `
    -Argument "`"$(Join-Path $PSScriptRoot 'app.py')`"" -WorkingDirectory $PSScriptRoot
# The sign-in trigger is a fallback; it does nothing if the server is already running.
$trigger = New-ScheduledTaskTrigger -AtStartup
# Local Service is a restricted built-in account: no admin rights, no password,
# and here only the one basic privilege every process needs.
$principal = New-ScheduledTaskPrincipal -UserId 'NT AUTHORITY\LOCAL SERVICE' -LogonType ServiceAccount `
    -RequiredPrivilege 'SeChangeNotifyPrivilege'
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew

# It may read this folder, and write only to logs and data.
icacls $PSScriptRoot /grant '*S-1-5-19:(OI)(CI)RX' /Q | Out-Null
if ($LASTEXITCODE) { throw 'Could not set folder permissions.' }
foreach ($folder in 'logs', 'data') {
    $path = Join-Path $PSScriptRoot $folder
    New-Item -ItemType Directory -Force $path | Out-Null
    icacls $path /grant '*S-1-5-19:(OI)(CI)M' /Q | Out-Null
    if ($LASTEXITCODE) { throw "Could not set permissions on $folder." }
}

Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Description 'Private webcam viewer (starts at boot)' -Force | Out-Null

# Let the normal user start and stop the task without administrator approval.
$sid = (New-Object Security.Principal.NTAccount $User).Translate([Security.Principal.SecurityIdentifier]).Value
$service = New-Object -ComObject Schedule.Service
$service.Connect()
$service.GetFolder('\').GetTask($name).SetSecurityDescriptor("D:(A;;FA;;;BA)(A;;FA;;;SY)(A;;GRGX;;;$sid)", 0)
Write-Host 'The camera server will start when Windows boots.'
