# WorkBuddy Manager —— 后台服务管理（Windows / PowerShell）
#
#   powershell -ExecutionPolicy Bypass -File windows\service-tools.ps1 start    后台启动（日志写 data\）
#   powershell -ExecutionPolicy Bypass -File windows\service-tools.ps1 stop     停止
#   powershell -ExecutionPolicy Bypass -File windows\service-tools.ps1 status   查看状态
#   powershell -ExecutionPolicy Bypass -File windows\service-tools.ps1 restart  重启
#
# 与同目录 start.ps1 的区别：start.ps1 是前台运行（关窗口即停），本脚本用 Start-Process
# 拉起独立进程，关掉终端也不影响；日志落在 data\manager.out.log 与 data\manager.err.log。
#
# 日志为什么要归档
# ----------------
# Start-Process 的 -RedirectStandardOutput/-RedirectStandardError **每次启动都会截断**
# 目标文件（PowerShell 没有「重定向并追加」这个选项）。结果是：面板每重启一次，上一轮
# 的日志就整段消失。2026-11-17 排查「进程为什么自己关闭」时，15:16:36 那次启动把 14:38
# 那一轮的日志冲得一个字节不剩，只能去翻 Security 4688 审计日志才还原出时间线。
#
# 现在改为：每次启动前把上一轮的日志重命名进 data\logs\manager-<时间戳>.log（保留最近
# 30 组），新启动写一份干净的 data\manager.*.log。要回溯历史就看 data\logs\。
param(
    [Parameter(Position = 0)]
    [ValidateSet('start', 'stop', 'status', 'restart')]
    [string]$Action = 'status'
)

# 项目根在上一级（server/、web/out、.env 所在处）；兄弟脚本用 $scriptDir 找
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$root = Split-Path -Parent $scriptDir
# Python 解释器：预置运行时（.runtime\python）优先，uv 虚拟环境（.venv）兜底
. (Join-Path $scriptDir 'python-env.ps1')
# 服务进程用 pythonw.exe：进程名是 pythonw，别的会话跑
# `Get-Process python | Stop-Process -Force` 时不会把它一起结束（详见 python-env.ps1）。
$python = Get-WbPythonw -Root $root
$dataDir = Join-Path $root 'data'
$logDir = Join-Path $dataDir 'logs'
$outLog = Join-Path $dataDir 'manager.out.log'
$errLog = Join-Path $dataDir 'manager.err.log'
# 归档保留组数（out+err 算一组）
$LogKeep = 30

# 监听地址与端口从 .env 读（与 start.ps1 同一处配置）
$bindHost = '127.0.0.1'
$bindPort = '7864'
$envPath = Join-Path $root '.env'
if (Test-Path $envPath) {
    foreach ($line in Get-Content $envPath) {
        if ($line -match '^\s*WB_MANAGER_HOST\s*=\s*(\S+)') { $bindHost = $Matches[1] }
        elseif ($line -match '^\s*WB_MANAGER_PORT\s*=\s*(\S+)') { $bindPort = $Matches[1] }
    }
}
$port = [int]$bindPort

# 监听地址 → 可连接地址（与 start.ps1、启动器 C# 侧同一套规则）：
# 通配地址（0.0.0.0 / ::）与 localhost 都归到 127.0.0.1 —— server/serve.py 把 ::
# 绑成双栈，IPv4 回环必然可连；其余 IPv6 一律加方括号。
function Get-WbConnectHost($addr) {
    $h = "$addr".Trim()
    if (-not $h) { return '127.0.0.1' }
    if ($h -match '^\[(.*)\]$') { $h = $Matches[1] }
    if ($h -eq '0.0.0.0' -or $h -eq '*' -or $h -eq '::' -or $h -eq '::0') { return '127.0.0.1' }
    if ($h -ieq 'localhost') { return '127.0.0.1' }
    if ($h -match ':') { return "[$h]" }
    return $h
}

function Get-ManagerProcess {
    $conns = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
    if (-not $conns) { return @() }
    return @($conns.OwningProcess | Sort-Object -Unique | ForEach-Object {
        Get-Process -Id $_ -ErrorAction SilentlyContinue
    } | Where-Object { $_ })
}

