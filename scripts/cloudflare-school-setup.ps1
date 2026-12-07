# School PC only.
# Import the home-PC export, install Cloudflared service and silent dashboard autostart.
# This script never opens a Cloudflare login page.
#
# Run as Administrator, from the project root:
#   powershell -ExecutionPolicy Bypass -File scripts\cloudflare-school-setup.ps1 -SourceDir "E:\classdash-cloudflare-export"
#
# If -SourceDir is omitted, the script searches:
#   .\cloudflare-export
#   Desktop\classdash-cloudflare-export
#   <each drive>:\classdash-cloudflare-export
#
# Optional:
#   -Domain example.com
#   -Hostname classdash.example.com
#   -TunnelName classdash
#   -Port 8765
#   -SkipDashboardTask
#   -SkipDns
param(
    [string]$SourceDir = "",
    [string]$Domain = "example.com",
    [string]$Hostname = "",
    [string]$TunnelName = "classdash",
    [int]$Port = 8765,
    [string]$DashboardExe = "",
    [switch]$SkipDashboardTask,
    [switch]$SkipDns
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

if (-not $Hostname) { $Hostname = "$TunnelName.$Domain" }
$root = Split-Path $PSScriptRoot -Parent
$cfDir = Join-Path $env:USERPROFILE ".cloudflared"
$config = Join-Path $cfDir "config.yml"
$cert = Join-Path $cfDir "cert.pem"
$localExe = "C:\Tools\cloudflared\cloudflared.exe"

# ---- 1. locate the exported folder from the home PC ----
if (-not $SourceDir) {
    $candidates = @(
        (Join-Path $root "cloudflare-export"),
        (Join-Path ([Environment]::GetFolderPath("Desktop")) "classdash-cloudflare-export")
    )
    foreach ($drive in (Get-PSDrive -PSProvider FileSystem -ErrorAction SilentlyContinue)) {
        if ($drive.Root) { $candidates += (Join-Path $drive.Root "classdash-cloudflare-export") }
    }
    $hit = $candidates | Where-Object {
        $_ -and (Test-Path (Join-Path $_ "cert.pem"))
    } | Select-Object -First 1
    if ($hit) { $SourceDir = (Resolve-Path -LiteralPath $hit).Path }
}
if ($SourceDir -and -not (Test-Path -LiteralPath $SourceDir)) {
    Fail "SourceDir not found: $SourceDir"
}

New-Item -ItemType Directory -Force -Path $cfDir | Out-Null
if (-not (Test-Path $localExe)) {
    New-Item -ItemType Directory -Force -Path (Split-Path $localExe) | Out-Null
}

if ($SourceDir) {
    Info "Importing files from $SourceDir"
    $srcCert = Join-Path $SourceDir "cert.pem"
    if (Test-Path -LiteralPath $srcCert) {
        Copy-Item -LiteralPath $srcCert -Destination $cert -Force
    } else {
        Warn "No cert.pem in SourceDir"
    }

    $srcExe = Join-Path $SourceDir "cloudflared.exe"
    if ((Test-Path -LiteralPath $srcExe) -and -not (Test-Path $localExe)) {
        Copy-Item -LiteralPath $srcExe -Destination $localExe -Force
        Ok "cloudflared imported from export"
    }

    Get-ChildItem -LiteralPath $SourceDir -Filter "*.json" -File -ErrorAction SilentlyContinue |
        Where-Object {
            $_.BaseName -match "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
        } |
        ForEach-Object {
            Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $cfDir $_.Name) -Force
        }

    $srcId = Join-Path $SourceDir "tunnel-id.txt"
    if (Test-Path -LiteralPath $srcId) {
        Copy-Item -LiteralPath $srcId -Destination (Join-Path $cfDir "tunnel-id.txt") -Force
    }
    Ok "Credentials imported"
} else {
    Warn "No export folder found. Using existing $cfDir"
}

if (-not (Test-Path $cert)) {
    Fail "Missing $cert. Run cloudflare-home-prepare.ps1 on the home PC first."
}
Ok "Using cert.pem"

