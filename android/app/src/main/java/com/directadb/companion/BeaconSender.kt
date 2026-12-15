package com.directadb.companion

import android.os.Build
import org.json.JSONObject
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.Inet4Address
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.NetworkInterface
import java.net.Socket
import java.net.SocketTimeoutException
import java.util.concurrent.atomic.AtomicBoolean

object NetworkHelper {
    const val BEACON_PORT = 37555

    fun getLocalIpv4List(): List<Pair<String, String>> {
        val result = mutableListOf<Pair<String, String>>()
        try {
            val interfaces = NetworkInterface.getNetworkInterfaces() ?: return result
            for (ni in interfaces) {
                if (!ni.isUp || ni.isLoopback) continue
                for (addr in ni.inetAddresses) {
                    if (addr is Inet4Address && !addr.isLoopbackAddress) {
                        result.add(ni.name to (addr.hostAddress ?: ""))
                    }
                }
            }
        } catch (_: Exception) {
        }
        return result
    }

    fun isLocalPortOpen(port: Int, timeoutMs: Int = 300): Boolean {
        return try {
            Socket().use { s ->
                s.connect(InetSocketAddress("127.0.0.1", port), timeoutMs)
                true
            }
        } catch (_: Exception) {
            false
        }
    }

    fun enableTcpipWithRoot(port: Int = 5555): Pair<Boolean, String> {
        return try {
            val cmd = "setprop service.adb.tcp.port $port && stop adbd && start adbd"
            val proc = Runtime.getRuntime().exec(arrayOf("su", "-c", cmd))
            val exitCode = proc.waitFor()
            if (exitCode == 0) {
                true to "已通过 Root 开启 adbd TCP 端口 $port"
            } else {
                false to "Root 执行失败 (exit=$exitCode)，设备可能未 Root 或拒绝授权"
            }
        } catch (e: Exception) {
            false to "无法调用 su（设备未 Root）: ${e.message}"
        }
    }
}

data class PcAckState(
    val connected: Boolean,
    val pcName: String = "",
    val sharing: Boolean = false
)

