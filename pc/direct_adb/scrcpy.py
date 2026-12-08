"""scrcpy 自动探测与一键无线投屏启动模块。"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional, Tuple


def find_scrcpy() -> Optional[str]:
    found = shutil.which("scrcpy")
    if found:
        return found

    candidates = [
        os.environ.get("SCRCPY_PATH"),
        r"D:\DirectADB\bin\scrcpy.exe",
        r"D:\scrcpy\scrcpy.exe",
        r"C:\scrcpy\scrcpy.exe",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Links", "scrcpy.exe"),
        os.path.join(os.environ.get("USERPROFILE", ""), "scoop", "shims", "scrcpy.exe"),
    ]
    for path in candidates:
        if path and Path(path).is_file():
            return path
    return None


def launch_scrcpy(
    serial: str,
    title: str = "",
    max_fps: int = 60,
    video_bit_rate: str = "8M",
    scrcpy_path: Optional[str] = None,
) -> Tuple[bool, str]:
    exe = scrcpy_path or find_scrcpy()
    if not exe:
        return (
            False,
            "未检测到 scrcpy.exe。请安装 scrcpy（如运行 `winget install Genymobile.scrcpy`）"
            "或将其放入 D:\\DirectADB\\bin\\ 目录。",
        )

    cmd = [
        exe,
        "-s",
        serial,
        f"--max-fps={max_fps}",
        f"--video-bit-rate={video_bit_rate}",
    ]
    if title:
        cmd.append(f"--window-title=DirectADB - {title}")

    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return True, f"已为 {serial} 启动 scrcpy 投屏。"
    except Exception as exc:
        return False, f"启动 scrcpy 失败: {exc}"
