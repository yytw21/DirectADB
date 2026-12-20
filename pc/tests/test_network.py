from direct_adb.adb import AdbDevice, DeviceIpIndex
from direct_adb import network
from direct_adb.network import parse_arp_output

ARP_SAMPLE = """
接口: 192.168.137.1 --- 0x4
  Internet 地址         物理地址              类型
  192.168.137.55        aa-bb-cc-dd-ee-ff     动态
  192.168.137.255       ff-ff-ff-ff-ff-ff     静态
  224.0.0.22            01-00-5e-00-00-16     静态

Interface: 10.0.0.2 --- 0x11
  10.0.0.1              11-22-33-44-55-66     dynamic
"""


def test_parse_arp_picks_only_requested_interface():
    assert parse_arp_output(ARP_SAMPLE, 4) == ["192.168.137.55"]
    assert parse_arp_output(ARP_SAMPLE, 0x11) == ["10.0.0.1"]


def test_parse_arp_unknown_interface_returns_none():
    assert parse_arp_output(ARP_SAMPLE, 9) is None


def test_ips_of_plain_and_mdns_serials():
    idx = DeviceIpIndex()
    assert idx.ips_of(AdbDevice("192.168.137.9:5555", "device")) == {"192.168.137.9"}
    mdns = AdbDevice("adb-ABC-xyz._adb-tls-connect._tcp", "device", transport_id="3")
    assert idx.ips_of(mdns) == set()
    idx._ips[mdns.serial] = ("3", 0.0, {"192.168.137.20", "10.1.1.2"})
    assert idx.ips_of(mdns) == {"192.168.137.20", "10.1.1.2"}
    assert idx.ips_of(AdbDevice("R5CT1234", "device")) == set()


def test_sweep_subnet_probes_every_host_except_skipped(monkeypatch):
    probed = []

    def fake_probe(ip, port, timeout=0.3):
        probed.append((ip, port))
        return ip == "192.168.137.77" and port == 5555

    monkeypatch.setattr(network, "probe_tcp_port", fake_probe)
    found = network.sweep_subnet("192.168.137.1", [5555, 5555, 40001], skip={"192.168.137.9"})
    assert found == [("192.168.137.77", 5555)]
    hosts = {ip for ip, _ in probed}
    assert "192.168.137.1" not in hosts and "192.168.137.9" not in hosts
    assert len(probed) == (253 - 1) * 2  # .2~.254 去掉跳过的一个，两个不重复端口


def test_native_snapshot_is_fast_and_sane():
    import time

    t = time.monotonic()
    snap = network.get_network_snapshot()
    assert time.monotonic() - t < 0.5
    assert snap.adapters and all(a.if_index > 0 and a.name for a in snap.adapters)
    assert all(not a.ipv4.startswith("169.254.") for a in snap.adapters)


def test_hotspot_state_does_not_wake_service(monkeypatch):
    from direct_adb import wifidirect

    calls = []
    monkeypatch.setattr(wifidirect, "query_host", lambda flag, timeout: calls.append(flag) or
                        {"type": "HOTSPOT", "on": "true", "clients": "2", "ssid": "PC 1"})
    monkeypatch.setattr(network.winnet, "service_running", lambda name: False)
    assert network.get_mobile_hotspot_state() == (False, 0, "")
    assert calls == []
    monkeypatch.setattr(network.winnet, "service_running", lambda name: True)
    assert network.get_mobile_hotspot_state() == (True, 2, "PC 1")


def test_session_ssid_rotates_only_default():
    from direct_adb import DEFAULT_WFD_SSID
    from direct_adb.wifidirect import session_ssid

    names = {session_ssid(DEFAULT_WFD_SSID) for _ in range(2000)}
    assert len(names) == 2000  # 撞上手机存过的旧名会一直被拒绝
    assert all(len(n) <= 32 and n.startswith("DIRECT-") and n.endswith("-DirectADB") for n in names)
    assert session_ssid("DIRECT-ZZ-MyLab") == "DIRECT-ZZ-MyLab"


def test_stuck_group_adapter_is_disabled_then_enabled_again(monkeypatch):
    from direct_adb import vpn_route, winnet

    devices = [winnet.WfdDevice("WFD\\1", "{AAA}", False), winnet.WfdDevice("WFD\\2", "{BBB}", False)]

    def fake_run(args, timeout=6.0):
        for d in devices:
            if d.instance_id == args[2]:
                d.disabled = args[1] == "/disable-device"
        return True

    stuck = winnet.NativeAdapter(3, "x", "Microsoft Wi-Fi Direct Virtual Adapter", 71, True, 0, 25, "{aaa}",
                                 [("192.168.137.1", 24)])
    monkeypatch.setattr(vpn_route, "is_admin", lambda: True)
    monkeypatch.setattr(vpn_route, "_hotspot_on", lambda: False)
    monkeypatch.setattr(winnet, "wfd_devices", lambda: devices)
    monkeypatch.setattr(winnet, "list_adapters", lambda: [stuck])
    monkeypatch.setattr(winnet, "run_tool", fake_run)
    assert vpn_route.release_stuck_group()
    assert [d.disabled for d in devices] == [True, False]  # 只动占用的那块
    assert vpn_route.enable_wfd_adapters() == 1
    assert not any(d.disabled for d in devices)