# ---- 2. cloudflared executable ----
$exe = $null
if (Test-Path $localExe) { $exe = $localExe }
if (-not $exe) {
    $cmd = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($cmd) { $exe = $cmd.Source }
}
if (-not $exe) {
    Info "Downloading cloudflared to $localExe"
    $urls = @(
        "https://ghproxy.net/https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe",
        "https://gh-proxy.com/https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe",
        "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
    )
    $downloaded = $false
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    foreach ($url in $urls) {
        try {
            Invoke-WebRequest -Uri $url -OutFile $localExe -UseBasicParsing -TimeoutSec 90
            if ((Get-Item $localExe).Length -gt 1MB) { $downloaded = $true; break }
        } catch {
            Warn "Invoke-WebRequest failed: $url"
        }
        if ($curl) {
            try {
                & $curl.Source -L --fail --retry 2 --connect-timeout 20 -o $localExe $url 2>$null
                if ((Test-Path $localExe) -and (Get-Item $localExe).Length -gt 1MB) { $downloaded = $true; break }
            } catch {
                Warn "curl failed: $url"
            }
        }
    }
    if (-not $downloaded) { Fail "Could not download cloudflared. Copy cloudflared.exe from the export folder." }
    $exe = $localExe
}
Ok "cloudflared: $exe"

# ---- 3. find the tunnel without logging in ----
$tunnelId = $null
try {
    $raw = & $exe tunnel list --output json 2>$null
    if ($LASTEXITCODE -eq 0 -and $raw) {
        $list = @($raw | ConvertFrom-Json)
        $hit = $list | Where-Object { $_.name -eq $TunnelName } | Select-Object -First 1
        if ($hit) { $tunnelId = $hit.id }
    }
} catch { }

if (-not $tunnelId) {
    $idFile = Join-Path $cfDir "tunnel-id.txt"
    if (Test-Path $idFile) {
        $candidate = (Get-Content -Raw -LiteralPath $idFile).Trim()
        if ($candidate -match "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$" -and
            (Test-Path (Join-Path $cfDir "$candidate.json"))) {
            $tunnelId = $candidate
            Warn "tunnel list failed; using tunnel-id.txt"
        }
    }
}
if (-not $tunnelId) {
    Fail "Cannot find tunnel $TunnelName. Check that cert.pem is from the same Cloudflare account."
}

$cred = Join-Path $cfDir "$tunnelId.json"
if (-not (Test-Path $cred)) {
    Fail "Missing tunnel credentials: $cred"
}
Ok "Tunnel: $TunnelName ($tunnelId)"

# ---- 4. write config.yml ----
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

if (-not $SkipDns) {
    Info "Checking DNS record $Hostname"
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $routeOut = & $exe tunnel route dns $TunnelName $Hostname 2>&1 | Out-String
    $routeCode = $LASTEXITCODE
    $ErrorActionPreference = $oldEap
    if ($routeCode -ne 0) {
        Warn "route dns failed (record may already exist). Check the CNAME in Cloudflare."
        Write-Host $routeOut
    } else {
        Ok "DNS points to tunnel"
    }
}

# ---- 5. Windows service, auto start + recovery ----
$svc = Get-Service -Name Cloudflared -ErrorAction SilentlyContinue
if ($svc) {
    Info "Removing existing Cloudflared service"
    & $exe service uninstall 2>$null | Out-Null
    Start-Sleep -Seconds 2
}
Info "Installing Cloudflared service"
& $exe service install
if ($LASTEXITCODE -ne 0) { Fail "cloudflared service install failed" }
sc.exe config Cloudflared start= auto | Out-Null
sc.exe failure Cloudflared reset= 86400 actions= restart/5000/restart/10000/restart/30000 | Out-Null
Start-Service Cloudflared
Start-Sleep -Seconds 3
$svc = Get-Service -Name Cloudflared -ErrorAction SilentlyContinue
if (-not $svc -or $svc.Status -ne "Running") {
    Fail "Cloudflared service is not running. Check: & `"$exe`" tunnel run $TunnelName"
}
Ok "Cloudflared service running, auto start enabled"

# ---- 6. Local-only origin + disable old Run-key autostart ----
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

# ---- 7. Scheduled task: start after logon, hidden, restart on crash ----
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
Write-Host "No Cloudflare login was used on this PC."
Write-Host "Then in the dashboard app: enable remote auth, set a long random password."
Write-Host "Android app URL: https://$Hostname"
