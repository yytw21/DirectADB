"""ADB 路径自动发现与命令封装。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

PC_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
EXE_ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent


def _ensure_ascii_adb(adb_file: Path) -> str:
    """Windows 下 adb.exe 位于中文路径时可能无法枚举 USB WinUSB 设备，自动同步至纯英文公共目录。"""
    raw = str(adb_file)
    if os.name != "nt" or raw.isascii():
        return raw
    try:
        stage_dir = Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "DirectADB" / "platform-tools"
        stage_dir.mkdir(parents=True, exist_ok=True)
        src_dir = adb_file.parent
        for name in ("adb.exe", "AdbWinApi.dll", "AdbWinUsbApi.dll"):
            src = src_dir / name
            if not src.is_file():
                continue
            dst = stage_dir / name
            if not dst.is_file() or dst.stat().st_size != src.stat().st_size:
                shutil.copy2(src, dst)
        staged = stage_dir / "adb.exe"
        if staged.is_file():
            return str(staged)
    except OSError:
        pass
    return raw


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


class DeviceIpIndex:
    """把 adb 设备对应到手机 IP。

    普通无线连接的序列号就是 IP:端口；系统「无线调试」连接的序列号是
    adb-xxxx._adb-tls-connect._tcp，不含 IP，需要向手机查询。
    """

    TTL = 10.0

    def __init__(self) -> None:
        self._ips: Dict[str, Tuple[str, float, Set[str]]] = {}

    def update(self, adb: "AdbClient", devs: List[AdbDevice]) -> None:
        """在后台线程调用：只查询序列号不含 IP 的无线设备，结果缓存数秒。"""
        now = time.monotonic()
        named = [d for d in devs if d.is_tcp and d.state == "device" and "._tcp" in d.serial]
        for gone in set(self._ips) - {d.serial for d in named}:
            self._ips.pop(gone, None)
        for d in named:
            cached = self._ips.get(d.serial)
            if cached and cached[0] == d.transport_id and now - cached[1] < self.TTL:
                continue
            code, out, _ = adb.run(["-s", d.serial, "shell", "ip", "-4", "-o", "addr"], timeout=4.0)
            if code == 0:
                ips = {ip for ip in re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out) if not ip.startswith("127.")}
                self._ips[d.serial] = (d.transport_id, now, ips)

    def ips_of(self, d: AdbDevice) -> Set[str]:
        """该设备已知的全部 IP（IP:端口 序列号直接取；mDNS 序列号取缓存的手机网卡地址）。"""
        if not d.is_tcp:
            return set()
        if "._tcp" not in d.serial:
            host = d.serial.rpartition(":")[0]
            return {host} if host else set()
        cached = self._ips.get(d.serial)
        return set(cached[2]) if cached else set()

    def matches(self, d: AdbDevice, ip: str) -> bool:
        if not ip or not d.is_tcp:
            return False
        if d.serial.startswith(f"{ip}:"):
            return True
        cached = self._ips.get(d.serial)
        return bool(cached) and ip in cached[2]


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
                return _ensure_ascii_adb(Path(path).resolve())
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

    def ping(self, serial: str, timeout: float = 3.0) -> bool:
        """真正走一次 adbd 往返：断线后 `adb devices` 仍会显示 device 好几秒，不能只看它。"""
        code, out, _ = self.run(["-s", serial, "shell", "echo", "ok"], timeout=timeout)
        return code == 0 and "ok" in out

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
