#Requires -Version 5.1
<#
重启本机全部 WorkBuddy 服务：面板（前端 + 后端，:7864）与所有上游号池实例
（默认组 :7863、微信组 :7873，以及今后新增的分组）。

为什么要有这个脚本
------------------
`一键启动.cmd` 是「缺什么补什么」：端口已经在听就打印「已在运行」然后跳过
（start-panel.ps1:189-192）。它**不会重启**已经在跑的实例 —— 改了 .env 或某个分组的
config.json（WB_MANAGER_PORT、max_in_flight、session_sticky、schedule.* 之类）之后，
一键启动不会让新配置生效，必须先把进程停掉再拉起。手动「停止 → 启动」两步容易漏掉
一组，本脚本把这步做成一条命令。

顺序
----
停止：面板 → 上游。面板先停，免得它的号池巡检、补偿任务在上游重启期间刷一屏错误日志。
启动：上游 → 面板。面板起来时上游已就绪，打开页面就能看到完整号池。

面板的启停不在这里重新实现
--------------------------
转交 windows\service-tools.ps1，因为它知道三件本脚本不该复刻的事：
  * 面板要用 pythonw 的**改名副本**启动（进程名里出现 python 会被别处按名字清场时杀掉）；
  * -RedirectStandardOutput 会截断日志，启动前必须先归档；
  * 从 dsh 会话里启动会挂进 dsh 的进程树（dsh 退出时 taskkill /T 收走整棵子树）——
    所以它检测到祖先里有 dsh 就改为交给计划任务 wb-services，让服务从 svchost 分支诞生。
上游的启停则沿用各分组目录自己的 start/stop-workbuddy2api.cmd，同样不重复实现。

用法
----
    restart-services.ps1                   # 面板 + 全部上游
    restart-services.ps1 -Only wx          # 面板 + 微信组（别名 wx / wechat / 微信 / 微信组）
    restart-services.ps1 -Only default     # 面板 + 默认组（别名 default / main / 默认 / 默认组）
    restart-services.ps1 -SkipUpstream     # 只重启面板（前后端）
    restart-services.ps1 -SkipPanel        # 只重启上游
    restart-services.ps1 -DryRun           # 只列出计划，不动进程

也可以双击同目录的「重启服务.cmd」，参数原样透传。
#>
[CmdletBinding()]
param(
    # 只处理指定上游分组。留空表示全部。可用目录名或别名。
    [string[]]$Only = @(),
    # 只打印计划，不停止也不启动任何进程。
    [switch]$DryRun,
    # 跳过上游，只重启面板。
    [switch]$SkipUpstream,
    # 跳过面板，只重启上游。
    [switch]$SkipPanel,
    # 每个上游实例等待 /healthz 就绪的秒数。
    [int]$HealthTimeout = 90,
    # 面板等待 /api/healthz 就绪的秒数。
    [int]$PanelHealthTimeout = 90
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }

# 项目根 = 本脚本所在目录（server\、web\out、.env 都在这里）；上游都在它的兄弟目录
$root   = Split-Path -Parent $MyInvocation.MyCommand.Path
$parent = Split-Path -Parent $root

function Info([string]$m) { Write-Host $m }
function Ok([string]$m)   { Write-Host $m -ForegroundColor Green }
function Warn([string]$m) { Write-Host $m -ForegroundColor Yellow }
function Fail([string]$m) { Write-Host $m -ForegroundColor Red }

# 目录名 → 别名（-Only 里可以随便用哪一种）
$aliases = @{
    'workbuddy2api-src' = @('default', 'main', '默认', '默认组', 'src')
    'workbuddy2api-wx' = @('wx', 'wechat', '微信', '微信组')
}

# ── 1. 面板（前端 + 后端）──────────────────────────────────────────────────
# 官方 v1.0.82 起把服务脚本收进了 windows\；兼容两种布局，谁在就用谁
$serviceTools = Join-Path $root 'windows\service-tools.ps1'
if (-not (Test-Path $serviceTools)) { $serviceTools = Join-Path $root 'service-tools.ps1' }

