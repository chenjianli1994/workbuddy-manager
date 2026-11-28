# WorkBuddy Manager —— 一键启动（Windows / PowerShell）
#
# 由同目录的「一键启动.cmd」双击调用，也可单独运行：
#   powershell -ExecutionPolicy Bypass -File start-panel.ps1
#
# 做四件事：环境自检 → 缺前端产物就自动构建 → 拉起上游 workbuddy2api-src(:7863)
# 与管理端(:7864) → 打开浏览器。
#
# -NoBrowser 只启动服务、不开浏览器（供脚本调用/自检使用）。
param(
    [switch]$NoBrowser
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$root     = Split-Path -Parent $MyInvocation.MyCommand.Path
$upstream = Join-Path (Split-Path -Parent $root) 'workbuddy2api-src'
$upstreamsDir   = Split-Path -Parent $root
# 额外的上游实例（可选）：每个分组可以有自己的一套号池 —— 独立 auth_dir、独立
# state.json、独立端口，账号与「参与调度」开关互不干扰。目录不存在就跳过，只用
# 默认分组时保持这份名单空着也能正常工作。
$extraUpstreams = @('workbuddy2api-wx')
$python   = Join-Path $root '.venv\Scripts\python.exe'
$webDir   = Join-Path $root 'web'
$webOut   = Join-Path $webDir 'out\index.html'
$envFile  = Join-Path $root '.env'

# 官方 v1.0.82 起把服务脚本收进了 windows\；兼容两种布局，谁在就用谁
$serviceTools = Join-Path $root 'windows\service-tools.ps1'
if (-not (Test-Path $serviceTools)) { $serviceTools = Join-Path $root 'service-tools.ps1' }

$upstreamHealth = 'http://127.0.0.1:7863/healthz'
$managerHealth  = 'http://127.0.0.1:7864/api/healthz'
$managerUrl     = 'http://127.0.0.1:7864'

function Info([string]$m) { Write-Host $m }
function Ok([string]$m)   { Write-Host $m -ForegroundColor Green }
function Warn([string]$m) { Write-Host $m -ForegroundColor Yellow }
function Fail([string]$m) { Write-Host $m -ForegroundColor Red }

function Test-Url([string]$Url) {
    # 「在监听」的判据是**拿到了 HTTP 响应**，不是 200：
    # 上游账号池为空时 /healthz 返回 503，面板 /api/healthz 之外的管理接口
    # 未登录时返回 401 —— 只看 200 会把已起来的服务误判为没起来。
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
    return $false
}

function Get-EnvValue([string]$Name) {
    if (-not (Test-Path $envFile)) { return '' }
    foreach ($line in Get-Content $envFile) {
        if ($line -match "^\s*$Name\s*=\s*(\S*)") { return $Matches[1] }
    }
    return ''
}

function Get-UpstreamPort([string]$Dir) {
    # 端口写在各实例自己的 config.json 里（listen ":7863"），不要在这里再抄一份：
    # 抄一份就迟早会和配置对不上，症状是「健康检查一直红」。
    $cfg = Join-Path $Dir 'config.json'
    if (-not (Test-Path $cfg)) { return 0 }
    try {
        $listen = (Get-Content $cfg -Raw -Encoding UTF8 | ConvertFrom-Json).listen
        if ($listen -match ':(\d+)\s*$') { return [int]$Matches[1] }
    } catch { }
    return 0
}

Info ''
Info '=== WorkBuddy Manager 一键启动 ==='
Info ''

# ── 1. 环境自检 ────────────────────────────────────────────────
if (-not (Test-Path $python)) {
    Fail "未找到虚拟环境：$python"
    Fail '请先在项目目录执行：'
    Fail '  python -m venv .venv'
    Fail '  .\.venv\Scripts\python.exe -m pip install -r server\requirements.txt'
    exit 1
}
$exe = Join-Path $upstream 'wb2api.exe'
if (-not (Test-Path $exe)) {
    Fail "未找到上游程序：$exe"
    Fail '请先构建上游：cd ..\workbuddy2api-src; go build -o wb2api.exe ./cmd/server'
    exit 1
}
if (-not (Test-Path (Join-Path $upstream 'config.json'))) {
    Fail "未找到上游配置：$(Join-Path $upstream 'config.json')"
    Fail '请复制 config.example.json 为 config.json 并填写 api_key。'
    exit 1
}

# ── 1.5 进程树归属自检 ─────────────────────────────────────────
# dsh 的 subprocess 插件结束一条命令用的是 `taskkill /PID <pid> /T /F`
# （packages/subprocess/subprocess-local/lib/types/spawn.js 里的 taskkillProcessTree）。
# `/T` 顺着 ParentProcessId 把**整棵子树**一起终结，所以只要上游 wb2api 或管理端是
# 从 dsh 会话里启动的，dsh 一退出/重启（含面板上的重启按钮走 quickrestart）就会
# 把它们一起收走 —— 这就是「每次重启 dsh，反代也跟着停」的原因。
#
# 出路是把启动动作转交给计划任务 wb-services：它的父进程是 Task Scheduler，
# 服务从那棵树下诞生，父链跟 dsh 再无关系，之后怎么重启 dsh 都够不到。
function Get-DshAncestorId {
    $current = $PID
    for ($i = 0; $i -lt 12; $i++) {
        $self = Get-CimInstance Win32_Process -Filter "ProcessId=$current" -ErrorAction SilentlyContinue
        if (-not $self) { return 0 }
        $parentId = $self.ParentProcessId
        if (-not $parentId) { return 0 }
        $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$parentId" -ErrorAction SilentlyContinue
        if (-not $parent) { return 0 }
        if ($parent.Name -eq 'node.exe' -and
            $parent.CommandLine -match 'dsh\\apps\\cli\\lib\\bin\.js|subprocess-local\\lib\\runner\.js') {
            return [int]$parent.ProcessId
        }
        $current = $parentId
    }
    return 0
}

$dshAncestor = Get-DshAncestorId
if ($dshAncestor) {
    Warn '============================================================'
    Warn "检测到本脚本挂在 dsh 的进程树里（祖先 PID $dshAncestor）。"
    Warn '  dsh 关闭或重启时会用 taskkill /T 杀整棵子树，'
    Warn '  从这里启动的上游和面板会被一起带走。'
    Warn '============================================================'
    if (Get-ScheduledTask -TaskName 'wb-services' -ErrorAction SilentlyContinue) {
        Warn '改为交给计划任务 wb-services 启动（父进程是 Task Scheduler，与 dsh 无关）…'
        Start-ScheduledTask -TaskName 'wb-services'
        $managerOk  = Wait-Url $managerHealth 90
        $upstreamOk = Wait-Url $upstreamHealth 30
        if ($managerOk) {
            Ok '管理端已在独立进程树中就绪（127.0.0.1:7864）。'
            if ($upstreamOk) { Ok '上游已在独立进程树中就绪（127.0.0.1:7863）。' }
            else { Warn '上游 30 秒内未就绪，面板「设置 → 上游」可看连接状态。' }
            if (-not $NoBrowser) { Start-Process $managerUrl }
            exit 0
        }
        Fail '计划任务已触发，但 90 秒内管理端未就绪；看 data\manager.err.log 与 data\logs\'
        exit 1
    }
    Warn '计划任务 wb-services 不存在，只能就地启动 —— dsh 重启仍会带走服务。'
    Warn '建议先运行：windows\services-task.ps1 register'
}

# ── 2. 前端产物 ────────────────────────────────────────────────
if (-not (Test-Path $webOut)) {
    Warn '前端产物 web\out 不存在，开始构建（需要 Node.js，约 1 分钟）...'
    Push-Location $webDir
    try {
        & npm ci
        if ($LASTEXITCODE -ne 0) { throw 'npm ci 失败' }
        & npm run build:export
        if ($LASTEXITCODE -ne 0) { throw 'npm run build:export 失败' }
    } catch {
        Pop-Location
        Fail "前端构建失败：$($_.Exception.Message)"
        Fail '可在 web 目录手动执行：npm ci; npm run build:export'
        exit 1
    }
    Pop-Location
    Ok '前端构建完成。'
}

# ── 3. 上游 workbuddy2api（默认分组 + 各分组自己的实例）──────────
$upstreamDirs = @($upstream) + @($extraUpstreams | ForEach-Object { Join-Path $upstreamsDir $_ } | Where-Object { Test-Path $_ })
foreach ($dir in $upstreamDirs) {
    $port = Get-UpstreamPort $dir
    $name = Split-Path -Leaf $dir
    if (-not $port) {
        Warn "跳过 $name：读不到 config.json 里的 listen 端口"
        continue
    }
    $health = "http://127.0.0.1:$port/healthz"
    if (Test-Url $health) {
        Ok "上游 $name 已在运行（127.0.0.1:$port）"
        continue
    }
    Info "启动上游 $name ..."
    # 注意：**不要**给这个调用加 `| Out-Null` 之类的管道。脚本里用 Start-Process
    # 拉起的 wb2api.exe 会继承 PowerShell 的管道写句柄，管道因此永不关闭，
    # PowerShell 就一直等在这里（表现为启动卡死，而服务其实已经起来了）。
    & cmd.exe /c "`"$(Join-Path $dir 'start-workbuddy2api.cmd')`""
    if (Wait-Url $health 30) {
        Ok "上游 $name 已就绪（127.0.0.1:$port）"
    } else {
        Warn "上游 $name 30 秒内未就绪；仍继续启动管理端（面板「设置 → 上游」可看到连接状态）。"
    }
}

# ── 4. 管理端 ──────────────────────────────────────────────────
if (Test-Url $managerHealth) {
    Ok '管理端已在运行（127.0.0.1:7864）'
} else {
    Info '启动管理端 ...'
    & powershell -NoProfile -ExecutionPolicy Bypass -File $serviceTools start
    if (Wait-Url $managerHealth 60) {
        Ok '管理端已就绪（127.0.0.1:7864）'
    } else {
        Fail '管理端 60 秒内未就绪，请看错误日志：data\manager.err.log'
        exit 1
    }
}

# ── 5. 打开浏览器 ──────────────────────────────────────────────
if (-not $NoBrowser) { Start-Process $managerUrl }
$adminPwd = Get-EnvValue 'WB_ADMIN_PASSWORD'
Info ''
Ok  "面板地址：$managerUrl"
Info '登录账号：admin'
if ($adminPwd) {
    Info "初始密码：$adminPwd（仅首次启动生效；若已在面板改过密码，以改后的为准）"
} else {
    Info '初始密码：首次启动时打印在 data\manager.err.log 里（搜索「初始管理员」）'
}
Info '停止服务：双击同目录的「一键停止.cmd」'
Info ''
