$ErrorActionPreference = 'Stop'

$src = Join-Path $PSScriptRoot 'bin\Release\net8.0'
$dst = 'D:\ClassIsland_app_windows_x64_selfContained_folder\data\Plugins\ClassIsland.DashboardBridge'

if (-not (Test-Path (Join-Path $src 'ClassIsland.DashboardBridge.dll'))) {
    throw "未找到编译产物：$src，请先运行 dotnet build -c Release"
}

New-Item -ItemType Directory -Force -Path $dst | Out-Null
foreach ($name in @('ClassIsland.DashboardBridge.dll', 'ClassIsland.DashboardBridge.deps.json', 'manifest.yml', 'README.md')) {
    $file = Join-Path $src $name
    if (Test-Path $file) {
        Copy-Item $file $dst -Force
    }
}

Write-Host "已安装到 $dst，重启 ClassIsland 生效。"
