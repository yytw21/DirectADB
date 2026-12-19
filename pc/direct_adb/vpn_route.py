"""针对全局虚拟网卡 VPN（如 Anchorfree HSS / Wintun 等）的 /32 最高优先级直连路由保护。"""

from __future__ import annotations

import atexit
import ctypes
import ipaddress
import json
import subprocess
from pathlib import Path
from typing import Dict, Optional, Tuple

STATE_FILE = Path.home() / ".direct_adb_routes.json"


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def deprioritize_wifidirect_adapters(metric: int = 500) -> Tuple[bool, str]:
    """保护代理软件（FlClash / Clash / Mihomo / sing-box）TUN 虚拟网卡与 DirectADB 共存：

    1. 调高所有 Microsoft Wi-Fi Direct 虚拟网卡的接口跃点数（默认 500），防止代理自动选网卡误选副卡；
    2. 当 Windows「移动热点 (icssvc)」未开启时，关闭物理上网网卡（如 WLAN / 以太网）上被 ICS 副作用
       打开的 IP Forwarding，彻底避免 ICS NAT 驱动吞掉代理 TUN 的出站流量导致全网超时。
       （DirectADB 手机走独立 5G/Wi-Fi 上网，仅在 192.168.137.0/24 子网内直连电脑，不需要物理网卡 IP 转发。）
    """
    metric = max(200, min(int(metric), 9999))
    if not is_admin():
        return False, "当前非管理员权限，跳过自动保护代理 TUN 兼容性。"
    ps = (
        "$wfd = Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue | "
        "Where-Object { $_.InterfaceDescription -like '*Wi-Fi Direct Virtual Adapter*' }; "
        "$changed = 0; "
        "foreach ($a in $wfd) { "
        "  $cur = Get-NetIPInterface -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue; "
        f"  if ($cur -and ($cur.AutomaticMetric -eq 'Enabled' -or $cur.InterfaceMetric -lt {metric})) {{ "
        f"    Set-NetIPInterface -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -InterfaceMetric {metric} -ErrorAction SilentlyContinue; "
        f"    Set-NetIPInterface -InterfaceIndex $a.ifIndex -AddressFamily IPv6 -InterfaceMetric {metric} -ErrorAction SilentlyContinue; "
        "    $changed++; "
        "  } "
        "} "
        "$ics = Get-Service icssvc -ErrorAction SilentlyContinue; "
        "$fwdFixed = 0; "
        "if (-not $ics -or $ics.Status -ne 'Running') { "
        "  $phys = Get-NetAdapter -Physical -ErrorAction SilentlyContinue; "
        "  foreach ($p in $phys) { "
        "    $ipif = Get-NetIPInterface -InterfaceIndex $p.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue; "
        "    if ($ipif -and $ipif.Forwarding -eq 'Enabled') { "
        "      Set-NetIPInterface -InterfaceIndex $p.ifIndex -AddressFamily IPv4 -Forwarding Disabled -ErrorAction SilentlyContinue; "
        "      $fwdFixed++; "
        "    } "
        "  } "
        "} "
        "Write-Output \"$changed|$fwdFixed\""
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0:
            raw = proc.stdout.strip()
            return True, f"已应用代理 TUN 兼容保护（跃点/转发修复={raw or '0|0'}）。"
        return False, proc.stderr.strip() or "应用代理 TUN 兼容保护失败。"
    except Exception as exc:
        return False, str(exc)


def cleanup_leftover_ics() -> Tuple[bool, str]:
    """停止 Wi-Fi Direct 并发通道后，若系统「移动热点 (icssvc)」未开启，自动清理残留的 ICS 转发状态，
    防止退出 DirectADB 后残留的 SharedAccess / WLAN Forwarding 影响代理软件 TUN 虚拟网卡。
    """
    if not is_admin():
        return False, "当前非管理员权限，跳过 ICS 残留清理。"
    ps = (
        "$ics = Get-Service icssvc -ErrorAction SilentlyContinue; "
        "if ($ics -and $ics.Status -eq 'Running') { Write-Output 'hotspot_active'; exit 0 } "
        "$sa = Get-Service SharedAccess -ErrorAction SilentlyContinue; "
        "if ($sa -and $sa.Status -eq 'Running') { "
        "  Stop-Service SharedAccess -Force -ErrorAction SilentlyContinue; "
        "} "
        "$targets = Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue | "
        "Where-Object { $_.PhysicalMediaType -ne 'Unspecified' -or $_.InterfaceDescription -like '*Wi-Fi Direct Virtual Adapter*' }; "
        "foreach ($t in $targets) { "
        "  $ipif = Get-NetIPInterface -InterfaceIndex $t.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue; "
        "  if ($ipif -and $ipif.Forwarding -eq 'Enabled') { "
        "    Set-NetIPInterface -InterfaceIndex $t.ifIndex -AddressFamily IPv4 -Forwarding Disabled -ErrorAction SilentlyContinue; "
        "  } "
        "} "
        "Write-Output 'cleaned'"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0:
            return True, proc.stdout.strip() or "cleaned"
        return False, proc.stderr.strip() or "清理 ICS 残留失败。"
    except Exception as exc:
        return False, str(exc)


def normalize_ipv4(value: object) -> Optional[str]:
    """返回规范化的 IPv4 字符串；非法输入返回 None。拼进命令行前必须先过这里。"""
    try:
        return str(ipaddress.IPv4Address(str(value)))
    except ValueError:
        return None


class VpnRouteManager:
    def __init__(self) -> None:
        self._managed_routes: Dict[str, int] = {}
        self._load_state()
        atexit.register(self.cleanup_all)

    def _load_state(self) -> None:
        if STATE_FILE.is_file():
            try:
                data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    # 状态文件普通权限即可改写，而本程序可能以管理员运行，内容一律不可信
                    for k, v in data.items():
                        ip = normalize_ipv4(k)
                        if ip and type(v) is int and v > 0:
                            self._managed_routes[ip] = v
            except Exception:
                self._managed_routes = {}

    def _save_state(self) -> None:
        try:
            if self._managed_routes:
                STATE_FILE.write_text(
                    json.dumps(self._managed_routes, indent=2),
                    encoding="utf-8",
                )
            elif STATE_FILE.is_file():
                STATE_FILE.unlink()
        except Exception:
            pass

    @staticmethod
    def build_manual_command(target_ip: str, if_index: int) -> str:
        return f"route add {target_ip} mask 255.255.255.255 0.0.0.0 metric 1 if {if_index}"

    def ensure_direct_route(self, target_ip: str, if_index: int) -> Tuple[bool, str]:
        """
        为单一手机 IP 添加最高优先级 /32 On-Link 直连路由，绕过全局 VPN 虚拟网卡。
        """
        ip = normalize_ipv4(target_ip)
        if not ip:
            return False, "目标不是有效的 IPv4 地址，跳过路由注入。"
        target_ip = ip
        if_index = int(if_index or 0)
        if if_index <= 0:
            return False, "未找到有效的直连网卡 InterfaceIndex，跳过路由注入。"

        if self._managed_routes.get(target_ip) == if_index:
            return True, f"已存在 {target_ip}/32 -> if {if_index} 直连路由保护。"

        if not is_admin():
            cmd = self.build_manual_command(target_ip, if_index)
            return (
                False,
                "当前非管理员权限，无法自动写入 /32 防 VPN 路由。"
                f"若开启全局 VPN 时出现断连，请用管理员终端运行:\n  {cmd}",
            )

        # 先尝试清理可能存在的旧 /32 路由
        self.remove_route(target_ip)

        # 使用 PowerShell New-NetRoute 添加 ActiveStore 临时路由（重启自动失效，最干净）
        ps = (
            f"New-NetRoute -DestinationPrefix '{target_ip}/32' "
            f"-InterfaceIndex {if_index} -NextHop '0.0.0.0' "
            f"-RouteMetric 1 -PolicyStore ActiveStore -ErrorAction Stop | Out-Null"
        )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0:
            self._managed_routes[target_ip] = if_index
            self._save_state()
            return True, f"已添加 /32 防 VPN 直连路由: {target_ip}/32 -> 接口 #{if_index} (metric=1)"

        # 回退使用传统 route.exe
        fb = subprocess.run(
            ["route", "add", target_ip, "mask", "255.255.255.255", "0.0.0.0", "metric", "1", "if", str(if_index)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if fb.returncode == 0:
            self._managed_routes[target_ip] = if_index
            self._save_state()
            return True, f"已通过 route.exe 添加 /32 直连路由: {target_ip}/32 -> 接口 #{if_index}"

        err = proc.stderr.strip() or fb.stderr.strip() or fb.stdout.strip()
        return False, f"添加 /32 路由失败: {err}"

    def remove_route(self, target_ip: str) -> bool:
        ip = normalize_ipv4(target_ip)
        if not ip or not is_admin():
            return False
        target_ip = ip
        ps = (
            f"Remove-NetRoute -DestinationPrefix '{target_ip}/32' "
            "-Confirm:$false -ErrorAction SilentlyContinue"
        )
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if target_ip in self._managed_routes:
            self._managed_routes.pop(target_ip, None)
            self._save_state()
        return True

    def cleanup_all(self) -> int:
        if not self._managed_routes or not is_admin():
            return 0
        count = 0
        for ip in list(self._managed_routes.keys()):
            if self.remove_route(ip):
                count += 1
        return count
