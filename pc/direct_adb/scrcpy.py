"""scrcpy 自动探测与一键无线投屏启动模块。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional, Tuple


PC_ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent


def find_scrcpy() -> Optional[str]:
    candidates = [
        os.environ.get("SCRCPY_PATH"),
        str(PC_ROOT / "bin" / "scrcpy.exe"),
        str(PC_ROOT / "bin" / "scrcpy" / "scrcpy.exe"),
        shutil.which("scrcpy"),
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
    video_bit_rate: str = "3M",
    max_size: int = 1280,
    no_audio: bool = True,
    scrcpy_path: Optional[str] = None,
) -> Tuple[bool, str]:
    exe = scrcpy_path or find_scrcpy()
    if not exe:
        return (
            False,
            "未检测到 scrcpy.exe。请安装 scrcpy（如运行 `winget install Genymobile.scrcpy`）"
            f"或将其放入 {PC_ROOT / 'bin'} 目录。",
        )

    cmd = [
        exe,
        "-s",
        serial,
        f"--max-size={max_size}",
        f"--max-fps={max_fps}",
        f"--video-bit-rate={video_bit_rate}",
        "--video-codec=h264",
    ]
    if no_audio:
        cmd.append("--no-audio")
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
