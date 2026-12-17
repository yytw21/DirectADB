"""Windows WinRT Wi-Fi Direct 并发热点管理模块（优先调用原生 Rust wfd-host.exe，支持复用已有虚拟网卡）。"""

from __future__ import annotations

import json
import secrets
import string
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import DEFAULT_WFD_PASS, DEFAULT_WFD_SSID

PC_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
EXE_ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else PC_ROOT
PS_SCRIPT_PATH = PC_ROOT / "scripts" / "wifidirect_host.ps1"


def find_wfd_host_exe() -> Optional[Path]:
    candidates = [
        EXE_ROOT / "bin" / "wfd-host.exe",
        PC_ROOT / "bin" / "wfd-host.exe",
        PC_ROOT / "wfd-host" / "target" / "release" / "wfd-host.exe",
        EXE_ROOT / "wfd-host.exe",
        PC_ROOT / "wfd-host.exe",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


_SSID_TAG_CHARS = string.ascii_uppercase + string.digits


def session_ssid(ssid: str) -> str:
    """默认热点名每次启动换一个两位标记（DIRECT-xx-DirectADB）。

    手机会按「电脑 P2P 地址 + 热点名」保存持久组；名字不变时，Android 直接拿旧凭据重连（REINVOKE），
    跳过 PBC 握手。一旦 Windows 丢了这台手机的配对记录，就会以 ASSOC-REJECT status 17 拒绝，
    而电脑端连请求都收不到，只能永远失败。换名字后旧持久组对不上，手机会重新握手、Windows 重新配对。
    用户自定义的热点名保持不变。
    """
    if ssid != DEFAULT_WFD_SSID:
        return ssid
    tag = "".join(secrets.choice(_SSID_TAG_CHARS) for _ in range(2))
    return f"DIRECT-{tag}-DirectADB"


@dataclass
class WiFiDirectInfo:
    ssid: str
    password: str
    status: str = "Stopped"
    reused_existing: bool = False
    adapter_ip: str = ""

    @property
    def wifi_qr_payload(self) -> str:
        if self.reused_existing:
            return "(复用系统已有并发 Wi-Fi Direct / 移动热点通道)"
        return f"WIFI:T:WPA;S:{self.ssid};P:{self.password};;"


class WiFiDirectHost:
    def __init__(
        self,
        ssid: str = DEFAULT_WFD_SSID,
        password: str = DEFAULT_WFD_PASS,
        on_event: Optional[Callable[[dict], None]] = None,
    ) -> None:
        self._requested_ssid = ssid
        self.ssid = ssid
        self.password = password
        self.on_event = on_event
        self._proc: Optional[subprocess.Popen] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._ready_event = threading.Event()
        self._error_message: str = ""
        self.info: Optional[WiFiDirectInfo] = None

    def start(self, timeout: float = 12.0) -> WiFiDirectInfo:
        if self._proc and self._proc.poll() is None and self.info:
            return self.info

        self.ssid = session_ssid(self._requested_ssid)
        exe = find_wfd_host_exe()
        if exe:
            cmd = [str(exe), "--ssid", self.ssid, "--password", self.password]
        elif PS_SCRIPT_PATH.is_file():
            cmd = [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(PS_SCRIPT_PATH),
                "-Ssid",
                self.ssid,
                "-Password",
                self.password,
            ]
        else:
            raise FileNotFoundError("未找到 wfd-host.exe 或 wifidirect_host.ps1。")

        self._ready_event.clear()
        self._error_message = ""

        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()

        if not self._ready_event.wait(timeout=timeout):
            err = self._error_message or "启动 Wi-Fi Direct 并发通道超时（可能已有系统热点占用虚拟网卡，可改用复用模式）。"
            self.stop()
            raise RuntimeError(err)

        if self._error_message or not self.info:
            err = self._error_message or "未知 Wi-Fi Direct 启动错误。"
            self.stop()
            raise RuntimeError(err)

        return self.info

    def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        for line in self._proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue

            etype = evt.get("type")
            if etype == "READY":
                self.info = WiFiDirectInfo(
                    ssid=evt.get("ssid", self.ssid),
                    password=evt.get("password", self.password),
                    status=evt.get("status", "Started"),
                )
                self._ready_event.set()
            elif etype == "ERROR":
                self._error_message = evt.get("message", "Wi-Fi Direct 发生错误")
                self._ready_event.set()

            if self.on_event:
                try:
                    self.on_event(evt)
                except Exception:
                    pass

        if not self._ready_event.is_set():
            stderr = ""
            if self._proc and self._proc.stderr:
                stderr = self._proc.stderr.read().strip()
            self._error_message = stderr or "Wi-Fi Direct 宿主进程提前退出。"
            self._ready_event.set()

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def stop(self) -> None:
        if self._proc and self._proc.poll() is None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.write("stop\n")
                    self._proc.stdin.flush()
                    self._proc.stdin.close()
                self._proc.wait(timeout=4.0)
            except Exception:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=2.0)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
        self._proc = None
        time.sleep(0.05)
