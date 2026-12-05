# XHX Manager 开机自启（Windows，不需要管理员权限）
#
#   powershell -ExecutionPolicy Bypass -File deploy\windows-autostart.ps1          # 开启：登录后在后台自动启动
#   powershell -ExecutionPolicy Bypass -File deploy\windows-autostart.ps1 -Remove  # 关闭
#
# 做法：在「启动」文件夹（shell:startup）放一个快捷方式，登录时以隐藏窗口运行 run.ps1。
# 日志写到 data\run.log。
param([switch]$Remove)
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$startup = [Environment]::GetFolderPath('Startup')
$lnk = Join-Path $startup 'XHX Manager.lnk'

if ($Remove) {
    if (Test-Path $lnk) { Remove-Item $lnk; Write-Host "已关闭开机自启：$lnk" } else { Write-Host '没有开启过开机自启' }
    return
}

$runPs1 = Join-Path $root 'run.ps1'
if (-not (Test-Path $runPs1)) { throw "找不到 $runPs1" }
New-Item -ItemType Directory -Force -Path (Join-Path $root 'data') | Out-Null

$shell = New-Object -ComObject WScript.Shell
$sc = $shell.CreateShortcut($lnk)
$sc.TargetPath = (Get-Command powershell.exe).Source
$sc.Arguments = "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -Command `"& '$runPs1' *>> '$root\data\run.log'`""
$sc.WorkingDirectory = $root
$sc.WindowStyle = 7
$sc.Description = 'XHX Manager (Xiaohuanxiong account pool & gateway)'
$sc.Save()
Write-Host "已开启开机自启：$lnk"
Write-Host "下次登录 Windows 后会在后台启动，日志：$root\data\run.log"
