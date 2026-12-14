#!/usr/bin/env python3
"""无线ADB 桌面 GUI 启动入口（自动关闭旧实例窗口，确保每次双击桌面图标都加载最新版本）。"""

from __future__ import annotations

import os
import subprocess
import sys


def _close_previous_gui_instances() -> None:
    my_pid = os.getpid()
    ps = (
        f"$old = @(Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe' OR Name='python.exe'\" | "
        f"Where-Object {{ $_.ProcessId -ne {my_pid} -and $_.CommandLine -like '*run_gui.py*' }}); "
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
    _close_previous_gui_instances()
    from direct_adb.gui import run_gui

    sys.exit(run_gui())
