@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
set "APK=%~dp0..\apk\DirectADB-v0.4.6.apk"
echo 正在检测已连接的 Android 设备...
adb devices -l
echo.
set "COUNT=0"
for /f "skip=1 tokens=1,2" %%a in ('adb devices') do (
    if "%%b"=="device" (
        set /a COUNT+=1
        echo [安装 !COUNT!] 正在安装到设备 %%a ...
        adb -s %%a install -r "%APK%"
        echo [激活 !COUNT!] 顺便激活 %%a 的 tcpip 5555 ...
        adb -s %%a tcpip 5555
        echo.
    )
)
if "%COUNT%"=="0" (
    echo 未检测到已授权的 Android 设备。请插入数据线并在手机上点击「允许 USB 调试」后重试。
) else (
    echo 已完成 %COUNT% 台设备的安装与 tcpip 5555 激活！现在可以拔线测试无线连接。
)
pause
