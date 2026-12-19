import threading

from direct_adb import gui
from direct_adb.adb import AdbDevice, DeviceIpIndex


class FakeAdb:
    def __init__(self):
        self.disconnected = 0

    def ping(self, serial, timeout=3.0):
        return False

    def disconnect(self, serial):
        self.disconnected += 1

    def connect(self, host, port):
        return True, ""


class FakeStop:
    def __init__(self, rounds):
        self.left = rounds

    def wait(self, _t):
        self.left -= 1
        return self.left < 0

    def is_set(self):
        return False


def run_rounds(rounds, bytes_per_round):
    app = object.__new__(gui.DirectAdbApp)
    d = app.__dict__
    d.update(adb=FakeAdb(), _running=True, _worker_stop=FakeStop(rounds), _health_fails={}, _connected_targets=set(),
             _last_ip_attempt={}, _device_ips=DeviceIpIndex(), _hotspot_check=threading.Event(),
             _devices_cache=[AdbDevice("10.0.0.9:5555", "device")])
    rx = iter(range(0, 10**9, max(bytes_per_round, 1)))
    d.update(_received_bytes_for=lambda dev: next(rx), _set_hint=lambda m: None, _on_wfd_event=lambda e: None,
             refresh_devices=lambda: None, _probe_wfd_peers_soon=lambda: None)
    app._health_loop()
    return app.adb.disconnected


def test_idle_dead_link_is_reconnected_after_three_fails():
    assert run_rounds(2, 0) == 0
    assert run_rounds(3, 0) == 1


def test_busy_link_is_not_disconnected():
    assert run_rounds(10, 1024 * 1024) == 0
