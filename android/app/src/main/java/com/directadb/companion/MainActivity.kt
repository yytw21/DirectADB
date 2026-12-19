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
import android.text.Editable
import android.text.TextWatcher
import android.view.View
import android.view.WindowInsets
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import android.widget.Toast
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

class MainActivity : Activity(), ConnectionRuntime.UiBridge {
    private val uiHandler = Handler(Looper.getMainLooper())
    private lateinit var runtime: ConnectionRuntime
    private var pcConfirmDialog: AlertDialog? = null

    private var nsdManager: NsdManager? = null
    private var discoveryListener: NsdManager.DiscoveryListener? = null
    private var connManager: ConnectivityManager? = null
    private var wifiCallback: ConnectivityManager.NetworkCallback? = null
    private var lastObservedP2pState: Boolean = false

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
    private lateinit var btnCompanionBind: Button
    private lateinit var btnBatteryOpt: Button

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        runtime = ConnectionRuntime.get(this)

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
        btnCompanionBind = findViewById(R.id.btnCompanionBind)
        btnBatteryOpt = findViewById(R.id.btnBatteryOpt)

        if (runtime.manualAdbPort > 0) {
            etAdbPort.setText(runtime.manualAdbPort.toString())
        } else if (runtime.detectedPort > 0) {
            etAdbPort.setText(runtime.detectedPort.toString())
        }
        if (runtime.pairPort > 0) etPairPort.setText(runtime.pairPort.toString())
        if (runtime.pairCode.isNotEmpty()) etPairCode.setText(runtime.pairCode)

        bindInputWatchers()

        val currentVer = try {
            packageManager.getPackageInfo(packageName, 0).versionName ?: "0.4.6"
        } catch (_: Exception) {
            "0.4.6"
        }
        btnVersionUpdate.text = "无线ADB v$currentVer"
        btnVersionUpdate.setOnClickListener {
            checkAppUpdate(currentVer)
        }

        findViewById<Button>(R.id.btnTrustList).setOnClickListener { showTrustList() }

        btnP2pDirect.setOnClickListener {
            if (runtime.p2pActive || runtime.p2pConnected) {
                runtime.stopP2pConnect()
            } else {
                requestP2pPermsAndConnect()
            }
        }

        getSharedPreferences("direct_adb_prefs", Context.MODE_PRIVATE).edit().remove("cloud_url").apply()

        btnOneClick.setOnClickListener {
            if (runtime.broadcasting) {
                runtime.stopBeacon()
            } else {
                runtime.tryAutoEnableWirelessDebugging()
                runtime.startBeacon()
            }
        }

        btnCompanionBind.setOnClickListener {
            onCompanionButtonClicked()
        }

        btnBatteryOpt.setOnClickListener {
            if (CompanionHelper.isIgnoringBatteryOptimizations(this)) {
                Toast.makeText(this, "✅ 已处于系统后台省电豁免白名单，切到其他应用不会断连", Toast.LENGTH_SHORT).show()
            } else {
                CompanionHelper.requestIgnoreBatteryOptimizations(this)
            }
        }

