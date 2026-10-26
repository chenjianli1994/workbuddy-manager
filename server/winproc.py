"""Windows 子进程的窗口 / 控制台控制。

为什么需要
----------
面板会拉起一批控制台程序（`cmd.exe` 跑启停脚本、`docker.exe`、`python.exe` 跑
签到任务）。Windows 的控制台归属是按**进程树继承**的，于是两种处境都不妙：

* 面板是从终端里起的（面板自己挂在那台终端上）：这些后台子进程也跟着挂上去，
  于是终端里一次 Ctrl+C、或者那个终端里跑的别的程序被重启，会**连带打断**它们；
* 面板是从计划任务 / 服务起的（自己**没有**控制台）：子进程理论上会新建控制台。
  实测在本机这种「stdio 已重定向到管道」的调用里并不会真的弹出窗口
  （`kernel32!GetConsoleWindow()` 返回 0，带不带这个标志都一样），但那是依赖
  「标准句柄不是控制台」这一偶然条件 —— 哪天某处改成继承 stdio，窗口就出来了。

所以后台 spawn 一律显式带 `CREATE_NO_WINDOW`：子进程彻底不带控制台，既不会被
别人的 Ctrl+C 波及，也不会在某天条件变化时冒出黑框。这是「稳妥」而不是「唯一
的修法」——真正让服务不再随终端消失的手段在 `windows/services-task.ps1` +
`windows/run-hidden.vbs`（计划任务 + wscript 隐藏启动，见 MANUAL「常用运维」）。

**别**给需要用户看见的进程加它：用默认浏览器打开链接、拉起桌面客户端。
"""
from __future__ import annotations

import subprocess
import sys

#: 传给 `subprocess.*` / `asyncio.create_subprocess_*` 的 creationflags。
#: 非 Windows 恒为 0（POSIX 上没有这个概念，传 0 是空操作）。
NO_WINDOW: int = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if sys.platform == 'win32' else 0


def no_window() -> dict:
    """给 `subprocess.run(..., **no_window())` 用：非 Windows 上不传任何参数。"""
    return {'creationflags': NO_WINDOW} if NO_WINDOW else {}
