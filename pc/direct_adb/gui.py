"""无线ADB 桌面端（现代卡片美化版）：一键连接 + 已连接徽章图标 + 高级控制 + 自动去重设备列表。"""

from __future__ import annotations

import ctypes
import json
import platform
import socket
import sys
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Callable, Dict, Optional

from . import DEFAULT_ADB_PORT, DEFAULT_WFD_PASS, DEFAULT_WFD_SSID, __version__
from .adb import AdbClient, AdbDevice, DeviceIpIndex
from .discovery import DiscoveredPhone, UdpBeaconListener
from .net_share import PcNetworkSharer
from .network import (
    detect_hotspot_phone,
    find_adapter_for_ip,
    get_arp_neighbors,
    get_mobile_hotspot_state,
    get_network_snapshot,
    probe_tcp_port,
    sweep_subnet,
)
from .qr_dialog import WifiQrDialog
from .scrcpy import find_scrcpy, launch_scrcpy
from .trust import CANCEL, TrustGate
from .trust_dialog import ConfirmPhoneDialog, TrustListDialog
from .updater import GITHUB_RELEASES_PAGE, fetch_latest_release, is_newer_version
from .usb_watcher import UsbAutoActivator
from .vpn_route import VpnRouteManager, cleanup_leftover_ics, deprioritize_wifidirect_adapters, enable_wfd_adapters, is_admin, release_stuck_group
from . import winnet
from .wifidirect import WiFiDirectHost, find_wfd_host_exe

HISTORY_FILE = Path.home() / ".direct_adb_history.json"
HISTORY_MAX = 12  # Wi-Fi Direct 每次分配随机地址，历史只留最近几条，否则逐个探测会越来越慢
OFFLINE_GRACE_SEC = 15.0  # 设备掉成 offline 后先留给 adb 自带的重连，超时再断开
HEALTH_INTERVAL_SEC = 8.0
HEALTH_PING_TIMEOUT_SEC = 5.0
HEALTH_MAX_FAILS = 3
HEALTH_HARD_FAILS = 12  # 即使网卡还有流量，连续这么多次没回应也判定断线
HEALTH_BUSY_BYTES = 64 * 1024  # 两次检测之间收到这么多数据，说明链路活着，只是 adb 正忙
WFD_RETRY_DELAYS = (5.0, 10.0, 20.0, 40.0)  # 副卡启动失败后的重试间隔，用完即停
WFD_PROBE_WINDOW_SEC = 25.0
WFD_REBUILD_VERIFY_SEC = 30.0  # 热点关闭重建副卡组后，等这么久没有手机接入就再重建一次
WFD_REBUILD_MAX_RETRIES = 2

BG_CANVAS = "#F1F5F9"
BG_CARD = "#FFFFFF"
BORDER_COLOR = "#E2E8F0"
TEXT_PRIMARY = "#0F172A"
TEXT_MUTED = "#64748B"
ACCENT_BLUE = "#0E74CC"
ACCENT_BLUE_HOVER = "#0B5EA8"
ACCENT_RED = "#DC2626"
ACCENT_RED_HOVER = "#B91C1C"
BADGE_GREEN_BG = "#DCFCE7"
BADGE_GREEN_FG = "#15803D"
BADGE_GRAY_BG = "#F1F5F9"
BADGE_GRAY_FG = "#64748B"


