package com.directadb.companion

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 进程级连接运行时单例（持有 applicationContext，不依赖 Activity 生命周期）。
 * 用户切到后台聊微信、刷视频或锁屏时，MainActivity 即使被系统回收也不会断开 P2P 副卡或停止信标，
 * 同时无需挂常驻前台通知栏（配合系统蓝牙伴侣设备 + 电池优化豁免即可稳定保活）。
 */
class ConnectionRuntime private constructor(context: Context) {
    interface UiBridge {
        fun onRuntimeStateChanged()
        fun onPairCodeConsumed()
        fun onAskPcTrust(
            name: String,
            detail: String,
            onAllow: () -> Unit,
            onCancel: () -> Unit,
            onBlock: () -> Unit
        )
    }

    val appContext: Context = context.applicationContext
    val trust = TrustStore(appContext)
    private val mainHandler = Handler(Looper.getMainLooper())
    private val declinedPcs = ConcurrentHashMap.newKeySet<String>()
    private val confirmOpen = AtomicBoolean(false)

    @Volatile
    private var uiBridge: UiBridge? = null

    private var beaconSender: BeaconSender? = null
    val p2pManager: P2pDirectManager

    @Volatile
    var broadcasting: Boolean = false
        private set
    @Volatile
    var lanConnected: Boolean = false
        private set
    @Volatile
    var lanSharing: Boolean = false
        private set
    @Volatile
    var beaconLog: String = "正在初始化连接状态..."
        private set

    @Volatile
    var p2pConnected: Boolean = false
        private set
    @Volatile
    var p2pActive: Boolean = false
        private set
    @Volatile
    var p2pIp: String = ""
        private set
    @Volatile
    var p2pStatusText: String = "副卡待机：点击上方用 p2p0 直连电脑，保持当前 Wi-Fi/5G 满血上网"
        private set
    @Volatile
    var hotspotOnMainWifi: Boolean = false
        private set

    @Volatile
    var manualAdbPort: Int = 0
    @Volatile
    var detectedPort: Int = 0
    @Volatile
    var detectedSource: String = ""
    @Volatile
    var autoEnableSupported: Boolean = false
    @Volatile
    var pairPort: Int = 0
    @Volatile
    var pairCode: String = ""

    private var lastCompanionWakeAt: Long = 0L

    init {
        p2pManager = P2pDirectManager(
            context = appContext,
            trust = trust,
            onConfirmPeer = { name, address -> confirmP2pPeer(name, address) },
            onState = { connected, ip, rawText -> handleP2pState(connected, ip, rawText) }
        )
        p2pManager.syncExistingConnection()
    }

    fun attachUi(bridge: UiBridge) {
        uiBridge = bridge
        bridge.onRuntimeStateChanged()
    }

    fun detachUi(bridge: UiBridge) {
        if (uiBridge === bridge) {
            uiBridge = null
            confirmOpen.set(false)
        }
    }

    fun clearDeclined() {
        declinedPcs.clear()
    }

    fun resolveActivePort(): Int {
        if (manualAdbPort > 0) return manualAdbPort
        if (detectedPort > 0) return detectedPort
        return 5555
    }

    fun tryAutoEnableWirelessDebugging(): Boolean {
        return try {
            Settings.Global.putInt(appContext.contentResolver, "adb_wifi_enabled", 1)
            autoEnableSupported = true
            true
        } catch (_: SecurityException) {
            autoEnableSupported = false
            false
        } catch (_: Exception) {
            false
        }
    }

    private fun handleP2pState(connected: Boolean, ip: String, rawText: String) {
        hotspotOnMainWifi = connected && NetworkHelper.getLocalIpv4List().any { (iface, addr) ->
            iface == "wlan0" && addr == ip
        }
        val statusText = if (hotspotOnMainWifi) {
            "📶 主 Wi-Fi 已连到电脑热点 ($ip)，未使用 P2P 副卡。想同时连其他 Wi-Fi，请先断开该热点再点上方按钮"
        } else {
            rawText
        }
        p2pConnected = connected && !hotspotOnMainWifi
        val prevIp = p2pIp
        p2pIp = if (p2pConnected) ip else ""
        if (p2pIp.isNotEmpty() && p2pIp != prevIp) {
            // 副卡刚拿到新地址：立刻经 p2p0 发信标，让电脑马上知道本机新 IP 和 ADB 端口
            if (!broadcasting) mainHandler.post { startBeacon() } else beaconSender?.kick()
        }
        if (hotspotOnMainWifi) p2pActive = false
        if (!connected && !statusText.startsWith("正在") && !statusText.contains("握手成功") && !statusText.contains("自动重连")) {
            p2pActive = false
        }
        p2pStatusText = statusText
        notifyUi()
    }

