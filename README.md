# DirectADB — 双模自适应无线 ADB 调试工具 (Wi-Fi Direct 并发 + 手机热点直连)

> 专为「电脑无法开传统热点、手机与电脑不在同一局域网、且本机可能开启全局 VPN」场景打造的高速无线 ADB 调试工具（270+ Mbps，无需蓝牙降速）。

## 核心架构

```text
+-------------------------------------------------------------------+
|                        PC 端 (Windows)                            |
|  1. 双模自动调度 (main.py):                                        |
|     - 模式 B (手机热点直连): 检测 WLAN 网关 -> 直连手机 5555/动态端口 |
|     - 模式 A (Wi-Fi Direct 并发): WinRT WiFiDirect Legacy AP      |
|       (不断电脑当前主 Wi-Fi，虚拟网卡 270+ Mbps 高速直连)          |
|  2. USB 秒级自激活 (usb_watcher.py):                              |
|     - 监听 USB 设备插入 -> 自动 adb tcpip 5555 -> 提示可拔线       |
|  3. VPN 防断连路由保护 (vpn_route.py):                            |
|     - 检测全局虚拟网卡 VPN (如 Anchorfree HSS / TUN)              |
|     - 自动为手机直连 IP 添加 /32 最高优先级直连路由，退出自动清理   |
|  4. 双通道设备发现 (discovery.py):                                |
|     - UDP 信标监听 (端口 37555) + ARP/子网快速端口探测 (免装 App 可用)|
+-------------------------------------------------------------------+
                     ▲   Wi-Fi Direct (270+ Mbps)
                     │   或 手机热点直连局域网
                     ▼
+-------------------------------------------------------------------+
|                  Android 端轻量伴侣 App (可选增强)                  |
|  - 实时检测本机 adbd 5555 / 系统无线调试状态                       |
|  - 定时向 PC 广播 UDP 信标 (设备型号 + 当前 ADB 端口 + 配对辅助)   |
|  - 支持 Root 一键开启 tcpip 5555 / 非 Root 快捷跳转系统无线调试    |
+-------------------------------------------------------------------+
```

## 目录结构

```text
direct-adb/
├── README.md
├── pc/
│   ├── run_direct_adb.py         # 启动入口脚本
│   ├── direct_adb/
│   │   ├── __init__.py
│   │   ├── adb.py                # ADB 路径探测与命令封装
│   │   ├── network.py            # Windows 网卡/热点/Wi-Fi Direct/VPN 探测
│   │   ├── vpn_route.py          # /32 最高优先级静态路由管理（防 VPN 劫持）
│   │   ├── wifidirect.py         # WinRT Wi-Fi Direct 并发热点启动与状态管理
│   │   ├── usb_watcher.py        # USB 插入自动激活 adb tcpip 5555 守护线程
│   │   ├── discovery.py          # UDP 37555 信标监听 + 子网/ARP 零 App 兜底扫描
│   │   └── main.py               # CLI 主控制循环（双模自适应调度）
│   └── scripts/
│       └── wifidirect_host.ps1   # Windows PowerShell 5.1 WinRT 并发 Wi-Fi Direct 宿主
└── android/                      # Android 端轻量伴侣 App (Kotlin + Gradle)
```

## 快速开始

### 1. 查看当前网络环境与 VPN 状态
```powershell
python D:\AntigravityWorkspace\direct-adb\pc\run_direct_adb.py status
```

### 2. 启动双模自适应模式（推荐）
```powershell
python D:\AntigravityWorkspace\direct-adb\pc\run_direct_adb.py auto
```
- 如果电脑当前**连着手机热点**：自动进入**模式 B（热点直连）**，直接探测手机网关并 `adb connect`。
- 如果电脑当前**连着公司/家里普通 Wi-Fi**：自动进入**模式 A（Wi-Fi Direct 并发）**，在不断当前 Wi-Fi 的情况下拉起 `DIRECT-xx-DirectADB` 热点，手机连上后自动 `adb connect`。
- 后台同时运行 **USB 插入自动激活**（插线 1 秒自动 `adb tcpip 5555`）与 **VPN `/32` 直连路由保护**。

### 3. 其他常用子命令
```powershell
# 仅启动模式 A（Wi-Fi Direct 并发直连）
python D:\AntigravityWorkspace\direct-adb\pc\run_direct_adb.py direct

# 仅启动模式 B（手机热点直连）
python D:\AntigravityWorkspace\direct-adb\pc\run_direct_adb.py hotspot

# 仅后台监听 USB 插入并自动激活 tcpip 5555
python D:\AntigravityWorkspace\direct-adb\pc\run_direct_adb.py watch-usb

# 手动为某个手机 IP 添加/清理防 VPN 劫持的 /32 路由（需管理员权限）
python D:\AntigravityWorkspace\direct-adb\pc\run_direct_adb.py route-fix 192.168.137.42
python D:\AntigravityWorkspace\direct-adb\pc\run_direct_adb.py route-clean
```

> **提示**：添加 Windows `/32` 静态路由（防全局 VPN 劫持）需要**以管理员身份运行终端**；若未以管理员运行，工具仍可正常完成 Wi-Fi Direct / 热点发现和 `adb connect`，并会在检测到活跃 VPN 时给出明确提示与一键命令。
