"""连接确认：陌生手机必须由用户在电脑上点「允许」才会执行 adb connect，并支持记住与拉黑。

只决定「是否连接」，不参与 Wi-Fi Direct 通道的建立。
"""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable, Dict, Set, Tuple

from .discovery import DiscoveredPhone

TRUST_FILE = Path.home() / ".direct_adb_trust.json"
BEACON_TTL = 10.0     # 信标多久内视为该 IP 的身份依据
NO_BEACON_GRACE = 6.0  # 先扫到端口时，等 App 信标到达再弹窗，以便显示型号
ALLOW, CANCEL, BLOCK = "allow", "cancel", "block"
SESSION = "session:"

PromptFn = Callable[[DiscoveredPhone, Callable[[str], None]], None]


def short_id(device_id: str) -> str:
    """两端弹窗都显示的 6 位编号，方便用户核对是不是同一台设备。"""
    return re.sub(r"[^0-9a-zA-Z]", "", device_id)[:6].upper()


class TrustGate:
    def __init__(self, on_prompt: PromptFn, path: Path = TRUST_FILE) -> None:
        self.on_prompt = on_prompt
        self.path = path
        self.pc_id = ""
        self.trusted: Dict[str, str] = {}
        self.blocked: Dict[str, str] = {}
        self._session_denied: Set[str] = set()
        self._pending: Set[str] = set()
        self._beacons: Dict[str, Tuple[float, DiscoveredPhone]] = {}
        self._probed: Dict[str, Tuple[float, float]] = {}
        self._last_ip: Dict[str, str] = {}
        self._lock = threading.RLock()
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.pc_id = str(data.get("pc_id") or "")
            self.trusted = {str(k): str(v) for k, v in data.get("trusted", {}).items()}
            self.blocked = {str(k): str(v) for k, v in data.get("blocked", {}).items()}
        except (OSError, ValueError, AttributeError):
            pass
        if not self.pc_id:
            self.pc_id = secrets.token_hex(16)
            self._save()

    def _save(self) -> None:
        keep = lambda d: {k: v for k, v in d.items() if not k.startswith(SESSION)}
        data = {"pc_id": self.pc_id, "trusted": keep(self.trusted), "blocked": keep(self.blocked)}
        try:
            self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def reset_session(self) -> None:
        """用户重新点击启动时调用：之前点过「取消」的设备可以再次询问。"""
        with self._lock:
            self._session_denied.clear()

    def forget(self, key: str) -> None:
        with self._lock:
            self.trusted.pop(key, None)
            self.blocked.pop(key, None)
            self._session_denied.clear()
            self._probed.clear()  # 重新给 App 信标留出等待时间，弹窗才能显示型号
            # 同一台手机的临时 IP 授权也一并作废，确保下次会重新询问
            for k in [k for k in self.trusted if k.startswith(SESSION)]:
                del self.trusted[k]
            self._save()

    def decide(self, key: str, label: str, choice: str) -> None:
        with self._lock:
            self._pending.discard(key)
            if choice == ALLOW:
                self.blocked.pop(key, None)
                self.trusted[key] = label
            elif choice == BLOCK:
                self.trusted.pop(key, None)
                self.blocked[key] = label
            else:
                self._session_denied.add(key)
            self._save()

    def is_blocked(self, device_id: str, ip: str = "") -> bool:
        """监听器收到每个信标都会调用；顺便记下设备当前 IP（重连后 IP 会变）。"""
        with self._lock:
            if device_id and ip:
                self._last_ip[device_id] = ip
            if not device_id or device_id not in self.blocked:
                return False
            if ip:
                self._deny_ip(SESSION + ip)
            return True

    def current_ip(self, key: str) -> str:
        with self._lock:
            return self._last_ip.get(key, "")

    def _deny_ip(self, ip_key: str) -> None:
        """App 关闭后只剩端口扫描/mDNS 能看到该手机，按 IP 记住结论，避免换条路又来询问或连上。"""
        self.trusted.pop(ip_key, None)
        self._session_denied.add(ip_key)

    def authorize(self, phone: DiscoveredPhone) -> bool:
        """返回 True 才可以连接。未知设备会触发一次弹窗并先返回 False，用户允许后下一轮自动放行。"""
        now = time.monotonic()
        with self._lock:
            ip_key = SESSION + phone.ip
            if phone.source == "beacon":
                prev = self._beacons.get(phone.ip)
                if (phone.phone_allowed is None and prev and now - prev[0] < BEACON_TTL
                        and prev[1].device_id == phone.device_id):
                    phone = replace(phone, phone_allowed=prev[1].phone_allowed)
                self._beacons[phone.ip] = (now, phone)
            else:
                seen = self._beacons.get(phone.ip)
                if seen and now - seen[0] < BEACON_TTL:
                    phone = seen[1]
                elif phone.device_id not in self.trusted and ip_key not in self.trusted:
                    first, last = self._probed.get(phone.ip, (now, now))
                    if now - last > 30.0:
                        first = now
                    self._probed[phone.ip] = (first, now)
                    if now - first < NO_BEACON_GRACE:
                        return False

            from_app = phone.source == "beacon" and bool(phone.device_id)
            key = phone.device_id or ip_key
            if key in self.blocked or key in self._session_denied:
                if from_app:
                    self._deny_ip(ip_key)
                return False
            if not from_app and ip_key in self._session_denied:
                return False
            if from_app and phone.phone_allowed is False:
                self.trusted.pop(ip_key, None)
                return False
            if key in self.trusted or (not from_app and ip_key in self.trusted):
                if from_app:
                    if not phone.phone_allowed:
                        return False  # 等手机端也点「允许」
                    self._session_denied.discard(ip_key)
                    self.trusted[ip_key] = phone.model  # App 退到后台后，本次运行内不再重复询问
                return True
            if key in self._pending or (not from_app and ip_key in self._pending):
                return False
            self._pending.update((key, ip_key))  # 同一 IP 的其他发现途径不再重复弹窗
        label = f"{phone.model or '未知型号'} ({phone.ip})"

        def _respond(choice: str) -> None:
            with self._lock:
                self._pending.discard(ip_key)
                self.decide(key, label, choice)
                if choice == ALLOW:
                    self._session_denied.discard(ip_key)
                else:
                    self._deny_ip(ip_key)

        self.on_prompt(phone, _respond)
        return False
