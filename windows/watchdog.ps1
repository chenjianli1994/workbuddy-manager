<#
WorkBuddy Manager 守护 —— 面板不通就把它拉回来。

背景
----
2026-11-17 一天内面板（:7864）先后中断三次：
  14:37:49  DSH 快速重启，面板在它进程树里被连带结束
  15:16:15  某会话执行 `Get-Process python | Stop-Process -Force`，全机 python 被清
  15:25:08  同上再来一次

前两条根因已经用「统一走计划任务启动」和 windows\kill-by-port.ps1 处理了，
但**任何**原因导致的掉线都应该能自愈，不必等人发现。这个脚本就是那层保险。

行为
----
每次运行做一次探测（刻意做成「一次性」而不是常驻进程：常驻进程自己也会死，
而计划任务由 Task Scheduler 托管，比任何看门狗循环都稳）：

  1. GET http://127.0.0.1:<port>/api/healthz
     - 拿到任意 HTTP 响应（含 401/503）= 进程在，计成功
     - 连不上 = 计一次失败
  2. 连续失败达到 -FailureThreshold（默认 3 次 ≈ 15 分钟）时：
     schtasks /run /tn wb-services（= 走计划任务，脱离任何终端与 DSH 会话）
  3. 计数存 data\watchdog-state.json，日志追加到 data\watchdog.log

用法
----
    windows\watchdog.ps1              # 正常探测一次（计划任务每分钟/每 5 分钟调用）
    windows\watchdog.ps1 -Status      # 只看当前状态，不探测不重启
    windows\watchdog.ps1 -Reset       # 把失败计数清零（人工确认服务正常后使用）
    windows\watchdog.ps1 -Force       # 无条件触发一次重启（等价手动 run 计划任务）

安装/卸载见 windows\install-watchdog.ps1。
#>
[CmdletBinding()]
param(
    [int]$FailureThreshold = 2,
    [int]$Port = 0,
    [string]$TaskName = 'wb-services',
    [switch]$Status,
    [switch]$Reset,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$root = Split-Path -Parent $scriptDir
$dataDir = Join-Path $root 'data'
New-Item -ItemType Directory -Force $dataDir | Out-Null

$statePath = Join-Path $dataDir 'watchdog-state.json'
$logPath = Join-Path $dataDir 'watchdog.log'

# 端口从 .env 读，与 service-tools.ps1 同一处配置——不要在这里再写死一份。
if (-not $Port) {
    $Port = 7864
    $envPath = Join-Path $root '.env'
    if (Test-Path $envPath) {
        foreach ($line in Get-Content $envPath) {
            if ($line -match '^\s*WB_MANAGER_PORT\s*=\s*(\d+)') { $Port = [int]$Matches[1]; break }
        }
    }
}

$healthUrl = "http://127.0.0.1:$Port/api/healthz"

function Write-Log([string]$Message) {
    $line = '{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    # 追加写：看门狗日志绝不能覆盖，否则复盘时又是一片空白。
    Add-Content -Path $logPath -Value $line -Encoding UTF8
    Write-Host $line
}

function Read-State {
    if (-not (Test-Path $statePath)) {
        return [pscustomobject]@{ failures = 0; lastCheck = $null; lastRestart = $null; lastOk = $null }
    }
    try {
        $j = Get-Content $statePath -Raw -Encoding UTF8 | ConvertFrom-Json
        return [pscustomobject]@{
            failures    = [int]$j.failures
            lastCheck   = $j.lastCheck
            lastRestart = $j.lastRestart
            lastOk      = $j.lastOk
        }
    } catch {
        return [pscustomobject]@{ failures = 0; lastCheck = $null; lastRestart = $null; lastOk = $null }
    }
}

function Save-State($State) {
    $State | ConvertTo-Json -Depth 4 | Set-Content -Path $statePath -Encoding UTF8
}

# 「在监听」的判据是拿到了 HTTP 响应，不是 200：面板未登录时 /api/healthz 之外的
# 接口返回 401，上游空号池返回 503——只看 200 会把活着的服务当成死的。
function Test-Health {
    try {
        Invoke-WebRequest -Uri $healthUrl -UseBasicParsing -TimeoutSec 5 | Out-Null
        return $true
    } catch {
        if ($_.Exception.Response) { return $true }
        return $false
    }
}

$state = Read-State

if ($Reset) {
    $state.failures = 0
    Save-State $state
    Write-Log '失败计数已清零（人工确认）'
    return
}

if ($Status) {
    Write-Host "看门狗状态"
    Write-Host ("  目标        {0}" -f $healthUrl)
    Write-Host ("  连续失败    {0} / {1}" -f $state.failures, $FailureThreshold)
    Write-Host ("  上次成功    {0}" -f $state.lastOk)
    Write-Host ("  上次检查    {0}" -f $state.lastCheck)
    Write-Host ("  上次重启    {0}" -f $state.lastRestart)
    Write-Host ("  当前探测    {0}" -f $(if (Test-Health) { '在线' } else { '不通' }))
    $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($t) {
        $info = Get-ScheduledTaskInfo -TaskName $TaskName
        Write-Host ("  恢复任务    {0} 状态={1} 上次={2} 结果={3}" -f $TaskName, $t.State, $info.LastRunTime, $info.LastTaskResult)
    } else {
        Write-Host ("  恢复任务    {0} 未注册（无法自动恢复）" -f $TaskName)
    }
    return
}

if ($Force) {
    Write-Log '收到 -Force，直接触发恢复'
} else {
    $state.lastCheck = (Get-Date).ToString('s')

    if (Test-Health) {
        if ($state.failures -gt 0) { Write-Log "面板恢复正常（此前连续失败 $($state.failures) 次）" }
        $state.failures = 0
        $state.lastOk = $state.lastCheck
        Save-State $state
        return
    }

    $state.failures = [int]$state.failures + 1
    Write-Log "探测失败（连续第 $($state.failures) 次，阈值 $FailureThreshold）：$healthUrl"
    Save-State $state

    if ($state.failures -lt $FailureThreshold) {
        return
    }
    Write-Log "连续失败达到阈值，触发计划任务 $TaskName"
}

# 走计划任务重启：父进程是 Task Scheduler，与任何终端 / DSH 会话都无关，
# 不会再出现「重启 dsh，面板跟着没」。
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $task) {
    Write-Log "恢复失败：计划任务 $TaskName 不存在，请先跑 windows\services-task.ps1 register"
    exit 1
}

try {
    Start-ScheduledTask -TaskName $TaskName
} catch {
    Write-Log "触发计划任务失败：$($_.Exception.Message)"
    exit 1
}

$state.failures = 0
$state.lastRestart = (Get-Date).ToString('s')
Save-State $state
Write-Log "已触发 $TaskName，等待面板恢复（最多 60 秒）"

$deadline = (Get-Date).AddSeconds(60)
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 3
    if (Test-Health) {
        Write-Log '面板已恢复'
        $state.lastOk = (Get-Date).ToString('s')
        Save-State $state
        exit 0
    }
}

Write-Log '60 秒内未恢复，请查看 data\manager.err.log'
exit 1
