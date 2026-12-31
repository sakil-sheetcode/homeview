# Stops the camera server. Add -Uninstall to also remove it from sign-in startup.
# (If boot.ps1 was used, remove that with: boot.ps1 -Remove, as administrator.)
param([switch]$Uninstall)
$app = Join-Path $PSScriptRoot 'app.py'
$port = 8088
$configPath = Join-Path $PSScriptRoot 'config.json'
if (Test-Path $configPath) {
    $config = Get-Content $configPath -Raw | ConvertFrom-Json
    if ($config.port) { $port = $config.port }
}
if ($Uninstall) {
    $link = Join-Path ([Environment]::GetFolderPath('Startup')) 'HomeView.lnk'
    if (Test-Path $link) { Remove-Item $link }
    Write-Host 'Removed from sign-in startup.'
}
cmd /c 'schtasks /end /tn "HomeView" >nul 2>&1'
function Get-CameraServer {
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" | Where-Object {
        $_.CommandLine -and $_.CommandLine.IndexOf($app, [StringComparison]::OrdinalIgnoreCase) -ge 0
    }
}
Get-CameraServer | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
foreach ($i in 1..15) {
    $listening = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
    if (-not $listening -and -not (Get-CameraServer)) { Write-Host 'Stopped.'; exit 0 }
    Start-Sleep -Milliseconds 300
}
Write-Host "Something is still running on port $port."
exit 1
