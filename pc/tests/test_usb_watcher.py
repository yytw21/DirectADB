import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from direct_adb.usb_watcher import UsbAutoActivator  # noqa: E402


class FakeAdb:
    """模拟真机：执行 tcpip 后 adbd 重启，USB 设备消失一轮再回来。"""

    def __init__(self, port=""):
        self.port = port
        self.gone = 0
        self.tcpip_calls = 0

    def list_devices(self):
        if self.gone:
            self.gone -= 1
            return []
        return [SimpleNamespace(serial="X", model="M", is_usb=True, state="device")]

    def run(self, args, timeout=None):
        return 0, self.port, ""

    def enable_tcpip(self, serial, port):
        self.tcpip_calls += 1
        self.port = str(port)
        self.gone = 1
        return True, ""


def poll(adb, rounds=8):
    w = UsbAutoActivator(adb, on_log=lambda _m: None)
    left = [rounds]

    def wait(_t):
        left[0] -= 1
        if left[0] <= 0:
            w.stop()

    w._stop_event.wait = wait
    w._run()


class UsbWatcherTest(unittest.TestCase):
    def test_activates_once_without_restart_loop(self):
        adb = FakeAdb()
        poll(adb)
        self.assertEqual(adb.tcpip_calls, 1)

    def test_already_active_is_left_alone(self):
        adb = FakeAdb("5555")
        poll(adb)
        self.assertEqual(adb.tcpip_calls, 0)

    def test_hyperos_empty_prop_no_restart_loop(self):
        """即使 getprop service.adb.tcp.port 始终为空且 adbd 重启导致 USB 短暂消失，也不应循环执行 tcpip。"""
        adb = FakeAdb("")
        orig_enable = adb.enable_tcpip

        def enable_without_prop(serial, port):
            res = orig_enable(serial, port)
            adb.port = ""  # 模拟 HyperOS 激活后属性仍返回空字符串
            adb.gone = 2
            return res

        adb.enable_tcpip = enable_without_prop
        poll(adb, rounds=8)
        self.assertEqual(adb.tcpip_calls, 1)


if __name__ == "__main__":
    unittest.main()