        findViewById<Button>(R.id.btnRefresh).setOnClickListener {
            runtime.tryAutoEnableWirelessDebugging()
            refreshCompanionButtons()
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
                val port = runtime.resolveActivePort()
                val (ok, msg) = NetworkHelper.enableTcpipWithRoot(port)
                uiHandler.post {
                    Toast.makeText(this, msg, Toast.LENGTH_LONG).show()
                    if (ok) {
                        runtime.detectedPort = port
                        runtime.detectedSource = "tcpip $port"
                        etAdbPort.setText(port.toString())
                        refreshStatus()
                    }
                }
            }.start()
        }

        runtime.attachUi(this)
        runtime.tryAutoEnableWirelessDebugging()
        CompanionHelper.ensureObservingPresence(this)
        refreshCompanionButtons()
        registerWifiAutoEnableCallback()
        startNsdAutoDetect()
        refreshStatus()
        if (!runtime.broadcasting) {
            runtime.startBeacon()
        }
    }

    override fun onResume() {
        super.onResume()
        runtime.attachUi(this)
        runtime.p2pManager.verifyLink()
        CompanionHelper.ensureObservingPresence(this)
        refreshCompanionButtons()
        refreshStatus()
    }

    override fun onDestroy() {
        pcConfirmDialog?.dismiss()
        // 只解绑界面，不销毁后台 P2P 副卡和信标连接，方便用户切去刷其他应用时不断连
        runtime.detachUi(this)
        stopNsdAutoDetect()
        unregisterWifiCallback()
        super.onDestroy()
    }

    private fun bindInputWatchers() {
        etAdbPort.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) {}
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) {}
            override fun afterTextChanged(s: Editable?) {
                runtime.manualAdbPort = s?.toString()?.trim()?.toIntOrNull() ?: 0
            }
        })
        etPairPort.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) {}
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) {}
            override fun afterTextChanged(s: Editable?) {
                runtime.pairPort = s?.toString()?.trim()?.toIntOrNull() ?: 0
            }
        })
        etPairCode.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) {}
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) {}
            override fun afterTextChanged(s: Editable?) {
                runtime.pairCode = s?.toString()?.trim().orEmpty()
            }
        })
    }

    override fun onRuntimeStateChanged() {
        tvP2pStatus.text = runtime.p2pStatusText
        btnP2pDirect.text = when {
            runtime.p2pConnected -> "■ 断开 P2P 副卡 (${runtime.p2pIp})"
            runtime.p2pActive -> "■ 取消 P2P 副卡连接"
            else -> "📡 P2P 副卡直连电脑（不断原网/5G）"
        }

        if (runtime.broadcasting) {
            btnOneClick.text = "■ 停止连接"
            btnOneClick.setBackgroundResource(R.drawable.bg_btn_danger)
        } else {
            btnOneClick.text = "⚡ 一键连接电脑"
            btnOneClick.setBackgroundResource(R.drawable.bg_btn_primary)
        }
        tvBeaconLog.text = runtime.beaconLog
        updateConnectionBadge()

        if (lastObservedP2pState != runtime.p2pConnected || runtime.hotspotOnMainWifi) {
            lastObservedP2pState = runtime.p2pConnected
            refreshStatus()
        }
    }

    override fun onPairCodeConsumed() {
        if (etPairCode.text.isNotEmpty()) etPairCode.setText("")
        if (etPairPort.text.isNotEmpty()) etPairPort.setText("")
    }

    override fun onAskPcTrust(
        name: String,
        detail: String,
        onAllow: () -> Unit,
        onCancel: () -> Unit,
        onBlock: () -> Unit
    ) {
        askPc(name, detail, onAllow, onCancel, onBlock)
    }

    private fun onCompanionButtonClicked() {
        val bound = CompanionHelper.getBoundCompanion(this)
        if (bound != null) {
            AlertDialog.Builder(this)
                .setTitle("已绑定电脑蓝牙伴侣")
                .setMessage(
                    "已绑定设备：${bound.name}\n蓝牙地址：${bound.mac}\n\n" +
                        "• 系统已授予后台运行与后台网络豁免（无需挂前台常驻通知栏）\n" +
                        "• 靠近电脑蓝牙范围时可自动唤醒并重连 P2P 副卡"
                )
                .setPositiveButton("重新绑定") { _, _ ->
                    requestBluetoothPermsAndBind()
                }
                .setNeutralButton("解除绑定") { _, _ ->
                    CompanionHelper.unbindAll(this)
                    refreshCompanionButtons()
                    refreshStatus()
                    Toast.makeText(this, "已解除蓝牙伴侣绑定", Toast.LENGTH_SHORT).show()
                }
                .setNegativeButton("关闭", null)
                .show()
        } else {
            requestBluetoothPermsAndBind()
        }
    }

    private fun requestBluetoothPermsAndBind() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            val perms = mutableListOf<String>()
            if (checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT) != PackageManager.PERMISSION_GRANTED) {
                perms.add(Manifest.permission.BLUETOOTH_CONNECT)
            }
            if (checkSelfPermission(Manifest.permission.BLUETOOTH_SCAN) != PackageManager.PERMISSION_GRANTED) {
                perms.add(Manifest.permission.BLUETOOTH_SCAN)
            }
            if (perms.isNotEmpty()) {
                requestPermissions(perms.toTypedArray(), 9003)
                return
            }
        }
        startCompanionAssociation()
    }

    private fun startCompanionAssociation() {
        Toast.makeText(this, "正在扫描附近的电脑蓝牙，请在系统弹窗中选择你的电脑...", Toast.LENGTH_SHORT).show()
        CompanionHelper.requestBind(
            activity = this,
            onSuccess = { bound ->
                uiHandler.post {
                    onCompanionBound(bound)
                }
            },
            onError = { err ->
                uiHandler.post {
                    Toast.makeText(this, err, Toast.LENGTH_LONG).show()
                }
            }
        )
    }

    private fun onCompanionBound(bound: CompanionHelper.BoundCompanion) {
        refreshCompanionButtons()
        refreshStatus()
        Toast.makeText(this, "✅ 已绑定电脑蓝牙伴侣: ${bound.name}", Toast.LENGTH_LONG).show()
        if (!CompanionHelper.isIgnoringBatteryOptimizations(this)) {
            CompanionHelper.requestIgnoreBatteryOptimizations(this)
        }
    }

    @Suppress("DEPRECATION")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        if (requestCode == CompanionHelper.REQ_COMPANION_CHOOSE) {
            val bound = CompanionHelper.handleActivityResult(this, resultCode, data)
            if (bound != null) {
                onCompanionBound(bound)
            }
            return
        }
        super.onActivityResult(requestCode, resultCode, data)
    }

    private fun refreshCompanionButtons() {
        val bound = CompanionHelper.getBoundCompanion(this)
        if (bound != null) {
            btnCompanionBind.text = "✅ 蓝牙伴侣已绑定: ${bound.name}（防杀后台 / 靠近自动连）"
            btnCompanionBind.setTextColor(0xFF15803D.toInt())
        } else {
            btnCompanionBind.text = "🔗 绑定电脑蓝牙伴侣（防杀后台 / 靠近自动连）"
            btnCompanionBind.setTextColor(0xFF0E74CC.toInt())
        }

        if (CompanionHelper.isIgnoringBatteryOptimizations(this)) {
            btnBatteryOpt.text = "✅ 后台无限制省电豁免已开启（切应用不断连）"
            btnBatteryOpt.setTextColor(0xFF15803D.toInt())
        } else {
            btnBatteryOpt.text = "🔋 开启后台无限制省电豁免（切应用不断连）"
            btnBatteryOpt.setTextColor(0xFF0F172A.toInt())
        }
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
        runtime.startP2pConnect()
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray
    ) {
        if (requestCode == 9002) {
            runtime.startP2pConnect()
            return
        }
        if (requestCode == 9003) {
            startCompanionAssociation()
            return
        }
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
    }

    private fun askPc(name: String, detail: String, onAllow: () -> Unit, onCancel: () -> Unit, onBlock: () -> Unit) {
        pcConfirmDialog?.dismiss()
        if (isFinishing || isDestroyed) {
            onCancel()
            return
        }
        pcConfirmDialog = AlertDialog.Builder(this)
            .setTitle("是否允许连接这台电脑？")
            .setMessage(
                "电脑名称：$name\n$detail\n本机编号：${runtime.trust.shortId}（电脑弹窗上应显示相同编号）\n\n" +
                    "允许后，这台电脑可以通过 ADB 控制本机。如果不是你自己的电脑，请取消或拉黑。"
            )
            .setPositiveButton("允许连接") { _, _ -> onAllow() }
            .setNegativeButton("取消") { _, _ -> onCancel() }
            .setNeutralButton("拉黑") { _, _ -> onBlock() }
            .setOnCancelListener { onCancel() }
            .create().apply {
                setCanceledOnTouchOutside(false)
                show()
            }
    }

    private fun showTrustList() {
        val items = runtime.trust.list()
        if (items.isEmpty()) {
            Toast.makeText(this, "还没有允许或拉黑过任何电脑", Toast.LENGTH_SHORT).show()
            return
        }
        AlertDialog.Builder(this)
            .setTitle("点击可移除，下次会重新询问")
            .setItems(items.map { (name, blocked) -> (if (blocked) "⛔ 已拉黑  " else "✅ 已允许  ") + name }.toTypedArray()) { _, i ->
                runtime.trust.forget(items[i].first)
                runtime.clearDeclined()
                Toast.makeText(this, "已移除 ${items[i].first}", Toast.LENGTH_SHORT).show()
            }
            .setNegativeButton("关闭", null)
            .show()
    }

    private fun updateConnectionBadge() {
        tvConnBadge.visibility = View.VISIBLE
        when {
            runtime.lanConnected -> {
                val extra = if (runtime.p2pConnected) " · 📡P2P副卡" else if (runtime.lanSharing) " · 🌐联网" else " · 📶直连"
                tvConnBadge.text = "✅ 已连接$extra"
                tvConnBadge.setTextColor(0xFF15803D.toInt())
                tvConnBadge.setBackgroundResource(R.drawable.bg_badge_connected)
            }
            runtime.p2pConnected -> {
                tvConnBadge.text = "📡 P2P副卡已通 · 等ADB"
                tvConnBadge.setTextColor(0xFF15803D.toInt())
                tvConnBadge.setBackgroundResource(R.drawable.bg_badge_connected)
            }
            runtime.broadcasting || runtime.p2pActive -> {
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
                        runtime.tryAutoEnableWirelessDebugging()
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
                                    runtime.detectedPort = port
                                    runtime.detectedSource = "系统无线调试"
                                    uiHandler.post {
                                        if (runtime.manualAdbPort == 0) {
                                            etAdbPort.setText(port.toString())
                                        }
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
        val port = runtime.resolveActivePort()
        val companion = CompanionHelper.getBoundCompanion(this)
        val batteryExempt = CompanionHelper.isIgnoringBatteryOptimizations(this)
        Thread {
            val ips = NetworkHelper.getLocalIpv4List()
            val open5555 = NetworkHelper.isLocalPortOpen(5555)
            val openActive = if (port == 5555) open5555 else NetworkHelper.isLocalPortOpen(port)
            val ipText = if (ips.isEmpty()) "无活跃网卡" else ips.joinToString("\n") { "  • ${it.first}: ${it.second}" }
            val adbText = when {
                runtime.detectedPort > 0 -> "✅ 已识别 ${runtime.detectedSource} 端口 ${runtime.detectedPort}"
                openActive -> "✅ 本机 adbd 端口 $port 已激活"
                else -> "⚠️ 本机端口 $port 暂未开放"
            }
            val autoLine = if (runtime.autoEnableSupported) {
                "连网自动开无线调试: ✅ 已启用"
            } else {
                "连网自动开无线调试: 需通过电脑授权一次"
            }
            val bgLine = buildString {
                append("后台保活: ")
                append(if (companion != null) "🔗伴侣(${companion.name})" else "蓝牙伴侣未绑定")
                append(" · ")
                append(if (batteryExempt) "🔋省电已豁免" else "省电未豁免")
            }
            uiHandler.post {
                tvStatus.text = "$adbText\n$autoLine\n$bgLine\n\n本机接口 IP:\n$ipText"
            }
        }.start()
    }
}