# 监听地址与端口从 .env 读，和 service-tools.ps1 用的是同一处配置
function Get-PanelInfo {
    $h = '127.0.0.1'
    $p = 7864
    $envFile = Join-Path $root '.env'
    if (Test-Path $envFile) {
        foreach ($line in Get-Content $envFile -ErrorAction SilentlyContinue) {
            if ($line -match '^\s*WB_MANAGER_HOST\s*=\s*(\S+)') { $h = $Matches[1] }
            elseif ($line -match '^\s*WB_MANAGER_PORT\s*=\s*(\S+)') { $p = [int]$Matches[1] }
        }
    }
    # 通配地址与 localhost 都归到 127.0.0.1（server/serve.py 把 :: 绑成双栈，IPv4 回环必通）
    $connect = "$h".Trim()
    if (-not $connect) { $connect = '127.0.0.1' }
    if ($connect -match '^\[(.*)\]$') { $connect = $Matches[1] }
    if ($connect -eq '0.0.0.0' -or $connect -eq '*' -or $connect -eq '::' -or
        $connect -eq '::0' -or $connect -ieq 'localhost') { $connect = '127.0.0.1' }
    if ($connect -match ':') { $connect = "[$connect]" }
    return [pscustomobject]@{
        Host   = $h
        Port   = $p
        Health = "http://${connect}:$p/api/healthz"
    }
}

# ── 2. 上游目录名单：以 start-panel.ps1 的 $extraUpstreams 为唯一真源 ──────────
# 抄一份名单到这里迟早会和启动脚本对不上，症状是「新加的分组一键启动起了、
# 重启脚本不知道」。所以优先从 start-panel.ps1 里解析，解析不到再退回目录扫描。
function Get-UpstreamDirNames {
    $names = @('workbuddy2api-src')
    $starter = Join-Path $root 'start-panel.ps1'
    if (Test-Path $starter) {
        $txt = [IO.File]::ReadAllText($starter, [Text.Encoding]::UTF8)
        if ($txt -match '(?s)\$extraUpstreams\s*=\s*@\(([^)]*)\)') {
            foreach ($m in [regex]::Matches($Matches[1], "'([^']+)'")) {
                $n = $m.Groups[1].Value.Trim()
                if ($n -and ($names -notcontains $n)) { $names += $n }
            }
        }
    }
    # 解析不到新增分组时，用目录扫描兜底：workbuddy2api* 且同时有 wb2api.exe + config.json
    $scanned = Get-ChildItem $parent -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -like 'workbuddy2api*' } |
        Where-Object {
            (Test-Path (Join-Path $_.FullName 'wb2api.exe')) -and
            (Test-Path (Join-Path $_.FullName 'config.json'))
        }
    foreach ($d in $scanned) {
        if ($names -notcontains $d.Name) { $names += $d.Name }
    }
    return $names
}

function Test-Wanted([string]$dirName) {
    if (-not $Only -or $Only.Count -eq 0) { return $true }
    $cand = @($dirName)
    if ($aliases.ContainsKey($dirName)) { $cand += $aliases[$dirName] }
    foreach ($o in $Only) { if ($cand -contains $o) { return $true } }
    return $false
}

# ── 3. 工具 ────────────────────────────────────────────────────────────────
function Get-ListenPort([string]$dir) {
    $cfg = Join-Path $dir 'config.json'
    if (-not (Test-Path $cfg)) { return 0 }
    try {
        # 必须显式指定 UTF8：config.json 里有中文（分组名），PowerShell 5.1 的
        # Get-Content -Raw 会按系统 ANSI(936) 解，中文变乱码后 ConvertFrom-Json 直接失败。
        $j = [IO.File]::ReadAllText($cfg, [Text.Encoding]::UTF8) | ConvertFrom-Json
        if ($j.listen -match ':(\d+)\s*$') { return [int]$Matches[1] }
    } catch {
        Warn "  读 $cfg 失败：$($_.Exception.Message)"
    }
    return 0
}