# 把上一轮日志挪进 data\logs\（-RedirectStandardOutput 只能截断，不能追加）
function Backup-ManagerLogs {
    if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Force $logDir | Out-Null }
    $stamp = (Get-Date).ToString('yyyyMMdd-HHmmss')
    $moved = @()
    foreach ($src in @($outLog, $errLog)) {
        if (-not (Test-Path $src)) { continue }
        $item = Get-Item $src
        if ($item.Length -eq 0) { Remove-Item $src -Force; continue }
        # 空文件直接删；非空的按原修改时间归档，时间戳才是它真正最后一次写入的时刻
        $ts = $item.LastWriteTime.ToString('yyyyMMdd-HHmmss')
        $base = [IO.Path]::GetFileNameWithoutExtension($src)   # manager.out / manager.err
        $dest = Join-Path $logDir ("{0}.{1}.log" -f $base, $ts)
        $n = 1
        while (Test-Path $dest) {
            $dest = Join-Path $logDir ("{0}.{1}-{2}.log" -f $base, $ts, $n)
            $n++
        }
        try {
            Move-Item -Path $src -Destination $dest -Force -ErrorAction Stop
            $moved += $dest
        } catch {
            # 文件被占用（比如还有旧进程持有句柄）就放弃归档，但绝不让启动失败
            Write-Warning "归档 $src 失败（可能被占用）：$($_.Exception.Message)"
        }
    }
    if ($moved) { Write-Host "上一轮日志已归档：$(Split-Path -Leaf $moved[0]) 等 $($moved.Count) 个 → data\logs\" }

    # 只保留最近 $LogKeep 组（按修改时间倒序，超出部分删掉）
    $old = Get-ChildItem $logDir -Filter '*.log' -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -Skip $LogKeep
    if ($old) {
        $old | Remove-Item -Force -ErrorAction SilentlyContinue
        Write-Host "已清理 $($old.Count) 个过期日志（保留最近 $LogKeep 组）"
    }

    # 抛掉没用到的变量，避免 PSScriptAnalyzer 噪声（$stamp 仅在需要时可复用）
    $null = $stamp
}

# 本进程是否挂在 dsh 的进程树里；命中则返回那个 node 宿主。
#
# dsh 的 subprocess 插件清理一条命令用的是 `taskkill /PID <pid> /T /F`
# （见 packages/subprocess/subprocess-local/lib/types/spawn.js 的 taskkillProcessTree，
#  第 78 行 spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'])）。
# `/T` 顺着 ParentProcessId 把整棵子树一起终结 —— 所以只要面板或上游反代是从 dsh
# 会话里启动的，哪怕中间隔了 Start-Process，dsh 一退出（含「重启 dsh」按钮触发的
# quickrestart），服务就会被一起带走。2026-11-18 15:05 那次 dsh 重启后 7864 面板
# 消失就是这个原因；两个 wb2api 之所以躲过，只是它们的父进程早就退出、链断成了孤儿。
#
# 正常启动路径的祖先链是 svchost（计划任务）或 explorer（双击），探测不到。
function Get-DshAncestor {
    $current = $PID
    for ($i = 0; $i -lt 12; $i++) {
        $self = Get-CimInstance Win32_Process -Filter "ProcessId=$current" -ErrorAction SilentlyContinue
        if (-not $self) { return $null }
        $parentId = $self.ParentProcessId
        if (-not $parentId) { return $null }
        $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$parentId" -ErrorAction SilentlyContinue
        if (-not $parent) { return $null }
        if ($parent.Name -eq 'node.exe' -and
            $parent.CommandLine -match 'dsh\\apps\\cli\\lib\\bin\.js|subprocess-local\\lib\\runner\.js') {
            return [pscustomobject]@{
                Id          = $parent.ProcessId
                CommandLine = $parent.CommandLine
            }
        }
        $current = $parentId
    }
    return $null
}

function Stop-Manager {
    $upstreamStop = Join-Path $root 'upstream\stop-workbuddy2api.cmd'
    if (Test-Path $upstreamStop) {
        & cmd.exe /c $upstreamStop
    }

    $procs = Get-ManagerProcess
    if (-not $procs) { Write-Host "端口 $port 没有监听进程，Manager 服务未运行"; return }
    foreach ($proc in $procs) {
        Write-Host "停止 PID $($proc.Id) ($($proc.ProcessName))"
        Stop-Process -Id $proc.Id -Force
    }
    Start-Sleep -Seconds 2
}

