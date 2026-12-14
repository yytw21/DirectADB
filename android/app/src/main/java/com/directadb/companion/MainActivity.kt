package com.directadb.companion

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.net.Uri
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.view.View
import android.view.WindowInsets
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import android.widget.Toast
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

class MainActivity : Activity() {
    private val uiHandler = Handler(Looper.getMainLooper())
    private var beaconSender: BeaconSender? = null
    private var broadcasting = false
    private var p2pManager: P2pDirectManager? = null
    private var p2pConnected = false
    private var p2pActive = false
    @Volatile
    private var hotspotOnMainWifi = false
    private var pcConfirmDialog: AlertDialog? = null
    private lateinit var trust: TrustStore
    private val declinedPcs = java.util.concurrent.ConcurrentHashMap.newKeySet<String>()
    private val confirmOpen = java.util.concurrent.atomic.AtomicBoolean(false)

    private var nsdManager: NsdManager? = null
    private var discoveryListener: NsdManager.DiscoveryListener? = null
    private var connManager: ConnectivityManager? = null
    private var wifiCallback: ConnectivityManager.NetworkCallback? = null

    @Volatile
    private var detectedPort: Int = 0
    @Volatile
    private var detectedSource: String = ""
    @Volatile
    private var autoEnableSupported: Boolean = false
    @Volatile
    private var lanConnected: Boolean = false
    @Volatile
    private var lanSharing: Boolean = false
    @Volatile

