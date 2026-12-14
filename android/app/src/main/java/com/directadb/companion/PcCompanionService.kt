package com.directadb.companion

import android.annotation.TargetApi
import android.companion.AssociationInfo
import android.companion.CompanionDeviceService
import android.os.Build
import android.util.Log

/**
 * 系统级蓝牙伴侣在场唤醒服务（Android 12+）。
 * 当已绑定的电脑蓝牙进入附近范围时，由系统自动拉起本进程并无感发起 P2P 副卡 + 信标重连，
 * 全程不弹前台常驻通知栏、不打扰日常使用手机。
 */
@TargetApi(Build.VERSION_CODES.S)
class PcCompanionService : CompanionDeviceService() {
    @Suppress("OVERRIDE_DEPRECATION")
    override fun onDeviceAppeared(address: String) {
        Log.d("PcCompanionService", "Companion PC appeared (legacy): $address")
        ConnectionRuntime.get(applicationContext).onCompanionDeviceAppeared()
    }

    override fun onDeviceAppeared(associationInfo: AssociationInfo) {
        Log.d("PcCompanionService", "Companion PC appeared: ${associationInfo.displayName} (${associationInfo.deviceMacAddress})")
        ConnectionRuntime.get(applicationContext).onCompanionDeviceAppeared()
    }

    @Suppress("OVERRIDE_DEPRECATION")
    override fun onDeviceDisappeared(address: String) {
        Log.d("PcCompanionService", "Companion PC disappeared (legacy): $address")
    }

    override fun onDeviceDisappeared(associationInfo: AssociationInfo) {
        Log.d("PcCompanionService", "Companion PC disappeared: ${associationInfo.displayName}")
    }
}
