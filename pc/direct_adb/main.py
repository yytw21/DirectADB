"""DirectADB CLI 主控制程序：双模自适应调度 + USB 自动激活 + VPN /32 路由保护。"""

from __future__ import annotations

import argparse
import signal
import sys
import threading
import time
from typing import Optional, Set

from . import DEFAULT_ADB_PORT, DEFAULT_WFD_PASS, DEFAULT_WFD_SSID, __version__
from .adb import AdbClient
from .discovery import DiscoveredPhone, UdpBeaconListener
from .network import (
    detect_hotspot_phone,
    find_adapter_for_ip,
    get_arp_neighbors,
    get_network_snapshot,
    probe_tcp_port,
)
from .trust import ALLOW, BLOCK, CANCEL, TrustGate, short_id
from .usb_watcher import UsbAutoActivator
from .vpn_route import VpnRouteManager, is_admin
from .wifidirect import WiFiDirectHost


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


class DirectAdbController:
    def __init__(
        self,
        adb_path: Optional[str] = None,
        adb_port: int = DEFAULT_ADB_PORT,
        ssid: str = DEFAULT_WFD_SSID,
        password: str = DEFAULT_WFD_PASS,
        enable_usb_watch: bool = True,
        enable_vpn_route: bool = True,
    ) -> None:
        self.adb = AdbClient(adb_path)
        self.adb_port = adb_port
        self.ssid = ssid
        self.password = password
        self.enable_usb_watch = enable_usb_watch
        self.enable_vpn_route = enable_vpn_route

        self.route_mgr = VpnRouteManager()
        self.usb_watcher = UsbAutoActivator(self.adb, port=adb_port, on_log=log)
        self.trust = TrustGate(on_prompt=self._prompt_phone)
        self._prompt_lock = threading.Lock()
        self.beacon_listener = UdpBeaconListener(
            on_discovered=self._handle_discovered_phone,
            on_log=log,
            pc_id=self.trust.pc_id,
            is_blocked=self.trust.is_blocked,
        )
        self.wfd_host: Optional[WiFiDirectHost] = None

        self._stop_event = threading.Event()
        self._connect_lock = threading.Lock()
        self._connected_targets: Set[str] = set()
        self._paired_targets: Set[str] = set()

    def stop(self) -> None:
        self._stop_event.set()
        self.usb_watcher.stop()
        self.beacon_listener.stop()
        if self.wfd_host:
            log("正在关闭 Wi-Fi Direct 并发通道...")
            self.wfd_host.stop()
        cleaned = self.route_mgr.cleanup_all()
        if cleaned:
            log(f"已自动清理 {cleaned} 条临时 /32 防 VPN 路由。")

    def _protect_route_if_needed(self, target_ip: str) -> None:
        if not self.enable_vpn_route:
            return
        snap = get_network_snapshot()
        adapter = find_adapter_for_ip(snap, target_ip)
        if not adapter:
            return

        # 只要检测到活跃 VPN 或已启用路由保护，均为目标单一 IP 注入 /32 最高优先级直连路由
        if snap.active_vpns or is_admin():
            if snap.active_vpns:
                vpn_names = ", ".join(v.description for v in snap.active_vpns)
                log(f"[VPN保护] 检测到活跃 VPN ({vpn_names})，正在保护直连目标 {target_ip}...")
            ok, msg = self.route_mgr.ensure_direct_route(target_ip, adapter.if_index)
            log(f"[路由] {'✅ ' if ok else '⚠️ '}{msg}")

    def _prompt_phone(self, phone: DiscoveredPhone, respond) -> None:
        def _ask() -> None:
            with self._prompt_lock:
                num = f"，手机编号 {short_id(phone.device_id)}" if phone.source == "beacon" and phone.device_id else ""
                print(f"\n是否允许连接这台手机？ {phone.model or '未知型号'} ({phone.ip}){num}", flush=True)
                try:
                    ans = input("  y=允许  n=取消  b=拉黑 > ").strip().lower()
                except (EOFError, OSError):
                    ans = "n"
                respond({"y": ALLOW, "b": BLOCK}.get(ans, CANCEL))

        threading.Thread(target=_ask, daemon=True).start()

    def _handle_discovered_phone(self, phone: DiscoveredPhone) -> None:
        target = f"{phone.ip}:{phone.adb_port}"
        if not self.trust.authorize(phone):
            return
        with self._connect_lock:
            # 若伴侣 App 带了 Android 11+ 系统无线调试配对码，先配对
            if phone.pair_port and phone.pair_code:
                pair_key = f"{phone.ip}:{phone.pair_port}:{phone.pair_code}"
                if pair_key not in self._paired_targets:
                    self._protect_route_if_needed(phone.ip)
                    log(f"[无线配对] 收到配对信标，正在执行 adb pair {phone.ip}:{phone.pair_port}...")
                    ok, msg = self.adb.pair(phone.ip, phone.pair_port, phone.pair_code)
                    if ok:
                        self._paired_targets.add(pair_key)
                        log(f"[无线配对] ✅ 配对成功: {msg}")
                    else:
                        log(f"[无线配对] 配对失败: {msg}")

            if target in self._connected_targets and self.adb.is_connected(phone.ip, phone.adb_port):
                return

            self._protect_route_if_needed(phone.ip)

            label = f"{phone.model} " if phone.model else ""
            log(f"[发现设备] ({phone.source}) 正在连接 {label}{target} ...")
            ok, msg = self.adb.connect(phone.ip, phone.adb_port)
            if ok:
                self._connected_targets.add(target)
                log(f"[ADB已连接] ✅ {label}{target} ({msg})")
            else:
                log(f"[ADB连接失败] {target}: {msg}")

    def _start_background_services(self) -> None:
        if self.enable_usb_watch:
            self.usb_watcher.start()
            log(f"[USB监测] 已启动：插线 1 秒自动激活 adb tcpip {self.adb_port}。")
        self.beacon_listener.start()
        log("[信标监听] 已启动 UDP 37555 监听（兼容 DirectADB 伴侣 App 与零 App 兜底扫描）。")

    def run_hotspot_mode(self) -> int:
        self._start_background_services()
        log("[模式 B - 手机热点直连] 正在监测热点网关与手机调试端口... (按 Ctrl+C 退出)")

        last_hint = 0.0
        while not self._stop_event.is_set():
            snap = get_network_snapshot()
            detected = detect_hotspot_phone(snap, adb_port=self.adb_port)
            if detected:
                wlan, gw, port_open = detected
                if port_open:
                    self._handle_discovered_phone(
                        DiscoveredPhone(ip=gw, adb_port=self.adb_port, source="hotspot")
                    )
                else:
                    now = time.time()
                    if now - last_hint > 12.0:
                        log(
                            f"[模式 B] 已检测到手机热点网关 {gw} (SSID: {snap.wlan_ssid or wlan.name})，"
                            f"但 {gw}:{self.adb_port} 尚未开放。请插线 1 秒自动激活 tcpip {self.adb_port}，或在手机伴侣 App 中开启。"
                        )
                        last_hint = now
            self._stop_event.wait(2.5)
        return 0

    def run_wifidirect_mode(self, force_new: bool = False) -> int:
        self._start_background_services()
        snap = get_network_snapshot()
        existing_wfd = snap.active_wifidirect

        if not force_new and existing_wfd and existing_wfd.ipv4:
            log(
                f"[模式 A - Wi-Fi Direct 并发] 检测到已有活跃虚拟网卡 {existing_wfd.name} ({existing_wfd.ipv4})，"
                "自动复用现有通道（不改动你电脑当前网络配置）。"
            )
            print("\n" + "=" * 62)
            print(f"  DirectADB 已复用现有并发虚拟网卡通道 ({existing_wfd.ipv4})")
            print("  提示: 手机连入该并发热点后，工具将自动通过 UDP 37555 / ARP 发现并连接 ADB")
            print("=" * 62 + "\n", flush=True)
        else:
            log("[模式 A - Wi-Fi Direct 并发直连] 正在通过原生 WinRT 拉起并发通道（不断当前主 Wi-Fi）...")

            self.wfd_host = WiFiDirectHost(
                ssid=self.ssid,
                password=self.password,
                on_event=lambda e: (
                    log(f"[Wi-Fi Direct] {e.get('message') or e.get('status')}")
                    if e.get("type") in ("PEER_REQUEST", "STATUS", "ERROR")
                    else None
                ),
            )
            try:
                info = self.wfd_host.start()
            except Exception as exc:
                log(f"[Wi-Fi Direct] ❌ 启动失败: {exc}")
                return 1

            print("\n" + "=" * 62)
            print("  DirectADB Wi-Fi Direct 并发通道已就绪（主 Wi-Fi 保持不断网）")
            print(f"  SSID (热点名): {info.ssid}")
            print(f"  密码         : {info.password}")
            print(f"  Wi-Fi 二维码 : {info.wifi_qr_payload}")
            print("  提示: 手机在系统 Wi-Fi 列表或伴侣 App 中连接此 SSID 即可自动连上 ADB")
            print("=" * 62 + "\n", flush=True)

        while not self._stop_event.is_set():
            if self.wfd_host and not self.wfd_host.is_running():
                log("[Wi-Fi Direct] 通道已停止。")
                break

            snap = get_network_snapshot()
            wfd = snap.active_wifidirect
            if wfd and wfd.if_index:
                neighbors = get_arp_neighbors(wfd.if_index)
                for ip in neighbors:
                    if ip == wfd.ipv4:
                        continue
                    if probe_tcp_port(ip, self.adb_port, timeout=0.35):
                        self._handle_discovered_phone(
                            DiscoveredPhone(ip=ip, adb_port=self.adb_port, source="wifidirect-arp")
                        )
            self._stop_event.wait(2.5)
        return 0

    def run_auto_mode(self) -> int:
        snap = get_network_snapshot()
        detected = detect_hotspot_phone(snap, adb_port=self.adb_port)
        if detected:
            wlan, gw, port_open = detected
            log(
                f"[双模自适应] 检测到电脑当前已直连手机热点 (SSID: {snap.wlan_ssid or wlan.name}, 网关: {gw})，"
                "自动进入【模式 B：热点直连】！"
            )
            return self.run_hotspot_mode()

        log(
            f"[双模自适应] 当前连接的是普通 Wi-Fi (SSID: {snap.wlan_ssid or '未知'})，"
            "自动进入【模式 A：Wi-Fi Direct 并发直连】！"
        )
        return self.run_wifidirect_mode()

    def run_watch_usb_only(self) -> int:
        self.usb_watcher.start()
        log(f"[USB监测模式] 正在监听 USB 手机插入，插线 1 秒自动激活 adb tcpip {self.adb_port} (按 Ctrl+C 退出)...")
        while not self._stop_event.is_set():
            self._stop_event.wait(1.0)
        return 0


