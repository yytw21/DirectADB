"""Windows 网络状态的原生查询（ctypes），毫秒级返回，不启动 PowerShell。

PowerShell 在部分电脑上会随机卡 9~23 秒，放进轮询循环会拖住整个连接流程，因此这里只用系统 API。
"""

from __future__ import annotations

import ctypes
import socket
import struct
import subprocess
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Dict, List, Optional

AF_INET = 2
_GAA_FLAGS = 0x2 | 0x4 | 0x8 | 0x80  # 跳过 anycast/multicast/dns，包含网关
_ERROR_BUFFER_OVERFLOW = 111
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class _SocketAddress(ctypes.Structure):
    _fields_ = [("lpSockaddr", ctypes.c_void_p), ("iSockaddrLength", ctypes.c_int)]


class _Unicast(ctypes.Structure):
    pass


_Unicast._fields_ = [
    ("Length", wintypes.ULONG),
    ("Flags", wintypes.DWORD),
    ("Next", ctypes.POINTER(_Unicast)),
    ("Address", _SocketAddress),
    ("PrefixOrigin", ctypes.c_int),
    ("SuffixOrigin", ctypes.c_int),
    ("DadState", ctypes.c_int),
    ("ValidLifetime", wintypes.ULONG),
    ("PreferredLifetime", wintypes.ULONG),
    ("LeaseLifetime", wintypes.ULONG),
    ("OnLinkPrefixLength", ctypes.c_ubyte),
]


class _Gateway(ctypes.Structure):
    pass


_Gateway._fields_ = [
    ("Length", wintypes.ULONG),
    ("Reserved", wintypes.DWORD),
    ("Next", ctypes.POINTER(_Gateway)),
    ("Address", _SocketAddress),
]


class _Adapter(ctypes.Structure):
    pass


_Adapter._fields_ = [
    ("Length", wintypes.ULONG),
    ("IfIndex", wintypes.DWORD),
    ("Next", ctypes.POINTER(_Adapter)),
    ("AdapterName", ctypes.c_char_p),
    ("FirstUnicastAddress", ctypes.POINTER(_Unicast)),
    ("FirstAnycastAddress", ctypes.c_void_p),
    ("FirstMulticastAddress", ctypes.c_void_p),
    ("FirstDnsServerAddress", ctypes.c_void_p),
    ("DnsSuffix", ctypes.c_wchar_p),
    ("Description", ctypes.c_wchar_p),
    ("FriendlyName", ctypes.c_wchar_p),
    ("PhysicalAddress", ctypes.c_ubyte * 8),
    ("PhysicalAddressLength", wintypes.DWORD),
    ("Flags", wintypes.DWORD),
    ("Mtu", wintypes.DWORD),
    ("IfType", wintypes.DWORD),
    ("OperStatus", ctypes.c_int),
    ("Ipv6IfIndex", wintypes.DWORD),
    ("ZoneIndices", wintypes.DWORD * 16),
    ("FirstPrefix", ctypes.c_void_p),
    ("TransmitLinkSpeed", ctypes.c_uint64),
    ("ReceiveLinkSpeed", ctypes.c_uint64),
    ("FirstWinsServerAddress", ctypes.c_void_p),
    ("FirstGatewayAddress", ctypes.POINTER(_Gateway)),
    ("Ipv4Metric", wintypes.ULONG),
    ("Ipv6Metric", wintypes.ULONG),
]


@dataclass
class NativeAdapter:
    if_index: int
    name: str
    description: str
    if_type: int
    up: bool
    speed_bps: int
    metric: int
    guid: str = ""
    ipv4: List[tuple[str, int]] = field(default_factory=list)  # (地址, 前缀长度)
    gateways: List[str] = field(default_factory=list)


def _ipv4_of(addr: _SocketAddress) -> str:
    if not addr.lpSockaddr or addr.iSockaddrLength < 8:
        return ""
    raw = ctypes.string_at(addr.lpSockaddr, 8)
    if struct.unpack_from("<H", raw)[0] != AF_INET:
        return ""
    return socket.inet_ntoa(raw[4:8])


