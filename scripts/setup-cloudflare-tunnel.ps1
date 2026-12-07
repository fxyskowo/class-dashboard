# 一键配置 Cloudflare Tunnel 远程访问。
# 前置：域名已托管到 Cloudflare 且站点状态 Active；看板已在本机 8765 端口运行。
# 用法（管理员 PowerShell）：
#   powershell -ExecutionPolicy Bypass -File scripts\setup-cloudflare-tunnel.ps1 -Domain example.xyz
# 可重复运行：已存在的隧道、配置、DNS 记录不会重复创建。

param(
    [Parameter(Mandatory = $true)][string]$Domain,
    [string]$Hostname = "",
    [string]$TunnelName = "classdash",
    [int]$LocalPort = 8765,
    [switch]$SkipTest,
    [switch]$SkipService
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Info($m) { Write-Host "[..] $m" -ForegroundColor Cyan }
function Ok($m)   { Write-Host "[OK] $m" -ForegroundColor Green }
function Warn($m) { Write-Host "[!!] $m" -ForegroundColor Yellow }
function Fail($m) { Write-Host "[ERR] $m" -ForegroundColor Red; exit 1 }

if (-not $Hostname) { $Hostname = "classdash.$Domain" }

# ---- 1. 找到或下载 cloudflared ----
$exe = $null
$cmd = Get-Command cloudflared -ErrorAction SilentlyContinue
if ($cmd) { $exe = $cmd.Source }
$localExe = "C:\Tools\cloudflared\cloudflared.exe"
if (-not $exe -and (Test-Path $localExe)) { $exe = $localExe }

if (-not $exe) {
    Info "未找到 cloudflared，下载到 C:\Tools\cloudflared"
    $dir = Split-Path $localExe
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    $url = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
    Invoke-WebRequest -Uri $url -OutFile $localExe -UseBasicParsing
    $exe = $localExe
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if ($userPath -notlike "*$dir*") {
        [Environment]::SetEnvironmentVariable("Path", "$userPath;$dir", "User")
    }
    $env:Path += ";$dir"
}
Ok "cloudflared: $exe"

$cfDir = Join-Path $env:USERPROFILE ".cloudflared"
New-Item -ItemType Directory -Force -Path $cfDir | Out-Null
$cert = Join-Path $cfDir "cert.pem"
$config = Join-Path $cfDir "config.yml"

# ---- 2. 登录 ----
if (-not (Test-Path $cert)) {
    Info "浏览器会打开 Cloudflare 授权页，请选择域名 $Domain 并确认"
    & $exe tunnel login
    if (-not (Test-Path $cert)) { Fail "登录未完成：没有生成 $cert" }
}
Ok "Cloudflare 登录凭据已就绪"

# ---- 3. 创建或复用隧道 ----
$tunnelId = $null
try {
    $list = & $exe tunnel list --output json 2>$null | ConvertFrom-Json
    $hit = $list | Where-Object { $_.name -eq $TunnelName } | Select-Object -First 1
    if ($hit) { $tunnelId = $hit.id }
} catch { }

if (-not $tunnelId) {
    Info "创建隧道 $TunnelName"
    $out = & $exe tunnel create $TunnelName 2>&1 | Out-String
    $m = [regex]::Match($out, "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
    if (-not $m.Success) { Fail "创建隧道失败：`n$out" }
    $tunnelId = $m.Value
}
Ok "Tunnel ID: $tunnelId"

# ---- 4. 写 config.yml ----
$cred = Join-Path $cfDir "$tunnelId.json"
if (-not (Test-Path $cred)) { Fail "缺少隧道凭据文件：$cred" }

if (Test-Path $config) {
    Copy-Item $config "$config.bak" -Force
    Warn "已备份原配置到 $config.bak"
}
$yaml = @"
tunnel: $tunnelId
credentials-file: $cred

ingress:
  - hostname: $Hostname
    service: http://127.0.0.1:$LocalPort
  - service: http_status:404
"@
# 不写 BOM，避免 YAML 解析问题
[IO.File]::WriteAllText($config, $yaml, (New-Object System.Text.UTF8Encoding($false)))
Ok "写入配置 $config"

# ---- 5. 建 DNS 记录 ----
Info "创建 DNS 记录 $Hostname"
$routeOut = & $exe tunnel route dns $TunnelName $Hostname 2>&1 | Out-String
if ($LASTEXITCODE -ne 0) {
    Warn "route dns 未成功（可能记录已存在）。请在 Cloudflare 后台确认："
    Warn "  CNAME $Hostname -> $tunnelId.cfargotunnel.com，代理状态为橙色云"
    Write-Host $routeOut
} else {
    Ok "DNS 已指向隧道"
}

# ---- 6. 连通性测试 ----
if (-not $SkipTest) {
    Info "临时启动隧道，测试 https://$Hostname/api/meta"
    $proc = Start-Process -FilePath $exe `
        -ArgumentList @("tunnel", "run", $TunnelName) `
        -PassThru -WindowStyle Hidden
    $code = ""
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Seconds 2
        $code = (& curl.exe -s -o NUL -w "%{http_code}" "https://$Hostname/api/meta") -join ""
        if ($code -eq "200" -or $code -eq "401") { break }
    }
    Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue

    if ($code -eq "200") { Ok "隧道连通（HTTP 200）" }
    elseif ($code -eq "401") { Ok "隧道连通（HTTP 401：已开启鉴权）" }
    else {
        Warn "测试未通过（HTTP $code）。检查 DNS 是否生效、看板是否在 127.0.0.1:$LocalPort 运行"
    }
}

# ---- 7. 安装 Windows 服务 ----
if (-not $SkipService) {
    $isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
    if (-not $isAdmin) {
        Warn "安装服务需要管理员权限。请用管理员 PowerShell 再运行本脚本，或执行："
        Warn "  & `"$exe`" service install"
    } else {
        & $exe service install
        Start-Sleep -Seconds 2
        Restart-Service Cloudflared -ErrorAction SilentlyContinue
        $svc = Get-Service Cloudflared -ErrorAction SilentlyContinue
        if ($svc -and $svc.Status -eq "Running") { Ok "Windows 服务 Cloudflared 运行中" }
        else { Warn "服务未运行，稍后执行 cloudflared tunnel run $TunnelName 查看日志" }
    }
}

Write-Host ""
Ok "完成。手表服务器地址：https://$Hostname"
Warn "公网暴露前必须在看板设置里启用远程访问验证（用户名 + 强密码）。"