function Test-Url([string]$Url) {
    # 「在监听」的判据是拿到了 HTTP 响应，不是 200：账号池为空时 /healthz 返回 503。
    try {
        Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 3 | Out-Null
        return $true
    } catch {
        if ($_.Exception.Response) { return $true }
        return $false
    }
}

function Wait-Url([string]$Url, [int]$Seconds) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-Url $Url) { return $true }
        Start-Sleep -Milliseconds 700
    }
    return (Test-Url $Url)
}

function Get-Healthz([string]$Url) {
    try {
        $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 5
        return ($r.Content | ConvertFrom-Json)
    } catch { return $null }
}

# 端口 → 监听 PID → 可执行文件路径 / 父链。停止与报告都用它。
function Get-PortOwner([int]$Port) {
    try {
        $c = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop |
             Select-Object -First 1
        if (-not $c) { return $null }
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$($c.OwningProcess)" -ErrorAction SilentlyContinue
        if (-not $p) { return $null }
        return [pscustomobject]@{ Pid = [int]$p.ProcessId; Name = $p.Name; Path = $p.ExecutablePath; Ppid = [int]$p.ParentProcessId }
    } catch { return $null }
}

function Format-Ancestors([int]$Ppid, [int]$Depth = 3) {
    $chain = @()
    $cur = $Ppid
    for ($i = 0; $i -lt $Depth -and $cur -and $cur -gt 0; $i++) {
        $pp = Get-CimInstance Win32_Process -Filter "ProcessId=$cur" -ErrorAction SilentlyContinue
        if (-not $pp) { $chain += "<已退出 $cur>"; break }
        $chain += ("{0}({1})" -f $pp.Name, $pp.ProcessId)
        $cur = [int]$pp.ParentProcessId
    }
    if ($chain.Count -eq 0) { return '(无)' }
    return ($chain -join ' <- ')
}

# 单独判断「这个进程是否还挂在 dsh 的进程树里」。挂在树里的时候 dsh 一退出
# （taskkill /PID <pid> /T /F 顺 ParentProcessId 收整棵子树）就会把它一起带走。
function Test-DshAttached([int]$Ppid) {
    $cur = $Ppid
    for ($i = 0; $i -lt 12 -and $cur -and $cur -gt 0; $i++) {
        $pp = Get-CimInstance Win32_Process -Filter "ProcessId=$cur" -ErrorAction SilentlyContinue
        if (-not $pp) { return $false }
        if ($pp.Name -eq 'node.exe' -and
            $pp.CommandLine -match 'dsh\\apps\\cli\\lib\\bin\.js|subprocess-local\\lib\\runner\.js') {
            return $true
        }
        $cur = [int]$pp.ParentProcessId
    }
    return $false
}

# 等端口不再监听（停止之后用）。返回 $true 表示已释放。
function Wait-PortFree([int]$Port, [int]$Seconds) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        if (-not (Get-PortOwner $Port)) { return $true }
        Start-Sleep -Milliseconds 400
    }
    return (-not (Get-PortOwner $Port))
}

# ── 4. 主流程 ──────────────────────────────────────────────────────────────
Info ''
Info '=== 重启服务（面板 + 上游）==='
if ($DryRun) { Warn '（-DryRun：只列出计划，不动任何进程）' }
Info ''

# 4.1 计划
$panel = Get-PanelInfo
if (-not $SkipPanel) {
    if (-not (Test-Path $serviceTools)) {
        Fail "找不到 $serviceTools，无法重启面板。"
        $SkipPanel = $true
    }
}

