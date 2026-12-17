<#
.SYNOPSIS
    WorkBuddy 桌面端 国内版 / 国际版 一键切换

.DESCRIPTION
    原理：WorkBuddy 登录页的归属由「客户端认证后端域名（product.json 顶层 endpoint）」决定，
    与出口 IP 无关。
        国内版：endpoint = https://copilot.tencent.com      env = internal
        国际版：endpoint = https://www.codebuddy.ai         env = external
    本脚本会：备份 product.json -> 改 endpoint -> 设环境变量 -> 重启 WorkBuddy。

.PARAMETER Mode
    cn   = 切换到国内版
    intl = 切换到国际版

.PARAMETER ClearSession
    切换时同时清掉当前登录会话（先备份再删除），强制回到该区登录页。
    不加则保留会话：若会话域名与目标区不匹配，客户端会自动走登录页。

.PARAMETER NoRestart
    只改配置，不重启客户端。

.EXAMPLE
    .\Switch-WorkBuddyEnv.ps1 -Mode cn
    .\Switch-WorkBuddyEnv.ps1 -Mode intl -ClearSession
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('cn', 'intl')]
    [string]$Mode,

    [switch]$ClearSession,
    [switch]$NoRestart
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8

# ============ 常量 ============
$Exe         = 'D:\workbuddy\WorkBuddy.exe'
$ProductJson = 'D:\workbuddy\resources\app.asar.unpacked\cli\product.json'
$AuthDir     = Join-Path $env:LOCALAPPDATA 'CodeBuddyExtension\Data\Public\auth'
$SessionFile = Join-Path $AuthDir 'workbuddy-desktop.info'
$LogoutMark  = "$SessionFile.logged-out"
$EnvKey      = 'CODEBUDDY_COPILOT_INTERNET_ENVIRONMENT'

$Map = @{
    cn   = @{ Endpoint = 'https://copilot.tencent.com'; Env = 'internal'; Label = '国内版' }
    intl = @{ Endpoint = 'https://www.codebuddy.ai';  Env = 'external'; Label = '国际版' }
}
$Cfg = $Map[$Mode]

function Write-Step($msg) { Write-Host "[*] $msg" -ForegroundColor Cyan }
function Write-Ok($msg)   { Write-Host "[OK] $msg" -ForegroundColor Green }
function Write-Warn2($msg){ Write-Host "[!] $msg" -ForegroundColor Yellow }

Write-Host ""
Write-Host "===== WorkBuddy 环境切换 -> $($Cfg.Label) =====" -ForegroundColor Magenta

if (-not (Test-Path -LiteralPath $ProductJson)) {
    throw "未找到 product.json：$ProductJson（WorkBuddy 是否装在 D:\workbuddy？）"
}

# ============ 1. 停主进程（只按路径+命令行过滤，禁止按名批量杀） ============
if (-not $NoRestart) {
    Write-Step '停止 WorkBuddy 主进程...'
    $all = Get-CimInstance Win32_Process -Filter "Name='WorkBuddy.exe'" -ErrorAction SilentlyContinue
    $mains = $all | Where-Object {
        ($_.ExecutablePath -eq $Exe) -or ($_.CommandLine -notmatch '--type=')
    } | Where-Object { $_.CommandLine -notmatch '--type=' }

    if ($mains) {
        foreach ($p in $mains) { Write-Host "     kill PID $($p.ProcessId)" }
        $mains | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    } else {
        Write-Warn2 '没有检测到运行中的主进程'
    }
    Start-Sleep -Seconds 2
    # 主进程退出后若还有残留的 Electron 子进程，按可执行路径精确清一次
    Get-CimInstance Win32_Process -Filter "Name='WorkBuddy.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.ExecutablePath -eq $Exe } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 1
    $left = (Get-CimInstance Win32_Process -Filter "Name='WorkBuddy.exe'" -ErrorAction SilentlyContinue | Measure-Object).Count
    Write-Ok "剩余 WorkBuddy 进程：$left"
}

# ============ 2. 备份并改写 product.json 顶层 endpoint ============
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$bak   = "$ProductJson.bak-$stamp"
Copy-Item -LiteralPath $ProductJson -Destination $bak -Force
Write-Ok "已备份：$bak"

$raw = [IO.File]::ReadAllText($ProductJson)
# 只匹配顶层第一个 "endpoint": "http..."，避开 galileo.endpoint
$rx  = [regex]::new('("endpoint"\s*:\s*")https?://[^"]+(")')
$m   = $rx.Match($raw)
if (-not $m.Success) { throw '在 product.json 里没找到顶层 endpoint 字段，可能版本结构已变' }
$oldEndpoint = $m.Groups[0].Value
$newRaw = $rx.Replace($raw, ('${1}' + $Cfg.Endpoint + '${2}'), 1)
try { $null = $newRaw | ConvertFrom-Json } catch { throw "改写后 JSON 非法：$($_.Exception.Message)" }
[IO.File]::WriteAllText($ProductJson, $newRaw, (New-Object Text.UTF8Encoding $false))
Write-Ok "endpoint -> $($Cfg.Endpoint)"
Write-Host "     原：$oldEndpoint"

# ============ 3. 环境变量（User 级持久 + 当前进程） ============
[Environment]::SetEnvironmentVariable($EnvKey, $Cfg.Env, 'User')
$env:CODEBUDDY_COPILOT_INTERNET_ENVIRONMENT = $Cfg.Env
Write-Ok "$EnvKey = $($Cfg.Env)"

# ============ 4. 可选：清会话 ============
if ($ClearSession) {
    Write-Step '清理当前登录会话（强制回登录页）...'
    if (Test-Path -LiteralPath $AuthDir) {
        if (Test-Path -LiteralPath $SessionFile) {
            Copy-Item -LiteralPath $SessionFile -Destination "$SessionFile.$stamp.bak" -Force
            Remove-Item -LiteralPath $SessionFile -Force
            Write-Ok "已移除 workbuddy-desktop.info（备份 $SessionFile.$stamp.bak）"
        }
        if (Test-Path -LiteralPath $LogoutMark) { Remove-Item -LiteralPath $LogoutMark -Force }
    } else {
        Write-Warn2 "会话目录不存在：$AuthDir"
    }
}

# ============ 5. 重启（WMI 脱离 dsh 进程树） ============
if (-not $NoRestart) {
    if (-not (Test-Path -LiteralPath $Exe)) { throw "未找到客户端：$Exe" }
    Write-Step '启动 WorkBuddy...'
    $cmdLine = 'cmd /c "set ' + $EnvKey + '=' + $Cfg.Env + '&& start "" "' + $Exe + '""'
    # 用 Invoke-CimMethod 而非 [wmiclass]：兼容 PowerShell 5.1 与 7
    $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
        CommandLine      = $cmdLine
        CurrentDirectory = 'C:\Windows\System32'
    }
    if ($r.ReturnValue -eq 0) { Write-Ok '已启动（父进程已脱离当前会话树）' }
    else { Write-Warn2 "WMI 启动返回码 $($r.ReturnValue)，请手动双击 $Exe" }
}

Write-Host ""
Write-Host "完成：已切换到 $($Cfg.Label)（$($Cfg.Endpoint)）。" -ForegroundColor Green
Write-Host "回滚：把最新 $($ProductJson).bak-* 覆盖回 product.json 即可。" -ForegroundColor DarkGray