def list_adapters() -> List[NativeAdapter]:
    """列出全部网卡（不含环回）；API 失败时抛 OSError。"""
    fn = ctypes.WinDLL("iphlpapi").GetAdaptersAddresses
    size = wintypes.ULONG(32 * 1024)
    for _ in range(4):
        buf = ctypes.create_string_buffer(size.value)
        rc = fn(AF_INET, _GAA_FLAGS, None, buf, ctypes.byref(size))
        if rc != _ERROR_BUFFER_OVERFLOW:
            break
    if rc != 0:
        raise OSError(rc, "GetAdaptersAddresses 失败")
    out: List[NativeAdapter] = []
    node = ctypes.cast(buf, ctypes.POINTER(_Adapter))
    while node:
        a = node.contents
        if a.IfType != 24:
            item = NativeAdapter(
                if_index=a.IfIndex,
                name=a.FriendlyName or "",
                description=a.Description or "",
                if_type=a.IfType,
                up=a.OperStatus == 1,
                speed_bps=0 if a.TransmitLinkSpeed >= 2**63 else a.TransmitLinkSpeed,
                metric=a.Ipv4Metric,
                guid=(a.AdapterName or b"").decode("ascii", errors="ignore"),
            )
            u = a.FirstUnicastAddress
            while u:
                ip = _ipv4_of(u.contents.Address)
                if ip:
                    item.ipv4.append((ip, u.contents.OnLinkPrefixLength))
                u = u.contents.Next
            g = a.FirstGatewayAddress
            while g:
                ip = _ipv4_of(g.contents.Address)
                if ip:
                    item.gateways.append(ip)
                g = g.contents.Next
            out.append(item)
        node = a.Next
    return out


class _MibIfRow(ctypes.Structure):
    _fields_ = [
        ("wszName", ctypes.c_wchar * 256),
        ("dwIndex", wintypes.DWORD),
        ("dwType", wintypes.DWORD),
        ("dwMtu", wintypes.DWORD),
        ("dwSpeed", wintypes.DWORD),
        ("dwPhysAddrLen", wintypes.DWORD),
        ("bPhysAddr", ctypes.c_ubyte * 8),
        ("dwAdminStatus", wintypes.DWORD),
        ("dwOperStatus", wintypes.DWORD),
        ("dwLastChange", wintypes.DWORD),
        ("dwInOctets", wintypes.DWORD),
        ("dwInUcastPkts", wintypes.DWORD),
        ("dwInNUcastPkts", wintypes.DWORD),
        ("dwInDiscards", wintypes.DWORD),
        ("dwInErrors", wintypes.DWORD),
        ("dwInUnknownProtos", wintypes.DWORD),
        ("dwOutOctets", wintypes.DWORD),
        ("dwOutUcastPkts", wintypes.DWORD),
        ("dwOutNUcastPkts", wintypes.DWORD),
        ("dwOutDiscards", wintypes.DWORD),
        ("dwOutErrors", wintypes.DWORD),
        ("dwOutQLen", wintypes.DWORD),
        ("dwDescrLen", wintypes.DWORD),
        ("bDescr", ctypes.c_ubyte * 256),
    ]


def received_bytes(if_index: int) -> Optional[int]:
    """网卡累计接收字节数（32 位回绕）；查询失败返回 None。"""
    row = _MibIfRow()
    row.dwIndex = if_index
    try:
        if ctypes.WinDLL("iphlpapi").GetIfEntry(ctypes.byref(row)) != 0:
            return None
    except OSError:
        return None
    return row.dwInOctets


def ipv4_forwarding(if_index: int) -> Optional[bool]:
    """网卡的 IPv4 转发是否打开；查询失败返回 None。"""
    buf = (ctypes.c_uint64 * 32)()  # MIB_IPINTERFACE_ROW 为 168 字节，留足余量并保证 8 字节对齐
    raw = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    struct.pack_into("<H", buf, 0, AF_INET)
    struct.pack_into("<I", buf, 16, if_index)
    try:
        if ctypes.WinDLL("iphlpapi").GetIpInterfaceEntry(ctypes.byref(buf)) != 0:
            return None
    except OSError:
        return None
    return bool(raw[41])


class _ServiceStatus(ctypes.Structure):
    _fields_ = [(n, wintypes.DWORD) for n in ("type", "state", "accepted", "exit", "specific", "checkpoint", "hint")]


def service_running(name: str) -> bool:
    """服务是否在运行。只读取状态，不会唤起服务。"""
    adv = ctypes.WinDLL("advapi32")
    for fn in (adv.OpenSCManagerW, adv.OpenServiceW):
        fn.restype = ctypes.c_void_p
    adv.OpenSCManagerW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    adv.OpenServiceW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.DWORD]
    adv.QueryServiceStatus.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ServiceStatus)]
    adv.CloseServiceHandle.argtypes = [ctypes.c_void_p]
    scm = adv.OpenSCManagerW(None, None, 0x0001)
    if not scm:
        return False
    try:
        svc = adv.OpenServiceW(scm, name, 0x0004)
        if not svc:
            return False
        try:
            st = _ServiceStatus()
            return bool(adv.QueryServiceStatus(svc, ctypes.byref(st))) and st.state in (2, 4)
        finally:
            adv.CloseServiceHandle(svc)
    finally:
        adv.CloseServiceHandle(scm)


