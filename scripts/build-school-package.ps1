# Build the one-click school package and zip it.
# Requires: dist\班级桌面看板.exe, cloudflared.exe, cert.pem, <Tunnel-ID>.json, tunnel-id.txt.
param(
    [string]$ExportDir = "$env:USERPROFILE\Desktop\classdash-cloudflare-export",
    [string]$DashboardExe = "",
    [string]$OutDir = "",
    [string]$Hostname = "classdash.example.com"
)

$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
if (-not $DashboardExe) { $DashboardExe = Join-Path $root "dist\班级桌面看板.exe" }
if (-not $OutDir) { $OutDir = Join-Path $root "dist\ClassDashboard-OneClick" }

function Info($m) { Write-Host "[..] $m" -ForegroundColor Cyan }
function Ok($m)   { Write-Host "[OK] $m" -ForegroundColor Green }
function Fail($m) { Write-Host "[ERR] $m" -ForegroundColor Red; exit 1 }

if (-not (Test-Path -LiteralPath $DashboardExe)) { Fail "Missing dashboard exe: $DashboardExe" }
if (-not (Test-Path -LiteralPath $ExportDir)) { Fail "Missing export dir: $ExportDir" }

$cert = Join-Path $ExportDir "cert.pem"
$idFile = Join-Path $ExportDir "tunnel-id.txt"
$cfExe = Join-Path $ExportDir "cloudflared.exe"
foreach ($p in @($cert, $idFile, $cfExe)) {
    if (-not (Test-Path -LiteralPath $p)) { Fail "Missing export file: $p" }
}
$tunnelId = (Get-Content -Raw -LiteralPath $idFile).Trim()
$cred = Join-Path $ExportDir "$tunnelId.json"
if (-not (Test-Path -LiteralPath $cred)) { Fail "Missing tunnel credential: $cred" }

if (Test-Path -LiteralPath $OutDir) {
    Info "Removing old package: $OutDir"
    Remove-Item -LiteralPath $OutDir -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

Info "Copying files"
Copy-Item -LiteralPath $DashboardExe -Destination (Join-Path $OutDir "班级桌面看板.exe") -Force
Copy-Item -LiteralPath $cfExe -Destination (Join-Path $OutDir "cloudflared.exe") -Force
Copy-Item -LiteralPath $cert -Destination (Join-Path $OutDir "cert.pem") -Force
Copy-Item -LiteralPath $cred -Destination (Join-Path $OutDir "$tunnelId.json") -Force
Copy-Item -LiteralPath $idFile -Destination (Join-Path $OutDir "tunnel-id.txt") -Force
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "install-school-oneclick.ps1") -Destination (Join-Path $OutDir "install-school.ps1") -Force

$utf8 = New-Object System.Text.UTF8Encoding($false)
$cmd = @"
@echo off
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install-school.ps1"
if errorlevel 1 pause
"@
$cmd = ($cmd -replace "`r?`n", "`r`n")
if (-not $cmd.EndsWith("`r`n")) { $cmd += "`r`n" }
[IO.File]::WriteAllText((Join-Path $OutDir "一键安装.cmd"), $cmd, $utf8)

$readme = @"
ClassDashboard 学校电脑一键安装包

1. 把整个文件夹解压到学校电脑。
2. 用你每天登录的 Windows 账号，双击 一键安装.cmd。
3. UAC 选择“是”。
4. 安装完成后，打开看板设置，启用远程访问验证并设置长随机密码。
5. 地址：https://$Hostname

安装位置：C:\Program Files\ClassDashboard
数据目录：%APPDATA%\班级桌面看板
隧道服务：Cloudflared（自动启动）
看板任务：ClassDashboard（登录后延迟 30 秒静默启动）

安全警告：
cert.pem 和 $tunnelId.json 是 Cloudflare 密钥。
不要上传到公开网盘、群聊或公开仓库。
安装成功后删除这个文件夹和网络传输副本。
"@
[IO.File]::WriteAllText((Join-Path $OutDir "README.txt"), $readme, $utf8)

$zip = "$OutDir.zip"
if (Test-Path -LiteralPath $zip) { Remove-Item -LiteralPath $zip -Force }
Info "Compressing $zip"
Compress-Archive -Path (Join-Path $OutDir "*") -DestinationPath $zip -CompressionLevel Optimal -Force

$hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $zip).Hash
[IO.File]::WriteAllText("$zip.sha256", "$hash  $(Split-Path $zip -Leaf)`r`n", $utf8)
Ok "Package: $OutDir"
Ok "Zip: $zip"
Write-Host "Size: $([math]::Round((Get-Item $zip).Length / 1MB, 1)) MB"
Write-Host "SHA256: $hash"
