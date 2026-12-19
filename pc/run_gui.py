#!/usr/bin/env python3
"""无线ADB 桌面 GUI 启动入口（自动关闭旧实例窗口，确保每次双击桌面图标都加载最新版本）。"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys


def _is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _ensure_admin_if_script() -> None:
    """源码直接运行时（非打包 exe）自动申请管理员权限，确保网卡跃点、ICS 清理与防 VPN 路由保护 100% 生效。"""
    if os.name != "nt" or getattr(sys, "frozen", False) or _is_admin():
        return
    if "--no-elevate" in sys.argv:
        return
    try:
        params = subprocess.list2cmdline([os.path.abspath(__file__), *sys.argv[1:]])
        ret = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, os.getcwd(), 1)
        if ret > 32:
            sys.exit(0)
    except Exception:
        pass


def _close_previous_gui_instances() -> None:
    my_pid = os.getpid()
    ps = (
        f"$old = @(Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe' OR Name='python.exe' OR Name='DirectADB.exe'\" | "
        f"Where-Object {{ $_.ProcessId -ne {my_pid} -and ($_.Name -eq 'DirectADB.exe' -or $_.CommandLine -like '*run_gui.py*') }}); "
        "foreach ($p in $old) { taskkill /PID $p.ProcessId | Out-Null }; "
        "if ($old.Count -gt 0) { Start-Sleep -Milliseconds 2200 }; "
        "foreach ($p in $old) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            capture_output=True,
            timeout=6.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass


if __name__ == "__main__":
    _ensure_admin_if_script()
    _close_previous_gui_instances()
    from direct_adb.gui import run_gui

    sys.exit(run_gui())