    fun startP2pConnect(ssid: String = "DIRECT-P2-DirectADB", pass: String = "DirectADB88") {
        declinedPcs.clear()
        p2pActive = true
        p2pManager.connect(ssid, pass)
        notifyUi()
    }

    fun stopP2pConnect() {
        p2pActive = false
        p2pConnected = false
        p2pIp = ""
        p2pManager.disconnect()
        notifyUi()
    }

    fun startBeacon() {
        if (broadcasting) return
        declinedPcs.clear()
        beaconSender = BeaconSender(
            deviceId = trust.deviceId,
            decide = ::decidePc,
            adbPortProvider = { resolveActivePort() },
            pairPortProvider = { pairPort },
            pairCodeProvider = { pairCode },
            onTick = { info ->
                beaconLog = info
                notifyUi()
            },
            onAckState = { state ->
                lanConnected = state.connected
                lanSharing = state.sharing
                if (state.connected && pairCode.isNotEmpty()) {
                    // 配对并连接成功后立即清空内存与界面中的一次性配对码，避免后续重复广播凭据
                    pairCode = ""
                    pairPort = 0
                    mainHandler.post { uiBridge?.onPairCodeConsumed() }
                }
                notifyUi()
            },
            p2pIpProvider = { p2pIp }
        ).also { it.start() }
        broadcasting = true
        notifyUi()
    }

    fun stopBeacon() {
        beaconSender?.stop()
        beaconSender = null
        broadcasting = false
        lanConnected = false
        lanSharing = false
        beaconLog = "已暂停广播"
        notifyUi()
    }

    /** 系统蓝牙伴侣服务检测到已绑定的电脑出现在附近时自动唤醒无感重连。 */
    fun onCompanionDeviceAppeared() {
        val now = System.currentTimeMillis()
        if (now - lastCompanionWakeAt < 5000L) return
        lastCompanionWakeAt = now
        mainHandler.post {
            tryAutoEnableWirelessDebugging()
            if (!broadcasting) {
                startBeacon()
            }
            if (!p2pConnected && !p2pActive && !p2pManager.hasActiveP2pIp() && hasP2pPermissions()) {
                startP2pConnect()
            }
        }
    }

    fun hasP2pPermissions(): Boolean {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (appContext.checkSelfPermission(Manifest.permission.NEARBY_WIFI_DEVICES) != PackageManager.PERMISSION_GRANTED) {
                return false
            }
        }
        return appContext.checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED
    }

    private fun decidePc(pcId: String, name: String, ip: String): Trust {
        val key = TrustStore.pcKey(pcId)
        if (trust.isBlocked(key, name) || pcId in declinedPcs) return Trust.DENY
        if (trust.isTrusted(key)) return Trust.ALLOW
        if (ip == "192.168.137.1" && p2pConnected && trust.hasTrustedP2p(name)) {
            trust.allow(key, name)
            return Trust.ALLOW
        }
        val bridge = uiBridge ?: return Trust.PENDING
        if (confirmOpen.compareAndSet(false, true)) {
            mainHandler.post {
                val activeBridge = uiBridge
                if (activeBridge == null) {
                    confirmOpen.set(false)
                    return@post
                }
                activeBridge.onAskPcTrust(
                    name = name,
                    detail = "地址：$ip",
                    onAllow = {
                        confirmOpen.set(false)
                        trust.allow(key, name)
                    },
                    onCancel = {
                        confirmOpen.set(false)
                        declinedPcs.add(pcId)
                    },
                    onBlock = {
                        confirmOpen.set(false)
                        trust.block(key, name)
                    }
                )
            }
        }
        return Trust.PENDING
    }

    private fun confirmP2pPeer(name: String, address: String): Boolean {
        val activeBridge = uiBridge ?: return false
        val key = TrustStore.p2pKey(address)
        confirmOpen.set(true)
        mainHandler.post {
            val bridgeNow = uiBridge
            if (bridgeNow == null) {
                confirmOpen.set(false)
                return@post
            }
            bridgeNow.onAskPcTrust(
                name = name,
                detail = "P2P 地址：$address",
                onAllow = {
                    confirmOpen.set(false)
                    trust.allow(key, name)
                    p2pManager.approvePeer(name, address)
                },
                onCancel = {
                    confirmOpen.set(false)
                    p2pManager.declinePeer(address)
                },
                onBlock = {
                    confirmOpen.set(false)
                    trust.block(key, name)
                    p2pManager.disconnect()
                }
            )
        }
        return true
    }

    private fun notifyUi() {
        mainHandler.post {
            uiBridge?.onRuntimeStateChanged()
        }
    }

    companion object {
        @Volatile
        private var instance: ConnectionRuntime? = null

        fun get(context: Context): ConnectionRuntime {
            return instance ?: synchronized(this) {
                instance ?: ConnectionRuntime(context.applicationContext).also { instance = it }
            }
        }
    }
}