def cmd_status(adb_path: Optional[str]) -> int:
    print(f"DirectADB v{__version__} - 系统环境与网络诊断")
    print("-" * 60)
    print(f"管理员权限 : {'是 (可自动写入 /32 防 VPN 路由)' if is_admin() else '否 (如需自动写入防 VPN 路由请以管理员运行)'}")

    try:
        adb = AdbClient(adb_path)
        print(f"ADB 路径   : {adb.adb_path}")
        devices = adb.list_devices()
        if devices:
            print("已连接设备 :")
            for d in devices:
                kind = "TCP/无线" if d.is_tcp else "USB"
                print(f"  - [{kind}] {d.serial} ({d.state}) {d.model}")
        else:
            print("已连接设备 : 无")
    except Exception as exc:
        print(f"ADB 状态   : 异常 ({exc})")

    snap = get_network_snapshot()
    print(f"当前 Wi-Fi : {snap.wlan_ssid or '未连接'}")
    if snap.active_wlan:
        w = snap.active_wlan
        print(f"主无线网卡 : {w.name} | {w.description} | IP={w.ipv4} | 网关={w.gateway} | ifIndex={w.if_index}")
    if snap.active_wifidirect:
        d = snap.active_wifidirect
        print(f"Wi-Fi Direct: {d.name} | {d.description} | 速率={d.link_speed} | IP={d.ipv4 or '待分配'} | ifIndex={d.if_index}")
    else:
        print("Wi-Fi Direct: 虚拟网卡待拉起（运行 direct/auto 时自动激活）")

    if snap.active_vpns:
        print("活跃 VPN   :")
        for v in snap.active_vpns:
            print(f"  ⚠️  {v.name} | {v.description} (建议以管理员运行以自动注入 /32 直连路由)")
    else:
        print("活跃 VPN   : 未检测到处于连接状态的全局虚拟网卡 VPN")

    detected = detect_hotspot_phone(snap)
    if detected:
        _, gw, open_5555 = detected
        print(f"推荐模式   : 模式 B (手机热点直连, 网关 {gw}, 5555端口={'已开放' if open_5555 else '未开放'})")
    else:
        print("推荐模式   : 模式 A (Wi-Fi Direct 并发直连，不断当前 Wi-Fi)")
    print("-" * 60)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="direct-adb",
        description="DirectADB - Wi-Fi Direct 并发 + 手机热点直连 双模自适应无线 ADB 调试工具",
    )
    p.add_argument("--adb", help="手动指定 adb.exe 路径")
    p.add_argument("--port", type=int, default=DEFAULT_ADB_PORT, help=f"ADB TCP 端口 (默认 {DEFAULT_ADB_PORT})")
    p.add_argument("--ssid", default=DEFAULT_WFD_SSID, help=f"Wi-Fi Direct 热点名 (默认 {DEFAULT_WFD_SSID})")
    p.add_argument("--password", default=DEFAULT_WFD_PASS, help="Wi-Fi Direct 密码 (至少 8 位)")
    p.add_argument("--no-usb-watch", action="store_true", help="关闭后台 USB 插入自动激活 tcpip 5555")
    p.add_argument("--no-vpn-route", action="store_true", help="关闭自动 /32 防 VPN 路由保护")

    sub = p.add_subparsers(dest="command")
    sub.add_parser("auto", help="双模自适应（自动判断热点直连或 Wi-Fi Direct 并发）[默认]")
    sub.add_parser("direct", help="强制启动模式 A：Wi-Fi Direct 并发直连")
    sub.add_parser("hotspot", help="强制启动模式 B：手机热点直连")
    sub.add_parser("watch-usb", help="仅监听 USB 插入并自动执行 adb tcpip 5555")
    sub.add_parser("status", help="检查网卡、VPN、ADB 与推荐模式")

    p_fix = sub.add_parser("route-fix", help="手动为指定手机 IP 添加 /32 最高优先级直连路由")
    p_fix.add_argument("ip", help="手机直连 IP（如 192.168.137.42 或 192.168.43.1）")
    p_fix.add_argument("--if-index", type=int, default=0, help="手动指定网卡 InterfaceIndex（默认自动匹配）")

    sub.add_parser("route-clean", help="清理 DirectADB 添加的所有临时 /32 路由")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command or "auto"

    if cmd == "status":
        return cmd_status(args.adb)

    if cmd == "route-fix":
        mgr = VpnRouteManager()
        if_idx = args.if_index
        if not if_idx:
            snap = get_network_snapshot()
            adapter = find_adapter_for_ip(snap, args.ip)
            if_idx = adapter.if_index if adapter else 0
        ok, msg = mgr.ensure_direct_route(args.ip, if_idx)
        print(msg)
        return 0 if ok else 1

    if cmd == "route-clean":
        mgr = VpnRouteManager()
        n = mgr.cleanup_all()
        print(f"已清理 {n} 条临时 /32 路由。")
        return 0

    ctrl = DirectAdbController(
        adb_path=args.adb,
        adb_port=args.port,
        ssid=args.ssid,
        password=args.password,
        enable_usb_watch=not args.no_usb_watch,
        enable_vpn_route=not args.no_vpn_route,
    )

    def _on_sigint(_sig, _frame):
        print("\n收到退出信号，正在清理资源...", flush=True)
        ctrl.stop()

    signal.signal(signal.SIGINT, _on_sigint)
    signal.signal(signal.SIGTERM, _on_sigint)

    try:
        if cmd == "auto":
            return ctrl.run_auto_mode()
        if cmd == "direct":
            return ctrl.run_wifidirect_mode()
        if cmd == "hotspot":
            return ctrl.run_hotspot_mode()
        if cmd == "watch-usb":
            return ctrl.run_watch_usb_only()
        parser.print_help()
        return 1
    finally:
        ctrl.stop()
