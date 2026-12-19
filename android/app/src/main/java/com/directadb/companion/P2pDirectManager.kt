package com.directadb.companion

import android.annotation.SuppressLint
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.MacAddress
import android.net.NetworkInfo
import android.net.wifi.WpsInfo
import android.net.wifi.p2p.WifiP2pConfig
import android.net.wifi.p2p.WifiP2pDevice
import android.net.wifi.p2p.WifiP2pManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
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
    /** 连续因「附近有电脑热点、等 Wi-Fi 连上」而推迟重连的次数（每次 5 秒）。 */
    private var hotspotWaitTicks = 0
    private var reconnectAttempts = 0
    /** 连续握手超时次数，连上后清零。 */
    private var handshakeFails = 0
    private var connectStartedAt = 0L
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
    /**
     * false = 搜索电脑后走 PBC 按键握手：Windows 会收到连接请求并（重新）登记这台手机，始终用它；
     * true = 用「热点名 + 密码」经 p2p0 加入电脑的组。实测 Windows 对没走过握手的 P2P 设备会直接拒绝关联
     * （status 17），而且电脑端热点名每次启动都会变，所以只在系统拒绝发起 PBC 时才用。
     */
    @Volatile
    private var usePassphraseFirst = false
    @Volatile
    private var passphraseAttempt = false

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
                                if (reconnectAttempts > 0) {
                                    connectAfterRefresh(mgr, ch, target.deviceName, target.deviceAddress)
                                } else {
                                    connectPeer(mgr, ch, target.deviceName, target.deviceAddress)
                                }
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
                            handshakeFails = 0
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
                        } else if (connectingInProgress &&
                            SystemClock.elapsedRealtime() - connectStartedAt >= JOIN_FAIL_MIN_MS
                        ) {
                            // 系统已判定这次入组失败，不用等满超时，马上重试
                            handshakeTimeoutRunnable?.let { t ->
                                cancelHandshakeTimeout()
                                t.run()
                            }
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
        if (mainWifiOnPcHotspot()) {
            rememberPcHotspotSsid()
            onState(false, "", "主 Wi-Fi 正连着电脑的热点。电脑网卡同时只能开一个直连组，要用副卡：先关闭电脑的「移动热点」，再在手机 WLAN 里断开该热点，然后点上方按钮")
            return
        }
        if (isAutoReconnect) {
            onState(false, "", "P2P 副卡断开，正在自动重连 ($reconnectAttempts/$MAX_RECONNECT_ATTEMPTS)...")
        } else {
            onState(false, "", "正在通过 P2P 副卡连接 $ssid ...")
        }

        val formattedSsid = if (ssid.startsWith("DIRECT-")) ssid else "DIRECT-P2-$ssid"
        pendingSsid = formattedSsid
        pendingPass = passphrase
        pendingPeerConnect = true

        val next = Runnable {
            if (usePassphraseFirst) {
                joinWithPassphrase(mgr, ch, formattedSsid, passphrase) {
                    // 密码方式被系统直接拒绝：改走搜索 + PBC
                    usePassphraseFirst = false
                    pendingPeerConnect = true
                    startDiscoveryOrFallback(mgr, ch, formattedSsid, passphrase)
                }
            } else {
                startDiscoveryOrFallback(mgr, ch, formattedSsid, passphrase)
            }
        }
        mgr.removeGroup(ch, object : WifiP2pManager.ActionListener {
            override fun onSuccess() {
                next.run()
            }
            override fun onFailure(reason: Int) {
                next.run()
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
        val tip = if (handshakeFails >= 3) "\n一直连不上：请在电脑端点「重置副卡配对」后再试" else ""
        onState(false, "", "P2P 副卡断开，${delaySec} 秒后自动重连 ($reconnectAttempts/$MAX_RECONNECT_ATTEMPTS)...$tip")
        lateinit var task: Runnable
        task = Runnable {
            if (!userDisconnected && mainWifiOnPcHotspot()) {
                // 主 Wi-Fi 正连着电脑热点：电脑的直连组此时被热点占着，重连只会白白失败，
                // 还可能让 Windows 卡住这台手机后续的连接请求。暂停计数，等手机离开热点再连。
                rememberPcHotspotSsid()
                hotspotWaitTicks = 0
                onState(false, "", "已通过电脑热点直连；热点关闭后会自动切回 P2P 副卡")
                mainHandler.postDelayed(task, 5_000L)
                return@Runnable
            }
            if (!userDisconnected && hotspotWaitTicks < HOTSPOT_WAIT_MAX_TICKS && pcHotspotNearby()) {
                // 电脑刚开了移动热点、手机 Wi-Fi 还没连上：此时发 P2P 请求会占住射频拖慢 Wi-Fi 入网，
                // 而且请求会落到热点上，让 Windows 之后一阵子都不理这台手机。先等 Wi-Fi 连热点。
                hotspotWaitTicks += 1
                onState(false, "", "发现电脑的移动热点，正在等 Wi-Fi 连上它...")
                mainHandler.postDelayed(task, 5_000L)
                return@Runnable
            }
            hotspotWaitTicks = 0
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
                        if (formattedSsid == DEFAULT_PC_SSID) {
                            // 电脑端默认热点名每次启动都会变（DIRECT-xx-DirectADB），按旧名字加入必然失败，继续搜索即可
                            Log.d("P2pDirect", "No P2P peer found in ${DISCOVERY_TIMEOUT_MS / 1000}s, retry discovery")
                            onState(false, "", "没搜到电脑的副卡信号：请确认电脑端已一键启动，且电脑「移动热点」已关闭")
                            if (reconnectAttempts < MAX_RECONNECT_ATTEMPTS) scheduleAutoReconnect()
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

    /** 用热点名 + 密码经 p2p0 加入电脑已建好的组：只需密码，不依赖 Windows 的 Wi-Fi Direct 配对记录。 */
    @SuppressLint("MissingPermission")
    private fun joinWithPassphrase(
        mgr: WifiP2pManager,
        ch: WifiP2pManager.Channel,
        formattedSsid: String,
        passphrase: String,
        onFail: () -> Unit
    ) {
        pendingPeerConnect = false
        currentTargetAddr = ""
        onState(false, "", "正在用热点密码通过 P2P 副卡加入 $formattedSsid ...")
        val config = WifiP2pConfig.Builder()
            .setNetworkName(formattedSsid)
            .setPassphrase(passphrase)
            .enablePersistentMode(false)
            .build()
        Log.d("P2pDirect", "Joining $formattedSsid by passphrase")
        doConnect(mgr, ch, config, formattedSsid, onFail, viaPassphrase = true)
    }

    /**
     * 自动重连时电脑往往刚重启副卡、换了热点名，而系统里还留着上一个名字的搜索结果。
     * 立刻连接会拿旧凭据去连已经不存在的组，白等一整个握手超时；先多搜一会儿，等结果刷新再连。
     */
    @SuppressLint("MissingPermission")
    private fun connectAfterRefresh(mgr: WifiP2pManager, ch: WifiP2pManager.Channel, name: String, address: String) {
        cancelHandshakeTimeout()
        connectingInProgress = true
        connectStartedAt = SystemClock.elapsedRealtime()
        mgr.discoverPeers(ch, null)
        val task = Runnable {
            handshakeTimeoutRunnable = null
            if (!userDisconnected) connectPeer(mgr, ch, name, address)
        }
        handshakeTimeoutRunnable = task // 复用握手定时器，取消连接时会一并清掉
        mainHandler.postDelayed(task, RECONNECT_REFRESH_MS)
    }

    private fun connectPeer(
        mgr: WifiP2pManager,
        ch: WifiP2pManager.Channel,
        name: String,
        address: String,
        onFail: (() -> Unit)? = null
    ) {
        // 必须是「临时组」：默认的持久组会被系统存下来，下次跳过按键握手直接用旧凭据重连，
        // 一旦 Windows 丢了配对记录就会一直被拒绝（status 17），而且应用无权删掉系统里的旧凭据。
        val cfg = try {
            WifiP2pConfig.Builder()
                .setDeviceAddress(MacAddress.fromString(address))
                .enablePersistentMode(false)
                .build()
        } catch (_: Throwable) {
            WifiP2pConfig().apply { deviceAddress = address }
        }.apply {
            wps.setup = WpsInfo.PBC
            groupOwnerIntent = 0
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
        onFail: (() -> Unit)? = null,
        viaPassphrase: Boolean = false
    ) {
        cancelHandshakeTimeout()
        connectingInProgress = true
        connectStartedAt = SystemClock.elapsedRealtime()
        passphraseAttempt = viaPassphrase
        mgr.connect(ch, config, object : WifiP2pManager.ActionListener {
            override fun onSuccess() {
                onState(false, "", "正在等待电脑响应（还没连上）...")
                val timeoutTask = Runnable {
                    connectingInProgress = false
                    if (findP2pIp().isEmpty() && !userDisconnected) {
                        handshakeFails += 1
                        Log.d("P2pDirect", "Handshake timeout #$handshakeFails for $ssid ($currentTargetAddr), cancelling")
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
                // 首次配对 + DHCP 实测可达 12 秒以上，太早取消会让电脑端白忙一场
                mainHandler.postDelayed(timeoutTask, HANDSHAKE_TIMEOUT_MS)

                // 延迟查询一次 IP，防止部分 ROM 广播延迟
                Thread {
                    for (i in 1..26) {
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
                var missing = 0
                while (keepaliveRunning) {
                    try {
                        sock.send(DatagramPacket(payload, payload.size, target, 37556))
                    } catch (_: Exception) {
                    }
                    for (step in 1..KEEPALIVE_INTERVAL_SEC) {
                        if (!keepaliveRunning) break
                        Thread.sleep(1000)
                    }
                    // 系统的断开通知可能漏掉或被握手状态挡住，那样界面会一直停在「已通 · 等ADB」；以真实地址为准
                    missing = if (findP2pIp() == localP2pIp) 0 else missing + 1
                    if (missing >= 2 && keepaliveRunning) {
                        mainHandler.post { onLinkLost(localP2pIp) }
                        break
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

    /** 回到界面时核对副卡是否真的还在：系统会冻结后台应用并扣下断开通知，界面可能停在旧状态。 */
    fun verifyLink() {
        if (keepaliveRunning && findP2pIp().isEmpty()) onLinkLost("p2p")
    }

    private fun onLinkLost(oldIp: String) {
        if (userDisconnected || !keepaliveRunning) return
        Log.d("P2pDirect", "Link lost without notice, $oldIp is gone")
        stopKeepalive()
        val ip = findP2pIp()
        if (ip.isNotEmpty()) {
            startKeepalive(ip)
            onState(true, ip, "📡 P2P 副卡已直连 ($ip)，主网/5G 不断网")
            return
        }
        if (handshakeTimeoutRunnable != null || reconnectScheduled) {
            onState(false, "", "P2P 副卡断开，正在自动重连...")
            return
        }
        connectingInProgress = false
        pendingPeerConnect = false
        wasConnected = true
        reconnectAttempts = 0
        scheduleAutoReconnect()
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
        list.firstOrNull { (iface, _) -> iface.contains("p2p", ignoreCase = true) }?.let { return it.second }
        // 个别 ROM 的副卡接口名不含 p2p；但主 Wi-Fi(wlan0) 连着电脑热点时也是 192.168.137.x，不能算副卡
        return list.firstOrNull { (iface, ip) -> ip.startsWith("192.168.137.") && iface != "wlan0" }?.second ?: ""
    }

    /** 主 Wi-Fi 正连着电脑的热点（同一个组）：此时副卡再加入同一个组通常会失败。 */
    private val prefs by lazy { appContext.getSharedPreferences("p2p_direct", Context.MODE_PRIVATE) }

    /** 记下电脑移动热点的名字（手机连上它时），以后据此判断电脑是否开着热点。 */
    @Suppress("DEPRECATION")
    private fun rememberPcHotspotSsid() {
        val wm = appContext.getSystemService(Context.WIFI_SERVICE) as? android.net.wifi.WifiManager ?: return
        val ssid = try { wm.connectionInfo?.ssid?.trim('"').orEmpty() } catch (_: Throwable) { "" }
        if (ssid.isNotEmpty() && ssid != "<unknown ssid>" && ssid != prefs.getString("pc_hotspot_ssid", "")) {
            prefs.edit().putString("pc_hotspot_ssid", ssid).apply()
        }
    }

    /** 最近 20 秒的 Wi-Fi 扫描里能看到电脑的移动热点（且手机还没连上它）。 */
    @SuppressLint("MissingPermission")
    private fun pcHotspotNearby(): Boolean {
        val ssid = prefs.getString("pc_hotspot_ssid", "").orEmpty()
        if (ssid.isEmpty()) return false
        val wm = appContext.getSystemService(Context.WIFI_SERVICE) as? android.net.wifi.WifiManager ?: return false
        if (!wm.isWifiEnabled) return false
        val nowUs = android.os.SystemClock.elapsedRealtime() * 1000
        return try {
            @Suppress("DEPRECATION")
            wm.scanResults.any { it.SSID == ssid && nowUs - it.timestamp < 20_000_000L }
        } catch (_: Throwable) {
            false
        }
    }

    private fun mainWifiOnPcHotspot(): Boolean =
        NetworkHelper.getLocalIpv4List().any { (iface, ip) -> iface == "wlan0" && ip.startsWith("192.168.137.") }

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
        private const val HANDSHAKE_TIMEOUT_MS = 20_000L
        private const val RECONNECT_REFRESH_MS = 2_500L
        private const val JOIN_FAIL_MIN_MS = 8_000L
        /** 电脑端默认热点名：电脑每次启动会把它换成 DIRECT-xx-DirectADB，所以不能拿它直接按名字加入。 */
        private const val DEFAULT_PC_SSID = "DIRECT-P2-DirectADB"
        /** 看到电脑热点时最多等 Wi-Fi 连它 8×5 秒，之后照常重连 P2P。 */
        private const val HOTSPOT_WAIT_MAX_TICKS = 8
        /** 搜索电脑的超时窗口（12 秒内每 3.5 秒全信道补扫一次，搜到立即连接）。 */
        private const val DISCOVERY_TIMEOUT_MS = 12_000L
        private const val DISCOVERY_RESCAN_MS = 3_500L
        /** 前 6 次快连 + 18 次每 15 秒慢扫，总计覆盖 ~5 分钟电脑重启窗口。 */
        private const val MAX_RECONNECT_ATTEMPTS = 24
        /** 副卡心跳间隔：25 秒太长，Windows 邻居表和射频省电都可能先把链路判死 */
        private const val KEEPALIVE_INTERVAL_SEC = 8
    }
}
