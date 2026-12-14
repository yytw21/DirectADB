import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from direct_adb import trust  # noqa: E402
from direct_adb.discovery import DiscoveredPhone  # noqa: E402
from direct_adb.trust import ALLOW, BLOCK, CANCEL, TrustGate  # noqa: E402


def beacon(allowed=None, dev="a" * 32, ip="192.168.137.177"):
    return DiscoveredPhone(ip=ip, model="OPPO PDRM00", source="beacon", device_id=dev, phone_allowed=allowed)


class TrustGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "trust.json"
        self.prompts = []
        self.gate = self.new_gate()

    def new_gate(self):
        return TrustGate(lambda p, respond: self.prompts.append((p, respond)), self.path)

    def test_needs_both_sides(self):
        self.assertFalse(self.gate.authorize(beacon(True)))
        self.assertFalse(self.gate.authorize(beacon(True)))
        self.assertEqual(len(self.prompts), 1)  # 不重复弹窗
        self.prompts[0][1](ALLOW)
        self.assertTrue(self.gate.authorize(beacon(True)))

    def test_pc_allowed_but_phone_undecided_or_denied(self):
        self.gate.authorize(beacon())
        self.prompts[0][1](ALLOW)
        self.assertFalse(self.gate.authorize(beacon()))
        self.assertFalse(self.gate.authorize(beacon(False)))
        self.assertFalse(self.gate.authorize(beacon()))  # 无表态的广播不能覆盖「拒绝」
        self.assertTrue(self.gate.authorize(beacon(True)))

    def test_phone_denied_never_prompts_pc(self):
        self.assertFalse(self.gate.authorize(beacon(False)))
        self.assertEqual(self.prompts, [])

    def test_remembered_after_restart(self):
        self.gate.authorize(beacon(True))
        self.prompts[0][1](ALLOW)
        gate = self.new_gate()
        self.assertTrue(gate.authorize(beacon(True)))
        self.assertEqual(gate.pc_id, self.gate.pc_id)
        self.assertEqual(len(self.prompts), 1)

    def test_cancel_until_restart_of_session(self):
        self.gate.authorize(beacon(True))
        self.prompts[0][1](CANCEL)
        self.assertFalse(self.gate.authorize(beacon(True)))
        self.assertEqual(len(self.prompts), 1)
        self.gate.reset_session()
        self.assertFalse(self.gate.authorize(beacon(True)))
        self.assertEqual(len(self.prompts), 2)

    def test_block_persists_and_forget_reasks(self):
        self.gate.authorize(beacon(True))
        self.prompts[0][1](BLOCK)
        gate = self.new_gate()
        self.assertTrue(gate.is_blocked("a" * 32))
        self.assertFalse(gate.authorize(beacon(True)))
        self.assertEqual(len(self.prompts), 1)
        gate.forget("a" * 32)
        gate.authorize(beacon(True))
        self.assertEqual(len(self.prompts), 2)

    def test_port_scan_cannot_bypass_block_or_denial(self):
        """同一 IP 的端口扫描/ARP 结果不能绕过对该设备的拉黑或手机端拒绝。"""
        scan = DiscoveredPhone(ip="192.168.137.177", source="arp")
        self.gate.authorize(beacon(True))
        self.prompts[0][1](BLOCK)
        self.assertFalse(self.gate.authorize(scan))
        self.gate.forget("a" * 32)
        self.gate.authorize(beacon(False))
        self.assertFalse(self.gate.authorize(scan))

    def test_blocked_device_not_reprompted_via_scan_after_beacon_expires(self):
        scan = DiscoveredPhone(ip="192.168.137.177", source="arp")
        self.gate.authorize(beacon(True))
        self.prompts[0][1](BLOCK)
        base = time.monotonic()
        for dt in (20, 22, 24, 27, 30):
            with mock.patch.object(trust.time, "monotonic", return_value=base + dt):
                self.assertFalse(self.gate.authorize(scan))
        self.assertEqual(len(self.prompts), 1)

    def test_blocked_after_restart_not_reprompted_via_scan_or_mdns(self):
        self.gate.authorize(beacon(True))
        self.prompts[0][1](BLOCK)
        gate = self.new_gate()
        self.assertTrue(gate.is_blocked("a" * 32, "192.168.137.177"))
        base = time.monotonic()
        for dt in (0, 7, 14):
            with mock.patch.object(trust.time, "monotonic", return_value=base + dt):
                for src, dev in (("arp", ""), ("mDNS无线调试", "mdns:x")):
                    self.assertFalse(gate.authorize(DiscoveredPhone(ip="192.168.137.177", source=src, device_id=dev)))
        self.assertEqual(len(self.prompts), 1)

    def test_other_phone_reusing_ip_can_connect(self):
        self.gate.authorize(beacon(True))
        self.prompts[0][1](BLOCK)
        self.gate.authorize(beacon(True, dev="b" * 32))
        self.prompts[1][1](ALLOW)
        self.assertTrue(self.gate.authorize(beacon(True, dev="b" * 32)))
        self.assertTrue(self.gate.authorize(DiscoveredPhone(ip="192.168.137.177", source="arp")))

    def test_single_dialog_when_app_closes_while_pending(self):
        self.gate.authorize(beacon())
        base = time.monotonic()
        for dt in (20, 27, 34):
            with mock.patch.object(trust.time, "monotonic", return_value=base + dt):
                self.assertFalse(self.gate.authorize(DiscoveredPhone(ip="192.168.137.177", source="arp")))
        self.assertEqual(len(self.prompts), 1)

    def test_no_beacon_waits_then_prompts(self):
        scan = DiscoveredPhone(ip="192.168.137.9", source="arp")
        base = time.monotonic()
        for dt, n in ((0, 0), (3, 0), (7, 1)):
            with mock.patch.object(trust.time, "monotonic", return_value=base + dt):
                self.assertFalse(self.gate.authorize(scan))
            self.assertEqual(len(self.prompts), n)
        self.prompts[0][1](ALLOW)
        self.assertTrue(self.gate.authorize(scan))
        self.assertFalse(any(k.startswith("session:") for k in json.loads(self.path.read_text("utf-8"))["trusted"]))

    def test_corrupt_file(self):
        for text in ("{bad", "[]", '{"trusted": [1]}', '{"trusted": null}'):
            self.path.write_text(text, encoding="utf-8")
            self.assertFalse(self.new_gate().trusted)


if __name__ == "__main__":
    unittest.main()
