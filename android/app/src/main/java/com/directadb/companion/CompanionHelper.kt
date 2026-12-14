package com.directadb.companion

import android.annotation.SuppressLint
import android.app.Activity
import android.bluetooth.BluetoothDevice
import android.companion.AssociationInfo
import android.companion.AssociationRequest
import android.companion.BluetoothDeviceFilter
import android.companion.CompanionDeviceManager
import android.content.Context
import android.content.Intent
import android.content.IntentSender
import android.net.Uri
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.provider.Settings
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 系统级蓝牙伴侣设备绑定 (CompanionDeviceManager) 与后台省电白名单辅助器。
 *
 * 绑定电脑蓝牙后，Android 系统会自动授予本应用：
 * 1. REQUEST_COMPANION_RUN_IN_BACKGROUND / USE_DATA_IN_BACKGROUND 后台运行与网络豁免（无需挂前台通知栏）；
 * 2. Android 12+ 蓝牙在场监听 (startObservingDevicePresence)，靠近电脑自动唤醒 PcCompanionService 重连。
 */
object CompanionHelper {
    const val REQ_COMPANION_CHOOSE = 9015
    private const val PREFS = "direct_adb_prefs"
    private const val KEY_BT_MAC = "companion_bt_mac"
    private const val KEY_BT_NAME = "companion_bt_name"

    data class BoundCompanion(val mac: String, val name: String)

