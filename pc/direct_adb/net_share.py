"""方案 2：基于 Genymobile 官方 gnirehtet (Rust) 的全流量反向网络共享（支持 100% TCP/UDP/DNS，不改电脑网络）。"""

from __future__ import annotations

import ipaddress
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional, Set, Tuple

from .adb import AdbClient

PC_ROOT = Path(__file__).resolve().parent.parent

# 精简公网路由（仅排除 192.168.0.0/16 与 10.0.0.0/8，避免路由条数过多被系统拒绝）
PUBLIC_ONLY_ROUTES = (
    "0.0.0.0/5,8.0.0.0/7,11.0.0.0/8,12.0.0.0/6,16.0.0.0/4,32.0.0.0/3,"
    "64.0.0.0/2,128.0.0.0/2,192.0.0.0/9,192.128.0.0/11,192.160.0.0/13,"
    "192.169.0.0/16,192.170.0.0/15,192.172.0.0/14,192.176.0.0/12,"
    "192.192.0.0/10,193.0.0.0/8,194.0.0.0/7,196.0.0.0/6,200.0.0.0/5,208.0.0.0/4"
)
FAST_DNS_SERVERS = "223.5.5.5,119.29.29.29"


def find_gnirehtet_dir() -> Optional[Path]:
    candidates = [
        PC_ROOT / "bin" / "gnirehtet" / "gnirehtet-rust-win64",
        PC_ROOT / "bin" / "gnirehtet",
        Path(r"D:\DirectADB\bin\gnirehtet\gnirehtet-rust-win64"),
        Path(r"D:\DirectADB\bin\gnirehtet"),
    ]
    for d in candidates:
        if (d / "gnirehtet.exe").is_file():
            return d
    return None


class PcNetworkSharer:
    """通过 gnirehtet.exe (Rust) 为多台无线 ADB 手机提供全流量电脑网络共享。"""

    def __init__(
        self,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.on_log = on_log or print
        self._relay_proc: Optional[subprocess.Popen] = None
        self._shared_serials: Set[str] = set()
        self._installed_serials: Set[str] = set()
        self._lock = threading.Lock()

    @property
    def shared_serials(self) -> Set[str]:
        return set(self._shared_serials)

    def _build_env(self, adb: AdbClient) -> dict[str, str]:
        env = os.environ.copy()
        env["ADB"] = adb.adb_path
        return env

    def ensure_relay_running(self, adb: AdbClient) -> Tuple[bool, str]:
        with self._lock:
            gdir = find_gnirehtet_dir()
            if not gdir:
                return False, "未找到 gnirehtet.exe（请确认位于 D:\\DirectADB\\bin\\gnirehtet\\）"
            if self._relay_proc and self._relay_proc.poll() is None:
                return True, "gnirehtet 中继服务运行中"

            exe = str(gdir / "gnirehtet.exe")
            try:
                self._relay_proc = subprocess.Popen(
                    [exe, "relay"],
                    cwd=str(gdir),
                    env=self._build_env(adb),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                time.sleep(0.35)
                if self._relay_proc.poll() is not None:
                    return False, "gnirehtet relay 启动后异常退出"
                return True, "已启动 gnirehtet 全流量网络共享中继"
            except Exception as exc:
                return False, f"启动 gnirehtet relay 失败: {exc}"

    def _ensure_client_installed(self, adb: AdbClient, gdir: Path, serial: str) -> Tuple[bool, str]:
        if serial in self._installed_serials:
            return True, ""
        code, out, _ = adb.run(["-s", serial, "shell", "pm", "list", "packages", "com.genymobile.gnirehtet"], timeout=6.0)
        if code == 0 and "com.genymobile.gnirehtet" in out:
            self._installed_serials.add(serial)
            return True, ""
        apk = gdir / "gnirehtet.apk"
        if not apk.is_file():
            return False, "缺少 gnirehtet.apk"
        code, out, err = adb.run(["-s", serial, "install", "--no-streaming", "-r", str(apk)], timeout=25.0)
        if code == 0 and "Success" in out:
            self._installed_serials.add(serial)
            return True, "已自动安装 gnirehtet 客户端"
        return False, f"安装 gnirehtet.apk 失败: {err or out}"

    def ensure_tunnel_alive(self, adb: AdbClient, serial: str) -> bool:
        """无线 ADB 闪断重连后 adb reverse 规则会自动清空；定时检测并无感补建 tcp:31416 隧道防断网。"""
        if serial not in self._shared_serials:
            return False
        code, out, _ = adb.run(["-s", serial, "reverse", "--list"], timeout=4.0)
        if code == 0 and "tcp:31416" in out:
            return True
        ok, _ = self.ensure_relay_running(adb)
        if not ok:
            return False
        rc, _, _ = adb.run(["-s", serial, "reverse", "tcp:31416", "tcp:31416"], timeout=5.0)
        return rc == 0

    def enable_for_device(self, adb: AdbClient, serial: str) -> Tuple[bool, str]:
        if serial in self._shared_serials:
            return True, f"{serial} 已开启电脑网络共享"

        gdir = find_gnirehtet_dir()
        if not gdir:
            return False, "未找到 gnirehtet.exe"

        ok, msg = self.ensure_relay_running(adb)
        if not ok:
            return False, msg

        inst_ok, inst_msg = self._ensure_client_installed(adb, gdir, serial)
        if not inst_ok:
            return False, inst_msg

        exe = str(gdir / "gnirehtet.exe")
        try:
            proc = subprocess.run(
                [exe, "start", serial, "-d", FAST_DNS_SERVERS, "-r", PUBLIC_ONLY_ROUTES],
                cwd=str(gdir),
                env=self._build_env(adb),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0:
                self._shared_serials.add(serial)
                return True, f"已为 {serial} 开启 gnirehtet 全流量共享（首次请在手机点「确定」允许 VPN）"
            err = proc.stderr.strip() or proc.stdout.strip()
            return False, f"启动 gnirehtet 失败: {err}"
        except Exception as exc:
            return False, f"调用 gnirehtet start 异常: {exc}"

    def disable_for_device(self, adb: AdbClient, serial: str) -> Tuple[bool, str]:
        gdir = find_gnirehtet_dir()
        if gdir:
            exe = str(gdir / "gnirehtet.exe")
            try:
                subprocess.run(
                    [exe, "stop", serial],
                    cwd=str(gdir),
                    env=self._build_env(adb),
                    capture_output=True,
                    timeout=8.0,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass
        self._shared_serials.discard(serial)
        return True, f"已关闭 {serial} 的电脑网络共享"

    def shutdown_all(self, adb: Optional[AdbClient]) -> None:
        if adb:
            for serial in list(self._shared_serials):
                try:
                    self.disable_for_device(adb, serial)
                except Exception:
                    pass
        with self._lock:
            if self._relay_proc and self._relay_proc.poll() is None:
                try:
                    self._relay_proc.terminate()
                    self._relay_proc.wait(timeout=2.0)
                except Exception:
                    try:
                        self._relay_proc.kill()
                    except Exception:
                        pass
            self._relay_proc = None
