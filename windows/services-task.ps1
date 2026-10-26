<#
把三套服务（上游 :7863、微信组上游 :7873、面板 :7864）挂到**计划任务**名下启动。

为什么需要这个
--------------
它们原来是「谁启动就跟着谁」：双击 `一键启动.cmd`、或在 DSH 的终端里敲一句，子进程
就继承那个控制台。Windows 里控制台是**共享**的——关掉那个窗口 / 按 Ctrl+C / 终端里的
进程被结束，挂在这个控制台上的所有进程都会一起收到 CTRL_CLOSE/CTRL_C 然后退出。
于是出现「重启 dsh，反代跟着挂」：不是它们自己崩了，是它们跟着那个控制台一起没了。

计划任务启动的进程属于 Task Scheduler（父进程是 taskhostw/svchost），有自己的会话与
作业对象，**与任何终端、任何 Agent 会话都无关**——关终端、重启 dsh、结束某个 shell
都不会波及它们。

用法
----
    windows\services-task.ps1 register     # 注册（幂等）并立刻跑一次
    windows\services-task.ps1 run          # 按任务启动（服务已在跑就什么都不做）
    windows\services-task.ps1 status       # 看任务状态 + 三个端口
    windows\services-task.ps1 unregister   # 注销任务（不影响已在跑的服务）

任务的动作就是 `windows\start-panel.ps1 -NoBrowser`：它本身幂等（端口已通就跳过），
所以重复跑安全。开机登录后会自动跑一次（延迟 30 秒，等网络/磁盘就绪）。
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('register', 'run', 'status', 'unregister')]
    [string]$Action = 'status'
)

$ErrorActionPreference = 'Stop'
$TaskName = 'wb-services'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$root = Split-Path -Parent $scriptDir
# 启动脚本在仓库根（本机自加的那个）；官方把服务脚本收进 windows\ 之后，
# 万一哪天它也被搬进来，两处都认。
$starter = Join-Path $root 'start-panel.ps1'
if (-not (Test-Path $starter)) { $starter = Join-Path $scriptDir 'start-panel.ps1' }
if (-not (Test-Path $starter)) { throw '找不到 start-panel.ps1（仓库根与 windows\ 都没有）' }

function Show-Ports {
    foreach ($port in 7863, 7873, 7864) {
        $c = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
             Select-Object -First 1
        if ($c) {
            $p = Get-CimInstance Win32_Process -Filter "ProcessId=$($c.OwningProcess)" -ErrorAction SilentlyContinue
            $parent = if ($p) {
                $pp = Get-CimInstance Win32_Process -Filter "ProcessId=$($p.ParentProcessId)" -ErrorAction SilentlyContinue
                if ($pp) { $pp.Name } else { '(已退出)' }
            } else { '?' }
            "  :{0}  PID {1,-7} {2,-14} 父进程 {3}" -f $port, $c.OwningProcess, $p.Name, $parent
        } else {
            "  :{0}  没有监听" -f $port
        }
    }
}

switch ($Action) {
    'register' {
        # 用 wscript 包一层：任务直接跑 powershell.exe 会在桌面上闪（并一直留着）一个
        # 黑色控制台窗口——start-panel 要等两套上游就绪，窗口能挂二三十秒。
        # run-hidden.vbs 用 Shell.Run(..., 0, False) 起，Windows 根本不建可见窗口。
        $vbs = Join-Path $scriptDir 'run-hidden.vbs'
        if (-not (Test-Path $vbs)) { throw "找不到 $vbs" }
        $arg = '//nologo "{0}" "{1}" -NoBrowser' -f $vbs, $starter
        $act = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument $arg -WorkingDirectory $root
        $trg = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
        $trg.Delay = 'PT30S'
        $set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew `
            -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -StartWhenAvailable
        $prn = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
            -LogonType Interactive -RunLevel Limited
        Register-ScheduledTask -TaskName $TaskName -Action $act -Trigger $trg `
            -Settings $set -Principal $prn `
            -Description 'WorkBuddy 面板与两套上游（:7863 / :7873 / :7864）。挂在这里启动，关终端或重启 dsh 都不会带走它们。' `
            -Force | Out-Null
        Write-Host "已注册计划任务 $TaskName（登录时自动启动）"
        Start-ScheduledTask -TaskName $TaskName
        Start-Sleep -Seconds 3
        Write-Host '当前监听：'
        Show-Ports
    }
    'run' {
        $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if (-not $t) { throw "任务 $TaskName 不存在，先跑 register" }
        Start-ScheduledTask -TaskName $TaskName
        Write-Host "已触发 $TaskName"
        Start-Sleep -Seconds 3
        Show-Ports
    }
    'status' {
        $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($t) {
            $info = Get-ScheduledTaskInfo -TaskName $TaskName
            "任务 {0}：{1}  上次运行 {2}  结果 {3}" -f $TaskName, $t.State, $info.LastRunTime, $info.LastTaskResult
        } else {
            "任务 $TaskName：未注册（服务是跟着某个终端起的，关掉那个终端就会一起没）"
        }
        Write-Host '当前监听：'
        Show-Ports
    }
    'unregister' {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "已注销 $TaskName（已在跑的服务不受影响）"
    }
}
