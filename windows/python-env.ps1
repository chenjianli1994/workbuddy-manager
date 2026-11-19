# WorkBuddy Manager —— Python 解释器解析（供其他脚本 dot-source 使用）
# 预置运行时（.runtime\python，随安装包分发）优先；uv 建的虚拟环境（.venv）兜底。

# 禁止用户级 site-packages 覆盖预置运行时的依赖（issue #268）：
# 用户目录里旧版 typing_extensions 等包会排在 .runtime 前面，首次运行自检
# 直接 ImportError。所有 dot-source 本文件的启动/更新脚本都继承这个设置。
$env:PYTHONNOUSERSITE = '1'

function Get-WbPython {
    param([Parameter(Mandatory = $true)][string]$Root)
    foreach ($rel in @('.runtime\python\python.exe', '.venv\Scripts\python.exe')) {
        $path = Join-Path $Root $rel
        if (Test-Path $path) { return $path }
    }
    return $null
}

# 启动**常驻服务**专用：用一份改名过的解释器副本，进程名里不带 python。
#
# 为什么要改名 —— 两次事故，两次都被按名字批量杀
# ------------------------------------------------
# 第一轮（2026-11-17，四次：15:16:15 / 15:25:08 / 16:07:58 / 16:18:27）
# 面板用 python.exe 启动，别的 DSH 会话跑
#     Get-Process python -ErrorAction SilentlyContinue | Stop-Process -Force
# 精确名匹配 python，全机 python 一起结束。
#
# 第二轮（2026-11-18 12:47:09）改成 pythonw.exe 规避，结果那个会话跑的是
#     Get-Process | Where-Object { $_.ProcessName -match '自动JX|browsercore|python' } |
#       ForEach-Object { Stop-Process -Id $_.Id -Force }
# -match 是**正则子串**匹配，'python' 命中了 pythonw —— 改名规避被通配打穿，
# 面板 12:47:05 停止写日志，看门狗 12:47:47 才探到、12:48:48 恢复。
#
# 第三轮（本实现）只要进程名里含 python 这个词就迟早被别人的通配误杀，所以把
# 解释器复制一份改名成 wb-manager-svc.exe，进程名变成 wb-manager-svc，
# 任何 'python' 通配/正则都抓不到。
#
# 关键细节：不能只复制 .venv\Scripts\pythonw.exe。
# 那个文件只是 venv 的 **launcher**，运行时它会 exec 真正的
# <base>\pythonw.exe 作为子进程，端口由子进程持有 —— 进程名依旧是 pythonw，
# 改名等于没做（2026-11-18 12:51 实测：37104 是 wb-manager-svc.exe，
# 但 7864 的属主是它派生的 78988，ProcessName='pythonw'）。
#
# 所以这里复制的是**真解释器**：从 .venv\pyvenv.cfg 的 home 找到 base 目录，
# 复制 <base>\pythonw.exe 为 <base>\wb-manager-svc.exe，并把 venv 的
# site-packages 注入 PYTHONPATH —— 实测 sys.prefix 变为 base 目录，但
# fastapi / uvicorn / pydantic / 项目 server 包全部可正常 import。
#
# 注意：这个函数只给 service-tools.ps1 启动服务用。安装依赖、跑更新这类需要看到
# 输出的场合继续用 Get-WbPython 拿 python.exe。
function Get-WbPythonw {
    param([Parameter(Mandatory = $true)][string]$Root)

    $py = Get-WbPython -Root $Root
    if (-not $py) { return $null }

    $shimName = 'wb-manager-svc.exe'

    # 场景 A：venv（有 pyvenv.cfg）—— 用 base 解释器的改名副本 + PYTHONPATH
    $cfg = Join-Path $Root '.venv\pyvenv.cfg'
    if (Test-Path $cfg) {
        $baseDir = (Select-String -Path $cfg -Pattern '^\s*home\s*=' -ErrorAction SilentlyContinue |
            Select-Object -First 1).Line -replace '^\s*home\s*=\s*', ''
        $baseDir = $baseDir.Trim()
        $baseW = if ($baseDir) { Join-Path $baseDir 'pythonw.exe' } else { $null }
        if ($baseW -and (Test-Path $baseW)) {
            $shim = Join-Path $baseDir $shimName
            $needCopy = (-not (Test-Path $shim)) -or
                        ((Get-Item $baseW).LastWriteTime -gt (Get-Item $shim).LastWriteTime)
            if ($needCopy) {
                try { Copy-Item $baseW $shim -Force }
                catch { Write-Warning "无法生成服务解释器副本 $shim：$($_.Exception.Message)" }
            }
            if (Test-Path $shim) {
                $sites = Join-Path $Root '.venv\Lib\site-packages'
                if (Test-Path $sites) {
                    $env:PYTHONPATH = $sites
                }
                return $shim
            }
        }
    }

    # 场景 B：预置运行时 / 无 venv —— 同目录 pythonw.exe 就是完整解释器，改名即可
    $dir = Split-Path -Parent $py
    $w = Join-Path $dir 'pythonw.exe'
    $base = if (Test-Path $w) { $w } else { $py }
    $shimB = Join-Path $dir $shimName
    $needB = (-not (Test-Path $shimB)) -or
             ((Get-Item $base).LastWriteTime -gt (Get-Item $shimB).LastWriteTime)
    if ($needB) {
        try { Copy-Item $base $shimB -Force }
        catch { Write-Warning "无法生成服务解释器副本 $shimB：$($_.Exception.Message)" }
    }
    if (Test-Path $shimB) { return $shimB }
    if (Test-Path $w) { return $w }
    return $py
}
