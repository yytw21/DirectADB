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
    private val context: Context,
    private val trust: TrustStore,
    /** 首次遇到某台电脑时请用户确认；允许后由调用方调用 approvePeer */
    private val onConfirmPeer: (name: String, address: String) -> Unit,
    private val onState: (connected: Boolean, p2pIp: String, statusText: String) -> Unit
) {
    private var manager: WifiP2pManager? = null
    private var channel: WifiP2pManager.Channel? = null
    private var receiver: BroadcastReceiver? = null
    private var registered = false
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

    private fun getLastGoAddr(): String {
        return context.getSharedPreferences("direct_adb_prefs", Context.MODE_PRIVATE)
            .getString("last_p2p_go_addr", "") ?: ""
    }

    private fun saveLastGoAddr(addr: String) {
        if (addr.isBlank()) return
        context.getSharedPreferences("direct_adb_prefs", Context.MODE_PRIVATE)
            .edit().putString("last_p2p_go_addr", addr).apply()
    }

    private fun cancelHandshakeTimeout() {
        handshakeTimeoutRunnable?.let { mainHandler.removeCallbacks(it) }
        handshakeTimeoutRunnable = null
    }

    private fun cancelPendingTimers() {
        cancelHandshakeTimeout()
        autoReconnectRunnable?.let { mainHandler.removeCallbacks(it) }
        autoReconnectRunnable = null
        discoveryFallbackRunnable?.let { mainHandler.removeCallbacks(it) }
        discoveryFallbackRunnable = null
        reconnectScheduled = false
    }

    fun init() {
        if (manager != null) return
        manager = context.getSystemService(Context.WIFI_P2P_SERVICE) as? WifiP2pManager
        channel = manager?.initialize(context, Looper.getMainLooper(), null)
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
                                currentTargetAddr = target.deviceAddress
                                if (!trust.isTrusted(TrustStore.p2pKey(target.deviceAddress))) {
                                    awaitingConfirm = true
                                    onState(false, "", "正在等待你确认是否连接 ${target.deviceName} ...")
                                    onConfirmPeer(target.deviceName, target.deviceAddress)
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
                            if (wasConnected && !userDisconnected && pendingSsid.isNotEmpty() && reconnectAttempts < 6) {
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
            context.registerReceiver(rec, filter, Context.RECEIVER_NOT_EXPORTED)
        } else {
            context.registerReceiver(rec, filter)
        }
        registered = true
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
            onState(false, "", "P2P 副卡断开，正在自动重连 ($reconnectAttempts/6)...")
        } else {
            onState(false, "", "正在通过 P2P 副卡连接 $ssid ...")
        }

        val formattedSsid = if (ssid.startsWith("DIRECT-")) ssid else "DIRECT-P2-$ssid"
        pendingSsid = formattedSsid
        pendingPass = passphrase
        pendingPeerConnect = true

        // 先尝试清理可能残留的旧 P2P 组，再发起 P2P 发现 + 直连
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
        onState(false, "", "P2P 副卡断开，2.5 秒后自动重连 ($reconnectAttempts/6)...")
        val task = Runnable {
            reconnectScheduled = false
            autoReconnectRunnable = null
            if (!userDisconnected && pendingSsid.isNotEmpty() && findP2pIp().isEmpty()) {
                Log.d("P2pDirect", "Auto-reconnecting attempt $reconnectAttempts to $pendingSsid")
                connectInternal(pendingSsid, pendingPass, isAutoReconnect = true)
            }
        }
        autoReconnectRunnable = task
        mainHandler.postDelayed(task, 2500L)
    }

    @SuppressLint("MissingPermission")
    private fun startDiscoveryOrFallback(
        mgr: WifiP2pManager,
        ch: WifiP2pManager.Channel,
        formattedSsid: String,
        passphrase: String
    ) {
        discoveryFallbackRunnable?.let { mainHandler.removeCallbacks(it) }
        mgr.discoverPeers(ch, object : WifiP2pManager.ActionListener {
            override fun onSuccess() {
                Log.d("P2pDirect", "discoverPeers started")
                onState(false, "", "正在搜索电脑（最多 ${DISCOVERY_TIMEOUT_MS / 1000} 秒）...")
                val fallback = Runnable {
                    discoveryFallbackRunnable = null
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
                onState(false, "", "P2P 副卡握手成功，等待分配调试 IP...")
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
                        if (reconnectAttempts < 6) {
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
            for (i in 1..5) {
                val ip = findP2pIp()
                if (ip.isNotEmpty()) {
                    startKeepalive(ip)
                    onState(true, ip, "📡 P2P 副卡已直连 ($ip)，主网/5G 不断网")
                    return@Thread
                }
                Thread.sleep(400)
            }
            onState(true, "", "📡 P2P 副卡已连接")
        }.start()
    }

    private fun startKeepalive(localP2pIp: String) {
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
                    for (step in 1..25) {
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
    }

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
                context.unregisterReceiver(receiver)
            } catch (_: Exception) {
            }
            registered = false
        }
    }

    companion object {
        /** 搜索电脑的最长等待时间；搜到会立即连接。部分机型搜索较慢，不能设得太短。 */
        private const val DISCOVERY_TIMEOUT_MS = 30_000L
    }
}
