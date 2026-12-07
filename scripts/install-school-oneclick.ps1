# School PC one-click installer.
# Put this file next to 班级桌面看板.exe, cloudflared.exe, cert.pem and <Tunnel-ID>.json.
# Run 一键安装.cmd as the daily Windows user. It self-elevates and installs everything.
param(
    [string]$Hostname = "classdash.example.com",
    [int]$Port = 8765,
    [string]$InstallDir = "C:\Program Files\ClassDashboard"
)

$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$logPath = Join-Path $here "install.log"

function Info($m) { Write-Host "[..] $m" -ForegroundColor Cyan }
function Ok($m)   { Write-Host "[OK] $m" -ForegroundColor Green }
function Warn($m) { Write-Host "[!!] $m" -ForegroundColor Yellow }
function Fail($m) {
    Write-Host "[ERR] $m" -ForegroundColor Red
    Write-Host "Log: $logPath"
    Read-Host "Press Enter to close"
    exit 1
}

$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "Requesting Administrator..."
    $argList = @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", "`"$PSCommandPath`""
    )
    try {
        Start-Process -FilePath "powershell.exe" -Verb RunAs -ArgumentList $argList -Wait
    } catch {
        Write-Host "[ERR] Elevation cancelled." -ForegroundColor Red
        Read-Host "Press Enter to close"
        exit 1
    }
    exit 0
}

try {
    Start-Transcript -Path $logPath -Force | Out-Null
} catch {
    Warn "Could not start log: $logPath"
}
Write-Host "Installing for: $env:USERDOMAIN\$env:USERNAME"
Write-Host "Profile: $env:USERPROFILE"
Write-Host ""

# ---- 1. validate package ----
$exeSrc = Join-Path $here "班级桌面看板.exe"
$cfSrc = Join-Path $here "cloudflared.exe"
$certSrc = Join-Path $here "cert.pem"
$idSrc = Join-Path $here "tunnel-id.txt"
foreach ($p in @($exeSrc, $cfSrc, $certSrc, $idSrc)) {
    if (-not (Test-Path -LiteralPath $p)) { Fail "Missing package file: $p" }
}
$tunnelId = (Get-Content -Raw -LiteralPath $idSrc).Trim()
if ($tunnelId -notmatch "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$") {
    Fail "Invalid tunnel-id.txt: $tunnelId"
}
$credSrc = Join-Path $here "$tunnelId.json"
if (-not (Test-Path -LiteralPath $credSrc)) { Fail "Missing tunnel credential: $credSrc" }
Ok "Package files found"

# ---- 2. stop old dashboard / task ----
Info "Stopping old dashboard"
try { & schtasks.exe /End /TN "ClassDashboard" 2>$null | Out-Null } catch { }
Get-Process -Name "班级桌面看板" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 2

# ---- 3. install dashboard exe ----
Info "Installing dashboard to $InstallDir"
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
$installedExe = Join-Path $InstallDir "班级桌面看板.exe"
Copy-Item -LiteralPath $exeSrc -Destination $installedExe -Force
try { Unblock-File -LiteralPath $installedExe } catch { }
Ok "Dashboard installed: $installedExe"

# ---- 4. cloudflared + credentials ----
Info "Installing cloudflared"
$cfDirExe = "C:\Tools\cloudflared"
New-Item -ItemType Directory -Force -Path $cfDirExe | Out-Null
$cfExe = Join-Path $cfDirExe "cloudflared.exe"
Copy-Item -LiteralPath $cfSrc -Destination $cfExe -Force
try { Unblock-File -LiteralPath $cfExe } catch { }

$cfDir = Join-Path $env:USERPROFILE ".cloudflared"
New-Item -ItemType Directory -Force -Path $cfDir | Out-Null
$cert = Join-Path $cfDir "cert.pem"
$credUser = Join-Path $cfDir "$tunnelId.json"
Copy-Item -LiteralPath $certSrc -Destination $cert -Force
Copy-Item -LiteralPath $credSrc -Destination $credUser -Force
Copy-Item -LiteralPath $idSrc -Destination (Join-Path $cfDir "tunnel-id.txt") -Force

$credDataDir = Join-Path $env:ProgramData "ClassDashboard\cloudflared"
New-Item -ItemType Directory -Force -Path $credDataDir | Out-Null
$credData = Join-Path $credDataDir "$tunnelId.json"
Copy-Item -LiteralPath $credSrc -Destination $credData -Force
Ok "cloudflared and credentials installed"

