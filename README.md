# DirectADB (无线ADB) — 手机 P2P 副卡分流 · 不断原网/5G 的无线 ADB 工具

> **Wireless ADB over Wi-Fi Direct (`p2p0` dual-NIC split) on Windows & Android — debug wirelessly without disconnecting your phone's primary Wi-Fi or 5G!**

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](./LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11%20%2B%20Android%2010%2B-blue.svg)]()

---

## 与同类工具相比，DirectADB 的核心优势

**为什么不是重复造轮子？**

- **同类工具的局限**（Android Studio 无线调试 / 普通无线 ADB 脚本）：
  - 必须要求手机和电脑在**同一个局域网路由器**下，遇到公司/校园网 AP 隔离、电脑插网线没连同一 Wi-Fi、或开了全局 VPN（TUN 模式）就会直接连不上；
  - 如果电脑开普通热点让手机主网卡 `wlan0` 去连，手机原本有网的 Wi-Fi 又会被顶掉。
- **DirectADB 的核心优势**：
  1. **双端不断原网（`p2p0` 副卡分流 + Windows Wi-Fi Direct 并发）**：PC 端用原生 Rust 调用 WinRT Wi-Fi Direct，不断电脑 Wi-Fi；手机端走独立 `p2p0`（`p2p-wlan0-0`）副卡直连（`192.168.137.0/24`），**完全不影响手机主 Wi-Fi 和 5G 满血上网**。
  2. **专治疑难网络环境**：内置全局 VPN `/32` 静态路由保护、Android 11+ 免 USB 无线配对、USB 插入自动激活 `tcpip 5555`，以及一键 `scrcpy` 投屏。
  3. **双端确认，陌生设备连不上**：首次连接时手机和电脑都会弹窗显示对方信息，**两边都点「允许」才会建立 ADB 连接**；不认识的设备可取消或拉黑。允许过的设备会记住，之后自动连接。

| 对比维度 | 传统无线 ADB / AS 无线调试 | 电脑普通热点直连 | **DirectADB (v0.4.5)** |
| :--- | :---: | :---: | :---: |
| 电脑插网线 / AP 隔离可用 | ❌ | ✅ | ✅ |
| 手机主 Wi-Fi 不断网 | ✅ | ❌（被顶掉） | ✅（走 `p2p0` 副卡） |
| 电脑主 Wi-Fi 不断网 | ✅ | 部分受限 | ✅（WinRT 并发通道） |
| 全局 VPN / TUN 代理防劫持 | ❌ | ❌ | ✅（`/32` 静态路由保护） |
| Android 11+ 全程免 USB 配对 | ✅ | 需手动 | ✅（UDP 信标自动配对） |
| 连接前双端确认 / 拉黑 | ❌ | ❌ | ✅ |

---

## 核心架构

```text
+-------------------------------------------------------------------+
|                        PC 端 (Windows 10/11)                      |
|  1. 桌面 GUI (pc/run_gui.py) & CLI (pc/run_direct_adb.py)         |
|     - 一键启动并发直连: 拉起 wfd-host.exe (5GHz DIRECT-P2-DirectADB) |
|     - 自动监听 UDP 37555 信标 + ARP 邻居探测 + mDNS 无线调试       |
|  2. 原生 Rust Wi-Fi Direct 宿主 (pc/wfd-host)                     |
|     - WinRT WiFiDirectAdvertisementPublisher + ConnectionListener |
|  3. 辅助工具                                                       |
|     - USB 插入自动激活 tcpip 5555 (usb_watcher.py)                |
|     - 全局 VPN /32 路由保护 (vpn_route.py)                        |
|     - 连接确认与黑名单 (trust.py / trust_dialog.py)               |
+-------------------------------------------------------------------+
                 ▲   5GHz Wi-Fi Direct (192.168.137.x)
                 │   仅调试流量走 p2p0 副卡，主网 wlan0 / 5G 不断网
                 ▼
+-------------------------------------------------------------------+
|               Android 伴侣 App (DirectADB-v0.4.5.apk)               |
|  - P2pDirectManager.kt: discoverPeers + WpsInfo.PBC 副卡直连      |
|    (内置 25s UDP 心跳保活 + 断线 2.5s 自动退避重连)                |
|  - BeaconSender.kt: 广播本机型号、ADB 端口及首次无线配对码         |
|  - MainActivity.kt: 支持 Android 11+ 免线配对，连接前弹窗确认 |
+-------------------------------------------------------------------+
```

---

## 快速开始

