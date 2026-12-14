import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from direct_adb.adb import AdbDevice, DeviceIpIndex  # noqa: E402

TLS = "adb-473c9dd3-iHW6SX._adb-tls-connect._tcp"
ADDR = """1: lo    inet 127.0.0.1/8 scope host lo
24: wlan0    inet 192.168.137.247/24 brd 192.168.137.255 scope global wlan0"""


class FakeAdb:
    def __init__(self):
        self.calls = 0

    def run(self, args, timeout=None):
        self.calls += 1
        return 0, ADDR, ""


class DeviceIpIndexTest(unittest.TestCase):
    def test_ip_serial(self):
        d = AdbDevice("192.168.137.59:5555", "device")
        self.assertTrue(DeviceIpIndex().matches(d, "192.168.137.59"))
        self.assertFalse(DeviceIpIndex().matches(d, "192.168.137.5"))
        self.assertFalse(DeviceIpIndex().matches(d, ""))

    def test_wireless_debugging_serial(self):
        adb, idx, d = FakeAdb(), DeviceIpIndex(), AdbDevice(TLS, "device", transport_id="15")
        self.assertFalse(idx.matches(d, "192.168.137.247"))
        idx.update(adb, [d])
        idx.update(adb, [d])
        self.assertEqual(adb.calls, 1)  # 有缓存，不会每轮都查询手机
        self.assertTrue(idx.matches(d, "192.168.137.247"))
        self.assertFalse(idx.matches(d, "192.168.137.59"))
        self.assertFalse(idx.matches(d, "127.0.0.1"))
        idx.update(adb, [])
        self.assertFalse(idx.matches(d, "192.168.137.247"))

    def test_usb_is_not_wireless(self):
        adb, idx, d = FakeAdb(), DeviceIpIndex(), AdbDevice("473c9dd3", "device")
        idx.update(adb, [d])
        self.assertEqual(adb.calls, 0)
        self.assertFalse(idx.matches(d, "192.168.137.247"))


if __name__ == "__main__":
    unittest.main()
