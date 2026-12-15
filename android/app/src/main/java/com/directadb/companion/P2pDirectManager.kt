package com.directadb.companion

import android.annotation.SuppressLint
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.NetworkInfo
import android.net.wifi.WpsInfo
import android.net.wifi.p2p.WifiP2pConfig
import android.net.wifi.p2p.WifiP2pDevice
import android.net.wifi.p2p.WifiP2pManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.util.Log
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress

/**
 * 利用手机独立 Wi-Fi P2P 副卡 (p2p0 / p2p-wlan0-0) 直连电脑并发通道。
 * 保持主网卡 wlan0 (有网 Wi-Fi) 或 5G 移动数据完全不断网，仅将 192.168.137.0/24 调试流量走副卡。
 */
class P2pDirectManager(
    context: Context,
    private val trust: TrustStore,
    /** 首次遇到某台电脑时请用户确认；返回 false 表示当前无前台界面可弹窗 */
    private val onConfirmPeer: (name: String, address: String) -> Boolean,
    private val onState: (connected: Boolean, p2pIp: String, statusText: String) -> Unit
) {
    private val appContext: Context = context.applicationContext
    private var manager: WifiP2pManager? = null
    private var channel: WifiP2pManager.Channel? = null
    private var receiver: BroadcastReceiver? = null
    private var registered = false
    private var wifiLock: android.net.wifi.WifiManager.WifiLock? = null
    private val mainHandler = Handler(Looper.getMainLooper())
    @Volatile
    private var pendingPeerConnect = false
    @Volatile
    private var connectingInProgress = false
    @Volatile
    private var awaitingConfirm = false
    @Volatile
    private var blockedPeerSeen = false
    @Volatile
    private var userDisconnected = false
    @Volatile
    private var wasConnected = false
    @Volatile
    private var reconnectScheduled = false
    private var reconnectAttempts = 0
    @Volatile
    private var keepaliveRunning = false
    private var keepaliveThread: Thread? = null
    private var pendingSsid = ""
    private var pendingPass = ""
    @Volatile
    private var currentTargetAddr = ""
    private val failedPeerAddrs = HashSet<String>()
    private var handshakeTimeoutRunnable: Runnable? = null
    private var autoReconnectRunnable: Runnable? = null
    private var discoveryFallbackRunnable: Runnable? = null
    private var discoveryRescanRunnable: Runnable? = null

    private fun getLastGoAddr(): String {
        return appContext.getSharedPreferences("direct_adb_prefs", Context.MODE_PRIVATE)
            .getString("last_p2p_go_addr", "") ?: ""
    }

    private fun saveLastGoAddr(addr: String) {
        if (addr.isBlank()) return
        appContext.getSharedPreferences("direct_adb_prefs", Context.MODE_PRIVATE)
            .edit().putString("last_p2p_go_addr", addr).apply()
    }

    private fun cancelHandshakeTimeout() {
        handshakeTimeoutRunnable?.let { mainHandler.removeCallbacks(it) }
        handshakeTimeoutRunnable = null
    }

    private fun cancelDiscoveryRescan() {
        discoveryRescanRunnable?.let { mainHandler.removeCallbacks(it) }
        discoveryRescanRunnable = null
    }

    private fun cancelPendingTimers() {
        cancelHandshakeTimeout()
        cancelDiscoveryRescan()
        autoReconnectRunnable?.let { mainHandler.removeCallbacks(it) }
        autoReconnectRunnable = null
        discoveryFallbackRunnable?.let { mainHandler.removeCallbacks(it) }
        discoveryFallbackRunnable = null
        reconnectScheduled = false
    }

    fun init() {
        if (manager != null) return
        manager = appContext.getSystemService(Context.WIFI_P2P_SERVICE) as? WifiP2pManager
        channel = manager?.initialize(appContext, Looper.getMainLooper(), null)
    }

    /** 启动时同步系统已存在的 P2P 副卡连接状态，确保应用重开或升级后立即接管保活与断线自动重连。 */
    fun syncExistingConnection(defaultSsid: String = "DIRECT-P2-DirectADB", defaultPass: String = "DirectADB88") {
        val ip = findP2pIp()
        if (ip.isEmpty()) return
        init()
        if (manager == null || channel == null) return
        pendingSsid = defaultSsid
        pendingPass = defaultPass
        wasConnected = true
        userDisconnected = false
        ensureReceiver()
        startKeepalive(ip)
        onState(true, ip, "📡 P2P 副卡已直连 ($ip)，主网/5G 不断网")
    }

    @SuppressLint("MissingPermission")
    private fun ensureReceiver() {
        if (registered) return
        val filter = IntentFilter().apply {
            addAction(WifiP2pManager.WIFI_P2P_CONNECTION_CHANGED_ACTION)
            addAction(WifiP2pManager.WIFI_P2P_STATE_CHANGED_ACTION)
            addAction(WifiP2pManager.WIFI_P2P_PEERS_CHANGED_ACTION)
        }
        val rec = object : BroadcastReceiver() {
            override fun onReceive(ctx: Context?, intent: Intent?) {
                when (intent?.action) {
                    WifiP2pManager.WIFI_P2P_PEERS_CHANGED_ACTION -> {
                        if (!pendingPeerConnect) return
                        val mgr = manager ?: return
                        val ch = channel ?: return
                        mgr.requestPeers(ch) { peers ->
                            val found = peers?.deviceList ?: emptyList()
                            val list = found.filterNot { trust.isBlocked(TrustStore.p2pKey(it.deviceAddress), it.deviceName) }
                            if (list.size < found.size) blockedPeerSeen = true
                            for (d in list) {
                                Log.d("P2pDirect", "Peer: name=${d.deviceName} addr=${d.deviceAddress} isGO=${d.isGroupOwner} status=${d.status}")
                            }
                            val savedAddr = getLastGoAddr()
                            var target: WifiP2pDevice? = if (savedAddr.isNotEmpty()) {
                                list.firstOrNull {
                                    it.deviceAddress.equals(savedAddr, ignoreCase = true) &&
                                        !failedPeerAddrs.contains(it.deviceAddress.lowercase())
                                }
                            } else null

                            if (target == null) {
                                val candidates = list.filter {
                                    it.isGroupOwner ||
                                        it.deviceName.contains("DESKTOP", ignoreCase = true) ||
                                        it.deviceName.contains("DirectADB", ignoreCase = true)
                                }
                                target = candidates.firstOrNull {
                                    !failedPeerAddrs.contains(it.deviceAddress.lowercase())
                                }
                                if (target == null && candidates.isNotEmpty()) {
                                    failedPeerAddrs.clear()
                                    target = candidates.firstOrNull()
                                }
                            }
                            if (target != null && pendingPeerConnect) {
                                pendingPeerConnect = false
                                cancelDiscoveryRescan()
                                discoveryFallbackRunnable?.let { mainHandler.removeCallbacks(it) }
                                discoveryFallbackRunnable = null
                                currentTargetAddr = target.deviceAddress
                                if (!trust.isTrusted(TrustStore.p2pKey(target.deviceAddress))) {
                                    awaitingConfirm = true
                                    onState(false, "", "正在等待你确认是否连接 ${target.deviceName} ...")
                                    val shown = onConfirmPeer(target.deviceName, target.deviceAddress)
                                    if (!shown) {
                                        awaitingConfirm = false
                                        onState(false, "", "发现未授权电脑 ${target.deviceName}，请打开应用确认")
                                    }
                                    return@requestPeers
                                }
                                connectPeer(mgr, ch, target.deviceName, target.deviceAddress)
                            }
                        }
                    }
                    WifiP2pManager.WIFI_P2P_CONNECTION_CHANGED_ACTION -> {
                        @Suppress("DEPRECATION")
                        val netInfo = intent.getParcelableExtra<NetworkInfo>(WifiP2pManager.EXTRA_NETWORK_INFO)
                        Log.d("P2pDirect", "CONNECTION_CHANGED isConnected=${netInfo?.isConnected}")
                        if (netInfo?.isConnected == true) {
                            cancelPendingTimers()
                            pendingPeerConnect = false
                            connectingInProgress = false
                            failedPeerAddrs.clear()
                            wasConnected = true
                            reconnectAttempts = 0
                            manager?.let { m ->
                                channel?.let { c ->
                                    m.requestGroupInfo(c) { grp ->
                                        val goAddr = grp?.owner?.deviceAddress ?: currentTargetAddr
                                        if (goAddr.isNotEmpty()) {
                                            saveLastGoAddr(goAddr)
                                        }
                                    }
                                }
                            }
                            queryP2pIpAndNotify()
                        } else if (!pendingPeerConnect && !connectingInProgress && !awaitingConfirm) {
                            stopKeepalive()
                            if (wasConnected && !userDisconnected && pendingSsid.isNotEmpty() && reconnectAttempts < MAX_RECONNECT_ATTEMPTS) {
                                scheduleAutoReconnect()
                            } else {
                                onState(false, "", "P2P 副卡未连接")
                            }
                        }
                    }
                }
            }
        }
        receiver = rec
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            appContext.registerReceiver(rec, filter, Context.RECEIVER_NOT_EXPORTED)
        } else {
            appContext.registerReceiver(rec, filter)
        }
        registered = true
    }

    /** 清理残留的持久化 P2P 组，防止小米 HyperOS 走 REINVOKE 跳过 PBC 握手导致电脑端拒绝关联。 */
    private fun clearPersistentGroups(mgr: WifiP2pManager, ch: WifiP2pManager.Channel) {
        try {
            val method = WifiP2pManager::class.java.getMethod(
                "deletePersistentGroup",
                WifiP2pManager.Channel::class.java,
                Int::class.javaPrimitiveType,
                WifiP2pManager.ActionListener::class.java
            )
            for (netId in 0..16) {
                try {
                    method.invoke(mgr, ch, netId, null)
                } catch (_: Throwable) {
                }
            }
        } catch (_: Throwable) {
        }
    }

    @SuppressLint("MissingPermission")
    fun connect(ssid: String, passphrase: String) {
        userDisconnected = false
        wasConnected = false
        reconnectAttempts = 0
        connectingInProgress = false
        awaitingConfirm = false
        blockedPeerSeen = false
        cancelPendingTimers()
        mainHandler.removeCallbacksAndMessages(null)
        connectInternal(ssid, passphrase, isAutoReconnect = false)
    }

    @SuppressLint("MissingPermission")
    private fun connectInternal(ssid: String, passphrase: String, isAutoReconnect: Boolean) {
        init()
        val mgr = manager
        val ch = channel
        if (mgr == null || ch == null) {
            onState(false, "", "设备不支持 Wi-Fi P2P 副卡")
            return
        }
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) {
            onState(false, "", "P2P 免密直连需要 Android 10 及以上系统")
            return
        }

        ensureReceiver()
        if (isAutoReconnect) {
            onState(false, "", "P2P 副卡断开，正在自动重连 ($reconnectAttempts/$MAX_RECONNECT_ATTEMPTS)...")
        } else {
            onState(false, "", "正在通过 P2P 副卡连接 $ssid ...")
        }

        val formattedSsid = if (ssid.startsWith("DIRECT-")) ssid else "DIRECT-P2-$ssid"
        pendingSsid = formattedSsid
        pendingPass = passphrase
        pendingPeerConnect = true

        // 先清理残留的持久化组与旧 P2P 组，再发起全信道 P2P 发现 + 直连
        clearPersistentGroups(mgr, ch)
        mgr.removeGroup(ch, object : WifiP2pManager.ActionListener {
            override fun onSuccess() {
                startDiscoveryOrFallback(mgr, ch, formattedSsid, passphrase)
            }
            override fun onFailure(reason: Int) {
                startDiscoveryOrFallback(mgr, ch, formattedSsid, passphrase)
            }
        })
    }

    private fun scheduleAutoReconnect() {
        if (reconnectScheduled || userDisconnected || findP2pIp().isNotEmpty()) return
        reconnectScheduled = true
        reconnectAttempts += 1
        // 前 6 次每 2.5 秒快连；第 7~24 次每 15 秒慢扫（覆盖电脑重启约 5 分钟窗口）
        val delayMs = if (reconnectAttempts <= 6) 2500L else 15_000L
        val delaySec = if (delayMs == 2500L) "2.5" else "15"
        onState(false, "", "P2P 副卡断开，${delaySec} 秒后自动重连 ($reconnectAttempts/$MAX_RECONNECT_ATTEMPTS)...")
        val task = Runnable {
            reconnectScheduled = false
            autoReconnectRunnable = null
            if (!userDisconnected && pendingSsid.isNotEmpty() && findP2pIp().isEmpty()) {
                Log.d("P2pDirect", "Auto-reconnecting attempt $reconnectAttempts to $pendingSsid")
                connectInternal(pendingSsid, pendingPass, isAutoReconnect = true)
            }
        }
        autoReconnectRunnable = task
        mainHandler.postDelayed(task, delayMs)
    }

    @SuppressLint("MissingPermission")
    private fun startDiscoveryOrFallback(
        mgr: WifiP2pManager,
        ch: WifiP2pManager.Channel,
        formattedSsid: String,
        passphrase: String
    ) {
        discoveryFallbackRunnable?.let { mainHandler.removeCallbacks(it) }
        cancelDiscoveryRescan()
        mgr.discoverPeers(ch, object : WifiP2pManager.ActionListener {
            override fun onSuccess() {
                Log.d("P2pDirect", "discoverPeers started")
                onState(false, "", "正在搜索电脑（最多 ${DISCOVERY_TIMEOUT_MS / 1000} 秒）...")

                // 当 wlan0 开启但未连路由器时，系统后台扫描可能抢占首轮 5GHz 全信道扫描；每 3.5 秒补扫一次
                val rescan = object : Runnable {
                    override fun run() {
                        if (!pendingPeerConnect || userDisconnected) return
                        try {
                            mgr.stopPeerDiscovery(ch, object : WifiP2pManager.ActionListener {
                                override fun onSuccess() {
                                    if (pendingPeerConnect && !userDisconnected) {
                                        mgr.discoverPeers(ch, null)
                                    }
                                }
                                override fun onFailure(reason: Int) {
                                    if (pendingPeerConnect && !userDisconnected) {
                                        mgr.discoverPeers(ch, null)
                                    }
                                }
                            })
                        } catch (_: Exception) {
                        }
                        if (pendingPeerConnect && !userDisconnected) {
                            mainHandler.postDelayed(this, DISCOVERY_RESCAN_MS)
                        }
                    }
                }
                discoveryRescanRunnable = rescan
                mainHandler.postDelayed(rescan, DISCOVERY_RESCAN_MS)

                val fallback = Runnable {
                    discoveryFallbackRunnable = null
                    cancelDiscoveryRescan()
                    if (pendingPeerConnect && !userDisconnected) {
                        pendingPeerConnect = false
                        if (blockedPeerSeen) {
                            onState(false, "", "附近只有已拉黑的电脑，未连接")
                            return@Runnable
                        }
                        Log.d("P2pDirect", "No P2P peer found in ${DISCOVERY_TIMEOUT_MS / 1000}s, fallback to SSID+Passphrase")
                        val config = WifiP2pConfig.Builder()
                            .setNetworkName(formattedSsid)
                            .setPassphrase(passphrase)
                            .build()
                        doConnect(mgr, ch, config, formattedSsid)
                    }
                }
                discoveryFallbackRunnable = fallback
                mainHandler.postDelayed(fallback, DISCOVERY_TIMEOUT_MS)
            }

            override fun onFailure(reason: Int) {
                Log.d("P2pDirect", "discoverPeers failed reason=$reason, fallback to SSID+Passphrase")
                pendingPeerConnect = false
                val config = WifiP2pConfig.Builder()
                    .setNetworkName(formattedSsid)
                    .setPassphrase(passphrase)
                    .build()
                doConnect(mgr, ch, config, formattedSsid)
            }
        })
    }

    private fun connectPeer(
        mgr: WifiP2pManager,
        ch: WifiP2pManager.Channel,
        name: String,
        address: String,
        onFail: (() -> Unit)? = null
    ) {
        val cfg = WifiP2pConfig().apply {
            deviceAddress = address
            wps.setup = WpsInfo.PBC
            groupOwnerIntent = 0
        }
        try {
            val netIdField = WifiP2pConfig::class.java.getDeclaredField("netId")
            netIdField.isAccessible = true
            netIdField.setInt(cfg, -1) // NETWORK_ID_TEMPORARY: 强制全新 PBC 协商，避免复用失效持久化组
        } catch (_: Throwable) {
        }
        Log.d("P2pDirect", "Connecting via peer discovery to $name ($address)")
        doConnect(mgr, ch, cfg, name, onFail)
    }

    /**
     * 用户在确认框点了允许：直接连接刚才发现的这台，不重新搜索
     * （部分机型再次搜索很慢，会超时落入备用路径而连不上）。确认太久、对方已从列表消失时才重新搜索。
     */
    fun approvePeer(name: String, address: String) {
        if (!awaitingConfirm) return
        awaitingConfirm = false
        val mgr = manager ?: return
        val ch = channel ?: return
        cancelPendingTimers()
        currentTargetAddr = address
        connectPeer(mgr, ch, name, address) { connect(pendingSsid, pendingPass) }
    }

    @SuppressLint("MissingPermission")
    private fun doConnect(
        mgr: WifiP2pManager,
        ch: WifiP2pManager.Channel,
        config: WifiP2pConfig,
        ssid: String,
        onFail: (() -> Unit)? = null
    ) {
        cancelHandshakeTimeout()
        connectingInProgress = true
        mgr.connect(ch, config, object : WifiP2pManager.ActionListener {
            override fun onSuccess() {
                onState(false, "", "正在等待电脑响应（还没连上）...")
                val timeoutTask = Runnable {
                    connectingInProgress = false
                    if (findP2pIp().isEmpty() && !userDisconnected) {
                        Log.d("P2pDirect", "Handshake 12s timeout for $ssid ($currentTargetAddr), cancelling")
                        if (currentTargetAddr.isNotEmpty()) {
                            failedPeerAddrs.add(currentTargetAddr.lowercase())
                        }
                        try {
                            mgr.cancelConnect(ch, null)
                        } catch (_: Exception) {
                        }
                        if (reconnectAttempts < MAX_RECONNECT_ATTEMPTS) {
                            wasConnected = true
                            scheduleAutoReconnect()
                        } else {
                            onState(false, "", "P2P 副卡握手超时，请重试")
                        }
                    }
                }
                handshakeTimeoutRunnable = timeoutTask
                mainHandler.postDelayed(timeoutTask, 12000L)

                // 延迟查询一次 IP，防止部分 ROM 广播延迟
                Thread {
                    for (i in 1..6) {
                        Thread.sleep(700)
                        val ip = findP2pIp()
                        if (ip.isNotEmpty()) {
                            cancelHandshakeTimeout()
                            startKeepalive(ip)
                            onState(true, ip, "📡 P2P 副卡已直连 ($ip)，主网/5G 不断网")
                            break
                        }
                    }
                }.start()
            }

            override fun onFailure(reason: Int) {
                Log.d("P2pDirect", "connect failed reason=$reason")
                connectingInProgress = false
                cancelHandshakeTimeout()
                if (onFail != null) {
                    onFail()
                    return
                }
                val hint = when (reason) {
                    WifiP2pManager.P2P_UNSUPPORTED -> "系统不支持 P2P"
                    WifiP2pManager.BUSY -> "P2P 通道正忙，请稍后重试"
                    else -> "连接失败(code=$reason)，请确认电脑已开启「Wi-Fi Direct 并发」"
                }
                onState(false, "", hint)
            }
        })
    }

    private fun queryP2pIpAndNotify() {
        Thread {
            // 电脑端 DHCP 分配地址有时要 5~10 秒；只等 2 秒会错过，导致心跳/信标不走副卡，一直卡在「等ADB」
            for (i in 1..60) {
                val ip = findP2pIp()
                if (ip.isNotEmpty()) {
                    startKeepalive(ip)
                    onState(true, ip, "📡 P2P 副卡已直连 ($ip)，主网/5G 不断网")
                    return@Thread
                }
                if (i == 4) onState(true, "", "📡 P2P 副卡已连接，正在获取地址...")
                try {
                    Thread.sleep(500)
                } catch (_: InterruptedException) {
                    return@Thread
                }
            }
            onState(true, "", "📡 P2P 副卡已连接，但 30 秒内未拿到地址，请点重连")
        }.start()
    }

    private fun acquireLowLatencyWifiLock() {
        try {
            if (wifiLock?.isHeld == true) return
            val wm = appContext.getSystemService(Context.WIFI_SERVICE) as? android.net.wifi.WifiManager ?: return
            val mode = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                android.net.wifi.WifiManager.WIFI_MODE_FULL_LOW_LATENCY
            } else {
                @Suppress("DEPRECATION")
                android.net.wifi.WifiManager.WIFI_MODE_FULL_HIGH_PERF
            }
            val lock = wm.createWifiLock(mode, "DirectADB:P2pLowLatency").apply {
                setReferenceCounted(false)
                acquire()
            }
            wifiLock = lock
        } catch (_: Throwable) {
        }
    }

    private fun releaseWifiLock() {
        try {
            if (wifiLock?.isHeld == true) {
                wifiLock?.release()
            }
        } catch (_: Throwable) {
        }
        wifiLock = null
    }

    private fun startKeepalive(localP2pIp: String) {
        acquireLowLatencyWifiLock()
        if (keepaliveRunning) return
        keepaliveRunning = true
        val t = Thread {
            val payload = byteArrayOf(0x4B) // 'K'
            var sock: DatagramSocket? = null
            try {
                sock = DatagramSocket(0, InetAddress.getByName(localP2pIp))
                val target = InetAddress.getByName("192.168.137.1")
                while (keepaliveRunning) {
                    try {
                        sock.send(DatagramPacket(payload, payload.size, target, 37556))
                    } catch (_: Exception) {
                    }
                    for (step in 1..KEEPALIVE_INTERVAL_SEC) {
                        if (!keepaliveRunning) break
                        Thread.sleep(1000)
                    }
                }
            } catch (_: Exception) {
            } finally {
                try {
                    sock?.close()
                } catch (_: Exception) {
                }
            }
        }
        t.isDaemon = true
        keepaliveThread = t
        t.start()
    }

    private fun stopKeepalive() {
        keepaliveRunning = false
        keepaliveThread?.interrupt()
        keepaliveThread = null
        releaseWifiLock()
    }

    fun hasActiveP2pIp(): Boolean = findP2pIp().isNotEmpty()

    private fun findP2pIp(): String {
        val list = NetworkHelper.getLocalIpv4List()
        for ((iface, ip) in list) {
            if (iface.contains("p2p", ignoreCase = true) || ip.startsWith("192.168.137.")) {
                return ip
            }
        }
        return ""
    }

    /** 用户在确认框点了取消：本次不再连这台，下次点击会尝试附近其他电脑。 */
    fun declinePeer(address: String) {
        disconnect()
        failedPeerAddrs.add(address.lowercase())
    }

    @SuppressLint("MissingPermission")
    fun disconnect() {
        awaitingConfirm = false
        userDisconnected = true
        wasConnected = false
        connectingInProgress = false
        cancelPendingTimers()
        failedPeerAddrs.clear()
        mainHandler.removeCallbacksAndMessages(null)
        pendingPeerConnect = false
        stopKeepalive()
        val mgr = manager ?: return
        val ch = channel ?: return
        try {
            mgr.cancelConnect(ch, null)
            mgr.removeGroup(ch, null)
        } catch (_: Exception) {
        }
        onState(false, "", "已断开 P2P 副卡连接")
    }

    fun release() {
        stopKeepalive()
        if (registered) {
            try {
                appContext.unregisterReceiver(receiver)
            } catch (_: Exception) {
            }
            registered = false
        }
    }

    companion object {
        /** 搜索电脑的超时窗口（12 秒内每 3.5 秒全信道补扫一次，搜到立即连接）。 */
        private const val DISCOVERY_TIMEOUT_MS = 12_000L
        private const val DISCOVERY_RESCAN_MS = 3_500L
        /** 前 6 次快连 + 18 次每 15 秒慢扫，总计覆盖 ~5 分钟电脑重启窗口。 */
        private const val MAX_RECONNECT_ATTEMPTS = 24
        /** 副卡心跳间隔：25 秒太长，Windows 邻居表和射频省电都可能先把链路判死 */
        private const val KEEPALIVE_INTERVAL_SEC = 8
    }
}