$targets = @()
if (-not $SkipUpstream) {
    foreach ($name in (Get-UpstreamDirNames)) {
        if (-not (Test-Wanted $name)) { continue }
        $dir = Join-Path $parent $name
        if (-not (Test-Path $dir)) { Warn "跳过 $name：目录不存在 $dir"; continue }
        $exe = Join-Path $dir 'wb2api.exe'
        if (-not (Test-Path $exe)) { Warn "跳过 $name：没有 wb2api.exe"; continue }
        $port = Get-ListenPort $dir
        if (-not $port) { Warn "跳过 $name：config.json 里读不到 listen 端口"; continue }
        $targets += [pscustomobject]@{ Name = $name; Dir = $dir; Exe = $exe; Port = $port }
    }
    if ($targets.Count -eq 0) {
        Fail "没有匹配的上游实例（-Only $($Only -join ', ')）。"
        Info ''
        Info '当前可用的上游目录：'
        Get-UpstreamDirNames | ForEach-Object { Info "  $_" }
        exit 1
    }
}

if ($SkipPanel -and $SkipUpstream) {
    Fail '面板和上游都被跳过了，没有可做的事。'
    exit 1
}

Info '目标：'
$panelOwner = Get-PortOwner $panel.Port
if ($SkipPanel) {
    "  {0,-20} :{1,-6} {2}" -f '面板', $panel.Port, '（本参数跳过）'
} else {
    $state = if ($panelOwner) { "PID $($panelOwner.Pid) 在跑" } else { '未运行' }
    "  {0,-20} :{1,-6} {2}" -f '面板', $panel.Port, $state
}
foreach ($t in $targets) {
    $owner = Get-PortOwner $t.Port
    $state = if ($owner) { "PID $($owner.Pid) 在跑" } else { '未运行' }
    "  {0,-20} :{1,-6} {2}" -f $t.Name, $t.Port, $state
}
Info ''

$results = @()

# ── 5. 停面板 ─────────────────────────────────────────────────────────────
# 先停面板：它在后台有号池巡检和补偿任务，上游重启期间会一直刷连接错误。
if (-not $SkipPanel) {
    Info ("── 面板（:{0}）  停止" -f $panel.Port)
    if (-not $panelOwner) {
        Info '  （原本没在运行）'
    } elseif ($DryRun) {
        Info ("  [DryRun] 将停止 PID {0}（{1}）" -f $panelOwner.Pid, $panelOwner.Name)
    } else {
        # 停面板不需要转交计划任务，service-tools 会直接按端口找进程并 Stop-Process
        & powershell -NoProfile -ExecutionPolicy Bypass -File $serviceTools stop
        if (-not (Wait-PortFree $panel.Port 20)) {
            Fail ("  :{0} 20 秒内没有释放，停止失败" -f $panel.Port)
        }
    }
    Info ''
}