### 1. 直接下载安装包（推荐 · 纯净电脑零依赖开箱即用）
- **PC 端**：前往 [GitHub Releases](https://github.com/yytw21/DirectADB/releases) 下载 **`DirectADB-Setup-v0.4.5-x64.exe`**，双击一路「下一步 → 安装」即可。
  - 已完整内置 **Python 运行环境、`wfd-host.exe`、`adb.exe` 及 `scrcpy.exe`（含全部依赖 DLL）**，即使电脑从未装过 Python、Android SDK 或 scrcpy 也能直接连接与一键投屏！
- **手机端**：下载安装 Release 中的 **`DirectADB-v0.4.5.apk`**（Android 10+，已在 OPPO ColorOS、小米 HyperOS 实测通过）。

> *(开发者源码运行)*：如需直接运行源码，请安装 Python 3.9+ 后执行 `python pc/run_gui.py`。

### 2. 首次使用说明（重要）

#### 方式 A：Android 11+ 全程免 USB 线（首次无线配对）
1. 在手机 **「设置 → 开发者选项 → 无线调试」** 中开启无线调试，点击 **「使用配对码配对设备」**，记下 **配对端口** 和 **6 位配对码**。
2. 确保手机 **WLAN 开关处于开启状态**（无需连接路由器，连着家里 Wi-Fi 或只开开关用 5G 均可）。
3. 电脑端运行 GUI：
   ```powershell
   python pc/run_gui.py
   ```
   点击顶部 **「⚡ 一键启动并发直连」**。
4. 手机端打开 **「无线ADB (DirectADB v0.4.5)」**，把刚才的配对端口和 6 位配对码填入下方 **「新电脑首次无数据线配对（可选）」** 输入框。
5. 依次点击手机端 **「📡 P2P 副卡直连电脑（不断原网/5G）」**（授予附近 WLAN/位置权限）和 **「⚡ 一键连接电脑」**，电脑端会自动完成 `adb pair` 信任配对并连上。

> **首次连接会弹窗确认**：手机显示电脑名称，电脑显示手机型号、IP 和编号。确认是自己的设备、且两边编号一致后点 **「允许连接」**；不是自己的就点「取消」或「拉黑」。要撤销或解除拉黑：电脑端点 **「🛡 信任/黑名单」**，手机端点 **「🛡 已允许 / 已拉黑的电脑」**。

> **提示**：首次配对成功一次后，以后只要手机系统「无线调试」开着（或执行过 `adb tcpip 5555`），再使用就**不再需要配对码**，直接点 P2P 副卡直连即可。

#### 方式 B：Android 10 及以下 / 有 USB 线最快激活（插一次线即可）
1. 用 USB 线把手机连上电脑并允许 USB 调试。
2. 电脑端运行 `python pc/run_gui.py`（勾选了「USB 自动激活 5555」），或直接执行 `pc/Install-APK-To-Phones.bat` 一键安装 APK 并激活 `adb tcpip 5555`。
3. 拔掉 USB 线，之后直接点击电脑端 **「⚡ 一键启动并发直连」** + 手机端 **「📡 P2P 副卡直连电脑」** 即可秒连（手机重启后需再插线激活一次 `5555`）。

---

## 目录结构

```text
DirectADB/
├── README.md
├── LICENSE
├── THIRD_PARTY_NOTICES.txt          # 第三方开源组件许可声明（licenses/generate.ps1 生成）
├── licenses/                         # 生成许可声明用的配置与手写部分
├── apk/
│   └── DirectADB-v0.4.5.apk          # 预编译 Android 伴侣 App
├── pc/
│   ├── run_gui.py                    # Windows 桌面 GUI 入口（推荐）
│   ├── run_direct_adb.py             # CLI 命令行入口
│   ├── direct_adb/                   # 核心调度、ADB、Wi-Fi Direct、VPN 路由、连接确认模块
│   ├── wfd-host/                     # Rust 原生 WinRT Wi-Fi Direct 并发宿主源码
│   └── scripts/                      # PowerShell 兜底宿主与图标脚本
└── android/                          # Android 伴侣 App 源码 (Kotlin + Gradle)
```

---

## 常见问题

- **为什么小米/OPPO 点 P2P 连接提示「通道正忙」？**
  - Android 的 `WifiP2pManager`（`p2p0` 副卡）要求手机系统 **WLAN 开关必须处于打开状态**（无需连上任何路由器），并且不能同时开启占用并发天线的「个人热点」。
- **为什么只点 P2P 副卡后显示「已通 · 等ADB」？**
  - 请确认手机端已开启系统「无线调试」或曾激活 `tcpip 5555`（手机重启后 5555 会失效，需要插线再激活一次）。
  - v0.4.4 起：手机拿到副卡地址后会立即经 `p2p0` 发信标，电脑在副卡接入后约 25 秒内持续扫描整个 `192.168.137.0/24`，一般不再需要手动重连。
- **如何从源码编译 Rust `wfd-host.exe`？**
  ```powershell
  cd pc/wfd-host
  cargo build --release
  # 将 target/release/wfd-host.exe 复制到 pc/bin/wfd-host.exe
  ```
- **如何重新打包 `DirectADB.exe`？**
  ```powershell
  cd pc
  .\build-exe.ps1          # 用 python.org 的 Python 建干净虚拟环境后打包（不要用 Anaconda）
  ```

---

## 许可证

DirectADB 本身使用 [MIT 许可证](LICENSE)。安装包里附带的第三方开源组件（Python 运行库、Pillow、qrcode、scrcpy、FFmpeg、libusb、SDL3、adb、gnirehtet 等）的版权与许可全文见 [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt)。打包 exe 后运行 `licenses/generate.ps1` 可重新生成。
