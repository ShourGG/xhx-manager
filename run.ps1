# Windows 本机直接运行：首次会建虚拟环境、装依赖、构建前端，然后启动。
#   powershell -ExecutionPolicy Bypass -File .\run.ps1            # 启动
#   powershell -ExecutionPolicy Bypass -File .\run.ps1 -Update    # 更新代码后重装依赖、重建前端再启动
param([switch]$Update)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
if (-not (Test-Path .venv)) { python -m venv .venv; $Update = $true }
if ($Update) { & .\.venv\Scripts\python.exe -m pip install -q -r server\requirements.txt }
if ($Update -or -not (Test-Path web\out\index.html)) {
    Push-Location web
    npm ci --no-audit --no-fund
    npm run build:export
    Pop-Location
}
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
$hostAddr = if ($env:WB_MANAGER_HOST) { $env:WB_MANAGER_HOST } else { '127.0.0.1' }
$port = if ($env:WB_MANAGER_PORT) { $env:WB_MANAGER_PORT } else { '7864' }
& .\.venv\Scripts\python.exe -m server.serve --host $hostAddr --port $port --env-file .env
