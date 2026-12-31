# Sets the password, adds the server to Windows startup, and starts it now.
$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$pythonw = Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
$app = Join-Path $PSScriptRoot 'app.py'
if (-not (Test-Path $python)) {
    python -m venv (Join-Path $PSScriptRoot '.venv')
    & $python -m pip install -r (Join-Path $PSScriptRoot 'requirements.txt')
    if ($LASTEXITCODE) { throw 'Installing packages failed.' }
}
& $python (Join-Path $PSScriptRoot 'set_password.py')
if ($LASTEXITCODE) { exit 1 }

# boot.ps1 creates this task; when it exists, the startup shortcut isn't needed.
cmd /c 'schtasks /query /tn "HomeView" >nul 2>&1'
$bootTask = $LASTEXITCODE -eq 0
if (-not $bootTask) {
    $link = Join-Path ([Environment]::GetFolderPath('Startup')) 'HomeView.lnk'
    $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
    $shortcut.TargetPath = $pythonw
    $shortcut.Arguments = "`"$app`""
    $shortcut.WorkingDirectory = $PSScriptRoot
    $shortcut.Save()
}

& (Join-Path $PSScriptRoot 'stop.ps1')
$started = $false
if ($bootTask) {
    cmd /c 'schtasks /run /tn "HomeView" >nul 2>&1'
    $started = $LASTEXITCODE -eq 0
}
if (-not $started) {
    Start-Process $pythonw -ArgumentList "`"$app`"" -WorkingDirectory $PSScriptRoot
}
$port = 8088
$config = Get-Content (Join-Path $PSScriptRoot 'config.json') -Raw | ConvertFrom-Json
if ($config.port) { $port = $config.port }
foreach ($i in 1..20) {
    Start-Sleep -Milliseconds 500
    try {
        Invoke-WebRequest "http://127.0.0.1:$port/login" -UseBasicParsing -TimeoutSec 2 | Out-Null
        Write-Host "Running. Open http://localhost:$port on this PC to test."
        exit 0
    } catch {}
}
Write-Host 'The server did not start. See logs\camera.log.'
exit 1
