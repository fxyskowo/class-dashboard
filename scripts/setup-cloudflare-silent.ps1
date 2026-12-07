# One-shot setup for Cloudflare Tunnel + silent dashboard autostart.
# Default domain: example.com, hostname: classdash.example.com
#
# Mode A (default): browser login once, script creates/reuses the tunnel,
# writes config.yml, creates DNS, installs the Windows service and the logon task.
#   powershell -ExecutionPolicy Bypass -File scripts\setup-cloudflare-silent.ps1 -Domain example.com
#
# Mode B: dashboard-managed tunnel token. The public hostname must be added in
# the Cloudflare dashboard manually.
#   powershell -ExecutionPolicy Bypass -File scripts\setup-cloudflare-silent.ps1 -TunnelToken "<TOKEN>"
param(
    [string]$Domain = "example.com",
    [string]$Hostname = "",
    [string]$TunnelName = "classdash",
    [int]$Port = 8765,
    [string]$TunnelToken = "",
    [string]$DashboardExe = "",
    [switch]$SkipDashboardTask
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Info($m) { Write-Host "[..] $m" -ForegroundColor Cyan }
function Ok($m)   { Write-Host "[OK] $m" -ForegroundColor Green }
function Warn($m) { Write-Host "[!!] $m" -ForegroundColor Yellow }
function Fail($m) { Write-Host "[ERR] $m" -ForegroundColor Red; exit 1 }

$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { Fail "Run this script as Administrator." }

if (-not $Hostname) { $Hostname = "classdash.$Domain" }
$root = Split-Path $PSScriptRoot -Parent

# ---- 1. cloudflared ----
$exe = $null
$cmd = Get-Command cloudflared -ErrorAction SilentlyContinue
if ($cmd) { $exe = $cmd.Source }
$localExe = "C:\Tools\cloudflared\cloudflared.exe"
if (-not $exe -and (Test-Path $localExe)) { $exe = $localExe }
if (-not $exe) {
    Info "Downloading cloudflared to C:\Tools\cloudflared"
    New-Item -ItemType Directory -Force -Path (Split-Path $localExe) | Out-Null
    Invoke-WebRequest `
        -Uri "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe" `
        -OutFile $localExe -UseBasicParsing
    $exe = $localExe
}
Ok "cloudflared: $exe"

$cfDir = Join-Path $env:USERPROFILE ".cloudflared"
New-Item -ItemType Directory -Force -Path $cfDir | Out-Null
$cert = Join-Path $cfDir "cert.pem"
$config = Join-Path $cfDir "config.yml"

# ---- 2. tunnel ----
if ($TunnelToken) {
    Info "Dashboard-managed tunnel token mode"
    Info "Remember to add Public Hostname in Cloudflare: $Hostname -> http://127.0.0.1:$Port"
} else {
    if (-not (Test-Path $cert)) {
        Info "Browser will open. Select domain $Domain and confirm."
        & $exe tunnel login
        if (-not (Test-Path $cert)) { Fail "Login incomplete: $cert not found" }
    }
    Ok "Cloudflare login certificate ready"

    $tunnelId = $null
    try {
        $list = & $exe tunnel list --output json 2>$null | ConvertFrom-Json
        $hit = $list | Where-Object { $_.name -eq $TunnelName } | Select-Object -First 1
        if ($hit) { $tunnelId = $hit.id }
    } catch { }
    if (-not $tunnelId) {
        Info "Creating tunnel $TunnelName"
        $out = & $exe tunnel create $TunnelName 2>&1 | Out-String
        $m = [regex]::Match($out, "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
        if (-not $m.Success) { Fail "tunnel create failed:`n$out" }
        $tunnelId = $m.Value
    }
    Ok "Tunnel ID: $tunnelId"

    $cred = Join-Path $cfDir "$tunnelId.json"
    if (-not (Test-Path $cred)) { Fail "Missing tunnel credentials: $cred" }
    if (Test-Path $config) {
        Copy-Item $config "$config.bak" -Force
        Warn "Existing config backed up to $config.bak"
    }
    $yaml = @"
tunnel: $tunnelId
credentials-file: $cred
protocol: http2
no-autoupdate: true

ingress:
  - hostname: $Hostname
    service: http://127.0.0.1:$Port
  - service: http_status:404
"@
    [IO.File]::WriteAllText($config, $yaml, (New-Object System.Text.UTF8Encoding($false)))
    Ok "Wrote $config"

    Info "Creating DNS record $Hostname"
    $routeOut = & $exe tunnel route dns $TunnelName $Hostname 2>&1 | Out-String
    if ($LASTEXITCODE -ne 0) {
        Warn "route dns failed (record may already exist). Check the CNAME in Cloudflare."
        Write-Host $routeOut
    } else {
        Ok "DNS points to tunnel"
    }
}

# ---- 3. Windows service, auto start + recovery ----
$svc = Get-Service -Name Cloudflared -ErrorAction SilentlyContinue
if ($svc) {
    Info "Removing existing Cloudflared service"
    & $exe service uninstall 2>$null | Out-Null
    Start-Sleep -Seconds 2
}
Info "Installing Cloudflared service"
if ($TunnelToken) {
    & $exe service install $TunnelToken
} else {
    & $exe service install
}
if ($LASTEXITCODE -ne 0) { Fail "cloudflared service install failed" }
sc.exe config Cloudflared start= auto | Out-Null
sc.exe failure Cloudflared reset= 86400 actions= restart/5000/restart/10000/restart/30000 | Out-Null
Start-Service Cloudflared
Start-Sleep -Seconds 3
$svc = Get-Service -Name Cloudflared -ErrorAction SilentlyContinue
if (-not $svc -or $svc.Status -ne "Running") {
    Fail "Cloudflared service is not running. Check: cloudflared tunnel run $TunnelName"
}
Ok "Cloudflared service running, auto start enabled"

# ---- 4. Local-only origin + disable old Run-key autostart ----
$cfgPath = Join-Path $root "data\config.json"
if (Test-Path $cfgPath) {
    $cfg = Get-Content -Raw -LiteralPath $cfgPath | ConvertFrom-Json
} else {
    $cfg = $null
}
if (-not $cfg) { $cfg = [pscustomobject]@{} }
if (-not $cfg.server) {
    $cfg | Add-Member -NotePropertyName server -NotePropertyValue ([pscustomobject]@{})
}
$cfg.server | Add-Member -Force -NotePropertyName host -NotePropertyValue "127.0.0.1"
$cfg.server | Add-Member -Force -NotePropertyName port -NotePropertyValue $Port
$cfg | Add-Member -Force -NotePropertyName autostart -NotePropertyValue $false
$json = $cfg | ConvertTo-Json -Depth 20
[IO.File]::WriteAllText($cfgPath, $json, (New-Object System.Text.UTF8Encoding($false)))
Ok "Dashboard bound to 127.0.0.1:$Port; Run-key autostart disabled"

# ---- 5. Scheduled task: start after logon, hidden, restart on crash ----
if (-not $SkipDashboardTask) {
    $dashArgs = ""
    if (-not $DashboardExe) {
        $packaged = Get-ChildItem -LiteralPath (Join-Path $root "dist") -Filter *.exe -File -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($packaged) {
            $DashboardExe = $packaged.FullName
        } else {
            $py = Join-Path $root ".venv\Scripts\pythonw.exe"
            $launch = Join-Path $root "launch.pyw"
            if (-not (Test-Path $py)) { Fail "Missing $py; pass -DashboardExe" }
            $DashboardExe = $py
            $dashArgs = '"' + $launch + '"'
        }
    }
    $me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $action = New-ScheduledTaskAction -Execute $DashboardExe -Argument $dashArgs -WorkingDirectory $root
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $me
    $trigger.Delay = "PT30S"
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
    $principal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName "ClassDashboard" `
        -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
    Ok "Scheduled task ClassDashboard created (logon + 30s delay, restart on failure)"

    # Restart the dashboard once so the new 127.0.0.1 binding takes effect.
    try {
        Get-CimInstance Win32_Process | Where-Object {
            ($_.CommandLine -like "*launch.pyw*") -or
            ($DashboardExe -and $_.ExecutablePath -eq $DashboardExe)
        } | ForEach-Object {
            Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
        }
        Start-Sleep -Seconds 2
        Start-ScheduledTask -TaskName "ClassDashboard"
        Ok "Dashboard restarted by scheduled task"
    } catch {
        Warn "Could not restart the dashboard automatically; start it manually once."
    }
}

Write-Host ""
Ok "Done."
Write-Host "Public URL: https://$Hostname"
if ($TunnelToken) {
    Write-Host "Cloudflare dashboard: add Public Hostname $Hostname -> http://127.0.0.1:$Port"
}
Write-Host "Then in the dashboard app: enable remote auth, set a long random password."
Write-Host "Android app URL: https://$Hostname"
Write-Host "The dashboard was restarted automatically; if it did not start, run Start-ScheduledTask ClassDashboard."
Write-Host "Do not enable the app's own autostart toggle; the scheduled task handles it."
