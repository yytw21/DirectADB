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
    private val adbPortProvider: () -> Int,
    private val pairPortProvider: () -> Int,
    private val pairCodeProvider: () -> String,
    private val onTick: (String) -> Unit,
    private val onAckState: (PcAckState) -> Unit
) {
    private val running = AtomicBoolean(false)
    private var worker: Thread? = null
    private var lastConnectedAt: Long = 0L
    private var lastPcName: String = ""
    private var lastSharing: Boolean = false

    fun start() {
        if (!running.compareAndSet(false, true)) return
        worker = Thread {
            DatagramSocket().use { socket ->
                socket.broadcast = true
                socket.soTimeout = 450
                val recvBuf = ByteArray(1024)

                while (running.get()) {
                    try {
                        val payload = JSONObject().apply {
                            put("app", "DirectADB")
                            put("model", "${Build.MANUFACTURER} ${Build.MODEL}".trim())
                            put("adb_port", adbPortProvider())
                            put("pair_port", pairPortProvider())
                            put("pair_code", pairCodeProvider())
                        }.toString().toByteArray(Charsets.UTF_8)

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

                        // 短暂等待电脑端回发的 ACK 连接确认包
                        val waitEnd = System.currentTimeMillis() + 450
                        while (System.currentTimeMillis() < waitEnd && running.get()) {
                            try {
                                val resp = DatagramPacket(recvBuf, recvBuf.size)
                                socket.receive(resp)
                                val text = String(resp.data, 0, resp.length, Charsets.UTF_8)
                                val json = JSONObject(text)
                                if (json.optString("app") == "DirectADB") {
                                    val ack = json.optString("ack")
                                    if (ack == "connected") {
                                        lastConnectedAt = System.currentTimeMillis()
                                        lastPcName = json.optString("pc_name", "电脑")
                                        lastSharing = json.optBoolean("sharing", false)
                                    }
                                }
                            } catch (_: SocketTimeoutException) {
                                break
                            } catch (_: Exception) {
                                break
                            }
                        }

                        val isConn = (System.currentTimeMillis() - lastConnectedAt) < 7000L
                        onAckState(PcAckState(isConn, lastPcName, lastSharing))
                        onTick(
                            if (isConn) {
                                "已连接至 $lastPcName (端口 ${adbPortProvider()})"
                            } else {
                                "正在向电脑广播信号 (端口 ${adbPortProvider()})"
                            }
                        )
                    } catch (e: Exception) {
                        onTick("广播异常: ${e.message}")
                    }

                    try {
                        Thread.sleep(1600)
                    } catch (_: InterruptedException) {
                        break
                    }
                }
            }
        }.apply {
            isDaemon = true
            start()
        }
    }

    fun stop() {
        running.set(false)
        worker?.interrupt()
        worker = null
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
