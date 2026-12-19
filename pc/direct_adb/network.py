"""Windows 网卡、手机热点、Wi-Fi Direct 虚拟网卡与全局 VPN 探测模块。"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Tuple

VPN_KEYWORDS = (
    "vpn",
    "anchorfree",
    "hss",
    "wintun",
    "wireguard",
    "tap-windows",
    "openvpn",
    "clash",
    "mihomo",
    "sing-box",
    "tailscale",
    "zerotier",
    "nordlynx",
    "expressvpn",
)

HOTSPOT_COMMON_GATEWAYS = (
    "192.168.43.1",   # 经典 Android 热点网关
    "172.20.10.1",    # iOS / 部分热点网关
    "192.168.137.1",  # Windows / 部分共享网关
    "192.168.42.129", # Android USB/热点常见网段
    "192.168.191.1",
)


@dataclass
class AdapterInfo:
    name: str
    description: str
    if_index: int
    status: str
    link_speed: str
    ipv4: str = ""
    prefix_length: int = 24
    gateway: str = ""

    @property
    def is_up(self) -> bool:
        return self.status.lower() == "up"

    @property
    def is_wifidirect(self) -> bool:
        desc = self.description.lower()
        return "wi-fi direct virtual adapter" in desc or "wifi direct" in desc

    @property
    def is_wlan(self) -> bool:
        desc = self.description.lower()
        name = self.name.lower()
        if self.is_wifidirect or self.is_vpn:
            return False
        return (
            "wi-fi" in desc
            or "wireless" in desc
            or "wlan" in desc
            or name.startswith("wlan")
            or name.startswith("wi-fi")
        )

    @property
    def is_vpn(self) -> bool:
        text = f"{self.name} {self.description}".lower()
        return any(k in text for k in VPN_KEYWORDS)


@dataclass
class NetworkSnapshot:
    adapters: List[AdapterInfo] = field(default_factory=list)
    wlan_ssid: str = ""

    @property
    def active_wlan(self) -> Optional[AdapterInfo]:
        for a in self.adapters:
            if a.is_wlan and a.is_up and a.ipv4:
                return a
        return None

    @property
    def active_wifidirect(self) -> Optional[AdapterInfo]:
        for a in self.adapters:
            if a.is_wifidirect and a.is_up:
                return a
        return None

    @property
    def active_vpns(self) -> List[AdapterInfo]:
        return [a for a in self.adapters if a.is_vpn and a.is_up]


def _run_ps_json(ps_script: str, timeout: float = 15.0):
    wrapped = (
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "$OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        + ps_script
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", wrapped],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        return json.loads(proc.stdout.strip())
    except json.JSONDecodeError:
        return None


def get_current_wlan_ssid() -> str:
    try:
        proc = subprocess.run(
            ["netsh", "wlan", "show", "interfaces"],
            capture_output=True,
            timeout=5.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        raw_out = proc.stdout.decode("mbcs", errors="replace")
        for line in raw_out.splitlines():
            stripped = line.strip()
            if stripped.startswith("SSID") and "BSSID" not in stripped and ":" in stripped:
                return stripped.split(":", 1)[1].strip()
    except Exception:
        pass
    return ""


def get_network_snapshot() -> NetworkSnapshot:
    ps = r"""
