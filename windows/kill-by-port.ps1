<#
按端口精确结束进程 —— 本机唯一允许的「清理 python / 清理残留服务」方式。

为什么必须有这个脚本
--------------------
2026-11-17 面板两次「意外关闭」（15:16:15、15:25:08）的真凶不是崩溃，而是某个
会话执行了：

    Get-Process python | Stop-Process -Force

这条命令按**进程名**匹配，会命中全机所有 python.exe —— 而 workbuddy 面板本身
就是 `.venv\Scripts\python.exe -m server.serve`，于是被一起带走。Security 日志
4688 里两条记录的命令行原文可查。

结论：清理只能按**端口**（= 精确 PID）定位，绝不能按进程名。

用法
----
    windows\kill-by-port.ps1 -Port 7864
    windows\kill-by-port.ps1 -Port 7863,7873,7864 -DryRun
    windows\kill-by-port.ps1 -Port 7864 -ExpectName python,wb2api

参数
----
-Port        要释放的 TCP 监听端口，一个或多个（必填；不提供就无法「精确」）
             从命令行传参时 "7864,7863" 会被当成一个字符串，脚本自己拆分，
             所以 -Port 7864,7863 与 -Port 7864 7863 两种写法都能用
-ExpectName  可选的进程名白名单（不含 .exe）；端口属主不在名单里时只报警不动手，
             用来防「端口被别人的程序占了，一杀就误伤」
-DryRun      只打印将要结束的 PID，不真的结束

退出码
------
0 = 端口全部释放（或本来就是空的）
1 = 有端口仍被占用
2 = 端口属主不在 -ExpectName 白名单里，已跳过（未结束任何进程）
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string[]]$Port,

    [string[]]$ExpectName = @(),

    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

# 拆成真正的端口号数组
$portList = New-Object System.Collections.ArrayList
foreach ($raw in $Port) {
    foreach ($piece in ("$raw" -split ',')) {
        $s = $piece.Trim()
        if ($s) { [void]$portList.Add([int]$s) }
    }
}
$portList = @($portList | Sort-Object -Unique)
if ($portList.Count -eq 0) { throw '-Port needs at least one port number' }

function Get-PortOwners([int]$p) {
    $conns = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue
    if (-not $conns) { return @() }
    $ids = $conns.OwningProcess | Sort-Object -Unique
    $out = New-Object System.Collections.ArrayList
    foreach ($procId in $ids) {
        $proc = Get-Process -Id $procId -ErrorAction SilentlyContinue
        if (-not $proc) { continue }
        $cim = Get-CimInstance Win32_Process -Filter "ProcessId=$procId" -ErrorAction SilentlyContinue
        # .Path 对系统/受保护进程会抛错，单独取、单独兜住
        $exePath = ''
        try { $exePath = $proc.Path } catch { $exePath = '' }
        $cmdLine = ''
        if ($cim -and $cim.CommandLine) { $cmdLine = $cim.CommandLine }
        $row = New-Object psobject
        $row | Add-Member -MemberType NoteProperty -Name Port -Value $p
        $row | Add-Member -MemberType NoteProperty -Name Id -Value $proc.Id
        $row | Add-Member -MemberType NoteProperty -Name Name -Value $proc.ProcessName
        $row | Add-Member -MemberType NoteProperty -Name Path -Value $exePath
        $row | Add-Member -MemberType NoteProperty -Name Cmd -Value $cmdLine
        [void]$out.Add($row)
    }
    return @($out)
}

$aBlocked = $false

foreach ($p in $portList) {
    $owners = Get-PortOwners $p
    if (-not $owners -or $owners.Count -eq 0) {
        Write-Host "Port $p : nothing listening, skipped"
        continue
    }

    foreach ($o in $owners) {
        if ($ExpectName.Count -gt 0 -and ($ExpectName -notcontains $o.Name)) {
            Write-Warning ("Port {0}: owner {1} (PID {2}) is not in whitelist [{3}], skipped" -f $p, $o.Name, $o.Id, ($ExpectName -join ', '))
            $aBlocked = $true
            continue
        }

        $desc = $o.Cmd
        if (-not $desc) { $desc = $o.Path }
        $desc = ($desc -replace '\s+', ' ')
        if ($desc.Length -gt 150) { $desc = $desc.Substring(0, 150) + '...' }

        if ($DryRun) {
            Write-Host ("[DryRun] would stop port {0}  PID {1,-7} {2,-10} {3}" -f $p, $o.Id, $o.Name, $desc)
            continue
        }

        Write-Host ("stopping port {0}  PID {1,-7} {2,-10} {3}" -f $p, $o.Id, $o.Name, $desc)
        try {
            Stop-Process -Id $o.Id -Force -ErrorAction Stop
        } catch {
            Write-Warning ("Failed to stop PID {0}: {1}" -f $o.Id, $_.Exception.Message)
        }
    }
}

if ($DryRun) {
    # 预演模式什么都没动，端口当然还在监听，不据此判定失败
    $nowListening = @()
    foreach ($p in $portList) {
        if (Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue) { $nowListening += $p }
    }
    Write-Host ("[DryRun] nothing was stopped; currently listening: {0}" -f ($nowListening -join ', '))
    if ($aBlocked) { exit 2 }
    exit 0
}

Start-Sleep -Seconds 2

$still = @()
foreach ($p in $portList) {
    if (Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue) { $still += $p }
}

Write-Host ''
if ($still.Count -eq 0) {
    Write-Host ("Ports {0} : all released" -f ($portList -join ', '))
} else {
    Write-Warning ("Still listening: {0}" -f ($still -join ', '))
}

if ($aBlocked) { exit 2 }
if ($still.Count -gt 0) { exit 1 }
exit 0
