package com.directadb.companion

import android.content.Context
import java.util.UUID

enum class Trust { ALLOW, DENY, PENDING }

/** 记住用户允许或拉黑过的电脑。key 为 "pc:<电脑ID>" 或 "p2p:<设备地址>"，value 为显示名称。 */
class TrustStore(context: Context) {
    private val trusted = context.getSharedPreferences("trusted_pcs", Context.MODE_PRIVATE)
    private val blocked = context.getSharedPreferences("blocked_pcs", Context.MODE_PRIVATE)

    /** 本机编号，供电脑端识别同一台手机（首次运行随机生成，不含硬件信息）。 */
    val deviceId: String = context.getSharedPreferences("direct_adb_prefs", Context.MODE_PRIVATE).let { p ->
        p.getString("device_id", null) ?: UUID.randomUUID().toString().replace("-", "").also {
            p.edit().putString("device_id", it).apply()
        }
    }
    val shortId: String get() = deviceId.take(6).uppercase()

    fun isTrusted(key: String) = trusted.contains(key)

    /** 同一台电脑的 P2P 地址和电脑 ID 不同，按名称一并拉黑。 */
    fun isBlocked(key: String, name: String) = blocked.contains(key) || (name.isNotBlank() && blocked.all.containsValue(name))

    /** 用户是否已允许过同名的 P2P 电脑（用于避免同一台电脑弹两次框）。 */
    fun hasTrustedP2p(name: String) = trusted.all.any { it.key.startsWith("p2p:") && it.value == name }

    fun allow(key: String, name: String) {
        blocked.edit().remove(key).apply()
        trusted.edit().putString(key, name).apply()
    }

    fun block(key: String, name: String) {
        // 同名的其他信任记录也要清掉，否则可能从另一条通道继续连上
        val edit = trusted.edit().remove(key)
        trusted.all.filterValues { it == name }.keys.forEach { edit.remove(it) }
        edit.apply()
        blocked.edit().putString(key, name).apply()
    }

    /** 名称 -> 是否被拉黑 */
    fun list(): List<Pair<String, Boolean>> =
        blocked.all.values.map { it.toString() to true }.distinct() +
            trusted.all.values.map { it.toString() to false }.distinct()

    fun forget(name: String) {
        for (p in listOf(trusted, blocked)) {
            val edit = p.edit()
            p.all.filterValues { it == name }.keys.forEach { edit.remove(it) }
            edit.apply()
        }
    }

    companion object {
        fun p2pKey(address: String) = "p2p:" + address.lowercase()
        fun pcKey(id: String) = "pc:$id"
    }
}
