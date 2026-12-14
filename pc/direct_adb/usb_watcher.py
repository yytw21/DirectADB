"""USB 自动监听模块：手机插线 1 秒自动执行 adb tcpip 5555 并提示可拔线。"""

from __future__ import annotations

import threading
import time
from typing import Callable, Optional, Set

from . import DEFAULT_ADB_PORT
from .adb import AdbClient, AdbDevice


class UsbAutoActivator:
    def __init__(
        self,
        adb: AdbClient,
        port: int = DEFAULT_ADB_PORT,
        poll_interval: float = 1.0,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.adb = adb
        self.port = port
        self.poll_interval = poll_interval
        self.on_log = on_log or print
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._activated_serials: Set[str] = set()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="usb-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                devices = self.adb.list_devices()
                current_usb: Set[str] = set()
                for dev in devices:
                    if dev.is_usb and dev.state == "device":
                        current_usb.add(dev.serial)
                        if dev.serial not in self._activated_serials:
                            self._activate_device(dev)
                    elif dev.is_usb and dev.state == "unauthorized":
                        if dev.serial not in self._activated_serials:
                            self.on_log(
                                f"[USB监测] 检测到未授权设备 {dev.serial}，请在手机屏幕上点击「允许 USB 调试」。"
                            )

                # 已拔出的设备从当前激活集合移除，方便下次插线重新检测
                removed = self._activated_serials - current_usb
                for s in removed:
                    self._activated_serials.discard(s)
            except Exception as exc:
                self.on_log(f"[USB监测] 检查异常: {exc}")

            self._stop_event.wait(self.poll_interval)

    def _activate_device(self, dev: AdbDevice) -> None:
        label = f"{dev.model} ({dev.serial})" if dev.model else dev.serial
        # adb tcpip 会重启手机 adbd，USB 随之短暂消失再出现；已激活的不能再执行，否则会无限循环重启
        code, out, _ = self.adb.run(["-s", dev.serial, "shell", "getprop", "service.adb.tcp.port"], timeout=4.0)
        if code != 0:
            return  # 设备尚未就绪，下一轮再试
        if out.strip() == str(self.port):
            self._activated_serials.add(dev.serial)
            self.on_log(f"[USB激活] ✅ {label} 的 tcpip {self.port} 已处于激活状态，可以拔掉数据线。")
            return
        self.on_log(f"[USB激活] 检测到新插入设备 {label}，正在激活 tcpip {self.port}...")
        ok, msg = self.adb.enable_tcpip(dev.serial, self.port)
        if ok:
            self._activated_serials.add(dev.serial)
            self.on_log(
                f"[USB激活] ✅ 已为 {label} 激活 tcpip {self.port}！现在可以拔掉数据线（手机重启前长期有效）。"
            )
        else:
            self.on_log(f"[USB激活] 激活失败 ({label}): {msg}")