$adapters = Get-NetAdapter | ForEach-Object {
    $idx = $_.ifIndex
    $ipObj = Get-NetIPAddress -InterfaceIndex $idx -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notlike '169.254.*' } | Select-Object -First 1
    $gwObj = Get-NetRoute -InterfaceIndex $idx -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
        Sort-Object RouteMetric | Select-Object -First 1
    [PSCustomObject]@{
        name = $_.Name
        description = $_.InterfaceDescription
        if_index = [int]$idx
        status = [string]$_.Status
        link_speed = [string]$_.LinkSpeed
        ipv4 = if ($ipObj) { [string]$ipObj.IPAddress } else { "" }
        prefix_length = if ($ipObj) { [int]$ipObj.PrefixLength } else { 24 }
        gateway = if ($gwObj) { [string]$gwObj.NextHop } else { "" }
    }
}
@($adapters) | ConvertTo-Json -Depth 3 -Compress
"""
    raw = _run_ps_json(ps)
    adapters: List[AdapterInfo] = []
    if isinstance(raw, dict):
        raw = [raw]
    if isinstance(raw, list):
        for item in raw:
            adapters.append(
                AdapterInfo(
                    name=item.get("name", ""),
                    description=item.get("description", ""),
                    if_index=int(item.get("if_index", 0)),
                    status=item.get("status", ""),
                    link_speed=item.get("link_speed", ""),
                    ipv4=item.get("ipv4", ""),
                    prefix_length=int(item.get("prefix_length", 24)),
                    gateway=item.get("gateway", ""),
                )
            )
    return NetworkSnapshot(adapters=adapters, wlan_ssid=get_current_wlan_ssid())


_ARP_SKIP_MACS = {"ff-ff-ff-ff-ff-ff", "00-00-00-00-00-00"}


def parse_arp_output(text: str, if_index: int) -> Optional[List[str]]:
    """解析 `arp -a` 输出中指定网卡（--- 0x<ifIndex>）下的邻居 IP；找不到该网卡段时返回 None。"""
    found = False
    in_section = False
    result: List[str] = []
    for line in text.splitlines():
        head = re.search(r"---\s*0x([0-9a-fA-F]+)", line)
        if head:
            in_section = int(head.group(1), 16) == if_index
            found = found or in_section
            continue
        if not in_section:
            continue
        m = re.match(r"\s*(\d+\.\d+\.\d+\.\d+)\s+([0-9a-fA-F-]{17})", line)
        if not m:
            continue
        ip, mac = m.group(1), m.group(2).lower()
        first = int(ip.split(".", 1)[0])
        if mac in _ARP_SKIP_MACS or 224 <= first <= 239 or ip.endswith(".255"):
            continue
        result.append(ip)
    return result if found else None


def get_arp_neighbors(if_index: int) -> List[str]:
    """获取指定网卡上的 IPv4 邻居地址。

    优先用 `arp -a`（约 30ms），比每轮启动 PowerShell（1~2 秒）快得多；解析失败再回退。
    """
    try:
        proc = subprocess.run(
            ["arp", "-a"],
            capture_output=True,
            timeout=4.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        parsed = parse_arp_output(proc.stdout.decode("mbcs", errors="replace"), if_index)
        if parsed is not None:
            return parsed
    except Exception:
        pass
    ps = (
        f"Get-NetNeighbor -AddressFamily IPv4 -InterfaceIndex {if_index} -ErrorAction SilentlyContinue | "
        "Where-Object { $_.State -in @('Reachable','Stale','Delay','Probe','Permanent') -and "
        "$_.IPAddress -notlike '224.*' -and $_.IPAddress -notlike '239.*' -and "
        "$_.IPAddress -notlike '255.*' -and $_.IPAddress -notlike '*.255' } | "
        "Select-Object -ExpandProperty IPAddress | ConvertTo-Json -Compress"
    )
    raw = _run_ps_json(ps)
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    return []


def sweep_subnet(
    local_ip: str,
    ports: Iterable[int],
    skip: Iterable[str] = (),
    timeout: float = 0.3,
    workers: int = 96,
) -> List[Tuple[str, int]]:
    """并发探测 local_ip 所在 /24 网段内开放了 ADB 端口的地址。

    Wi-Fi Direct 每次重连都会给手机分配新的随机地址，而 Windows 邻居表是被动的——
    手机没往电脑发过包，邻居表里就没有它。主动扫一遍整个 /24（约 1 秒）可以不依赖邻居表。
    """
    parts = local_ip.split(".")
    if len(parts) != 4:
        return []
    prefix = ".".join(parts[:3])
    skip_set = set(skip) | {local_ip}
    port_list = [p for p in dict.fromkeys(ports) if p and p > 0]
    jobs = [(f"{prefix}.{i}", port) for i in range(2, 255) for port in port_list if f"{prefix}.{i}" not in skip_set]
    if not jobs:
        return []
    found: List[Tuple[str, int]] = []
    with ThreadPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
        for (ip, port), ok in zip(jobs, pool.map(lambda j: probe_tcp_port(j[0], j[1], timeout), jobs)):
            if ok:
                found.append((ip, port))
    return found


def get_mobile_hotspot_state() -> Optional[Tuple[bool, int, str]]:
    """Windows「移动热点」状态：(是否开启, 已连设备数, 热点名)；查询失败返回 None。

    大多数网卡同时只能当 1 个 Wi-Fi Direct 组长（netsh 里的「P2P GO ports count: 1」），
    移动热点开着时，wfd-host 的 DIRECT-P2-DirectADB 组根本发不出去，手机副卡必然连不上。
    这里必须用 Windows PowerShell 5.1（powershell.exe）才能直接调用 WinRT 类型。
    """
    script = (
        "$p=[Windows.Networking.Connectivity.NetworkInformation,Windows.Networking.Connectivity,ContentType=WindowsRuntime]"
        "::GetInternetConnectionProfile(); if (-not $p) { exit 2 }; "
        "$m=[Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager,Windows.Networking.NetworkOperators,ContentType=WindowsRuntime]"
        "::CreateFromConnectionProfile($p); "
        "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false); "
        "'{0}|{1}|{2}' -f $m.TetheringOperationalState, $m.ClientCount, $m.GetCurrentAccessPointConfiguration().Ssid"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", script],
            capture_output=True,
            timeout=8.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return parse_hotspot_state(proc.stdout.decode("utf-8", errors="replace"))
    except Exception:
        return None


def parse_hotspot_state(text: str) -> Optional[Tuple[bool, int, str]]:
    line = text.strip().splitlines()[-1] if text.strip() else ""
    parts = line.split("|", 2)
    if len(parts) != 3 or not parts[1].strip().isdigit():
        return None
    return parts[0].strip().lower() in ("on", "intransition"), int(parts[1]), parts[2].strip()


def probe_tcp_port(ip: str, port: int, timeout: float = 0.45) -> bool:
    """快速探测目标 IP:port 是否开放 TCP 监听。"""
    if not ip:
        return False
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        return sock.connect_ex((ip, port)) == 0
    except OSError:
        return False
    finally:
        sock.close()


def detect_hotspot_phone(snapshot: NetworkSnapshot, adb_port: int = 5555) -> Optional[tuple[AdapterInfo, str, bool]]:
    """
    检测当前是否通过 WLAN 直连了手机热点。
    返回: (wlan_adapter, gateway_ip, adb_port_open) 或 None。
    """
    wlan = snapshot.active_wlan
    if not wlan or not wlan.gateway or wlan.gateway == "0.0.0.0":
        return None

    gw = wlan.gateway
    # 1. 最强信号：网关的 ADB 5555 端口直接开放（兼容任何厂商的随机热点网段，如小米/华为/OPPO 随机 192.168.x.1）
    if probe_tcp_port(gw, adb_port, timeout=0.5):
        return (wlan, gw, True)

    # 2. 次强信号：网关属于常见手机热点网段
    if gw in HOTSPOT_COMMON_GATEWAYS:
        return (wlan, gw, False)

    # 3. 辅助信号：SSID 明显包含手机热点特征
    ssid_lower = snapshot.wlan_ssid.lower()
    hotspot_hints = ("iphone", "android", "redmi", "xiaomi", "huawei", "honor", "oppo", "vivo", "oneplus", "pixel", "realme", "hotspot", "热点")
    if any(h in ssid_lower for h in hotspot_hints):
        return (wlan, gw, False)

    return None


def find_adapter_for_ip(snapshot: NetworkSnapshot, target_ip: str) -> Optional[AdapterInfo]:
    """根据目标 IP 所属子网，找到最匹配的本地直连网卡（优先 Wi-Fi Direct，其次 WLAN）。"""
    try:
        target = ipaddress.IPv4Address(target_ip)
    except ValueError:
        return None

    # 优先精确匹配同网段网卡
    for a in snapshot.adapters:
        if not a.is_up or not a.ipv4 or a.is_vpn:
            continue
        try:
            net = ipaddress.IPv4Network(f"{a.ipv4}/{a.prefix_length}", strict=False)
            if target in net:
                return a
        except ValueError:
            continue

    # 兜底：若目标在 192.168.137.0/24 且有活跃的 Wi-Fi Direct 网卡
    if target_ip.startswith("192.168.137.") and snapshot.active_wifidirect:
        return snapshot.active_wifidirect

    return snapshot.active_wlan
