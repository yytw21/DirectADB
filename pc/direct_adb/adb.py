"""ADB 路径自动发现与命令封装。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

PC_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
EXE_ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent


@dataclass
class AdbDevice:
    serial: str
    state: str
    model: str = ""
    transport_id: str = ""

    @property
    def is_tcp(self) -> bool:
        return (
            ":" in self.serial
            or "_adb-tls-connect" in self.serial
            or "_adb._tcp" in self.serial
            or self.serial.endswith("._tcp")
        )

    @property
    def is_usb(self) -> bool:
        return not self.is_tcp and not self.serial.startswith("adb-")


class AdbClient:
    def __init__(self, adb_path: Optional[str] = None) -> None:
        self.adb_path = adb_path or self.find_adb()
        if not self.adb_path:
            raise FileNotFoundError(
                "未找到 adb.exe。请将 Android platform-tools 加入 PATH，或通过 --adb 指定路径。"
            )

    @staticmethod
    def find_adb() -> Optional[str]:
        candidates = [
            os.environ.get("ADB_PATH"),
            str(EXE_ROOT / "bin" / "adb.exe"),
            str(EXE_ROOT / "bin" / "scrcpy" / "adb.exe"),
            str(PC_ROOT / "bin" / "adb.exe"),
            str(PC_ROOT / "bin" / "scrcpy" / "adb.exe"),
            shutil.which("adb"),
            os.path.join(os.environ.get("ANDROID_HOME", ""), "platform-tools", "adb.exe"),
            os.path.join(os.environ.get("ANDROID_SDK_ROOT", ""), "platform-tools", "adb.exe"),
            os.path.join(
                os.environ.get("LOCALAPPDATA", ""),
                "Android",
                "Sdk",
                "platform-tools",
                "adb.exe",
            ),
        ]
        for path in candidates:
            if path and Path(path).is_file():
                return path
        return None

    def run(self, args: List[str], timeout: float = 10.0) -> Tuple[int, str, str]:
        cmd = [self.adb_path, *args]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
        except subprocess.TimeoutExpired:
            return -1, "", f"ADB 命令超时: {' '.join(args)}"
        except Exception as exc:
            return -1, "", str(exc)

    def list_devices(self) -> List[AdbDevice]:
        code, out, _ = self.run(["devices", "-l"], timeout=12.0)
        if code != 0:
            return []

        devices: List[AdbDevice] = []
        for line in out.splitlines():
            line = line.strip()
            if not line or line.startswith("List of devices") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, state = parts[0], parts[1]
            model = ""
            transport_id = ""
            for token in parts[2:]:
                if token.startswith("model:"):
                    model = token.split(":", 1)[1]
                elif token.startswith("transport_id:"):
                    transport_id = token.split(":", 1)[1]
            devices.append(
                AdbDevice(
                    serial=serial,
                    state=state,
                    model=model,
                    transport_id=transport_id,
                )
            )
        return devices

    def enable_tcpip(self, serial: str, port: int = 5555) -> Tuple[bool, str]:
        code, out, err = self.run(["-s", serial, "tcpip", str(port)], timeout=8.0)
        msg = out or err
        ok = code == 0 and ("restarting in TCP mode" in msg or "already" in msg.lower() or not err)
        return ok, msg

    def connect(self, ip: str, port: int = 5555) -> Tuple[bool, str]:
        target = f"{ip}:{port}"
        code, out, err = self.run(["connect", target], timeout=6.0)
        msg = out or err
        lower = msg.lower()
        ok = code == 0 and ("connected to" in lower or "already connected" in lower)
        return ok, msg

    def pair(self, ip: str, port: int, code_str: str) -> Tuple[bool, str]:
        target = f"{ip}:{port}"
        code, out, err = self.run(["pair", target, code_str], timeout=12.0)
        msg = out or err
        ok = code == 0 and "successfully paired" in msg.lower()
        return ok, msg

    def disconnect(self, target: Optional[str] = None) -> Tuple[bool, str]:
        args = ["disconnect", target] if target else ["disconnect"]
        code, out, err = self.run(args, timeout=5.0)
        return code == 0, out or err

    def is_connected(self, ip: str, port: int = 5555) -> bool:
        target = f"{ip}:{port}"
        for dev in self.list_devices():
            if dev.serial == target and dev.state == "device":
                return True
        return False

    def mdns_services(self) -> List[Tuple[str, int, str]]:
        """
        调用 adb mdns services 发现局域网/直连网卡上开启了 Android 11+ 无线调试的设备。
        返回: [(ip, port, instance_name), ...]，instance_name 含设备序列号，可用于识别设备
        """
        code, out, _ = self.run(["mdns", "services"], timeout=5.0)
        if code != 0 or not out:
            return []
        results: List[Tuple[str, int, str]] = []
        for line in out.splitlines():
            line = line.strip()
            if not line or line.startswith("List of") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 3:
                continue
            svc_type = parts[1]
            endpoint = parts[-1]
            if ":" not in endpoint:
                continue
            ip, port_str = endpoint.rsplit(":", 1)
            try:
                port = int(port_str)
            except ValueError:
                continue
            if "_adb-tls-connect" in svc_type or "_adb._tcp" in svc_type:
                results.append((ip, port, parts[0]))
        return results