    private lateinit var tvConnBadge: TextView
    private lateinit var btnVersionUpdate: TextView
    private lateinit var tvStatus: TextView
    private lateinit var tvBeaconLog: TextView
    private lateinit var etAdbPort: EditText
    private lateinit var etPairPort: EditText
    private lateinit var etPairCode: EditText
    private lateinit var btnOneClick: Button
    private lateinit var btnP2pDirect: Button
    private lateinit var tvP2pStatus: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        val rootScroll = findViewById<View>(R.id.rootScroll)
        val density = resources.displayMetrics.density
        val padH = (18 * density).toInt()
        val padTopBase = (16 * density).toInt()
        val padBottomBase = (32 * density).toInt()
        rootScroll.setOnApplyWindowInsetsListener { v, insets ->
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                val sysBars = insets.getInsets(WindowInsets.Type.systemBars() or WindowInsets.Type.displayCutout())
                v.setPadding(padH + sysBars.left, padTopBase + sysBars.top, padH + sysBars.right, padBottomBase + sysBars.bottom)
            } else {
                @Suppress("DEPRECATION")
                v.setPadding(padH, padTopBase + insets.systemWindowInsetTop, padH, padBottomBase + insets.systemWindowInsetBottom)
            }
            insets
        }

        tvConnBadge = findViewById(R.id.tvConnBadge)
        btnVersionUpdate = findViewById(R.id.btnVersionUpdate)
        tvStatus = findViewById(R.id.tvStatus)
        tvBeaconLog = findViewById(R.id.tvBeaconLog)
        etAdbPort = findViewById(R.id.etAdbPort)
        etPairPort = findViewById(R.id.etPairPort)
        etPairCode = findViewById(R.id.etPairCode)
        btnOneClick = findViewById(R.id.btnOneClick)
        btnP2pDirect = findViewById(R.id.btnP2pDirect)
        tvP2pStatus = findViewById(R.id.tvP2pStatus)

        val currentVer = try {
            packageManager.getPackageInfo(packageName, 0).versionName ?: "0.4.3"
        } catch (_: Exception) {
            "0.4.3"
        }
        btnVersionUpdate.text = "无线ADB v$currentVer"
        btnVersionUpdate.setOnClickListener {
            checkAppUpdate(currentVer)
        }

        trust = TrustStore(this)
        findViewById<Button>(R.id.btnTrustList).setOnClickListener { showTrustList() }
        p2pManager = P2pDirectManager(this, trust, { name, address -> confirmP2pPeer(name, address) }) { connected, ip, rawText ->
            // 手机也可能把电脑热点当普通 Wi-Fi 连（占用主网卡 wlan0），这不是 P2P 副卡，要如实显示
            hotspotOnMainWifi = connected && NetworkHelper.getLocalIpv4List().any { (iface, addr) -> iface == "wlan0" && addr == ip }
            val statusText = if (hotspotOnMainWifi) {
                "📶 主 Wi-Fi 已连到电脑热点 ($ip)，未使用 P2P 副卡。想同时连其他 Wi-Fi，请先断开该热点再点上方按钮"
            } else rawText
            p2pConnected = connected && !hotspotOnMainWifi
            if (hotspotOnMainWifi) p2pActive = false
            if (!connected && !statusText.startsWith("正在") && !statusText.contains("握手成功") && !statusText.contains("自动重连")) {
                p2pActive = false
            }
            uiHandler.post {
                tvP2pStatus.text = statusText
                if (p2pConnected) {
                    btnP2pDirect.text = "■ 断开 P2P 副卡 ($ip)"
                    refreshStatus()
                } else if (!p2pActive) {
                    btnP2pDirect.text = "📡 P2P 副卡直连电脑（不断原网/5G）"
                }
                if (hotspotOnMainWifi) refreshStatus()
                updateConnectionBadge()
            }
        }

        btnP2pDirect.setOnClickListener {
            if (p2pActive || p2pConnected) {
                p2pActive = false
                p2pConnected = false
                p2pManager?.disconnect()
                btnP2pDirect.text = "📡 P2P 副卡直连电脑（不断原网/5G）"
                updateConnectionBadge()
            } else {
                requestP2pPermsAndConnect()
            }
        }

        // 清理旧版本遗留的隧道地址（内含访问令牌）
        getSharedPreferences("direct_adb_prefs", Context.MODE_PRIVATE).edit().remove("cloud_url").apply()

        btnOneClick.setOnClickListener {
            if (broadcasting) {
                stopBeacon()
            } else {
                tryAutoEnableWirelessDebugging()
                startOneClick()
            }
        }

        findViewById<Button>(R.id.btnRefresh).setOnClickListener {
            tryAutoEnableWirelessDebugging()
            refreshStatus()
        }
        findViewById<Button>(R.id.btnOpenWifi).setOnClickListener {
            startActivity(Intent(Settings.ACTION_WIFI_SETTINGS))
        }
        findViewById<Button>(R.id.btnOpenDevOptions).setOnClickListener {
            try {
                startActivity(Intent(Settings.ACTION_APPLICATION_DEVELOPMENT_SETTINGS))
            } catch (_: Exception) {
                Toast.makeText(this, "请先在系统设置中开启开发者选项", Toast.LENGTH_SHORT).show()
            }
        }
        findViewById<Button>(R.id.btnRootEnable).setOnClickListener {
            Thread {
                val port = resolveActivePort()
                val (ok, msg) = NetworkHelper.enableTcpipWithRoot(port)
                uiHandler.post {
                    Toast.makeText(this, msg, Toast.LENGTH_LONG).show()
                    if (ok) {
                        detectedPort = port
                        detectedSource = "tcpip $port"
                        etAdbPort.setText(port.toString())
                        refreshStatus()
                    }
                }
            }.start()
        }

        tryAutoEnableWirelessDebugging()
        registerWifiAutoEnableCallback()
        startNsdAutoDetect()
        refreshStatus()
        startOneClick()
    }

    private fun checkAppUpdate(currentVer: String) {
        btnVersionUpdate.isEnabled = false
        Toast.makeText(this, "正在检查更新...", Toast.LENGTH_SHORT).show()
        Thread {
            try {
                val conn = (URL("https://api.github.com/repos/yytw21/DirectADB/releases/latest").openConnection() as HttpURLConnection).apply {
                    connectTimeout = 8000
                    readTimeout = 8000
                    setRequestProperty("Accept", "application/vnd.github+json")
                    setRequestProperty("User-Agent", "DirectADB-Android")
                }
                val code = conn.responseCode
                val body = (if (code in 200..299) conn.inputStream else conn.errorStream)
                    ?.bufferedReader()?.use { it.readText() } ?: ""
                conn.disconnect()
                if (code !in 200..299) {
                    throw RuntimeException("HTTP $code")
                }
                val json = JSONObject(body)
                val tag = json.optString("tag_name", "").trim()
                val notes = json.optString("body", "").trim()
                val htmlUrl = json.optString("html_url", "https://github.com/yytw21/DirectADB/releases").trim()
                var apkUrl = ""
                val assets = json.optJSONArray("assets")
                if (assets != null) {
                    for (i in 0 until assets.length()) {
                        val a = assets.optJSONObject(i) ?: continue
                        val name = a.optString("name", "").lowercase()
                        if (name.endsWith(".apk")) {
                            apkUrl = a.optString("browser_download_url", "")
                            break
                        }
                    }
                }
                val hasNew = tag.isNotEmpty() && isNewerVersion(tag, currentVer)
                uiHandler.post {
                    btnVersionUpdate.isEnabled = true
                    btnVersionUpdate.text = "无线ADB v$currentVer"
                    if (hasNew) {
                        val preview = if (notes.length > 300) notes.substring(0, 300) + "..." else notes
                        AlertDialog.Builder(this)
                            .setTitle("发现新版本 $tag")
                            .setMessage("当前版本：v$currentVer\n最新版本：$tag\n\n$preview")
                            .setPositiveButton("立即下载") { _, _ ->
                                val targetUrl = if (apkUrl.isNotEmpty()) apkUrl else htmlUrl
                                startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(targetUrl)))
                            }
                            .setNegativeButton("暂不", null)
                            .show()
                    } else {
                        Toast.makeText(this, "✅ 当前已是最新版本 (v$currentVer)", Toast.LENGTH_SHORT).show()
                    }
                }
            } catch (e: Exception) {
                uiHandler.post {
                    btnVersionUpdate.isEnabled = true
                    btnVersionUpdate.text = "无线ADB v$currentVer"
                    Toast.makeText(this, "检查更新失败: ${e.message}", Toast.LENGTH_SHORT).show()
                }
            }
        }.start()
    }

    private fun isNewerVersion(latest: String, current: String): Boolean {
        val a = Regex("\\d+").findAll(latest).map { it.value.toIntOrNull() ?: 0 }.toList()
        val b = Regex("\\d+").findAll(current).map { it.value.toIntOrNull() ?: 0 }.toList()
        val maxLen = maxOf(a.size, b.size)
        for (i in 0 until maxLen) {
            val av = if (i < a.size) a[i] else 0
            val bv = if (i < b.size) b[i] else 0
            if (av != bv) return av > bv
        }
        return false
    }

    override fun onDestroy() {
        pcConfirmDialog?.dismiss()
        p2pManager?.release()
        stopBeacon()
        stopNsdAutoDetect()
        unregisterWifiCallback()
        super.onDestroy()
    }

    private fun requestP2pPermsAndConnect() {
        val perms = mutableListOf<String>()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (checkSelfPermission(Manifest.permission.NEARBY_WIFI_DEVICES) != PackageManager.PERMISSION_GRANTED) {
                perms.add(Manifest.permission.NEARBY_WIFI_DEVICES)
            }
        }
        if (checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED) {
            perms.add(Manifest.permission.ACCESS_FINE_LOCATION)
        }
        if (perms.isNotEmpty()) {
            requestPermissions(perms.toTypedArray(), 9002)
            return
        }
        startP2pConnect()
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray
    ) {
        if (requestCode == 9002) {
            startP2pConnect()
            return
        }
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
    }

    /** 在信标线程调用：已知电脑直接给结论，未知电脑弹框询问。 */
    private fun decidePc(pcId: String, name: String, ip: String): Trust {
        val key = TrustStore.pcKey(pcId)
        if (trust.isBlocked(key, name) || pcId in declinedPcs) return Trust.DENY
        if (trust.isTrusted(key)) return Trust.ALLOW
        if (ip == "192.168.137.1" && p2pConnected && trust.hasTrustedP2p(name)) {
            trust.allow(key, name) // 刚在 P2P 确认框里允许过的同一台电脑，不重复询问
            return Trust.ALLOW
        }
        if (confirmOpen.compareAndSet(false, true)) {
            uiHandler.post {
                askPc(name, "地址：$ip",
                    onAllow = { trust.allow(key, name) },
                    onCancel = { declinedPcs.add(pcId) },
                    onBlock = { trust.block(key, name) })
            }
        }
        return Trust.PENDING
    }

    private fun confirmP2pPeer(name: String, address: String) {
        val key = TrustStore.p2pKey(address)
        confirmOpen.set(true)
        uiHandler.post {
            askPc(name, "P2P 地址：$address",
                onAllow = { trust.allow(key, name); p2pManager?.approvePeer(name, address) },
                onCancel = { p2pManager?.declinePeer(address) },
                onBlock = { trust.block(key, name); p2pManager?.disconnect() })
        }
    }

    private fun askPc(name: String, detail: String, onAllow: () -> Unit, onCancel: () -> Unit, onBlock: () -> Unit) {
        pcConfirmDialog?.dismiss()
        if (isFinishing || isDestroyed) {
            confirmOpen.set(false)
            return
        }
        confirmOpen.set(true)
        pcConfirmDialog = AlertDialog.Builder(this)
            .setTitle("是否允许连接这台电脑？")
            .setMessage(
                "电脑名称：$name\n$detail\n本机编号：${trust.shortId}（电脑弹窗上应显示相同编号）\n\n" +
                    "允许后，这台电脑可以通过 ADB 控制本机。如果不是你自己的电脑，请取消或拉黑。"
            )
            .setPositiveButton("允许连接") { _, _ -> onAllow() }
            .setNegativeButton("取消") { _, _ -> onCancel() }
            .setNeutralButton("拉黑") { _, _ -> onBlock() }
            .setOnCancelListener { onCancel() }
            .create().apply {
                setCanceledOnTouchOutside(false)
                setOnDismissListener { if (pcConfirmDialog === this) confirmOpen.set(false) }
                show()
            }
    }

    private fun showTrustList() {
        val items = trust.list()
        if (items.isEmpty()) {
            Toast.makeText(this, "还没有允许或拉黑过任何电脑", Toast.LENGTH_SHORT).show()
            return
        }
        AlertDialog.Builder(this)
            .setTitle("点击可移除，下次会重新询问")
            .setItems(items.map { (name, blocked) -> (if (blocked) "⛔ 已拉黑  " else "✅ 已允许  ") + name }.toTypedArray()) { _, i ->
                trust.forget(items[i].first)
                declinedPcs.clear()
                Toast.makeText(this, "已移除 ${items[i].first}", Toast.LENGTH_SHORT).show()
            }
            .setNegativeButton("关闭", null)
            .show()
    }

    private fun startP2pConnect() {
        declinedPcs.clear()
        p2pActive = true
        btnP2pDirect.text = "■ 取消 P2P 副卡连接"
        p2pManager?.connect("DIRECT-P2-DirectADB", "DirectADB88")
        updateConnectionBadge()
    }

    private fun updateConnectionBadge() {
        tvConnBadge.visibility = View.VISIBLE
        when {
            lanConnected -> {
                val extra = if (p2pConnected) " · 📡P2P副卡" else if (lanSharing) " · 🌐联网" else " · 📶直连"
                tvConnBadge.text = "✅ 已连接$extra"
                tvConnBadge.setTextColor(0xFF15803D.toInt())
                tvConnBadge.setBackgroundResource(R.drawable.bg_badge_connected)
            }
            p2pConnected -> {
                tvConnBadge.text = "📡 P2P副卡已通 · 等ADB"
                tvConnBadge.setTextColor(0xFF15803D.toInt())
                tvConnBadge.setBackgroundResource(R.drawable.bg_badge_connected)
            }
            broadcasting || p2pActive -> {
                tvConnBadge.text = "⏳ 正在连接..."
                tvConnBadge.setTextColor(0xFFB45309.toInt())
                tvConnBadge.setBackgroundResource(R.drawable.bg_badge_connecting)
            }
            else -> {
                tvConnBadge.text = "❌ 未连接"
                tvConnBadge.setTextColor(0xFFB91C1C.toInt())
                tvConnBadge.setBackgroundResource(R.drawable.bg_badge_disconnected)
            }
        }
    }

    /**
     * 连上 Wi-Fi 时自动打开系统「无线调试」（需一次性通过 ADB 授予 WRITE_SECURE_SETTINGS 权限）。
     */
    private fun tryAutoEnableWirelessDebugging(): Boolean {
        return try {
            Settings.Global.putInt(contentResolver, "adb_wifi_enabled", 1)
            autoEnableSupported = true
            true
        } catch (_: SecurityException) {
            autoEnableSupported = false
            false
        } catch (_: Exception) {
            false
        }
    }

    private fun registerWifiAutoEnableCallback() {
        try {
            val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return
            connManager = cm
            val req = NetworkRequest.Builder()
                .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
                .build()
            val cb = object : ConnectivityManager.NetworkCallback() {
                override fun onAvailable(network: Network) {
                    uiHandler.postDelayed({
                        tryAutoEnableWirelessDebugging()
                        refreshStatus()
                    }, 800)
                }
            }
            wifiCallback = cb
            cm.registerNetworkCallback(req, cb)
        } catch (_: Exception) {
        }
    }

    private fun unregisterWifiCallback() {
        try {
            wifiCallback?.let { connManager?.unregisterNetworkCallback(it) }
        } catch (_: Exception) {
        }
        wifiCallback = null
    }

    private fun resolveActivePort(): Int {
        val manual = etAdbPort.text.toString().trim().toIntOrNull()
        if (manual != null && manual > 0) return manual
        if (detectedPort > 0) return detectedPort
        return 5555
    }

    private fun startNsdAutoDetect() {
        try {
            val mgr = getSystemService(Context.NSD_SERVICE) as? NsdManager ?: return
            nsdManager = mgr
            val listener = object : NsdManager.DiscoveryListener {
                override fun onDiscoveryStarted(regType: String) {}
                override fun onServiceFound(serviceInfo: NsdServiceInfo) {
                    try {
                        @Suppress("DEPRECATION")
                        mgr.resolveService(serviceInfo, object : NsdManager.ResolveListener {
                            override fun onResolveFailed(si: NsdServiceInfo, errorCode: Int) {}
                            override fun onServiceResolved(si: NsdServiceInfo) {
                                val hostIp = si.host?.hostAddress ?: return
                                val port = si.port
                                val myIps = NetworkHelper.getLocalIpv4List().map { it.second }.toSet()
                                if (port > 0 && hostIp in myIps) {
                                    detectedPort = port
                                    detectedSource = "系统无线调试"
                                    uiHandler.post {
                                        etAdbPort.setText(port.toString())
                                        refreshStatus()
                                    }
                                }
                            }
                        })
                    } catch (_: Exception) {
                    }
                }
                override fun onServiceLost(serviceInfo: NsdServiceInfo) {}
                override fun onDiscoveryStopped(serviceType: String) {}
                override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int) {}
                override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int) {}
            }
            discoveryListener = listener
            mgr.discoverServices("_adb-tls-connect._tcp.", NsdManager.PROTOCOL_DNS_SD, listener)
        } catch (_: Exception) {
        }
    }

    private fun stopNsdAutoDetect() {
        try {
            discoveryListener?.let { nsdManager?.stopServiceDiscovery(it) }
        } catch (_: Exception) {
        }
        discoveryListener = null
    }

    private fun refreshStatus() {
        val port = resolveActivePort()
        Thread {
            val ips = NetworkHelper.getLocalIpv4List()
            val open5555 = NetworkHelper.isLocalPortOpen(5555)
            val openActive = if (port == 5555) open5555 else NetworkHelper.isLocalPortOpen(port)
            val ipText = if (ips.isEmpty()) "无活跃网卡" else ips.joinToString("\n") { "  • ${it.first}: ${it.second}" }
            val adbText = when {
                detectedPort > 0 -> "✅ 已识别 $detectedSource 端口 $detectedPort"
                openActive -> "✅ 本机 adbd 端口 $port 已激活"
                else -> "⚠️ 本机端口 $port 暂未开放"
            }
            val autoLine = if (autoEnableSupported) {
                "连网自动开无线调试: ✅ 已启用"
            } else {
                "连网自动开无线调试: 需通过电脑授权一次"
            }
            uiHandler.post {
                tvStatus.text = "$adbText\n$autoLine\n\n本机接口 IP:\n$ipText"
            }
        }.start()
    }

    private fun startOneClick() {
        if (broadcasting) return
        declinedPcs.clear()
        beaconSender = BeaconSender(
            deviceId = trust.deviceId,
            decide = ::decidePc,
            adbPortProvider = { resolveActivePort() },
            pairPortProvider = { etPairPort.text.toString().toIntOrNull() ?: 0 },
            pairCodeProvider = { etPairCode.text.toString().trim() },
            onTick = { info ->
                uiHandler.post { tvBeaconLog.text = info }
            },
            onAckState = { state ->
                lanConnected = state.connected
                lanSharing = state.sharing
                uiHandler.post { updateConnectionBadge() }
            }
        ).also { it.start() }
        broadcasting = true
        btnOneClick.text = "■ 停止连接"
        btnOneClick.setBackgroundResource(R.drawable.bg_btn_danger)
        updateConnectionBadge()
    }

    private fun stopBeacon() {
        beaconSender?.stop()
        beaconSender = null
        broadcasting = false
        lanConnected = false
        lanSharing = false
        btnOneClick.text = "⚡ 一键连接电脑"
        btnOneClick.setBackgroundResource(R.drawable.bg_btn_primary)
        tvBeaconLog.text = "已暂停广播"
        updateConnectionBadge()
    }
}
