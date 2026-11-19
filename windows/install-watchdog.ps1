<#
注册 / 注销 WorkBuddy Manager 守护计划任务（wb-manager-watchdog）。

它每 5 分钟跑一次 windows\watchdog.ps1：面板 :7864 连续三次（≈15 分钟）探测不通
就 schtasks /run wb-services 把服务拉回来。

为什么动作必须用 wscript.exe 包一层
----------------------------------
Task Scheduler 直接跑 powershell.exe 时，每次触发 Windows 都会创建一个**可见**的
控制台窗口（conhost 在 PowerShell 有机会隐藏自己之前就已经建好了，
-WindowStyle Hidden 不管用；schtasks /Create 也不写 <Hidden> 元素）。
所以统一走 run-hidden.vbs（Shell.Run(..., 0, False)），Windows 根本不建窗口。

用法
----
    windows\install-watchdog.ps1               # 注册（幂等）+ 立刻跑一次
    windows\install-watchdog.ps1 -Status       # 看任务与最近日志
    windows\install-watchdog.ps1 -Uninstall    # 注销
    windows\install-watchdog.ps1 -IntervalMinutes 1   # 改变检查间隔
#>
[CmdletBinding()]
param(
    [ValidateSet('install', 'status', 'uninstall')]
    [string]$Action = 'install',

    [int]$IntervalMinutes = 1,

    [int]$FailureThreshold = 2,

    [switch]$Status,

    [switch]$Uninstall
)

$ErrorActionPreference = 'Stop'
$TaskName = 'wb-manager-watchdog'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$root = Split-Path -Parent $scriptDir
$watchdog = Join-Path $scriptDir 'watchdog.ps1'
$vbs = Join-Path $scriptDir 'run-hidden.vbs'

if ($Status) { $Action = 'status' }
if ($Uninstall) { $Action = 'uninstall' }

if (-not (Test-Path $watchdog)) { throw "找不到 $watchdog" }
if (-not (Test-Path $vbs)) { throw "找不到 $vbs" }

switch ($Action) {
    'install' {
        if ($IntervalMinutes -lt 1) { throw '-IntervalMinutes 至少为 1' }

        # run-hidden.vbs 把第一个参数当 ps1 路径，其余原样透传。
        $arg = '//nologo "{0}" "{1}" -FailureThreshold {2}' -f $vbs, $watchdog, $FailureThreshold
        $act = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument $arg -WorkingDirectory $root

        # Once + Repetition：给一个必须的起点，然后每 N 分钟重复，无限期。
        $trg = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
            -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)
        $trg.Repetition.Duration = 'P1D'
        $trg.Repetition.StopAtDurationEnd = $false

        $set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew `
            -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -StartWhenAvailable

        $prn = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
            -LogonType Interactive -RunLevel Limited

        Register-ScheduledTask -TaskName $TaskName -Action $act -Trigger $trg `
            -Settings $set -Principal $prn `
            -Description ("每 {0} 分钟探测一次 http://127.0.0.1:7864/api/healthz；连续 {1} 次不通就 schtasks /run wb-services 恢复。动作经 wscript 隐藏启动，不闪黑框。" -f $IntervalMinutes, $FailureThreshold) `
            -Force | Out-Null

        Write-Host "已注册计划任务 $TaskName（每 $IntervalMinutes 分钟一次，连续失败阈值 $FailureThreshold）"

        # 立刻实跑一次：验证动作能执行、且不产生可见窗口。
        Start-ScheduledTask -TaskName $TaskName
        Start-Sleep -Seconds 6
        $info = Get-ScheduledTaskInfo -TaskName $TaskName
        Write-Host ("实跑一次：上次运行 {0}  结果 {1}" -f $info.LastRunTime, $info.LastTaskResult)

        $visible = @(Get-Process cmd, powershell, conhost -ErrorAction SilentlyContinue |
            Where-Object { $_.MainWindowHandle -ne 0 })
        Write-Host ("当前有可见窗口的控制台进程：{0} 个（应为 0 或与触发前持平）" -f $visible.Count)
        foreach ($v in $visible) { Write-Host ("  PID {0} {1} «{2}»" -f $v.Id, $v.ProcessName, $v.MainWindowTitle) }

        $log = Join-Path $root 'data\watchdog.log'
        if (Test-Path $log) {
            Write-Host '看门狗日志尾部：'
            Get-Content $log -Tail 5 -Encoding UTF8 | ForEach-Object { Write-Host "  $_" }
        }
    }

    'status' {
        $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if (-not $t) {
            Write-Host "任务 $TaskName 未注册（面板掉线不会自动恢复）"
        } else {
            $info = Get-ScheduledTaskInfo -TaskName $TaskName
            Write-Host ("任务 {0}：{1}" -f $TaskName, $t.State)
            Write-Host ("  上次运行 {0}  结果 {1}  下次运行 {2}" -f $info.LastRunTime, $info.LastTaskResult, $info.NextRunTime)
        }
        $recover = Get-ScheduledTask -TaskName 'wb-services' -ErrorAction SilentlyContinue
        if ($recover) {
            $ri = Get-ScheduledTaskInfo -TaskName 'wb-services'
            Write-Host ("恢复任务 wb-services：{0}  上次运行 {1}  结果 {2}" -f $recover.State, $ri.LastRunTime, $ri.LastTaskResult)
        } else {
            Write-Host '恢复任务 wb-services：未注册（看门狗无处可调，先跑 windows\ensure-services-task.ps1）'
        }
        $log = Join-Path $root 'data\watchdog.log'
        if (Test-Path $log) {
            Write-Host '看门狗日志尾部：'
            Get-Content $log -Tail 12 -Encoding UTF8 | ForEach-Object { Write-Host "  $_" }
        } else {
            Write-Host '（还没有 watchdog.log，说明一次都没跑过）'
        }
    }

    'uninstall' {
        $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if (-not $t) {
            Write-Host "任务 $TaskName 本来就不存在"
            return
        }
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "已注销 $TaskName（不影响正在运行的服务）"
    }
}