# ── 6. 上游：停 + 起 ──────────────────────────────────────────────────────
foreach ($t in $targets) {
    Info ("── {0}（:{1}）" -f $t.Name, $t.Port)

    # 6.1 停止：端口 + pid 文件两路取 PID，逐个校验 exe 路径
    $candidates = @()
    $owner = Get-PortOwner $t.Port
    if ($owner) { $candidates += $owner.Pid }
    $pidFile = Join-Path $t.Dir 'wb2api.pid'
    if (Test-Path $pidFile) {
        $raw = (Get-Content $pidFile -Raw).Trim()
        if ($raw -match '^\d+$') { $candidates += [int]$raw }
    }
    $candidates = $candidates | Sort-Object -Unique

    $stopped = @()
    foreach ($pidToKill in $candidates) {
        # 绝不按名字杀：先确认这个 PID 的可执行文件就是本目录的 wb2api.exe。
        # pid 会被复用，只凭 pid 文件里的数字去 kill 有杀到别的服务的历史。
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$pidToKill" -ErrorAction SilentlyContinue
        if (-not $proc) { continue }
        $same = $false
        if ($proc.ExecutablePath) {
            $same = ([IO.Path]::GetFullPath($proc.ExecutablePath) -eq [IO.Path]::GetFullPath($t.Exe))
        } else {
            $same = ($proc.Name -eq 'wb2api.exe')
        }
        if (-not $same) {
            Warn ("  跳过 PID {0}：{1} 不属于本目录" -f $pidToKill, $proc.Name)
            continue
        }
        if ($DryRun) { Info ("  [DryRun] 将停止 PID {0}" -f $pidToKill); $stopped += $pidToKill; continue }
        try {
            Stop-Process -Id $pidToKill -Force -ErrorAction Stop
            Info ("  已停止 PID {0}" -f $pidToKill)
            $stopped += $pidToKill
        } catch {
            Warn ("  停止 PID {0} 失败：{1}" -f $pidToKill, $_.Exception.Message)
        }
    }
    if ($candidates.Count -eq 0) { Info '  （原本没在运行）' }

    # 6.2 等端口释放（最多 20 秒）。不释放就不要再起第二个进程抢端口。
    if (-not $DryRun) {
        if (-not (Wait-PortFree $t.Port 20)) {
            Fail ("  :{0} 20 秒内没有释放，跳过启动" -f $t.Port)
            $results += [pscustomobject]@{ Name = $t.Name; Port = $t.Port; Ok = $false; Pid = ''; Detail = '端口未释放' }
            continue
        }
        # pid 文件留着会让 start-workbuddy2api.cmd 以为「已在运行」而直接退出
        if (Test-Path $pidFile) { Remove-Item $pidFile -Force -ErrorAction SilentlyContinue }
    }

    if ($DryRun) {
        Info ("  [DryRun] 将调用 {0}" -f (Join-Path $t.Dir 'start-workbuddy2api.cmd'))
        $results += [pscustomobject]@{ Name = $t.Name; Port = $t.Port; Ok = $true; Pid = '(dry)'; Detail = 'DryRun' }
        continue
    }

    # 6.3 启动：沿用各目录自己的 cmd（它内部用 Start-Process -WindowStyle Hidden 重定向
    # 日志并写 pid 文件）。注意**不要**给这个调用加 `| Out-Null` 之类的管道 ——
    # Start-Process 拉起的 wb2api.exe 会继承管道写句柄，管道永不关闭，脚本就卡在这里
    # （服务其实已经起来了）。start-panel.ps1:194-196 有同样的注释。
    $starterCmd = Join-Path $t.Dir 'start-workbuddy2api.cmd'
    if (-not (Test-Path $starterCmd)) {
        Fail "  缺少 $starterCmd，无法启动"
        $results += [pscustomobject]@{ Name = $t.Name; Port = $t.Port; Ok = $false; Pid = ''; Detail = '缺启动脚本' }
        continue
    }
    Info '  启动中 …'
    & cmd.exe /c "`"$starterCmd`""

    # 6.4 等就绪
    $health = "http://127.0.0.1:$($t.Port)/healthz"
    $ready = Wait-Url $health $HealthTimeout
    if (-not $ready) {
        Fail ("  {0} 秒内 /healthz 未就绪，看 {1}" -f $HealthTimeout, (Join-Path $t.Dir 'data\server.err.log'))
        $results += [pscustomobject]@{ Name = $t.Name; Port = $t.Port; Ok = $false; Pid = ''; Detail = 'healthz 超时' }
        continue
    }

    $h = Get-Healthz $health
    $ownerNow = Get-PortOwner $t.Port
    $newPid = if ($ownerNow) { $ownerNow.Pid } else { '' }
    $detail = if ($h) { "healthy $($h.healthy)/$($h.total)" } else { 'healthz 通' }
    Ok ("  就绪：PID {0}，{1}" -f $newPid, $detail)

    # 6.5 归属检查：还在 dsh 树里就意味着下次重启 dsh 会把它一起收走
    if ($ownerNow -and (Test-DshAttached $ownerNow.Ppid)) {
        Warn '  ⚠ 这个进程仍挂在 dsh 的进程树里，dsh 重启会带走它。'
        Warn '    重开一个普通终端（或双击「重启服务.cmd」）再跑一次即可脱离。'
    }

    $results += [pscustomobject]@{ Name = $t.Name; Port = $t.Port; Ok = $true; Pid = $newPid; Detail = $detail }
}

# ── 7. 起面板 ─────────────────────────────────────────────────────────────
# 最后起面板：此时上游都已就绪，页面一打开就能看到完整号池。
if (-not $SkipPanel) {
    Info ("── 面板（:{0}）  启动" -f $panel.Port)
    if ($DryRun) {
        Info ("  [DryRun] 将调用 {0} start" -f $serviceTools)
        $results += [pscustomobject]@{ Name = '面板'; Port = $panel.Port; Ok = $true; Pid = '(dry)'; Detail = 'DryRun' }
    } else {
        # service-tools 自己会判断是否挂在 dsh 树里；挂了就转交计划任务 wb-services，
        # 并等 /api/healthz 通过后才返回。这里再独立验一次，避免它提前 return 时误判。
        & powershell -NoProfile -ExecutionPolicy Bypass -File $serviceTools start
        $ready = Wait-Url $panel.Health $PanelHealthTimeout
        $panelNow = Get-PortOwner $panel.Port
        if (-not $ready) {
            Fail ("  面板 {0} 秒内 /api/healthz 未就绪，看 {1}" -f $PanelHealthTimeout, (Join-Path $root 'data\manager.err.log'))
            $results += [pscustomobject]@{ Name = '面板'; Port = $panel.Port; Ok = $false; Pid = ''; Detail = 'healthz 超时' }
        } else {
            $newPid = if ($panelNow) { $panelNow.Pid } else { '' }
            $hj = Get-Healthz $panel.Health
            $detail = if ($hj -and $hj.ok) { 'HTTP 200 ok' } else { 'healthz 通' }
            Ok ("  就绪：PID {0}，{1}" -f $newPid, $detail)
            if ($panelNow -and (Test-DshAttached $panelNow.Ppid)) {
                Warn '  ⚠ 面板仍挂在 dsh 的进程树里，dsh 重启会带走它。'
                Warn '    用「一键停止.cmd」停掉，再从开始菜单/计划任务 wb-services 启动一次即可脱离。'
            }
            $results += [pscustomobject]@{ Name = '面板'; Port = $panel.Port; Ok = $true; Pid = $newPid; Detail = $detail }
        }
    }
    Info ''
}

# ── 8. 汇总 ────────────────────────────────────────────────────────────────
Info ''
Info '=== 结果 ==='
foreach ($r in $results) {
    $mark = if ($r.Ok) { 'OK  ' } else { 'FAIL' }
    $color = if ($r.Ok) { 'Green' } else { 'Red' }
    Write-Host ("  [{0}] {1,-20} :{2,-6} PID {3,-8} {4}" -f $mark, $r.Name, $r.Port, $r.Pid, $r.Detail) -ForegroundColor $color
}

Info ''
Info '当前监听与父链：'
foreach ($r in $results) {
    $o = Get-PortOwner $r.Port
    if ($o) {
        Info ("  :{0,-6} PID {1,-8} {2}  父进程 {3}" -f $r.Port, $o.Pid, $o.Name, (Format-Ancestors $o.Ppid 2))
    } else {
        Info ("  :{0,-6} 没有监听" -f $r.Port)
    }
}

$failed = @($results | Where-Object { -not $_.Ok })
if ($failed.Count -gt 0) {
    Info ''
    Fail ("有 {0} 个服务没起来。" -f $failed.Count)
    exit 1
}
Info ''
Ok '全部完成。'
if (-not $SkipPanel) { Ok ("  面板：http://127.0.0.1:{0}/  （浏览器刷新即可）" -f $panel.Port) }
exit 0