class BeaconSender(
    private val deviceId: String,
    /** 由界面决定是否允许某台电脑连接；未知电脑会弹框并先返回 PENDING */
    private val decide: (pcId: String, pcName: String, pcIp: String) -> Trust,
    private val adbPortProvider: () -> Int,
    private val pairPortProvider: () -> Int,
    private val pairCodeProvider: () -> String,
    private val onTick: (String) -> Unit,
    private val onAckState: (PcAckState) -> Unit,
    /** 当前 P2P 副卡 IP（未连接时为空）。发往电脑的信标会绑定这个源地址，强制走 p2p0。 */
    private val p2pIpProvider: () -> String = { "" }
) {
    private val running = AtomicBoolean(false)
    private var worker: Thread? = null
    private var ackListenerThread: Thread? = null
    private var ackListenerSocket: DatagramSocket? = null
    @Volatile
    private var lastConnectedAt: Long = 0L
    @Volatile
    private var lastPcName: String = ""
    @Volatile
    private var lastSharing: Boolean = false
    private var p2pSocket: DatagramSocket? = null
    private var p2pSocketIp: String = ""
    private val wakeLock = Object()
    @Volatile
    private var wakeRequested = false

    /** 副卡刚拿到 IP 时调用：立即发一轮信标，不再等下一个周期。 */
    fun kick() {
        synchronized(wakeLock) {
            wakeRequested = true
            wakeLock.notifyAll()
        }
    }

    /** 绑定到副卡 IP 的套接字：手机开 5G 时，未绑定的 UDP 可能被系统路由到蜂窝网卡，电脑收不到。 */
    private fun ensureP2pSocket(): DatagramSocket? {
        val ip = p2pIpProvider()
        if (ip == p2pSocketIp && p2pSocket?.isClosed == false) return p2pSocket
        try {
            p2pSocket?.close()
        } catch (_: Exception) {
        }
        p2pSocket = null
        p2pSocketIp = ip
        if (ip.isEmpty()) return null
        return try {
            DatagramSocket(InetSocketAddress(InetAddress.getByName(ip), 0)).apply {
                broadcast = true
                soTimeout = 120
            }.also { p2pSocket = it }
        } catch (_: Exception) {
            p2pSocketIp = ""
            null
        }
    }

    fun start() {
        if (!running.compareAndSet(false, true)) return
        startDirectAckListener()
        worker = Thread {
            DatagramSocket().use { socket ->
                socket.broadcast = true
                socket.soTimeout = 150
                val recvBuf = ByteArray(1024)

                while (running.get()) {
                    try {
                        // 广播内容不含配对码：它等同于 adb 授权凭据，只单独发给用户允许过的电脑
                        val payload = buildPayload().toString().toByteArray(Charsets.UTF_8)
                        val replied = HashSet<String>()
                        var waitingConfirm = false

                        val p2pSock = ensureP2pSocket()
                        val pcGateway = InetAddress.getByName(P2P_GATEWAY)
                        if (p2pSock != null) {
                            try {
                                p2pSock.send(DatagramPacket(payload, payload.size, pcGateway, NetworkHelper.BEACON_PORT))
                            } catch (_: Exception) {
                            }
                        }
                        val targets = collectBroadcastTargets()
                        for (target in targets) {
                            try {
                                val packet = DatagramPacket(
                                    payload,
                                    payload.size,
                                    target,
                                    NetworkHelper.BEACON_PORT
                                )
                                socket.send(packet)
                            } catch (_: Exception) {
                            }
                        }

                        // 短暂等待电脑端回发的 ACK 连接确认包（普通套接字与副卡套接字都要收）
                        val waitEnd = System.currentTimeMillis() + 450
                        val sockets = listOfNotNull(socket, p2pSock)
                        while (System.currentTimeMillis() < waitEnd && running.get()) {
                            for (s in sockets) {
                                try {
                                    val resp = DatagramPacket(recvBuf, recvBuf.size)
                                    s.receive(resp)
                                    val text = String(resp.data, 0, resp.length, Charsets.UTF_8)
                                    val json = JSONObject(text)
                                    if (json.optString("app") != "DirectADB") continue
                                    val ack = json.optString("ack")
                                    val pcId = json.optString("pc_id")
                                    if (pcId.isNotEmpty()) {
                                        val verdict = decide(pcId, json.optString("pc_name", "电脑"), resp.address.hostAddress ?: "")
                                        if (verdict == Trust.PENDING) waitingConfirm = true
                                        else if (replied.add(pcId)) sendVerdict(s, resp.address, pcId, verdict == Trust.ALLOW)
                                        if (verdict != Trust.ALLOW) continue
                                    }
                                    if (ack == "connected") {
                                        lastConnectedAt = System.currentTimeMillis()
                                        lastPcName = json.optString("pc_name", "电脑")
                                        lastSharing = json.optBoolean("sharing", false)
                                    }
                                } catch (_: SocketTimeoutException) {
                                } catch (_: Exception) {
                                }
                            }
                        }

                        val isConn = (System.currentTimeMillis() - lastConnectedAt) < 7000L
                        onAckState(PcAckState(isConn, lastPcName, lastSharing))
                        onTick(
                            when {
                                isConn -> "已连接至 $lastPcName (端口 ${adbPortProvider()})"
                                waitingConfirm -> "发现电脑，请在弹窗中确认是否允许连接"
                                else -> "正在向电脑广播信号 (端口 ${adbPortProvider()})"
                            }
                        )
                    } catch (e: Exception) {
                        onTick("广播异常: ${e.message}")
                    }

                    // 副卡已通但还没收到电脑确认时加快节奏，尽快让电脑发现本机
                    val pause = if (p2pIpProvider().isNotEmpty() && System.currentTimeMillis() - lastConnectedAt > 7000L) 700L else 1600L
                    try {
                        synchronized(wakeLock) {
                            if (!wakeRequested) wakeLock.wait(pause)
                            wakeRequested = false
                        }
                    } catch (_: InterruptedException) {
                        break
                    }
                }
                try {
                    p2pSocket?.close()
                } catch (_: Exception) {
                }
                p2pSocket = null
                p2pSocketIp = ""
            }
        }.apply {
            isDaemon = true
            start()
        }
    }

    /**
     * 监听电脑端经 p2p0 主动推送到 37556 端口的已连接 ACK：
     * 手机使用 5G 流量 + P2P 副卡时，Android fwmark 会把本机发往 192.168.137.1 的 UDP 误路由至 5G 网卡，
     * 由电脑端直接向 192.168.137.x:37556 回推 ACK 可 100% 绕过该路由限制，消除「副卡已通·等ADB」卡住。
     */
    private fun startDirectAckListener() {
        val t = Thread {
            var sock: DatagramSocket? = null
            try {
                sock = DatagramSocket(null).apply {
                    reuseAddress = true
                    bind(InetSocketAddress(37556))
                    soTimeout = 1000
                }
                ackListenerSocket = sock
                val buf = ByteArray(1024)
                while (running.get()) {
                    try {
                        val pkt = DatagramPacket(buf, buf.size)
                        sock.receive(pkt)
                        if (pkt.length < 2) continue
                        val text = String(pkt.data, 0, pkt.length, Charsets.UTF_8)
                        val json = JSONObject(text)
                        if (json.optString("app") == "DirectADB" && json.optString("ack") == "connected") {
                            lastConnectedAt = System.currentTimeMillis()
                            lastPcName = json.optString("pc_name", "电脑")
                            lastSharing = json.optBoolean("sharing", false)
                            onAckState(PcAckState(true, lastPcName, lastSharing))
                            onTick("已连接至 $lastPcName (端口 ${adbPortProvider()})")
                        }
                    } catch (_: SocketTimeoutException) {
                    } catch (_: Exception) {
                        if (!running.get()) break
                    }
                }
            } catch (_: Exception) {
            } finally {
                try {
                    sock?.close()
                } catch (_: Exception) {
                }
                ackListenerSocket = null
            }
        }
        t.isDaemon = true
        ackListenerThread = t
        t.start()
    }

    fun stop() {
        running.set(false)
        try {
            ackListenerSocket?.close()
        } catch (_: Exception) {
        }
        ackListenerSocket = null
        ackListenerThread?.interrupt()
        ackListenerThread = null
        worker?.interrupt()
        worker = null
    }

    companion object {
        const val P2P_GATEWAY = "192.168.137.1"
    }

    private fun buildPayload(): JSONObject = JSONObject().apply {
        put("app", "DirectADB")
        put("id", deviceId)
        put("model", "${Build.MANUFACTURER} ${Build.MODEL}".trim())
        put("adb_port", adbPortProvider())
    }

    /** 单独告知某台电脑：用户是否允许它连接；允许时附带首次配对信息。 */
    private fun sendVerdict(socket: DatagramSocket, address: InetAddress, pcId: String, allow: Boolean) {
        val data = buildPayload().apply {
            put("pc_id", pcId)
            put("allow", allow)
            if (allow) {
                put("pair_port", pairPortProvider())
                put("pair_code", pairCodeProvider())
            }
        }.toString().toByteArray(Charsets.UTF_8)
        socket.send(DatagramPacket(data, data.size, address, NetworkHelper.BEACON_PORT))
    }

    private fun collectBroadcastTargets(): List<InetAddress> {
        val targets = LinkedHashSet<InetAddress>()
        try {
            val interfaces = NetworkInterface.getNetworkInterfaces()
            if (interfaces != null) {
                for (ni in interfaces) {
                    if (!ni.isUp || ni.isLoopback) continue
                    for (ia in ni.interfaceAddresses) {
                        val bc = ia.broadcast
                        if (bc is Inet4Address) {
                            targets.add(bc)
                        }
                    }
                }
            }
        } catch (_: Exception) {
        }
        try {
            targets.add(InetAddress.getByName("192.168.137.1"))
            targets.add(InetAddress.getByName("255.255.255.255"))
        } catch (_: Exception) {
        }
        return targets.toList()
    }
}