# ---- 5. config.yml for service (user profile + LocalSystem profile) ----
$yaml = @"
tunnel: $tunnelId
credentials-file: $credData
protocol: http2
no-autoupdate: true

ingress:
  - hostname: $Hostname
    service: http://127.0.0.1:$Port
  - service: http_status:404
"@
$utf8 = New-Object System.Text.UTF8Encoding($false)
$configUser = Join-Path $cfDir "config.yml"
[IO.File]::WriteAllText($configUser, $yaml, $utf8)

$sysCfDir = Join-Path $env:SystemRoot "System32\config\systemprofile\.cloudflared"
New-Item -ItemType Directory -Force -Path $sysCfDir | Out-Null
[IO.File]::WriteAllText((Join-Path $sysCfDir "config.yml"), $yaml, $utf8)
Ok "Wrote service config (user + LocalSystem)"

# ---- 6. install Cloudflared service ----
$svc = Get-Service -Name Cloudflared -ErrorAction SilentlyContinue
if ($svc) {
    Info "Removing existing Cloudflared service"
    try { & $cfExe service uninstall 2>$null | Out-Null } catch { }
    Start-Sleep -Seconds 2
}
Info "Installing Cloudflared service"
Remove-Item -Path "HKLM:\SYSTEM\CurrentControlSet\Services\EventLog\Application\Cloudflared" -Recurse -Force -ErrorAction SilentlyContinue
try { & $cfExe service install } catch { }
if ($LASTEXITCODE -ne 0) { Fail "cloudflared service install failed" }
# Re-write LocalSystem config after install in case install created its own template.
[IO.File]::WriteAllText((Join-Path $sysCfDir "config.yml"), $yaml, $utf8)
$sysConfig = Join-Path $sysCfDir "config.yml"
& sc.exe config Cloudflared binPath= "$cfExe --config=$sysConfig tunnel run" | Out-Null
& sc.exe config Cloudflared start= auto | Out-Null
& sc.exe failure Cloudflared reset= 86400 actions= restart/5000/restart/10000/restart/30000 | Out-Null
Start-Service Cloudflared
Start-Sleep -Seconds 4
$svc = Get-Service -Name Cloudflared -ErrorAction SilentlyContinue
if (-not $svc -or $svc.Status -ne "Running") {
    Fail "Cloudflared service is not running. Check $logPath"
}
Ok "Cloudflared service running"

# ---- 7. packaged dashboard config: %%APPDATA%%\班级桌面看板\config.json ----
$dataDir = $env:CLASSDASH_DATA_DIR
if (-not $dataDir) { $dataDir = Join-Path $env:APPDATA "班级桌面看板" }
New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
$cfgPath = Join-Path $dataDir "config.json"
$cfg = $null
if (Test-Path $cfgPath) {
    try { $cfg = Get-Content -Raw -LiteralPath $cfgPath | ConvertFrom-Json } catch { $cfg = $null }
}
if (-not $cfg) { $cfg = [pscustomobject]@{} }
if (-not $cfg.server) {
    $cfg | Add-Member -NotePropertyName server -NotePropertyValue ([pscustomobject]@{})
}
$cfg.server | Add-Member -Force -NotePropertyName host -NotePropertyValue "127.0.0.1"
$cfg.server | Add-Member -Force -NotePropertyName port -NotePropertyValue $Port
$cfg | Add-Member -Force -NotePropertyName autostart -NotePropertyValue $false
[IO.File]::WriteAllText($cfgPath, ($cfg | ConvertTo-Json -Depth 20), $utf8)
Ok "Dashboard config: $cfgPath"

# ---- 8. scheduled task at logon ----
$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $installedExe -WorkingDirectory $InstallDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $me
$trigger.Delay = "PT30S"
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "ClassDashboard" `
    -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Ok "Scheduled task ClassDashboard created"

# ---- 9. start dashboard ----
Start-ScheduledTask -TaskName "ClassDashboard"
Start-Sleep -Seconds 5
$dash = Get-Process -Name "班级桌面看板" -ErrorAction SilentlyContinue
if ($dash) {
    Ok "Dashboard is running"
} else {
    Warn "Dashboard did not appear in 5s. Start it from the Start Menu or reboot."
}

Write-Host ""
Ok "Install complete."
Write-Host "URL: https://$Hostname"
Write-Host "Next: open the dashboard settings and enable remote auth with a long random password."
Write-Host "Android URL: https://$Hostname"
Write-Host ""
Read-Host "Press Enter to close"
try { Stop-Transcript | Out-Null } catch { }
