package com.directadb.companion

import android.os.Build
import android.util.Base64
import java.io.BufferedInputStream
import java.io.ByteArrayOutputStream
import java.io.DataInputStream
import java.io.OutputStream
import java.net.InetSocketAddress
import java.net.Socket
import java.net.URI
import java.net.URLEncoder
import java.nio.ByteBuffer
import java.security.SecureRandom
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicBoolean
import javax.net.ssl.SSLSocket
import javax.net.ssl.SSLSocketFactory

/**
 * 手机端跨网加密隧道客户端（纯标准 SSLSocket + RFC6455 WebSocket 多路复用，零第三方依赖）。
 * 手机正常使用 5G 或任意 Wi-Fi，通过 443 WSS 加密隧道将本机 127.0.0.1:<adbPort> 映射给电脑。
 */
class CloudTunnelClient(
    private val wssUrl: String,
    private val adbPortProvider: () -> Int,
    private val onState: (connected: Boolean, text: String) -> Unit
) {
    companion object {
        private const val FRAME_OPEN = 1
        private const val FRAME_DATA = 2
        private const val FRAME_CLOSE = 3
        private const val FRAME_PING = 4
        private const val FRAME_PONG = 5
    }

    private val running = AtomicBoolean(false)
    private val rng = SecureRandom()
    private val sendLock = Any()
    private val localConns = ConcurrentHashMap<Int, Socket>()
    private var worker: Thread? = null
    @Volatile
    private var wsSocket: Socket? = null

    fun start() {
        if (!running.compareAndSet(false, true)) return
        worker = Thread {
            while (running.get()) {
                try {
                    runOnce()
                } catch (e: Exception) {
                    if (running.get()) {
                        onState(false, "跨网隧道重连中: ${e.message ?: "连接断开"}")
                    }
                } finally {
                    closeAllLocal()
                    closeWs()
                }
                if (running.get()) {
                    try {
                        Thread.sleep(3000)
                    } catch (_: InterruptedException) {
                        break
                    }
                }
            }
            onState(false, "跨网隧道已断开")
        }.apply {
            isDaemon = true
            start()
        }
    }

    fun stop() {
        running.set(false)
        closeAllLocal()
        closeWs()
        worker?.interrupt()
        worker = null
    }

    private fun runOnce() {
        val cleanUrl = wssUrl.trim()
            .replace("https://", "wss://", ignoreCase = true)
            .replace("http://", "ws://", ignoreCase = true)
            .replace("/open?", "/ws?")
        val uri = URI(cleanUrl)
        val isTls = uri.scheme.equals("wss", ignoreCase = true)
        val host = uri.host ?: throw IllegalArgumentException("隧道地址格式不正确")
        val port = if (uri.port > 0) uri.port else if (isTls) 443 else 80

        val modelEnc = URLEncoder.encode("${Build.MANUFACTURER} ${Build.MODEL}".trim(), "UTF-8")
        val basePath = if (uri.rawPath.isNullOrEmpty()) "/ws" else uri.rawPath
        val query = if (uri.rawQuery.isNullOrEmpty()) "model=$modelEnc" else "${uri.rawQuery}&model=$modelEnc"
        val fullPath = "$basePath?$query"

        onState(false, "正在连接跨网加密隧道 $host ...")

        val sock: Socket = if (isTls) {
            val s = SSLSocketFactory.getDefault().createSocket() as SSLSocket
            s.connect(InetSocketAddress(host, port), 12000)
            s.startHandshake()
            s
        } else {
            Socket().apply { connect(InetSocketAddress(host, port), 12000) }
        }
        sock.tcpNoDelay = true
        wsSocket = sock

        val out = sock.getOutputStream()
        val rawIn = BufferedInputStream(sock.getInputStream(), 32768)

        // 1. RFC 6455 HTTP Upgrade 握手
        val keyBytes = ByteArray(16).also { rng.nextBytes(it) }
        val wsKey = Base64.encodeToString(keyBytes, Base64.NO_WRAP)
        val hostHeader = if ((isTls && port == 443) || (!isTls && port == 80)) host else "$host:$port"
        val req = buildString {
            append("GET $fullPath HTTP/1.1\r\n")
            append("Host: $hostHeader\r\n")
            append("Upgrade: websocket\r\n")
            append("Connection: Upgrade\r\n")
            append("Sec-WebSocket-Key: $wsKey\r\n")
            append("Sec-WebSocket-Version: 13\r\n\r\n")
        }
        out.write(req.toByteArray(Charsets.US_ASCII))
        out.flush()

        val statusLine = readHttpHeaders(rawIn)
        if (!statusLine.contains("101")) {
            throw RuntimeException("隧道握手被拒绝: $statusLine")
        }

        onState(true, "🌍 跨网隧道已连通（本机端口 ${adbPortProvider()}）")

        val din = DataInputStream(rawIn)
        while (running.get()) {
            val b1 = din.read()
            if (b1 < 0) break
            val b2 = din.read()
            if (b2 < 0) break

            val opcode = b1 and 0x0F
            val masked = (b2 and 0x80) != 0
            var len = (b2 and 0x7F).toLong()
            if (len == 126L) {
                len = din.readUnsignedShort().toLong()
            } else if (len == 127L) {
                len = din.readLong()
            }
            val maskKey = if (masked) ByteArray(4).also { din.readFully(it) } else null
            val payload = ByteArray(len.toInt())
            if (len > 0) {
                din.readFully(payload)
                if (masked && maskKey != null) {
                    for (i in payload.indices) {
                        payload[i] = (payload[i].toInt() xor maskKey[i and 3].toInt()).toByte()
                    }
                }
            }

            when (opcode) {
                0x08 -> break // Close
                0x09 -> sendWsFrame(out, 0x0A, payload) // Pong
                0x02 -> handleMuxFrame(out, payload)
            }
        }
    }

    private fun readHttpHeaders(input: BufferedInputStream): String {
        val baos = ByteArrayOutputStream()
        var matched = 0
        while (true) {
            val b = input.read()
            if (b < 0) break
            baos.write(b)
            matched = when (matched) {
                0 -> if (b == '\r'.code) 1 else 0
                1 -> if (b == '\n'.code) 2 else 0
                2 -> if (b == '\r'.code) 3 else 0
                3 -> if (b == '\n'.code) 4 else 0
                else -> 0
            }
            if (matched == 4) break
            if (baos.size() > 16384) break
        }
        val text = baos.toString("ISO-8859-1")
        return text.lineSequence().firstOrNull()?.trim() ?: ""
    }

    private fun sendWsFrame(out: OutputStream, opcode: Int, payload: ByteArray) {
        val mask = ByteArray(4).also { rng.nextBytes(it) }
        val len = payload.size
        val header = ByteArrayOutputStream(14)
        header.write(0x80 or (opcode and 0x0F))
        when {
            len < 126 -> header.write(0x80 or len)
            len < 65536 -> {
                header.write(0x80 or 126)
                header.write((len shr 8) and 0xFF)
                header.write(len and 0xFF)
            }
            else -> {
                header.write(0x80 or 127)
                val bb = ByteBuffer.allocate(8).putLong(len.toLong()).array()
                header.write(bb)
            }
        }
        header.write(mask)
        val maskedPayload = ByteArray(len)
        for (i in 0 until len) {
            maskedPayload[i] = (payload[i].toInt() xor mask[i and 3].toInt()).toByte()
        }
        synchronized(sendLock) {
            out.write(header.toByteArray())
            if (len > 0) out.write(maskedPayload)
            out.flush()
        }
    }

    private fun sendMux(out: OutputStream, type: Int, connId: Int, data: ByteArray = ByteArray(0)) {
        val buf = ByteBuffer.allocate(5 + data.size)
        buf.put(type.toByte())
        buf.putInt(connId)
        if (data.isNotEmpty()) buf.put(data)
        try {
            sendWsFrame(out, 0x02, buf.array())
        } catch (_: Exception) {
        }
    }

    private fun handleMuxFrame(out: OutputStream, payload: ByteArray) {
        if (payload.size < 5) return
        val bb = ByteBuffer.wrap(payload)
        val type = bb.get().toInt() and 0xFF
        val connId = bb.int
        val bodyLen = payload.size - 5

        when (type) {
            FRAME_OPEN -> {
                val port = adbPortProvider()
                try {
                    // 同步建立本机回环连接（<1ms），确保紧随其后的首帧 ADB CNXN 握手包绝不丢失！
                    val local = Socket()
                    local.connect(InetSocketAddress("127.0.0.1", port), 2000)
                    local.tcpNoDelay = true
                    localConns[connId] = local
                    Thread {
                        try {
                            val inp = local.getInputStream()
                            val buf = ByteArray(32768)
                            while (running.get()) {
                                val n = inp.read(buf)
                                if (n <= 0) break
                                val slice = if (n == buf.size) buf.copyOf() else buf.copyOfRange(0, n)
                                sendMux(out, FRAME_DATA, connId, slice)
                            }
                        } catch (_: Exception) {
                        } finally {
                            closeLocal(connId)
                            sendMux(out, FRAME_CLOSE, connId)
                        }
                    }.apply {
                        isDaemon = true
                        start()
                    }
                } catch (_: Exception) {
                    onState(true, "⚠️ 隧道已通，但本机端口 $port 未开放（请开无线调试或插线激活5555）")
                    sendMux(out, FRAME_CLOSE, connId)
                }
            }
            FRAME_DATA -> {
                val local = localConns[connId] ?: return
                try {
                    local.getOutputStream().write(payload, 5, bodyLen)
                    local.getOutputStream().flush()
                } catch (_: Exception) {
                    closeLocal(connId)
                    sendMux(out, FRAME_CLOSE, connId)
                }
            }
            FRAME_CLOSE -> closeLocal(connId)
            FRAME_PING -> sendMux(out, FRAME_PONG, 0)
        }
    }

    private fun closeLocal(connId: Int) {
        localConns.remove(connId)?.let {
            try {
                it.close()
            } catch (_: Exception) {
            }
        }
    }

    private fun closeAllLocal() {
        for (id in localConns.keys.toList()) {
            closeLocal(id)
        }
    }

    private fun closeWs() {
        wsSocket?.let {
            try {
                it.close()
            } catch (_: Exception) {
            }
        }
        wsSocket = null
    }
}