class DirectAdbApp(tk.Tk):
    def __init__(self) -> None:
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("io.github.yytw21.directadb")
        except Exception:
            pass
        super().__init__()
        self.title(f"无线ADB v{__version__}")
        self.geometry("940x680")
        self.minsize(860, 620)
        self.configure(bg=BG_CANVAS)

        icon_base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
        icon_path = icon_base / "assets" / "wireless-adb.ico"
        if icon_path.is_file():
            try:
                self.iconbitmap(str(icon_path))
            except Exception:
                pass

        self.adb: Optional[AdbClient] = None
        self.route_mgr = VpnRouteManager()
        self.net_sharer = PcNetworkSharer(on_log=self._noop_log)
        self.usb_watcher: Optional[UsbAutoActivator] = None
        self.beacon_listener: Optional[UdpBeaconListener] = None
        self.wfd_host: Optional[WiFiDirectHost] = None

        self._running = False
        self._worker_stop = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._connect_lock = threading.Lock()
        self._connected_targets: set[str] = set()
        self._paired_targets: set[str] = set()
        self._last_ip_attempt: Dict[str, float] = {}
        self._devices_cache: list[AdbDevice] = []
        self._device_ips = DeviceIpIndex()
        self._refresh_in_progress = False
        self._history: Dict[str, int] = self._load_history()
        self._offline_since: Dict[str, float] = {}
        self._health_fails: Dict[str, int] = {}
        self._wfd_probe_until = 0.0
        self._wfd_probe_lock = threading.Lock()
        self._health_thread: Optional[threading.Thread] = None
        self._wfd_last_connected = 0.0
        self._wfd_reset = threading.Event()
        self._hotspot_check = threading.Event()
        self._stopping = False
        self._closing = False

        self.var_mode_status = tk.StringVar(value="待机中 · 点击左侧按钮一键连接手机")
        self.var_net_status = tk.StringVar(value="正在检测网卡...")
        self.var_vpn_status = tk.StringVar(value="检测中...")
        self.var_wfd_info = tk.StringVar(value="Wi-Fi Direct 并发通道: 未启动")
        self.var_footer_hint = tk.StringVar(value="支持 Wi-Fi Direct 5GHz 并发、手机热点直连与全流量网络共享")

        self.var_usb_watch = tk.BooleanVar(value=True)
        self.var_auto_net_share = tk.BooleanVar(value=False)  # 默认关闭，避免无线动态调试端口被 VPN 踢断导致跳端口
        self.var_vpn_protect = tk.BooleanVar(value=False)
        self.var_reuse_wfd = tk.BooleanVar(value=False)  # 默认始终由 wfd-host.exe 保活 Wi-Fi Direct 监听，避免复用旧会话掉线
        self.var_ssid = tk.StringVar(value=DEFAULT_WFD_SSID)
        self.var_pass = tk.StringVar(value=DEFAULT_WFD_PASS)
        self.trust = TrustGate(on_prompt=self._prompt_phone)
        self._confirm_dialogs: list[ConfirmPhoneDialog] = []
        self._hardware_ids: Dict[tuple[str, str], str] = {}
        self.var_port = tk.StringVar(value=str(DEFAULT_ADB_PORT))
        self.var_manual_addr = tk.StringVar(value="")

        self._build_ui()
        self._init_adb()
        self.after(400, self._refresh_devices_periodic)
        self.after(300, self.refresh_network_status)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    @staticmethod
    def _noop_log(_msg: str) -> None:
        pass

    def _set_hint(self, msg: str) -> None:
        self.after(0, lambda: self.var_footer_hint.set(msg))

    def _load_history(self) -> Dict[str, int]:
        if HISTORY_FILE.is_file():
            try:
                data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    items = [(str(k), int(v)) for k, v in data.items()]
                    return dict(items[-HISTORY_MAX:])
            except Exception:
                pass
        return {}

    def _save_history(self, ip: str, port: int) -> None:
        self._history.pop(ip, None)
        self._history[ip] = port
        while len(self._history) > HISTORY_MAX:
            self._history.pop(next(iter(self._history)))
        try:
            HISTORY_FILE.write_text(json.dumps(self._history, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _make_card(self, parent: tk.Misc, title: str = "") -> tk.Frame:
        outer = tk.Frame(parent, bg=BG_CARD, highlightthickness=1, highlightbackground=BORDER_COLOR)
        outer.pack(fill="x", padx=16, pady=(0, 10))
        inner = tk.Frame(outer, bg=BG_CARD, padx=16, pady=12)
        inner.pack(fill="both", expand=True)
        if title:
            tk.Label(
                inner,
                text=title,
                font=("Microsoft YaHei UI", 9, "bold"),
                fg=TEXT_MUTED,
                bg=BG_CARD,
                anchor="w",
            ).pack(fill="x", pady=(0, 8))
        return inner

    def _build_ui(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("vista")
        except Exception:
            pass

        style.configure("TFrame", background=BG_CARD)
        style.configure("TLabel", background=BG_CARD, foreground=TEXT_PRIMARY, font=("Microsoft YaHei UI", 9))
        style.configure("TCheckbutton", background=BG_CARD, foreground=TEXT_PRIMARY, font=("Microsoft YaHei UI", 9))
        style.configure(
            "Treeview",
            font=("Microsoft YaHei UI", 9),
            rowheight=32,
            background=BG_CARD,
            fieldbackground=BG_CARD,
            borderwidth=0,
        )
        style.configure(
            "Treeview.Heading",
            font=("Microsoft YaHei UI", 9, "bold"),
            foreground="#334155",
            padding=(6, 6),
        )
        style.map("Treeview", background=[("selected", "#E0F2FE")], foreground=[("selected", "#0F172A")])

        # 顶部 Hero 卡片（一键连接 + 已连接绿色徽章图标）
        hero_outer = tk.Frame(self, bg=BG_CARD, highlightthickness=1, highlightbackground=BORDER_COLOR)
        hero_outer.pack(fill="x", padx=16, pady=(14, 10))
        hero = tk.Frame(hero_outer, bg=BG_CARD, padx=18, pady=14)
        hero.pack(fill="x")

        self.btn_oneclick = tk.Button(
            hero,
            text="⚡ 一键启动并发直连",
            font=("Microsoft YaHei UI", 12, "bold"),
            fg="#FFFFFF",
            bg=ACCENT_BLUE,
            activebackground=ACCENT_BLUE_HOVER,
            activeforeground="#FFFFFF",
            relief="flat",
            cursor="hand2",
            padx=24,
            pady=10,
            command=self.toggle_oneclick,
        )
        self.btn_oneclick.pack(side="left")

        # 连接成功后显示的绿色徽章图标（未连接时隐藏）
        self.lbl_conn_badge = tk.Label(
            hero,
            text="✅ 已连接",
            font=("Microsoft YaHei UI", 10, "bold"),
            fg=BADGE_GREEN_FG,
            bg=BADGE_GREEN_BG,
            padx=12,
            pady=6,
        )

        info_box = tk.Frame(hero, bg=BG_CARD)
        info_box.pack(side="left", fill="x", expand=True, padx=(16, 0))
        tk.Label(
            info_box,
            textvariable=self.var_mode_status,
            font=("Microsoft YaHei UI", 10, "bold"),
            fg=TEXT_PRIMARY,
            bg=BG_CARD,
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            info_box,
            textvariable=self.var_footer_hint,
            font=("Microsoft YaHei UI", 8),
            fg=TEXT_MUTED,
            bg=BG_CARD,
            anchor="w",
        ).pack(fill="x", pady=(2, 0))

        self.btn_version = ttk.Button(hero, text=f"v{__version__}", width=8, command=self.action_check_update)
        self.btn_version.pack(side="right", padx=(8, 0))
        ttk.Button(hero, text="🔄 刷新连接状态", command=self.action_refresh_all_status).pack(side="right", padx=(10, 0))

        # 卡片 1：网络与运行状态
        net_card = self._make_card(self, "网络与运行状态")
        net_grid = tk.Frame(net_card, bg=BG_CARD)
        net_grid.pack(fill="x")
        tk.Label(net_grid, textvariable=self.var_net_status, font=("Microsoft YaHei UI", 9), fg=TEXT_PRIMARY, bg=BG_CARD, anchor="w").grid(
            row=0, column=0, sticky="w"
        )
        tk.Label(net_grid, textvariable=self.var_vpn_status, font=("Microsoft YaHei UI", 8), fg=TEXT_MUTED, bg=BG_CARD, anchor="w").grid(
            row=1, column=0, sticky="w", pady=(2, 0)
        )
        tk.Label(net_grid, textvariable=self.var_wfd_info, font=("Microsoft YaHei UI", 9, "bold"), fg="#0B6E4F", bg=BG_CARD, anchor="w").grid(
            row=2, column=0, sticky="w", pady=(3, 0)
        )
        ttk.Button(net_grid, text="🔄 刷新网络状态", command=self.refresh_network_status).grid(
            row=0, column=1, rowspan=2, sticky="e", padx=(12, 0)
        )
        net_grid.columnconfigure(0, weight=1)

        # 卡片 2：双模连接与高级控制
        ctrl = self._make_card(self, "双模连接与高级控制")

        row1 = tk.Frame(ctrl, bg=BG_CARD)
        row1.pack(fill="x")
        self.btn_auto = ttk.Button(row1, text="▶ 双模自适应", command=lambda: self.start_service("auto"))
        self.btn_auto.pack(side="left", padx=(0, 6))
        self.btn_direct = ttk.Button(row1, text="📡 Wi-Fi Direct 并发", command=lambda: self.start_service("direct"))
        self.btn_direct.pack(side="left", padx=(0, 6))
        self.btn_hotspot = ttk.Button(row1, text="📱 手机热点直连", command=lambda: self.start_service("hotspot"))
        self.btn_hotspot.pack(side="left", padx=(0, 6))
        self.btn_stop = ttk.Button(row1, text="■ 停止服务", command=self.stop_service, state="disabled")
        self.btn_stop.pack(side="left", padx=(0, 14))

        ttk.Checkbutton(
            row1,
            text="🌐 共享电脑网络 (仅建议USB/5555)",
            variable=self.var_auto_net_share,
            command=self._toggle_auto_net_share,
        ).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(
            row1,
            text="USB 自动激活 5555",
            variable=self.var_usb_watch,
            command=self._toggle_usb_watch,
        ).pack(side="left")

        row2 = tk.Frame(ctrl, bg=BG_CARD)
        row2.pack(fill="x", pady=(8, 0))
        ttk.Label(row2, text="SSID:").pack(side="left")
        ttk.Entry(row2, textvariable=self.var_ssid, width=21).pack(side="left", padx=(4, 10))
        ttk.Label(row2, text="密码:").pack(side="left")
        ttk.Entry(row2, textvariable=self.var_pass, width=13).pack(side="left", padx=(4, 10))
        ttk.Label(row2, text="端口:").pack(side="left")
        ttk.Entry(row2, textvariable=self.var_port, width=6).pack(side="left", padx=(4, 10))
        ttk.Checkbutton(row2, text="复用已有虚拟网卡", variable=self.var_reuse_wfd).pack(side="left", padx=(0, 8))
        ttk.Button(row2, text="♻️ 重置副卡配对", command=self.action_reset_pairing).pack(side="left")
        ttk.Checkbutton(row2, text="防 VPN /32 路由", variable=self.var_vpn_protect).pack(side="left")

        row3 = tk.Frame(ctrl, bg=BG_CARD)
        row3.pack(fill="x", pady=(8, 0))
        ttk.Label(row3, text="手动直连 (IP:端口):").pack(side="left")
        ttk.Entry(row3, textvariable=self.var_manual_addr, width=26).pack(side="left", padx=(6, 6))
        ttk.Button(row3, text="立即连接", command=self.action_manual_connect).pack(side="left", padx=(0, 12))
        ttk.Button(row3, text="📷 显示扫码连接二维码", command=self.action_show_qr).pack(side="left", padx=(0, 8))
        ttk.Button(row3, text="🛡 信任/黑名单", command=lambda: TrustListDialog(self, self.trust, self._disconnect_blocked)).pack(side="left")

        # 卡片 3：已连接设备
        dev_outer = tk.Frame(self, bg=BG_CARD, highlightthickness=1, highlightbackground=BORDER_COLOR)
        dev_outer.pack(fill="both", expand=True, padx=16, pady=(0, 14))
        dev_card = tk.Frame(dev_outer, bg=BG_CARD, padx=16, pady=12)
        dev_card.pack(fill="both", expand=True)

        tk.Label(
            dev_card,
            text="已连接设备",
            font=("Microsoft YaHei UI", 9, "bold"),
            fg=TEXT_MUTED,
            bg=BG_CARD,
            anchor="w",
        ).pack(fill="x", pady=(0, 8))

        cols = ("type", "serial", "model", "state")
        self.tree = ttk.Treeview(dev_card, columns=cols, show="headings", height=4)
        self.tree.heading("type", text="连接方式")
        self.tree.heading("serial", text="序列号 / IP:端口")
        self.tree.heading("model", text="设备型号")
        self.tree.heading("state", text="状态")
        self.tree.column("type", width=100, anchor="center")
        self.tree.column("serial", width=240)
        self.tree.column("model", width=220)
        self.tree.column("state", width=180, anchor="center")

        dev_btns = tk.Frame(dev_card, bg=BG_CARD)
        dev_btns.pack(side="bottom", fill="x", pady=(10, 0))
        self.tree.pack(side="top", fill="both", expand=True)
        ttk.Button(dev_btns, text="📺 一键 scrcpy 投屏", command=self.action_scrcpy).pack(side="left", padx=(0, 6))
        ttk.Button(dev_btns, text="⚡ 激活 tcpip 5555", command=self.action_tcpip).pack(side="left", padx=(0, 6))
        ttk.Button(dev_btns, text="🔌 断开选中设备", command=self.action_disconnect).pack(side="left", padx=(0, 6))
        ttk.Button(dev_btns, text="🔄 刷新设备", command=self.refresh_devices).pack(side="left")

        scrcpy_ok = find_scrcpy()
        wfd_ok = find_wfd_host_exe()
        tk.Label(
            dev_btns,
            text=f"wfd-host: {'就绪' if wfd_ok else '回退PS'}  |  scrcpy: {'就绪' if scrcpy_ok else '未安装'}",
            font=("Microsoft YaHei UI", 8),
            fg=TEXT_MUTED,
            bg=BG_CARD,
        ).pack(side="right")

    def _init_adb(self) -> None:
        try:
            self.adb = AdbClient()
            self._toggle_usb_watch()
        except Exception as exc:
            self._set_hint(f"❌ 未找到 adb.exe: {exc}")

    def _toggle_usb_watch(self) -> None:
        if not self.adb:
            return
        if self.var_usb_watch.get():
            if not self.usb_watcher:
                self.usb_watcher = UsbAutoActivator(self.adb, port=self._get_port(), on_log=self._set_hint)
            self.usb_watcher.start()
        elif self.usb_watcher:
            self.usb_watcher.stop()

    def _toggle_auto_net_share(self) -> None:
        if not self.adb:
            return
        enabled = self.var_auto_net_share.get()

        def _task() -> None:
            assert self.adb is not None
            if enabled:
                for d in self._devices_cache:
                    if d.is_tcp and d.state == "device" and d.serial not in self.net_sharer.shared_serials:
                        self.net_sharer.enable_for_device(self.adb, d.serial)
                self._set_hint("🌐 已开启电脑全流量网络共享")
            else:
                for s in list(self.net_sharer.shared_serials):
                    self.net_sharer.disable_for_device(self.adb, s)
                self._set_hint("已关闭电脑网络共享")
            self.refresh_devices()

        threading.Thread(target=_task, daemon=True).start()

    def _get_port(self) -> int:
        try:
            return int(self.var_port.get().strip())
        except ValueError:
            return DEFAULT_ADB_PORT

    def _check_ip_connected(self, ip: str) -> tuple[bool, bool]:
        for d in self._devices_cache:
            if d.state == "device" and self._device_ips.matches(d, ip):
                return True, (d.serial in self.net_sharer.shared_serials)
        return False, False

    def refresh_network_status(self) -> None:
        def _task() -> None:
            snap = get_network_snapshot()
            wlan = snap.active_wlan
            wfd = snap.active_wifidirect
            wlan_str = f"主 Wi-Fi: {wlan.name} ({wlan.ipv4})" if wlan else "主 Wi-Fi: 未连接"
            wfd_str = (
                f"   |   Wi-Fi Direct 虚拟网卡: {wfd.ipv4 or '已就绪'} ({wfd.link_speed})"
                if wfd
                else "   |   Wi-Fi Direct 虚拟网卡: 待启动"
            )
            vpn_str = (
                "⚠️ 检测到活跃 VPN: " + ", ".join(v.description for v in snap.active_vpns)
                if snap.active_vpns
                else f"VPN 状态: 正常   |   管理员权限: {'是' if is_admin() else '否'}"
            )
            self.after(0, lambda: self.var_net_status.set(wlan_str + wfd_str))
            self.after(0, lambda: self.var_vpn_status.set(vpn_str))

        threading.Thread(target=_task, daemon=True).start()

    def _get_hardware_id(self, d: AdbDevice) -> str:
        assert self.adb is not None
        key = (d.serial, d.transport_id)
        if key not in self._hardware_ids:
            code, out, _ = self.adb.run(["-s", d.serial, "shell", "getprop", "ro.serialno"], timeout=4.0)
            if code != 0 or not out or out.lower() == "unknown":
                return ""  # 取不到就不去重，也不缓存，下次再试
            self._hardware_ids[key] = out
        return self._hardware_ids[key]

    def _deduplicate_and_clean_devices(self, devs: list[AdbDevice]) -> list[AdbDevice]:
        assert self.adb is not None
        cleaned: list[AdbDevice] = []
        seen_hardware: set[str] = set()

        def _tid(d: AdbDevice) -> int:
            return int(d.transport_id) if d.transport_id.isdigit() else 0

        now = time.monotonic()
        live = {d.serial for d in devs}
        for gone in [s for s in self._offline_since if s not in live]:
            self._offline_since.pop(gone, None)
        for d in sorted(devs, key=_tid, reverse=True):
            if d.is_tcp and d.state == "offline":
                # 先给 adb 自带的掉线重连一点时间；信号抖一下就 disconnect 反而会把它彻底断掉
                first = self._offline_since.setdefault(d.serial, now)
                if now - first < OFFLINE_GRACE_SEC:
                    cleaned.append(d)
                    continue
                self._offline_since.pop(d.serial, None)
                self.adb.disconnect(d.serial)
                self._connected_targets.discard(d.serial)
                self._forget_attempt(d.serial)
                continue
            self._offline_since.pop(d.serial, None)
            if d.is_tcp and d.state == "device":
                # 按硬件序列号去重：同一台手机的重复通道才断开，两台同型号手机可以并存
                hw_id = self._get_hardware_id(d)
                if hw_id and hw_id in seen_hardware:
                    self.adb.disconnect(d.serial)
                    self._connected_targets.discard(d.serial)
                    continue
                if hw_id:
                    seen_hardware.add(hw_id)
            cleaned.append(d)
        self._device_ips.update(self.adb, cleaned)

        if self.var_auto_net_share.get():
            for d in cleaned:
                if d.is_tcp and d.state == "device":
                    if d.serial not in self.net_sharer.shared_serials:
                        ok, msg = self.net_sharer.enable_for_device(self.adb, d.serial)
                        if ok:
                            self._set_hint(f"🌐 {msg}")
                    else:
                        # 无线闪断重连后自动无感补建 adb reverse tcp:31416，防止 gnirehtet 假死断网
                        self.net_sharer.ensure_tunnel_alive(self.adb, d.serial)

        return cleaned

    def _forget_attempt(self, serial: str) -> None:
        """断开后清掉该地址的 15 秒重试节流，让信标/扫描能立刻重新连。"""
        host = serial.rpartition(":")[0]
        if host:
            self._last_ip_attempt.pop(host, None)

    def refresh_devices(self) -> None:
        if not self.adb or self._refresh_in_progress:
            return
        self._refresh_in_progress = True

        def _task() -> None:
            try:
                raw_devs = self.adb.list_devices()
                devs = self._deduplicate_and_clean_devices(raw_devs)
                self.after(0, lambda: self._render_devices(devs))
            finally:
                self._refresh_in_progress = False

        threading.Thread(target=_task, daemon=True).start()

    def _refresh_devices_periodic(self) -> None:
        self.refresh_devices()
        self.after(2500, self._refresh_devices_periodic)

    def _render_devices(self, devs: list[AdbDevice]) -> None:
        selected = self.tree.selection()
        selected_serial = self.tree.item(selected[0], "values")[1] if selected else None

        self._devices_cache = devs
        for item in self.tree.get_children():
            self.tree.delete(item)

        online_count = 0
        state_map = {"device": "✅ 已连接", "offline": "❌ 已断开", "unauthorized": "⚠️ 待授权"}
        for d in devs:
            kind = "无线 TCP" if d.is_tcp else "USB 有线"
            if d.state == "device":
                online_count += 1
            display_state = state_map.get(d.state, f"❌ {d.state}")
            if d.serial in self.net_sharer.shared_serials and d.state == "device":
                display_state = "✅ 已连接 · 🌐共享中"
            iid = self.tree.insert("", "end", values=(kind, d.serial, d.model or "-", display_state))
            if selected_serial and d.serial == selected_serial:
                self.tree.selection_set(iid)

        # 连接上后在一键连接按钮旁显示醒目的绿色「✅ 已连接」徽章图标
        if online_count > 0:
            self.lbl_conn_badge.configure(text=f"✅ 已连接 ({online_count}台)")
            if not self.lbl_conn_badge.winfo_ismapped():
                self.lbl_conn_badge.pack(side="left", padx=(10, 0), after=self.btn_oneclick)
            self.var_mode_status.set(f"当前已连接 {online_count} 台手机，调试通道稳定在线")
        else:
            if self.lbl_conn_badge.winfo_ismapped():
                self.lbl_conn_badge.pack_forget()
            if self._running:
                self.var_mode_status.set("🔍 正在自动搜寻手机（当前 0 台在线）...")
            else:
                self.var_mode_status.set("待机中 · 点击左侧按钮一键连接手机")

    def _get_selected_device(self) -> Optional[AdbDevice]:
        sel = self.tree.selection()
        if not sel:
            if len(self._devices_cache) == 1:
                return self._devices_cache[0]
            messagebox.showinfo("提示", "请先在列表中选中一台设备。")
            return None
        serial = self.tree.item(sel[0], "values")[1]
        for d in self._devices_cache:
            if d.serial == serial:
                return d
        return None

    def action_refresh_all_status(self) -> None:
        """一键刷新全部连接状态：重检网卡、刷新设备列表。"""
        self._set_hint("🔄 正在刷新连接状态...")
        self.refresh_network_status()

        def _task() -> None:
            self.refresh_devices()
            self._set_hint("✅ 连接状态已刷新")

        threading.Thread(target=_task, daemon=True).start()

    def action_show_qr(self, ssid: Optional[str] = None, password: Optional[str] = None, note: str = "") -> None:
        live = self.wfd_host.info.ssid if self.wfd_host and self.wfd_host.info else ""
        s = (ssid or live or self.var_ssid.get()).strip() or DEFAULT_WFD_SSID
        p = (password or self.var_pass.get()).strip() or DEFAULT_WFD_PASS
        if not s.startswith("DIRECT-"):
            s = f"DIRECT-DA-{s}"
        try:
            WifiQrDialog(self, ssid=s, password=p, note=note)
        except Exception as exc:
            messagebox.showerror("二维码生成失败", str(exc))

    def action_scrcpy(self) -> None:
        dev = self._get_selected_device()
        if not dev:
            return
        ok, msg = launch_scrcpy(dev.serial, title=dev.model or dev.serial)
        self._set_hint(msg)
        if not ok:
            messagebox.showwarning("未找到 scrcpy", msg)

    def action_tcpip(self) -> None:
        dev = self._get_selected_device()
        if not dev or not self.adb:
            return
        port = self._get_port()

        def _task() -> None:
            ok, msg = self.adb.enable_tcpip(dev.serial, port)
            self._set_hint(f"{'✅ ' if ok else '❌ '}{dev.serial} -> tcpip {port}: {msg}")

        threading.Thread(target=_task, daemon=True).start()

    def action_disconnect(self) -> None:
        dev = self._get_selected_device()
        if not dev or not self.adb:
            return
        if not dev.is_tcp:
            messagebox.showinfo("提示", "USB 设备直接拔线即可。")
            return

        def _task() -> None:
            if dev.serial in self.net_sharer.shared_serials:
                self.net_sharer.disable_for_device(self.adb, dev.serial)
            self.adb.disconnect(dev.serial)
            self._connected_targets.discard(dev.serial)
            self._set_hint(f"已断开 {dev.serial}")
            self.refresh_devices()

        threading.Thread(target=_task, daemon=True).start()

    def action_manual_connect(self) -> None:
        raw = self.var_manual_addr.get().strip().replace("：", ":")
        if not raw:
            return
        if ":" in raw:
            ip, p_str = raw.rsplit(":", 1)
            port = int(p_str) if p_str.isdigit() else self._get_port()
        else:
            ip, port = raw, self._get_port()
        threading.Thread(
            target=self._handle_discovered_phone,
            args=(DiscoveredPhone(ip=ip, adb_port=port, source="手动直连"),),
            daemon=True,
        ).start()

    def _check_blocked(self, device_id: str, ip: str) -> bool:
        if not self.trust.is_blocked(device_id, ip):
            return False
        if any(self._device_ips.matches(d, ip) for d in self._devices_cache):
            self._disconnect_blocked(device_id, ip)
        return True

    def _disconnect_blocked(self, key: str, label: str) -> None:
        """拉黑时若该手机正连着，立即断开。"""
        ip = self.trust.current_ip(key) or label.rpartition("(")[2].rstrip(")")

        def _task() -> None:
            for d in list(self._devices_cache):
                if self.adb and self._device_ips.matches(d, ip):
                    self.adb.disconnect(d.serial)
            self.refresh_devices()

        threading.Thread(target=_task, daemon=True).start()

    def _prompt_phone(self, phone: DiscoveredPhone, respond) -> None:
        def _show() -> None:
            dlg = ConfirmPhoneDialog(self, phone, respond)
            self._confirm_dialogs = [d for d in self._confirm_dialogs if d.winfo_exists()] + [dlg]

        self._set_hint(f"📱 {phone.model or phone.ip} 请求连接，请在弹窗中确认")
        self.after(0, _show)

    def _handle_discovered_phone(self, phone: DiscoveredPhone) -> None:
        if not self.adb:
            return
        target = f"{phone.ip}:{phone.adb_port}"
        with self._connect_lock:
            for d in self._devices_cache:
                if d.state == "device" and self._device_ips.matches(d, phone.ip):
                    return

            # 手动输入地址本身就是用户的明确选择，其余来源都要先确认
            if phone.source != "手动直连" and not self.trust.authorize(phone):
                return

            now = time.time()
            if phone.source != "手动直连":
                if now - self._last_ip_attempt.get(phone.ip, 0.0) < 15.0:
                    return
            self._last_ip_attempt[phone.ip] = now

            if phone.pair_port and phone.pair_code:
                pair_key = f"{phone.ip}:{phone.pair_port}:{phone.pair_code}"
                if pair_key not in self._paired_targets:
                    ok, _ = self.adb.pair(phone.ip, phone.pair_port, phone.pair_code)
                    if ok:
                        self._paired_targets.add(pair_key)

            if self.var_vpn_protect.get():
                snap = get_network_snapshot()
                adapter = find_adapter_for_ip(snap, phone.ip)
                if adapter:
                    self.route_mgr.ensure_direct_route(phone.ip, adapter.if_index)

            ok, _ = self.adb.connect(phone.ip, phone.adb_port)
            if ok:
                self._connected_targets.add(target)
                self._save_history(phone.ip, phone.adb_port)
                if self.var_auto_net_share.get():
                    self.net_sharer.enable_for_device(self.adb, target)
                if phone.ip.startswith("192.168.137."):
                    self._push_direct_ack(phone.ip, target in self.net_sharer.shared_serials)
                self._set_hint(f"✅ 已连接 {phone.model or target}")
                self.refresh_devices()

    def toggle_oneclick(self) -> None:
        if self._running:
            self.stop_service()
        else:
            self.start_service("direct")

    def start_service(self, mode: str) -> None:
        if self._stopping or self._closing:
            return
        if self._worker_thread and self._worker_thread.is_alive():
            return
        if not self.adb:
            messagebox.showerror("错误", "未找到 adb.exe，无法启动服务。")
            return

        self._running = True
        self._worker_stop.clear()
        self.trust.reset_session()
        for b in (self.btn_auto, self.btn_direct, self.btn_hotspot):
            b.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.btn_oneclick.configure(text="■ 停止连接", bg=ACCENT_RED, activebackground=ACCENT_RED_HOVER)

        self.beacon_listener = UdpBeaconListener(
            on_discovered=self._handle_discovered_phone,
            is_ip_connected=self._check_ip_connected,
            on_log=self._noop_log,
            pc_id=self.trust.pc_id,
            is_blocked=self._check_blocked,
        )
        self.beacon_listener.start()

        self._worker_thread = threading.Thread(target=self._run_worker, args=(mode,), daemon=True)
        self._worker_thread.start()
        if not (self._health_thread and self._health_thread.is_alive()):
            self._health_thread = threading.Thread(target=self._health_loop, name="adb-health", daemon=True)
            self._health_thread.start()

    def _run_worker(self, mode: str) -> None:
        try:
            self._run_worker_inner(mode)
        except Exception as exc:
            self._set_hint(f"⚠️ 后台服务异常: {exc}")
            self._on_wfd_event({"type": "WORKER_ERROR", "message": str(exc)})
            self.after(0, self._reset_buttons)

    def _run_worker_inner(self, mode: str) -> None:
        assert self.adb is not None
        port = self._get_port()
        snap = get_network_snapshot()

        if mode == "oneclick":
            self._set_hint("正在自动监听手机信标 + mDNS 无线调试 + 热点/并发网卡（不改电脑网络）")
            for ip, hport in list(self._history.items()):
                if self._worker_stop.is_set():
                    break
                if probe_tcp_port(ip, hport, timeout=0.3):
                    self._handle_discovered_phone(DiscoveredPhone(ip=ip, adb_port=hport, source="历史记忆"))

            while not self._worker_stop.is_set():
                for ip, mport, name in self.adb.mdns_services():
                    if self._worker_stop.is_set():
                        break
                    self._handle_discovered_phone(DiscoveredPhone(ip=ip, adb_port=mport, source="mDNS无线调试", device_id=f"mdns:{name}"))

                cur = get_network_snapshot()
                det = detect_hotspot_phone(cur, adb_port=port)
                if det and det[2]:
                    self._handle_discovered_phone(DiscoveredPhone(ip=det[1], adb_port=port, source="热点直连"))

                wfd = cur.active_wifidirect
                if wfd and wfd.if_index:
                    for ip in get_arp_neighbors(wfd.if_index):
                        if ip == wfd.ipv4 or self._worker_stop.is_set() or self._check_ip_connected(ip)[0]:
                            continue
                        if probe_tcp_port(ip, port, timeout=0.3):
                            self._handle_discovered_phone(DiscoveredPhone(ip=ip, adb_port=port, source="并发直连"))
                        hp = self._history.get(ip)
                        if hp and hp != port and probe_tcp_port(ip, hp, timeout=0.25):
                            self._handle_discovered_phone(DiscoveredPhone(ip=ip, adb_port=hp, source="并发直连"))
                self._worker_stop.wait(2.0)

            self.after(0, self._reset_buttons)
            return

        actual_mode = ("hotspot" if detect_hotspot_phone(snap, adb_port=port) else "direct") if mode == "auto" else mode

        if actual_mode == "hotspot":
            self.after(0, lambda: self.var_wfd_info.set("Wi-Fi Direct: 已跳过（手机热点直连模式）"))
            while not self._worker_stop.is_set():
                cur = get_network_snapshot()
                wlan = cur.active_wlan
                if not (wlan and wlan.gateway and self._check_ip_connected(wlan.gateway)[0]):
                    det = detect_hotspot_phone(cur, adb_port=port)
                    if det and det[2]:
                        self._handle_discovered_phone(DiscoveredPhone(ip=det[1], adb_port=port, source="hotspot"))
                for ip, mport, name in self.adb.mdns_services():
                    self._handle_discovered_phone(DiscoveredPhone(ip=ip, adb_port=mport, source="mDNS无线调试", device_id=f"mdns:{name}"))
                self._worker_stop.wait(2.5)
        else:
            existing_wfd = snap.active_wifidirect
            if self.var_reuse_wfd.get() and existing_wfd and existing_wfd.ipv4:
                self.after(0, lambda: self.var_wfd_info.set(f"Wi-Fi Direct: 复用现有通道 {existing_wfd.ipv4}"))
            else:
                self.wfd_host = WiFiDirectHost(
                    ssid=self.var_ssid.get().strip() or DEFAULT_WFD_SSID,
                    password=self.var_pass.get().strip() or DEFAULT_WFD_PASS,
                    on_event=self._on_wfd_event,
                )

            last_keepalive = time.time()
            last_hotspot_check = 0.0
            hotspot_on = False
            icssvc_was_running = False
            rebuild_check_at = 0.0
            rebuild_retries = 0
            wfd_fails = 0
            wfd_retry_at = 0.0  # 到点才启动；inf 表示已放弃自动重试
            wfd_up_since = 0.0
            wlan_was_up = True
            while not self._worker_stop.is_set():
                now = time.time()
                cur = get_network_snapshot()
                host = self.wfd_host

                # 移动热点和副卡抢同一个直连组。查询会唤起系统热点服务，所以只在有迹象时才查：
                # 热点服务刚启动、副卡出现异常、热点已知开着，或服务持续运行时低频复查。
                icssvc = winnet.service_running("icssvc")
                due = 8.0 if hotspot_on else 30.0
                if host is not None and icssvc and (
                    not icssvc_was_running or self._hotspot_check.is_set() or now - last_hotspot_check >= due
                ):
                    last_hotspot_check = now
                    self._hotspot_check.clear()
                    hs = get_mobile_hotspot_state()
                    if hs and hs[0]:
                        if not hotspot_on:
                            hotspot_on = True
                            self._set_hint(
                                f"⚠️ Windows「移动热点」已开启（{hs[2]}，{hs[1]} 台设备）。本机网卡同时只能开 1 个直连组，"
                                "P2P 副卡无法使用：要用副卡请先关闭移动热点；手机已连该热点的话可继续用热点直连"
                            )
                            self._set_wfd_info("Wi-Fi Direct: 被「移动热点」占用，副卡不可用")
                    elif hs and hotspot_on:
                        hotspot_on = False
                        # 热点占用过之后旧组不会再广播（状态却仍显示 Started），必须重建
                        if self._rebuild_wfd("移动热点已关闭"):
                            wfd_up_since = now
                            rebuild_check_at = time.time() + WFD_REBUILD_VERIFY_SEC
                            rebuild_retries = 0
                        wfd_fails, wfd_retry_at = 0, 0.0
                elif not icssvc and hotspot_on:
                    hotspot_on = False
                    self._rebuild_wfd("移动热点已关闭")
                icssvc_was_running = icssvc

                # 热点开着时手机若先对电脑发起过 P2P 请求，Windows 会有一阵子吞掉它对新副卡组的请求；
                # 重建后迟迟没有手机接入就再重建一次，实测可解开。
                if rebuild_check_at and now >= rebuild_check_at:
                    rebuild_check_at = 0.0
                    if (
                        host is not None
                        and not hotspot_on
                        and self._wfd_last_connected < now - WFD_REBUILD_VERIFY_SEC
                        and rebuild_retries < WFD_REBUILD_MAX_RETRIES
                    ):
                        rebuild_retries += 1
                        if self._rebuild_wfd(f"{int(WFD_REBUILD_VERIFY_SEC)} 秒内没有手机接入副卡"):
                            rebuild_check_at = time.time() + WFD_REBUILD_VERIFY_SEC

                if self._wfd_reset.is_set():
                    self._wfd_reset.clear()
                    if host is not None:
                        self._rebuild_wfd("已重置副卡配对")
                        wfd_fails, wfd_retry_at = 0, 0.0

                # 主 Wi-Fi 重新打开后再给副卡一次机会
                wlan_up = any(a.is_wlan and a.is_up for a in cur.adapters)
                if wlan_up and not wlan_was_up:
                    wfd_fails, wfd_retry_at = 0, min(wfd_retry_at, now + 3.0)
                wlan_was_up = wlan_up

                # 启动副卡；异常退出时自动恢复，连续失败则停下来并说明原因，不再无限重试
                if host is not None and not host.is_running() and not hotspot_on:
                    if wfd_up_since:
                        wfd_fails = 0 if now - wfd_up_since >= 60.0 else wfd_fails + 1
                        wfd_up_since = 0.0
                        wfd_retry_at = now + WFD_RETRY_DELAYS[min(wfd_fails, len(WFD_RETRY_DELAYS) - 1)]
                    if now >= wfd_retry_at:
                        try:
                            fixed = enable_wfd_adapters()
                            if fixed:
                                self._on_wfd_event({"type": "ADAPTERS_ENABLED", "count": fixed})
                            try:
                                info = host.start()
                            except RuntimeError:
                                # 上次异常退出残留的直连组会占住网卡，清掉后立即再试
                                if self._worker_stop.is_set() or not release_stuck_group():
                                    raise
                                self._on_wfd_event({"type": "STUCK_GROUP_RELEASED"})
                                try:
                                    info = host.start()
                                finally:
                                    enable_wfd_adapters()
                            if self._worker_stop.is_set():
                                host.stop()
                                break
                            wfd_up_since = time.time()
                            self._hotspot_check.set()
                            self._show_wfd_ready(info)
                            self._set_hint("📡 Wi-Fi Direct 并发通道已就绪，手机可直接点击「P2P 副卡直连电脑」")
                            threading.Thread(target=deprioritize_wifidirect_adapters, daemon=True).start()
                        except Exception as exc:
                            self._hotspot_check.set()
                            wfd_fails += 1
                            if wfd_fails > len(WFD_RETRY_DELAYS):
                                wfd_retry_at = float("inf")
                                self._set_wfd_info("Wi-Fi Direct: 启动失败，已停止重试")
                                self._set_hint(
                                    f"❌ 副卡连续 {wfd_fails} 次启动失败，已停止重试。请关闭「移动热点」，"
                                    "把电脑 Wi-Fi 关掉再打开（会自动重试）；仍不行请重启电脑"
                                )
                                self._on_wfd_event({"type": "GAVE_UP", "fails": wfd_fails, "message": str(exc)})
                            else:
                                delay = WFD_RETRY_DELAYS[wfd_fails - 1]
                                wfd_retry_at = time.time() + delay
                                self._set_wfd_info(f"Wi-Fi Direct: 启动失败，{delay:g} 秒后重试")
                                self._set_hint(
                                    f"⚠️ 副卡启动失败（第 {wfd_fails} 次，{delay:g} 秒后重试）: {exc}"
                                )

                for ip, mport, name in self.adb.mdns_services():
                    self._handle_discovered_phone(DiscoveredPhone(ip=ip, adb_port=mport, source="mDNS无线调试", device_id=f"mdns:{name}"))
                wfd = cur.active_wifidirect
                if wfd and wfd.if_index:
                    for ip in get_arp_neighbors(wfd.if_index):
                        # 已连接的手机严禁再做裸 TCP connect()+close() 端口探测，防止冲击 adbd 导致闪断
                        if ip == wfd.ipv4 or self._check_ip_connected(ip)[0]:
                            continue
                        if probe_tcp_port(ip, port, timeout=0.35):
                            self._handle_discovered_phone(DiscoveredPhone(ip=ip, adb_port=port, source="wifidirect-arp"))
                if now - last_keepalive >= 3.0:
                    last_keepalive = now
                    self._push_acks_to_connected()
                self._worker_stop.wait(2.5)

        self.after(0, self._reset_buttons)

    def _push_acks_to_connected(self) -> None:
        """按 IP 给所有已连上的副卡手机推「已连接」：mDNS 自动连上的设备序列号不含 IP，也要推到。"""
        for d in list(self._devices_cache):
            if not (d.is_tcp and d.state == "device"):
                continue
            for ip in self._device_ips.ips_of(d):
                if ip.startswith("192.168.137."):
                    self._push_direct_ack(ip, d.serial in self.net_sharer.shared_serials)

    def _received_bytes_for(self, d: AdbDevice) -> Optional[int]:
        """承载这台手机的网卡累计收到的字节数，用来区分「链路断了」和「链路正忙」。"""
        snap = get_network_snapshot()
        for ip in self._device_ips.ips_of(d):
            adapter = find_adapter_for_ip(snap, ip)
            if adapter:
                return winnet.received_bytes(adapter.if_index)
        return None

    def _health_loop(self) -> None:
        """应用层保活：定期对每台无线设备做一次真实的 adb 往返，连续失败才断开重连。

        传大文件或投屏时 adb 往返会变慢甚至超时，但网卡仍在收数据，这时绝不能主动断开。
        """
        last_rx: Dict[str, int] = {}
        while self._running and not self._worker_stop.wait(HEALTH_INTERVAL_SEC):
            if not self.adb:
                continue
            devs = [d for d in list(self._devices_cache) if d.is_tcp and d.state == "device"]
            live = {d.serial for d in devs}
            for store in (self._health_fails, last_rx):
                for gone in [s for s in store if s not in live]:
                    store.pop(gone, None)
            for d in devs:
                if self._worker_stop.is_set():
                    return
                rx_before = last_rx.get(d.serial)
                ok = self.adb.ping(d.serial, timeout=HEALTH_PING_TIMEOUT_SEC)
                rx = self._received_bytes_for(d)
                if rx is not None:
                    last_rx[d.serial] = rx
                if ok:
                    self._health_fails.pop(d.serial, None)
                    continue
                fails = self._health_fails.get(d.serial, 0) + 1
                self._health_fails[d.serial] = fails
                busy = rx is not None and rx_before is not None and (rx - rx_before) % 2**32 >= HEALTH_BUSY_BYTES
                if fails < (HEALTH_HARD_FAILS if busy else HEALTH_MAX_FAILS):
                    continue
                self._health_fails.pop(d.serial, None)
                ips = self._device_ips.ips_of(d)
                self._on_wfd_event({"type": "HEALTH_RECONNECT", "name": d.model or d.serial, "fails": fails})
                self.adb.disconnect(d.serial)
                self._connected_targets.discard(d.serial)
                self._hotspot_check.set()
                self._set_hint(f"🔄 {d.model or d.serial} 无响应，正在重新连接...")
                host, _, port_s = d.serial.rpartition(":")
                if host and port_s.isdigit():
                    self._last_ip_attempt.pop(host, None)
                    ok, _ = self.adb.connect(host, int(port_s))
                    if ok:
                        self._set_hint(f"✅ 已重新连接 {d.model or d.serial}")
                if any(ip.startswith("192.168.137.") for ip in ips):
                    self._probe_wfd_peers_soon()
                self.refresh_devices()

    def _push_direct_ack(self, ip: str, sharing: bool = False) -> None:
        """经 p2p0 主动向手机 37556 端口推送已连接 ACK（兼作 5GHz 射频保活）。
        绕过 Android 5G 流量模式下默认 fwmark 将手机主动发出的 UDP 信标误路由到蜂窝网卡的问题。
        """
        payload = json.dumps(
            {
                "app": "DirectADB",
                "ack": "connected",
                "pc_name": platform.node() or "Windows PC",
                "pc_id": self.trust.pc_id,
                "sharing": sharing,
            }
        ).encode("utf-8")
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.sendto(payload, (ip, 37556))
        except OSError:
            pass

    def _probe_wfd_peers_soon(self) -> None:
        """副卡接入后持续约 25 秒主动找手机：先查邻居表和历史，再并发扫描整个 192.168.137.0/24。

        手机每次重连都会拿到新的随机地址，DHCP 有时要 5~10 秒；只扫 2.5 秒会扑空，
        之后又只能靠被动的邻居表，导致手机一直停在「副卡已通 · 等ADB」。
        """
        if not self.adb or self._worker_stop.is_set():
            return
        with self._wfd_probe_lock:
            already = time.monotonic() < self._wfd_probe_until
            self._wfd_probe_until = time.monotonic() + WFD_PROBE_WINDOW_SEC
            if already:
                return  # 已有扫描线程在跑，只延长窗口

        def _connected_ips() -> set[str]:
            ips: set[str] = set()
            for d in list(self._devices_cache):
                if d.is_tcp and d.state == "device":
                    ips |= self._device_ips.ips_of(d)
            return ips

        def _task() -> None:
            port = self._get_port()
            first = True
            while not self._worker_stop.is_set() and time.monotonic() < self._wfd_probe_until:
                if self._worker_stop.wait(0.6 if first else 2.0):
                    return
                first = False
                cur = get_network_snapshot()
                wfd = cur.active_wifidirect
                if not (wfd and wfd.ipv4):
                    continue
                connected = _connected_ips()
                if connected:
                    self._push_acks_to_connected()
                ports = [port] + [p for ip, p in self._history.items() if ip.startswith("192.168.137.")]
                quick: list[str] = []
                for ip in get_arp_neighbors(wfd.if_index) + list(self._history.keys()):
                    if ip.startswith("192.168.137.") and ip != wfd.ipv4 and ip not in quick and ip not in connected:
                        quick.append(ip)
                hits: list[tuple[str, int]] = []
                for ip in quick:
                    hp = self._history.get(ip, port)
                    if probe_tcp_port(ip, hp, timeout=0.3):
                        hits.append((ip, hp))
                    elif hp != port and probe_tcp_port(ip, port, timeout=0.3):
                        hits.append((ip, port))
                if not hits:
                    hits = sweep_subnet(wfd.ipv4, ports, skip=connected | {wfd.ipv4}, timeout=0.3)
                for ip, hp in hits:
                    if self._worker_stop.is_set():
                        return
                    self._last_ip_attempt.pop(ip, None)
                    self._handle_discovered_phone(DiscoveredPhone(ip=ip, adb_port=hp, source="wifidirect-arp"))
                if hits and _connected_ips() - connected:
                    with self._wfd_probe_lock:
                        self._wfd_probe_until = 0.0  # 新手机已连上，结束本轮
            with self._wfd_probe_lock:
                self._wfd_probe_until = 0.0

        threading.Thread(target=_task, name="wfd-probe", daemon=True).start()

    def _reset_buttons(self) -> None:
        if self._stopping or self._closing:
            return  # 清理完成后由停止流程统一恢复
        self._running = False
        for b in (self.btn_auto, self.btn_direct, self.btn_hotspot):
            b.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.btn_oneclick.configure(text="⚡ 一键启动并发直连", bg=ACCENT_BLUE, activebackground=ACCENT_BLUE_HOVER)

    def _set_wfd_info(self, text: str) -> None:
        self.after(0, lambda: self.var_wfd_info.set(text))

    def _show_wfd_ready(self, info) -> None:
        self._set_wfd_info(f"Wi-Fi Direct 已就绪 | SSID: {info.ssid} | 密码: {info.password}")

    def action_reset_pairing(self) -> None:
        if not messagebox.askyesno(
            "重置副卡配对",
            "手机一直连不上副卡时使用。\n\n会换一个副卡热点名，已连接的副卡会断开，"
            "所有手机自动重新配对一次（约 4 秒）。\n\n要继续吗？",
        ):
            return
        self._wfd_reset.set()
        self._set_hint("♻️ 已重置副卡配对，请在手机上重新点「P2P 副卡直连电脑」")

    def _rebuild_wfd(self, reason: str) -> bool:
        """停掉并重新建立 Wi-Fi Direct 组（默认热点名会换新，手机自动重新配对）。"""
        if self.wfd_host is None:
            return False
        self._set_hint(f"🔄 {reason}，正在重建 Wi-Fi Direct 副卡通道...")
        try:
            self.wfd_host.stop()
            # 等 Windows 把 GO 端口从热点手里彻底收回再建组
            self._worker_stop.wait(3.0)
            if self._worker_stop.is_set():
                return False
            info = self.wfd_host.start()
        except Exception as exc:
            self._set_hint(f"⚠️ 重建副卡通道失败: {exc}")
            return False
        threading.Thread(target=deprioritize_wifidirect_adapters, daemon=True).start()
        self._show_wfd_ready(info)
        self._set_hint("📡 副卡通道已重建，手机会自动切回 P2P 副卡（也可手动点「P2P 副卡直连电脑」）")
        return True

    def _on_wfd_event(self, evt: dict) -> None:
        """记录副卡连接过程；失败时在界面上说明，避免只看到手机一直等待。"""
        shown = {k: v for k, v in evt.items() if k != "password"}
        try:
            log = Path.home() / ".direct_adb_wfd.log"
            mode = "a" if not log.exists() or log.stat().st_size < 200_000 else "w"
            with log.open(mode, encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {json.dumps(shown, ensure_ascii=False)}\n")
        except OSError:
            pass
        etype, name = evt.get("type"), evt.get("name") or "手机"
        if etype == "PEER_PAIRING":
            ok = evt.get("status") in ("Paired", "AlreadyPaired")
            self._set_hint(f"✅ {name} 副卡配对成功" if ok else f"⚠️ {name} 副卡配对未成功: {evt.get('status')}")
        elif etype == "PEER_CONNECTED":
            self._wfd_last_connected = time.time()
            self._set_hint(f"✅ {name} 副卡已接入，正在连接 ADB...")
            threading.Thread(target=deprioritize_wifidirect_adapters, daemon=True).start()
            self._probe_wfd_peers_soon()
        elif etype == "PEER_FAILED":
            self._hotspot_check.set()
            self._set_hint(f"⚠️ 副卡连接失败（{evt.get('step')}）: {evt.get('message')}")

    def _begin_stop(self) -> Callable[[], None]:
        """在界面线程里摘下各组件，返回真正耗时的清理函数（必须放后台线程执行）。"""
        self._running = False
        self._stopping = True
        self._worker_stop.set()
        beacon, self.beacon_listener = self.beacon_listener, None
        wfd, self.wfd_host = self.wfd_host, None
        for dlg in self._confirm_dialogs:
            if dlg.winfo_exists():
                dlg.answer(CANCEL)

        def _cleanup() -> None:
            if beacon:
                beacon.stop()
            if wfd:
                wfd.stop()
                cleanup_leftover_ics()
            self.route_mgr.cleanup_all()

        return _cleanup

    def stop_service(self) -> None:
        if self._stopping or self._closing:
            return
        cleanup = self._begin_stop()
        self.var_wfd_info.set("Wi-Fi Direct 并发通道: 正在停止...")
        for b in (self.btn_stop, self.btn_oneclick, self.btn_auto, self.btn_direct, self.btn_hotspot):
            b.configure(state="disabled")
        self._set_hint("⏳ 正在停止并发通道并清理网络状态...")
        done = threading.Event()

        def _task() -> None:
            try:
                cleanup()
            finally:
                done.set()

        def _poll() -> None:
            if self._closing:
                return
            if not done.is_set() or (self._worker_thread and self._worker_thread.is_alive()):
                self.after(100, _poll)
                return
            self._stopping = False
            self.var_wfd_info.set("Wi-Fi Direct 并发通道: 已停止")
            self.btn_oneclick.configure(state="normal")
            self._reset_buttons()
            self._set_hint("服务已停止")

        threading.Thread(target=_task, name="stop-cleanup", daemon=True).start()
        self.after(100, _poll)

    def action_check_update(self) -> None:
        self.btn_version.configure(text="⏳ 检查中...", state="disabled")
        self._set_hint("正在检查 GitHub 最新版本...")

        def _task() -> None:
            try:
                info = fetch_latest_release(timeout=8.0)
                has_new = bool(info.tag) and is_newer_version(info.tag, __version__)

                def _on_done() -> None:
                    self.btn_version.configure(text=f"v{__version__}", state="normal")
                    if has_new:
                        preview = info.notes[:400] + ("..." if len(info.notes) > 400 else "")
                        self._set_hint(f"🎉 发现新版本 {info.tag}")
                        if messagebox.askyesno(
                            "发现新版本",
                            f"当前版本：v{__version__}\n最新版本：{info.tag}\n\n{preview}\n\n是否立即打开下载？",
                        ):
                            webbrowser.open(info.exe_url or info.html_url)
                    else:
                        self._set_hint(f"✅ 当前已是最新版本 (v{__version__})")
                        messagebox.showinfo("检查更新", f"当前已是最新版本 (v{__version__})。")

                self.after(0, _on_done)
            except Exception as exc:
                err = str(exc)

                def _on_err() -> None:
                    self.btn_version.configure(text=f"v{__version__}", state="normal")
                    self._set_hint(f"检查更新失败: {err}")
                    if messagebox.askyesno(
                        "检查更新失败",
                        f"无法连接 GitHub 检查更新：\n{err}\n\n是否手动打开发布页查看？",
                    ):
                        webbrowser.open(GITHUB_RELEASES_PAGE)

                self.after(0, _on_err)

        threading.Thread(target=_task, daemon=True).start()

    def _on_close(self) -> None:
        """窗口立刻消失，停副卡和清理网络在后台做完再真正退出，界面不会卡死。"""
        if self._closing:
            return
        self._closing = True
        self.withdraw()
        cleanup = self._begin_stop()
        if self.usb_watcher:
            self.usb_watcher.stop()
        done = threading.Event()

        def _task() -> None:
            try:
                self.net_sharer.shutdown_all(self.adb)
                cleanup()
            finally:
                done.set()

        deadline = time.monotonic() + 18.0

        def _poll() -> None:
            if done.is_set() or time.monotonic() > deadline:
                self.destroy()
            else:
                self.after(100, _poll)

        threading.Thread(target=_task, name="close-cleanup", daemon=True).start()
        self.after(100, _poll)


def run_gui(autostart: bool = False) -> int:
    app = DirectAdbApp()
    if autostart or "--autostart" in sys.argv:
        app.after(500, lambda: app.start_service("direct"))
    app.mainloop()
    return 0
