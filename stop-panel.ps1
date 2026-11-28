# WorkBuddy Manager —— 一键停止（Windows / PowerShell）
#
# 由同目录的「一键停止.cmd」双击调用；也可单独运行：
#   powershell -ExecutionPolicy Bypass -File stop-panel.ps1
$ErrorActionPreference = 'Continue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$root     = Split-Path -Parent $MyInvocation.MyCommand.Path
$upstream = Join-Path (Split-Path -Parent $root) 'workbuddy2api-src'
$upstreamsDir   = Split-Path -Parent $root
# 与 start-panel.ps1 保持同一份名单：这里多停的那几套，是各分组自己的号池。
$extraUpstreams = @('workbuddy2api-wx')

# 官方 v1.0.82 起把服务脚本收进了 windows\；兼容两种布局，谁在就用谁
$serviceTools = Join-Path $root 'windows\service-tools.ps1'
if (-not (Test-Path $serviceTools)) { $serviceTools = Join-Path $root 'service-tools.ps1' }

Write-Host ''
Write-Host '=== WorkBuddy Manager 停止服务 ==='
Write-Host ''

Write-Host '停止管理端 ...'
& powershell -NoProfile -ExecutionPolicy Bypass -File $serviceTools stop

foreach ($dir in (@($upstream) + @($extraUpstreams | ForEach-Object { Join-Path $upstreamsDir $_ } | Where-Object { Test-Path $_ }))) {
    $name = Split-Path -Leaf $dir
    Write-Host "停止上游 $name ..."
    & cmd.exe /c "`"$(Join-Path $dir 'stop-workbuddy2api.cmd')`""
}

Write-Host ''
Write-Host '已停止。' -ForegroundColor Green
Write-Host ''
