"""双通道设备发现：UDP 37555 伴侣 App 信标监听 + 双向 ACK 状态回执给手机。"""

from __future__ import annotations

import json
import platform
import socket
import threading
from dataclasses import dataclass
from typing import Callable, Optional

from . import BEACON_UDP_PORT, DEFAULT_ADB_PORT


@dataclass
class DiscoveredPhone:
    ip: str
    adb_port: int = DEFAULT_ADB_PORT
    model: str = ""
    source: str = "probe"
    pair_port: int = 0
    pair_code: str = ""
    device_id: str = ""
    phone_allowed: Optional[bool] = None  # 手机端用户是否已允许本机连接；None 表示尚未表态


class UdpBeaconListener:
    """监听 Android 伴侣 App 发来的 UDP 广播信标，并向已连接的手机回发 ACK 状态确认。"""

    def __init__(
        self,
        on_discovered: Callable[[DiscoveredPhone], None],
        is_ip_connected: Optional[Callable[[str], tuple[bool, bool]]] = None,
        port: int = BEACON_UDP_PORT,
        on_log: Optional[Callable[[str], None]] = None,
        pc_id: str = "",
        is_blocked: Optional[Callable[[str, str], bool]] = None,
    ) -> None:
        self.pc_id = pc_id
        self.is_blocked = is_blocked or (lambda _id, _ip: False)
        self.on_discovered = on_discovered
        self.is_ip_connected = is_ip_connected
        self.port = port
        self.on_log = on_log or print
        self._stop_event = threading.Event()
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._pc_name = platform.node() or "Windows PC"

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="udp-beacon", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass

    def _run(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(1.0)
        try:
            sock.bind(("0.0.0.0", self.port))
        except OSError as exc:
            self.on_log(f"[信标监听] UDP {self.port} 绑定失败: {exc}")
            sock.close()
            return

        self._sock = sock
        while not self._stop_event.is_set():
            try:
                data, addr = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break

            try:
                payload = json.loads(data.decode("utf-8", errors="ignore"))
                if payload.get("app") != "DirectADB":
                    continue
                ip = addr[0]
                device_id = str(payload.get("id") or "")[:64]
                if self.is_blocked(device_id, ip):
                    continue  # 已拉黑：不回应，也不进入后续流程
                phone_allowed = None
                if self.pc_id and payload.get("pc_id") == self.pc_id:
                    phone_allowed = payload.get("allow") is True
                phone = DiscoveredPhone(
                    ip=ip,
                    adb_port=int(payload.get("adb_port") or DEFAULT_ADB_PORT),
                    model=str(payload.get("model") or ""),
                    source="beacon",
                    pair_port=int(payload.get("pair_port") or 0),
                    pair_code=str(payload.get("pair_code") or ""),
                    device_id=device_id,
                    phone_allowed=phone_allowed,
                )
                self.on_discovered(phone)

                # 回发双向 ACK 给手机端，让手机实时显示「✅ 已连接」与网络共享状态
                connected, sharing = (False, False)
                if self.is_ip_connected:
                    connected, sharing = self.is_ip_connected(ip)
                ack = json.dumps(
                    {
                        "app": "DirectADB",
                        "ack": "connected" if connected else "seen",
                        "pc_name": self._pc_name,
                        "pc_id": self.pc_id,
                        "sharing": sharing,
                    }
                ).encode("utf-8")
                try:
                    sock.sendto(ack, addr)
                except OSError:
                    pass
            except Exception:
                continue

        try:
            sock.close()
        except OSError:
            pass