function Start-Manager {
    # 在 dsh 会话里被调用时，把活转交给计划任务，让服务从 svchost 分支重新诞生。
    # 就地启动等于把面板和上游挂进 dsh 树，dsh 一重启就被 taskkill /T 收走
    # （详见 Get-DshAncestor 上方注释）。
    $dsh = Get-DshAncestor
    if ($dsh) {
        Write-Host "检测到本进程挂在 dsh 的进程树里（祖先 PID $($dsh.Id)）。"
        Write-Host '  dsh 退出或重启时用 taskkill /T 终结整棵子树，服务会被一起带走。'
        $task = Get-ScheduledTask -TaskName 'wb-services' -ErrorAction SilentlyContinue
        if ($task) {
            Write-Host '  改为交给计划任务 wb-services 启动（父进程是 Task Scheduler，与 dsh 无关）…'
            Start-ScheduledTask -TaskName 'wb-services'
            $healthUrl = "http://$(Get-WbConnectHost $bindHost):$port/api/healthz"
            for ($i = 0; $i -lt 30; $i++) {
                Start-Sleep -Seconds 2
                try {
                    $null = Invoke-WebRequest -Uri $healthUrl -UseBasicParsing -TimeoutSec 3
                    Write-Host "  已在独立进程树中启动，健康检查通过：$healthUrl"
                    return
                } catch {
                    # 还没起来，继续等
                }
            }
            Write-Host "  计划任务已触发，但 60 秒内健康检查未通过；错误日志：$errLog"
            return
        }
        Write-Warning '  计划任务 wb-services 不存在，只能就地启动 —— dsh 重启仍会带走服务。先运行 windows\services-task.ps1 register'
    }

    $upstreamStart = Join-Path $root 'upstream\start-workbuddy2api.cmd'
    if (Test-Path $upstreamStart) {
        Write-Host "正在启动上游 workbuddy2api 服务..."
        & cmd.exe /c $upstreamStart
    }

    if (Get-ManagerProcess) { Write-Host "端口 $port 已被占用，服务似乎已在运行（用 status 确认）"; return }
    if (-not $python) {
        # 只报一次就返回：原来 Write-Error 之后会继续往下跑，紧接着再抛一条
        # 「Start-Process: 系统找不到指定的文件」，用户看到的是两条错、猜不出哪条是真因。
        Write-Error "未找到可用的 Python 环境（.runtime\python 或 .venv），请先运行 windows\prepare.ps1 完成准备"
        return
    }
    New-Item -ItemType Directory -Force (Join-Path $root 'data') | Out-Null
    # 先把上一轮日志归档，再启动——否则 -RedirectStandardOutput 会把历史整段截掉
    Backup-ManagerLogs
    # 中文 Windows 默认 GBK：不切 UTF-8 模式时，读 docker logs（UTF-8）的线程会抛
    # UnicodeDecodeError，任务记录页拿不到上游日志。子进程继承这里的变量。
    $env:PYTHONUTF8 = '1'
    $env:PYTHONIOENCODING = 'utf-8'
    # 走 server.serve 而不是 `-m uvicorn`：绑 :: 时它会把 v6only 关掉（双栈），
    # 否则 IPv4（本机虚拟网卡 / 回环）都访问不到。
    $uvicornArgs = @(
        '-m', 'server.serve',
        '--host', $bindHost,
        '--port', $bindPort,
        '--env-file', '.env'
    )
    $proc = Start-Process -FilePath $python -ArgumentList $uvicornArgs `
        -WorkingDirectory $root -WindowStyle Hidden `
        -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru
    Start-Sleep -Seconds 4
    if ($proc.HasExited) {
        Write-Host "启动失败（退出码 $($proc.ExitCode)），错误日志尾部："
        Get-Content $errLog -Tail 20 -ErrorAction SilentlyContinue
        return
    }
    Write-Host "已启动，PID $($proc.Id)，日志：$outLog"
}

switch ($Action) {
    'start'   { Start-Manager }
    'stop'    { Stop-Manager }
    'restart' { Stop-Manager; Start-Manager }
    'status'  {
        $procs = Get-ManagerProcess
        if ($procs) {
            $names = ($procs | ForEach-Object { "PID $($_.Id) ($($_.ProcessName))" }) -join ', '
            Write-Host "WorkBuddy Manager 运行中：$names"
            try {
                # 监听在 :: 时只能走 [::1]（v6only），写死 127.0.0.1 会一直探测失败
                $resp = Invoke-WebRequest -Uri "http://$(Get-WbConnectHost $bindHost):$port/api/healthz" -UseBasicParsing -TimeoutSec 5
                Write-Host "健康检查：$($resp.StatusCode) $($resp.Content)"
            } catch {
                Write-Host "健康检查失败：$($_.Exception.Message)"
            }
        } else {
            Write-Host 'WorkBuddy Manager 未运行'
        }

        # 日志位置 + 归档情况：出事后第一步就是看这里，所以状态里直接给出来
        Write-Host "当前日志：$outLog"
        if (Test-Path $logDir) {
            $arch = @(Get-ChildItem $logDir -Filter 'manager.*.log' -File -ErrorAction SilentlyContinue |
                Sort-Object LastWriteTime -Descending)
            if ($arch.Count -gt 0) {
                Write-Host "历史日志：data\logs\ 共 $($arch.Count) 个，最近一个是 $($arch[0].Name)（$($arch[0].LastWriteTime)）"
            } else {
                Write-Host '历史日志：data\logs\ 为空（服务还没重启过，或归档尚未触发）'
            }
        } else {
            Write-Host '历史日志：data\logs\ 尚未创建（下次重启服务时自动归档上一轮日志）'
        }

        $upstreamStatus = Join-Path $root 'upstream\status-workbuddy2api.cmd'
        if (Test-Path $upstreamStatus) {
            Write-Host "上游状态："
            & cmd.exe /c $upstreamStatus
        }
    }
}