    fun getBoundCompanion(context: Context): BoundCompanion? {
        val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        val savedMac = prefs.getString(KEY_BT_MAC, "")?.trim().orEmpty()
        val savedName = prefs.getString(KEY_BT_NAME, "")?.trim().orEmpty()
        val cdm = context.getSystemService(Context.COMPANION_DEVICE_SERVICE) as? CompanionDeviceManager

        if (cdm != null) {
            try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    val list = cdm.myAssociations
                    if (list.isNotEmpty()) {
                        val match = if (savedMac.isNotEmpty()) {
                            list.firstOrNull { it.deviceMacAddress?.toString().equals(savedMac, ignoreCase = true) }
                                ?: list.first()
                        } else {
                            list.first()
                        }
                        val mac = match.deviceMacAddress?.toString()?.uppercase().orEmpty()
                        val name = match.displayName?.toString()?.takeIf { it.isNotBlank() }
                            ?: savedName.ifBlank { mac }
                        if (mac.isNotEmpty()) {
                            savePrefs(context, mac, name)
                            return BoundCompanion(mac, name)
                        }
                    } else if (savedMac.isNotEmpty()) {
                        clearPrefs(context)
                        return null
                    }
                } else {
                    @Suppress("DEPRECATION")
                    val list = cdm.associations
                    if (list.isNotEmpty()) {
                        val mac = (if (savedMac.isNotEmpty() && list.any { it.equals(savedMac, ignoreCase = true) }) savedMac else list.first()).uppercase()
                        val name = savedName.ifBlank { mac }
                        savePrefs(context, mac, name)
                        return BoundCompanion(mac, name)
                    } else if (savedMac.isNotEmpty()) {
                        clearPrefs(context)
                        return null
                    }
                }
            } catch (_: Throwable) {
            }
        }
        return if (savedMac.isNotEmpty()) BoundCompanion(savedMac, savedName.ifBlank { savedMac }) else null
    }

    fun ensureObservingPresence(context: Context): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S) return false
        val bound = getBoundCompanion(context) ?: return false
        val cdm = context.getSystemService(Context.COMPANION_DEVICE_SERVICE) as? CompanionDeviceManager ?: return false
        return try {
            cdm.startObservingDevicePresence(bound.mac)
            android.util.Log.d("CompanionHelper", "startObservingDevicePresence OK for ${bound.name} (${bound.mac})")
            true
        } catch (t: Throwable) {
            android.util.Log.w("CompanionHelper", "startObservingDevicePresence failed for ${bound.mac}: ${t.message}")
            false
        }
    }

    fun requestBind(
        activity: Activity,
        onSuccess: (BoundCompanion) -> Unit,
        onError: (String) -> Unit
    ) {
        val cdm = activity.getSystemService(Context.COMPANION_DEVICE_SERVICE) as? CompanionDeviceManager
        if (cdm == null) {
            onError("当前系统不支持蓝牙伴侣设备绑定")
            return
        }
        val filter = BluetoothDeviceFilter.Builder().build()
        val request = AssociationRequest.Builder()
            .addDeviceFilter(filter)
            .setSingleDevice(false)
            .build()

        val launched = AtomicBoolean(false)
        val launchChooser: (IntentSender) -> Unit = { sender ->
            if (launched.compareAndSet(false, true)) {
                try {
                    activity.startIntentSenderForResult(sender, REQ_COMPANION_CHOOSE, null, 0, 0, 0)
                } catch (e: Exception) {
                    onError("无法打开蓝牙伴侣选择框: ${e.message}")
                }
            }
        }

        try {
            cdm.associate(
                request,
                object : CompanionDeviceManager.Callback() {
                    @Suppress("OVERRIDE_DEPRECATION")
                    override fun onDeviceFound(chooserLauncher: IntentSender) {
                        launchChooser(chooserLauncher)
                    }

                    override fun onAssociationPending(intentSender: IntentSender) {
                        launchChooser(intentSender)
                    }

                    override fun onAssociationCreated(associationInfo: AssociationInfo) {
                        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                            val mac = associationInfo.deviceMacAddress?.toString()?.uppercase().orEmpty()
                            val name = associationInfo.displayName?.toString()?.takeIf { it.isNotBlank() } ?: mac
                            if (mac.isNotEmpty()) {
                                savePrefs(activity, mac, name)
                                ensureObservingPresence(activity)
                                onSuccess(BoundCompanion(mac, name))
                            }
                        }
                    }

                    override fun onFailure(error: CharSequence?) {
                        onError(error?.toString()?.takeIf { it.isNotBlank() } ?: "未找到电脑蓝牙（请确认电脑与手机蓝牙已开启）")
                    }
                },
                Handler(Looper.getMainLooper())
            )
        } catch (e: Exception) {
            onError("发起蓝牙伴侣绑定失败: ${e.message}")
        }
    }

    @SuppressLint("MissingPermission")
    fun handleActivityResult(context: Context, resultCode: Int, data: Intent?): BoundCompanion? {
        if (resultCode != Activity.RESULT_OK) return null
        var mac = ""
        var name = ""
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU && data != null) {
                val assoc = data.getParcelableExtra(CompanionDeviceManager.EXTRA_ASSOCIATION, AssociationInfo::class.java)
                if (assoc != null) {
                    mac = assoc.deviceMacAddress?.toString()?.uppercase().orEmpty()
                    name = assoc.displayName?.toString().orEmpty()
                }
            }
            if (mac.isEmpty() && data != null) {
                @Suppress("DEPRECATION")
                val raw = data.getParcelableExtra<android.os.Parcelable>(CompanionDeviceManager.EXTRA_DEVICE)
                when (raw) {
                    is BluetoothDevice -> {
                        mac = raw.address?.uppercase().orEmpty()
                        name = try { raw.name.orEmpty() } catch (_: SecurityException) { "" }
                    }
                    is android.bluetooth.le.ScanResult -> {
                        mac = raw.device?.address?.uppercase().orEmpty()
                        name = try { raw.device?.name.orEmpty() } catch (_: SecurityException) { "" }
                    }
                }
            }
        } catch (_: Throwable) {
        }

        if (mac.isNotEmpty()) {
            savePrefs(context, mac, name.ifBlank { mac })
            ensureObservingPresence(context)
            return BoundCompanion(mac, name.ifBlank { mac })
        }
        val fallback = getBoundCompanion(context)
        if (fallback != null) {
            ensureObservingPresence(context)
        }
        return fallback
    }

    fun unbindAll(context: Context) {
        val cdm = context.getSystemService(Context.COMPANION_DEVICE_SERVICE) as? CompanionDeviceManager
        if (cdm != null) {
            try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                    getBoundCompanion(context)?.let {
                        try { cdm.stopObservingDevicePresence(it.mac) } catch (_: Throwable) {}
                    }
                }
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    for (a in cdm.myAssociations) {
                        try { cdm.disassociate(a.id) } catch (_: Throwable) {}
                    }
                } else {
                    @Suppress("DEPRECATION")
                    for (mac in cdm.associations) {
                        try {
                            @Suppress("DEPRECATION")
                            cdm.disassociate(mac)
                        } catch (_: Throwable) {}
                    }
                }
            } catch (_: Throwable) {
            }
        }
        clearPrefs(context)
    }

    fun isIgnoringBatteryOptimizations(context: Context): Boolean {
        val pm = context.getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return false
        return pm.isIgnoringBatteryOptimizations(context.packageName)
    }

    @SuppressLint("BatteryLife")
    fun requestIgnoreBatteryOptimizations(activity: Activity) {
        if (isIgnoringBatteryOptimizations(activity)) return
        try {
            val intent = Intent(
                Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                Uri.parse("package:${activity.packageName}")
            )
            activity.startActivity(intent)
        } catch (_: Exception) {
            try {
                activity.startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
            } catch (_: Exception) {
            }
        }
    }

    private fun savePrefs(context: Context, mac: String, name: String) {
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_BT_MAC, mac)
            .putString(KEY_BT_NAME, name)
            .apply()
    }

    private fun clearPrefs(context: Context) {
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit()
            .remove(KEY_BT_MAC)
            .remove(KEY_BT_NAME)
            .apply()
    }
}
