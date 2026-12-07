# Home PC only.
# Create/reuse the Cloudflare Tunnel and export portable files for the school PC.
# This script does NOT install a Windows service and does NOT change dashboard config.
#
# Run as the normal Windows user who will own the Cloudflare login:
#   powershell -ExecutionPolicy Bypass -File scripts\cloudflare-home-prepare.ps1
#
# Optional:
#   -Domain example.com
#   -Hostname classdash.example.com
#   -TunnelName classdash
#   -ExportDir "D:\usb\classdash-cloudflare-export"
param(
    [string]$Domain = "example.com",
    [string]$Hostname = "",
    [string]$TunnelName = "classdash",
    [string]$ExportDir = "",
    [string]$CloudflaredExe = "C:\Tools\cloudflared\cloudflared.exe"
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Info($m) { Write-Host "[..] $m" -ForegroundColor Cyan }
function Ok($m)   { Write-Host "[OK] $m" -ForegroundColor Green }
function Warn($m) { Write-Host "[!!] $m" -ForegroundColor Yellow }
function Fail($m) { Write-Host "[ERR] $m" -ForegroundColor Red; exit 1 }

if (-not $Hostname) { $Hostname = "$TunnelName.$Domain" }
if (-not $ExportDir) {
    $ExportDir = Join-Path ([Environment]::GetFolderPath("Desktop")) "classdash-cloudflare-export"
}

# ---- 1. cloudflared ----
$exe = $CloudflaredExe
if (-not (Test-Path $exe)) {
    $cmd = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($cmd) { $exe = $cmd.Source }
}
if (-not (Test-Path $exe)) {
    Info "Downloading cloudflared to $exe"
    New-Item -ItemType Directory -Force -Path (Split-Path $exe) | Out-Null
    $urls = @(
        "https://ghproxy.net/https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe",
        "https://gh-proxy.com/https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe",
        "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
    )
    $downloaded = $false
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    foreach ($url in $urls) {
        try {
            Invoke-WebRequest -Uri $url -OutFile $exe -UseBasicParsing -TimeoutSec 90
            if ((Get-Item $exe).Length -gt 1MB) { $downloaded = $true; break }
        } catch {
            Warn "Invoke-WebRequest failed: $url"
        }
        if ($curl) {
            try {
                & $curl.Source -L --fail --retry 2 --connect-timeout 20 -o $exe $url 2>$null
                if ((Test-Path $exe) -and (Get-Item $exe).Length -gt 1MB) { $downloaded = $true; break }
            } catch {
                Warn "curl failed: $url"
            }
        }
    }
    if (-not $downloaded) { Fail "Could not download cloudflared. Download it manually to $exe" }
}
Ok "cloudflared: $exe"

# ---- 2. Cloudflare login certificate ----
$cfDir = Join-Path $env:USERPROFILE ".cloudflared"
New-Item -ItemType Directory -Force -Path $cfDir | Out-Null
$cert = Join-Path $cfDir "cert.pem"

if (-not (Test-Path $cert)) {
    Info "Browser will open. Log in and select domain $Domain."
    & $exe tunnel login
    if (-not (Test-Path $cert)) { Fail "Login incomplete: $cert not found" }
}
Ok "Cloudflare login certificate ready"

# ---- 3. find or create tunnel ----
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
    Info "Creating tunnel $TunnelName"
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $out = & $exe tunnel create $TunnelName 2>&1 | Out-String
    $createCode = $LASTEXITCODE
    $ErrorActionPreference = $oldEap
    $m = [regex]::Match($out, "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
    if ($createCode -ne 0 -or -not $m.Success) { Fail "tunnel create failed:`n$out" }
    $tunnelId = $m.Value
}
Ok "Tunnel: $TunnelName ($tunnelId)"

$cred = Join-Path $cfDir "$tunnelId.json"
if (-not (Test-Path $cred)) { Fail "Missing tunnel credentials: $cred" }

# ---- 4. DNS ----
Info "Creating DNS record $Hostname"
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

# ---- 5. export portable files ----
Info "Exporting to $ExportDir"
New-Item -ItemType Directory -Force -Path $ExportDir | Out-Null
Copy-Item -LiteralPath $exe -Destination (Join-Path $ExportDir "cloudflared.exe") -Force
Copy-Item -LiteralPath $cert -Destination (Join-Path $ExportDir "cert.pem") -Force
Copy-Item -LiteralPath $cred -Destination (Join-Path $ExportDir "$tunnelId.json") -Force

$utf8 = New-Object System.Text.UTF8Encoding($false)
[IO.File]::WriteAllText((Join-Path $ExportDir "tunnel-id.txt"), $tunnelId, $utf8)

$lines = @(
    "ClassDashboard Cloudflare export",
    "",
    "Domain:    $Domain",
    "Hostname:  $Hostname",
    "Tunnel:    $TunnelName",
    "Tunnel ID: $tunnelId",
    "",
    "On the school PC, run as Administrator from the project root:",
    "powershell -ExecutionPolicy Bypass -File scripts\cloudflare-school-setup.ps1",
    "",
    "If auto-detect fails, pass the copied folder path:",
    "powershell -ExecutionPolicy Bypass -File scripts\cloudflare-school-setup.ps1 -SourceDir `"E:\classdash-cloudflare-export`"",
    "",
    "SECURITY:",
    "cert.pem and $tunnelId.json are secrets.",
    "Copy this folder by USB. Do not upload, email, or chat them.",
    "Delete the USB copy after the school PC is configured."
)
[IO.File]::WriteAllText((Join-Path $ExportDir "README.txt"), ($lines -join "`r`n"), $utf8)

Write-Host ""
Ok "Export complete: $ExportDir"
Write-Host "Copy this folder to USB: $ExportDir"
Write-Host "Do not run setup-cloudflare-silent.ps1 on this home PC."