def run_tool(args: List[str], timeout: float = 6.0) -> bool:
    """运行系统自带小工具（netsh / sc / route），返回是否成功。"""
    try:
        return subprocess.run(args, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# ---- Wi-Fi Direct 虚拟网卡设备 ---------------------------------------------

_WFD_ENUM = r"{5D624F94-8850-40C3-A3FA-A4FD2080BAF3}\VWIFIMP_WFD"


@dataclass
class WfdDevice:
    instance_id: str
    guid: str
    disabled: bool


def wfd_devices() -> List[WfdDevice]:
    """系统里的 Wi-Fi Direct 虚拟网卡设备，包括已被禁用的（禁用后 list_adapters 看不到）。"""
    import winreg

    out: List[WfdDevice] = []
    hklm = winreg.HKEY_LOCAL_MACHINE
    try:
        with winreg.OpenKey(hklm, "SYSTEM\\CurrentControlSet\\Enum\\" + _WFD_ENUM) as root:
            for name in [winreg.EnumKey(root, i) for i in range(winreg.QueryInfoKey(root)[0])]:
                try:
                    with winreg.OpenKey(root, name) as key:
                        flags = winreg.QueryValueEx(key, "ConfigFlags")[0]
                        driver = winreg.QueryValueEx(key, "Driver")[0]
                    with winreg.OpenKey(hklm, "SYSTEM\\CurrentControlSet\\Control\\Class\\" + driver) as key:
                        guid = winreg.QueryValueEx(key, "NetCfgInstanceId")[0]
                except OSError:
                    continue
                out.append(WfdDevice(f"{_WFD_ENUM}\\{name}", str(guid), bool(flags & 1)))
    except OSError:
        pass
    return out


# ---- 结束旧实例 ----------------------------------------------------------


def _process_image(pid: int) -> str:
    k = ctypes.WinDLL("kernel32")
    k.OpenProcess.restype = ctypes.c_void_p
    h = k.OpenProcess(0x1000, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        ok = k.QueryFullProcessImageNameW(ctypes.c_void_p(h), 0, buf, ctypes.byref(size))
        return buf.value.rsplit("\\", 1)[-1].lower() if ok else ""
    finally:
        k.CloseHandle(ctypes.c_void_p(h))


def find_app_windows(title_prefix: str, images: tuple[str, ...], skip_pid: int) -> Dict[int, List[int]]:
    """按窗口标题前缀和进程名查找本程序的其他实例，返回 {pid: [hwnd]}（含已隐藏的窗口）。"""
    user = ctypes.WinDLL("user32")
    user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    found: Dict[int, List[int]] = {}

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _each(hwnd, _lparam):
        buf = ctypes.create_unicode_buffer(128)
        user.GetWindowTextW(hwnd, buf, 128)
        if buf.value.startswith(title_prefix):
            pid = wintypes.DWORD()
            user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value != skip_pid and _process_image(pid.value) in images:
                found.setdefault(pid.value, []).append(hwnd)
        return True

    user.EnumWindows(_each, 0)
    return found


def close_and_wait(windows: Dict[int, List[int]], timeout: float) -> None:
    """请旧实例正常关闭并等它真正退出（它要停副卡、清理网络）；超时才强制结束。"""
    user = ctypes.WinDLL("user32")
    k = ctypes.WinDLL("kernel32")
    k.OpenProcess.restype = ctypes.c_void_p
    user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    handles = []
    for pid, hwnds in windows.items():
        h = k.OpenProcess(0x00100000 | 0x0001, False, pid)  # SYNCHRONIZE | TERMINATE
        for hwnd in hwnds:
            user.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
        if h:
            handles.append(h)
    for h in handles:
        if k.WaitForSingleObject(ctypes.c_void_p(h), int(timeout * 1000)) != 0:
            k.TerminateProcess(ctypes.c_void_p(h), 1)
            k.WaitForSingleObject(ctypes.c_void_p(h), 3000)
        k.CloseHandle(ctypes.c_void_p(h))
