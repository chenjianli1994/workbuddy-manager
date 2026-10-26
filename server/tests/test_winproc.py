"""`server/winproc.py` 的守卫：无窗口启动的标志必须一直是「安全的」。

背景：面板由计划任务拉起后自己没有控制台，任何 `subprocess` 调用控制台程序都会
给子进程新建一个黑色窗口（用户看到的就是「重启时冒黑框」）。修法是在每个调用点
传 `creationflags=CREATE_NO_WINDOW`；这个模块锁住三件事：

1. Windows 上 `NO_WINDOW` 就是 `subprocess.CREATE_NO_WINDOW`，非 Windows 上是 0；
2. `no_window()` 在非 Windows 上返回空字典（不能塞 `creationflags=0` 之外的垃圾）；
3. 关键调用点确实带上了标志 —— 用源码扫描，防止以后新增 spawn 时忘掉。
"""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

from server import winproc

_ROOT = Path(__file__).resolve().parents[2]


class NoWindowFlagTest(unittest.TestCase):
    def test_value_matches_platform(self) -> None:
        if sys.platform == 'win32':
            self.assertEqual(winproc.NO_WINDOW, subprocess.CREATE_NO_WINDOW)
            self.assertEqual(winproc.NO_WINDOW, 0x08000000)
        else:
            self.assertEqual(winproc.NO_WINDOW, 0)

    def test_kwargs_helper(self) -> None:
        kwargs = winproc.no_window()
        if winproc.NO_WINDOW:
            self.assertEqual(kwargs, {'creationflags': winproc.NO_WINDOW})
        else:
            self.assertEqual(kwargs, {})

    def test_spawn_sites_pass_the_flag(self) -> None:
        """关键路径必须传标志：少一处就是一次可见的黑窗口。"""
        targets = {
            'server/services/wb2api.py': 5,   # 启停脚本、docker start/stop、原生重启、docker restart、docker logs
            'server/services/taskrun.py': 3,  # docker inspect / docker cp / 脚本执行
            'server/services/updater.py': 2,  # docker info / docker inspect
        }
        for rel, least in targets.items():
            src = (_ROOT / rel).read_text(encoding='utf-8')
            self.assertIn('winproc', src, f'{rel} 没有 import winproc')
            hits = src.count('winproc.NO_WINDOW') + src.count('winproc.no_window()')
            self.assertGreaterEqual(hits, least, f'{rel} 只有 {hits} 处带标志，至少 {least} 处')

    def test_browser_opener_is_left_alone(self) -> None:
        """用浏览器打开链接必须让用户看得见 —— 别给它加标志。"""
        src = (_ROOT / 'server/services/keyimport.py').read_text(encoding='utf-8')
        self.assertNotIn('winproc', src)


if __name__ == '__main__':
    unittest.main()
