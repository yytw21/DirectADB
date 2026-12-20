"""针对全局虚拟网卡 VPN（如 Anchorfree HSS / Wintun 等）的 /32 最高优先级直连路由保护。"""

from __future__ import annotations

import atexit
import ctypes
import ipaddress
import json
from pathlib import Path
from typing import Dict, Optional, Tuple

from . import winnet

STATE_FILE = Path.home() / ".direct_adb_routes.json"


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _hotspot_on() -> bool:
    from .network import get_mobile_hotspot_state

    state = get_mobile_hotspot_state()
    return state is None or state[0]  # 查不出来时按开着处理，宁可不动用户的网络


def _is_virtual_wfd(a: "winnet.NativeAdapter") -> bool:
    return "wi-fi direct virtual adapter" in a.description.lower()


def _disable_leftover_forwarding(include_wfd: bool) -> int:
    """关掉网络共享在物理网卡上残留的 IP 转发（残留会吞掉代理 TUN 的流量）。"""
    fixed = 0
    for a in winnet.list_adapters():
        if a.if_type not in (6, 71):
            continue
        if _is_virtual_wfd(a):
            if not include_wfd:
                continue
        elif any(k in a.description.lower() for k in ("virtual", "vmware", "hyper-v", "tap", "tun", "bluetooth")):
            continue
        if winnet.ipv4_forwarding(a.if_index) and winnet.run_tool(
            ["netsh", "interface", "ipv4", "set", "interface", str(a.if_index), "forwarding=disabled"]
        ):
            fixed += 1
    return fixed


def deprioritize_wifidirect_adapters(metric: int = 500) -> Tuple[bool, str]:
    """保护代理软件（FlClash / Clash / Mihomo / sing-box）TUN 虚拟网卡与 DirectADB 共存：

    1. 调高 Wi-Fi Direct 虚拟网卡的接口跃点数（默认 500），防止代理自动选网卡误选副卡；
    2. 移动热点没开时，关掉物理网卡上被网络共享副作用打开的 IP 转发，避免它吞掉代理的出站流量。
       （手机走自己的 5G/Wi-Fi 上网，只在 192.168.137.0/24 内直连电脑，不需要转发。）
    """
    metric = max(200, min(int(metric), 9999))
    if not is_admin():
        return False, "当前非管理员权限，跳过自动保护代理 TUN 兼容性。"
    try:
        changed = 0
        for a in winnet.list_adapters():
            if _is_virtual_wfd(a) and a.metric < metric:
                idx = str(a.if_index)
                if winnet.run_tool(["netsh", "interface", "ipv4", "set", "interface", idx, f"metric={metric}"]):
                    changed += 1
                winnet.run_tool(["netsh", "interface", "ipv6", "set", "interface", idx, f"metric={metric}"])
        fixed = 0 if _hotspot_on() else _disable_leftover_forwarding(include_wfd=False)
        return True, f"已应用代理 TUN 兼容保护（跃点/转发修复={changed}|{fixed}）。"
    except OSError as exc:
        return False, str(exc)


def enable_wfd_adapters() -> int:
    """重新启用被禁用的 Wi-Fi Direct 虚拟网卡，返回处理的数量。

    v0.4.8 清理残留组时会把网卡停用而没有恢复，停用几块之后 Windows 无网卡可用，副卡就再也启动不了。
    """
    if not is_admin():
        return 0
    broken = [d for d in winnet.wfd_devices() if d.disabled]
    for d in broken:
        winnet.run_tool(["pnputil", "/enable-device", d.instance_id], timeout=15.0)
    return len(broken)


def release_stuck_group() -> bool:
    """停用被残留直连组占住的虚拟网卡，让组释放；返回是否做了处理。

    副卡进程被强行结束时，Windows 会继续保留那个组（手机甚至还能连上去），而多数网卡只能同时有 1 个组，
    新进程就会一直启动失败（Aborted）。停用后立即启动副卡，Windows 会改用另一块虚拟网卡；
    调用方必须在启动之后调用 enable_wfd_adapters() 把它启用回来。
    不能用「重启设备」代替：在同一块网卡上马上重建组会让部分驱动卡死 30 秒，连主 Wi-Fi 一起断开。
    """
    if not is_admin() or _hotspot_on():
        return False
    try:
        stuck = {
            a.guid.lower() for a in winnet.list_adapters()
            if _is_virtual_wfd(a) and a.up and any(ip == "192.168.137.1" for ip, _ in a.ipv4)
        }
    except OSError:
        return False
    done = False
    for d in winnet.wfd_devices():
        if d.guid.lower() in stuck:
            done = winnet.run_tool(["pnputil", "/disable-device", d.instance_id], timeout=15.0) or done
    return done


def cleanup_leftover_ics() -> Tuple[bool, str]:
    """停止副卡后清理残留的网络共享状态，避免影响代理软件；移动热点开着时不动。"""
    if not is_admin():
        return False, "当前非管理员权限，跳过 ICS 残留清理。"
    try:
        if _hotspot_on():
            return True, "hotspot_active"
        if winnet.service_running("SharedAccess"):
            winnet.run_tool(["sc", "stop", "SharedAccess"])
        _disable_leftover_forwarding(include_wfd=True)
        return True, "cleaned"
    except OSError as exc:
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

        # store=active：临时路由，重启自动失效
        if winnet.run_tool(
            ["netsh", "interface", "ipv4", "add", "route", f"{target_ip}/32", str(if_index), "0.0.0.0",
             "metric=1", "store=active"]
        ):
            self._managed_routes[target_ip] = if_index
            self._save_state()
            return True, f"已添加 /32 防 VPN 直连路由: {target_ip}/32 -> 接口 #{if_index} (metric=1)"
        return False, "添加 /32 路由失败。"

    def remove_route(self, target_ip: str) -> bool:
        ip = normalize_ipv4(target_ip)
        if not ip or not is_admin():
            return False
        target_ip = ip
        winnet.run_tool(["route", "delete", target_ip, "mask", "255.255.255.255"])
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
