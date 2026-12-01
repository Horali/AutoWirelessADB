import pytest

from autowirelessadb import wifi
from autowirelessadb.adb import Adb
from autowirelessadb.config import Config
from autowirelessadb.core import Controller

from .fakes import ADB, SERIAL, Clock, FakePhone


def make(phone: FakePhone, **cfg_kw):
    cfg_kw.setdefault("notify_target", "pc")
    cfg = Config(serial=SERIAL, adb_path=ADB, allowed_ssids=["HomeNet"], enable_timeout=10, **cfg_kw)
    clock = Clock()
    toasts = []
    ctl = Controller(
        cfg,
        adb=Adb(ADB, phone),
        get_ssid=lambda: wifi.current_ssid(phone),
        toast=lambda t, b: toasts.append((t, b)),
        sleep=clock.sleep,
        clock=clock,
    )
    return ctl, toasts, clock


def enabled_writes(phone):
    return [c for c in phone.adb_calls() if "adb_wifi_enabled" in c and "put" in c]


def test_unlisted_wifi_never_enables():
    phone = FakePhone(pc_ssid="CoffeeShop")
    ctl, toasts, _ = make(phone)
    st = ctl.tick()
    assert not st.ssid_allowed
    assert enabled_writes(phone) == []
    assert not any(c[0] == "connect" for c in phone.adb_calls())
    assert toasts == []


def test_no_wifi_fails_closed():
    phone = FakePhone(pc_ssid=None)
    ctl, _, _ = make(phone)
    ctl.tick()
    assert enabled_writes(phone) == []


def test_usb_on_allowed_wifi_enables_connects_and_toasts():
    phone = FakePhone()
    ctl, toasts, _ = make(phone)
    st = ctl.tick()
    assert phone.wifi_enabled
    assert st.wireless == phone.endpoint
    assert phone.endpoint in phone.connected
    # It verified the link with a shell echo over the wireless serial.
    assert ["-s", phone.endpoint, "shell", "echo", "awadb-ok"] in phone.adb_calls()
    assert toasts == [("Wireless ADB connected", f"Safe to unplug USB. ({phone.endpoint})")]
    # Second tick: nothing new, no second toast.
    ctl.tick()
    assert len(toasts) == 1


def test_phone_on_other_wifi_is_not_enabled():
    phone = FakePhone(phone_ssid="Neighbour")
    ctl, _, _ = make(phone)
    ctl.tick()
    assert enabled_writes(phone) == []


def test_already_advertising_connects_without_usb():
    phone = FakePhone(usb=False, wifi_enabled=True)
    ctl, toasts, _ = make(phone)
    st = ctl.tick()
    assert st.wireless == phone.endpoint
    assert enabled_writes(phone) == []
    assert toasts == [("Wireless ADB connected", phone.endpoint)]


def test_ignores_other_phones_on_mdns():
    phone = FakePhone(usb=False, wifi_enabled=True)
    ctl, _, _ = make(phone)
    ctl.tick()
    assert ["connect", "192.168.1.50:40000"] not in phone.adb_calls()


def test_reconnects_when_port_rotates():
    phone = FakePhone(usb=False, wifi_enabled=True)
    ctl, _, _ = make(phone)
    ctl.tick()
    old = phone.endpoint
    phone.tls_port = 41234  # phone rotated its TLS port
    st = ctl.tick()
    assert st.wireless == phone.endpoint
    assert ["disconnect", old] in phone.adb_calls()
    assert old not in phone.connected


def test_reconnects_when_ip_changes():
    phone = FakePhone(usb=False, wifi_enabled=True)
    ctl, toasts, _ = make(phone)
    ctl.tick()
    phone.ip = "192.168.1.77"
    st = ctl.tick()
    assert st.wireless == "192.168.1.77:38605"
    assert len(toasts) == 2


def test_leaving_allowed_wifi_disconnects():
    phone = FakePhone(usb=False, wifi_enabled=True)
    ctl, _, _ = make(phone)
    ctl.tick()
    phone.pc_ssid = "Airport"
    st = ctl.tick()
    assert st.wireless is None
    assert phone.connected == set()


def test_tls_timeout_no_fallback_by_default():
    phone = FakePhone(advertise_after_enable=False)
    ctl, toasts, clock = make(phone)
    st = ctl.tick()
    assert st.wireless is None
    assert clock.t >= 10
    assert not any(c[-2:] == ["tcpip", "5555"] for c in phone.adb_calls())
    assert toasts == []


def test_tls_timeout_with_fallback_uses_tcpip():
    phone = FakePhone(advertise_after_enable=False)
    ctl, toasts, _ = make(phone, fallback_tcpip=True)
    st = ctl.tick()
    assert ["-s", SERIAL, "tcpip", "5555"] in phone.adb_calls()
    assert st.wireless == "192.168.1.6:5555"
    assert toasts


def test_enable_backoff_per_usb_session():
    phone = FakePhone(advertise_after_enable=False)
    ctl, _, clock = make(phone)
    ctl.tick()
    ctl.tick()  # within backoff window: no second attempt
    assert len(enabled_writes(phone)) == 1
    clock.t += 61
    ctl.tick()
    assert len(enabled_writes(phone)) == 2


def test_off_disables_and_resets_tcpip():
    phone = FakePhone(wifi_enabled=True, tcp_port="5555")
    ctl, _, _ = make(phone)
    ctl.tick()
    done = ctl.turn_off()
    assert not phone.wifi_enabled
    assert phone.tcp_port == ""
    assert phone.connected == set()
    assert "adb_wifi_enabled = 0" in done


def test_off_over_wireless_only():
    phone = FakePhone(usb=False, wifi_enabled=True)
    ctl, _, _ = make(phone)
    ctl.tick()
    ctl.turn_off()
    assert not phone.wifi_enabled
    assert ["-s", "192.168.1.6:38605", "shell", "settings", "put", "global", "adb_wifi_enabled", "0"] in phone.adb_calls()


def test_disconnect_notifies_once_on_pc_when_no_usb():
    phone = FakePhone(usb=False, wifi_enabled=True)
    ctl, toasts, _ = make(phone, notify_target="phone")
    ctl.tick()
    assert len(phone.notifications) == 1  # "connected" on the phone
    phone.pc_ssid = "Airport"
    ctl.tick()
    ctl.tick()  # no repeat
    assert toasts == [("Wireless ADB disconnected", "Wi-Fi 'Airport' is not on the allowlist.")]


def test_disconnect_posts_to_phone_over_usb():
    phone = FakePhone(wifi_enabled=True)
    ctl, toasts, _ = make(phone, notify_target="phone")
    ctl.tick()
    # The TLS service goes away and stays away (a re-enable over USB cannot fix it).
    phone.advertise_after_enable = False
    phone.connected.clear()
    st = ctl.tick()
    assert f"lost {phone.endpoint}" in st.actions
    via, script = phone.notifications[-1]
    assert via == SERIAL and "Wireless ADB disconnected" in script
    assert toasts == []


def test_port_rotation_is_not_a_disconnect():
    phone = FakePhone(usb=False, wifi_enabled=True)
    ctl, toasts, _ = make(phone)
    ctl.tick()
    phone.tls_port = 41234
    ctl.tick()
    assert [t for t, _ in toasts] == ["Wireless ADB connected", "Wireless ADB connected"]


def test_reconnect_after_disconnect_announces_again():
    phone = FakePhone(usb=False, wifi_enabled=True)
    ctl, toasts, _ = make(phone)
    ctl.tick()
    phone.pc_ssid = "Airport"
    ctl.tick()
    phone.pc_ssid = "HomeNet"
    ctl.tick()
    assert [t for t, _ in toasts] == [
        "Wireless ADB connected", "Wireless ADB disconnected", "Wireless ADB connected"]


def test_usb_plug_in_while_wireless_reannounces():
    phone = FakePhone(usb=False, wifi_enabled=True)
    ctl, toasts, _ = make(phone)
    ctl.tick()
    ctl.tick()
    assert len(toasts) == 1
    phone.usb = True  # user plugs in the cable
    ctl.tick()
    ctl.tick()  # only once per plug-in
    assert toasts[1] == ("Wireless ADB connected", f"Safe to unplug USB. ({phone.endpoint})")
    assert len(toasts) == 2


def test_watch_warns_when_allowlist_empty():
    phone = FakePhone()
    ctl, toasts, _ = make(phone)
    ctl.cfg.allowed_ssids = []
    n = {"i": 0}

    def stop():
        n["i"] += 1
        return n["i"] > 2

    ctl.watch(stop=stop)
    assert toasts and toasts[0][0] == "AutoWirelessADB is idle"
    assert enabled_writes(phone) == []


def test_watch_survives_errors():
    phone = FakePhone()
    ctl, _, _ = make(phone)
    n = {"i": 0}

    def boom():
        n["i"] += 1
        raise RuntimeError("x")

    ctl.get_ssid = boom
    ctl.watch(stop=lambda: n["i"] >= 3)
    assert n["i"] == 3


@pytest.mark.parametrize("cmd", ["status", "off"])
def test_cli_parser(cmd):
    from autowirelessadb.cli import build_parser

    assert build_parser().parse_args([cmd]).cmd == cmd


def test_phone_notification_goes_over_wireless_link():
    phone = FakePhone()
    ctl, toasts, _ = make(phone, notify_target="phone")
    ctl.tick()
    assert toasts == []
    assert len(phone.notifications) == 1
    via, script = phone.notifications[0]
    assert via == phone.endpoint  # posted through the wireless link, not USB
    assert "su 2000 -c" in script and "cmd notification post" in script
    assert "Safe to unplug USB." in script


def test_phone_notification_failure_falls_back_to_pc():
    phone = FakePhone(notif_ok=False)
    ctl, toasts, _ = make(phone, notify_target="phone")
    ctl.tick()
    assert len(toasts) == 1


def test_notify_both():
    phone = FakePhone(usb=False, wifi_enabled=True)
    ctl, toasts, _ = make(phone, notify_target="both")
    ctl.tick()
    assert len(toasts) == 1 and len(phone.notifications) == 1


def test_notifications_off():
    phone = FakePhone(usb=False, wifi_enabled=True)
    ctl, toasts, _ = make(phone, notify_target="both", notifications=False)
    ctl.tick()
    assert toasts == [] and phone.notifications == []


# --- several phones / legacy tcpip control link ------------------------------

def test_legacy_link_enables_tls_without_usb():
    # The Infinix case: no USB, only a plaintext ip:5555 link, TLS off.
    phone = FakePhone(usb=False, tcp_port="5555")
    phone.connected.add(f"{phone.ip}:5555")
    ctl, toasts, _ = make(phone)
    st = ctl.tick()
    legacy = f"{phone.ip}:5555"
    assert ["-s", legacy, "shell", "settings", "put", "global", "adb_wifi_enabled", "1"] in phone.adb_calls()
    assert st.wireless == phone.endpoint  # TLS wins over the legacy link
    assert st.legacy == legacy
    assert legacy in phone.connected  # the legacy link is left alone
    assert [t for t, _ in toasts] == ["Wireless ADB connected"]


def test_legacy_link_backoff_holds():
    phone = FakePhone(usb=False, tcp_port="5555", advertise_after_enable=False)
    phone.connected.add(f"{phone.ip}:5555")
    ctl, _, clock = make(phone)
    ctl.tick()
    ctl.tick()
    assert len(enabled_writes(phone)) == 1  # no retry every 5 s
    clock.t += 61
    ctl.tick()
    assert len(enabled_writes(phone)) == 2


def test_legacy_link_respects_phone_ssid():
    phone = FakePhone(usb=False, tcp_port="5555", phone_ssid="Neighbour")
    phone.connected.add(f"{phone.ip}:5555")
    ctl, _, _ = make(phone)
    st = ctl.tick()
    assert enabled_writes(phone) == []
    assert st.wireless == f"{phone.ip}:5555"  # still reported, as plaintext


def test_untrusted_wifi_drops_legacy_link_too():
    phone = FakePhone(usb=False, tcp_port="5555", wifi_enabled=True)
    phone.connected.add(f"{phone.ip}:5555")
    ctl, _, _ = make(phone)
    ctl.tick()
    phone.pc_ssid = "Airport"
    ctl.tick()
    assert phone.connected == set()


class TwoPhones:
    """Routes adb calls to one of two FakePhones; merges devices and mDNS."""

    def __init__(self, a: FakePhone, b: FakePhone, b_serial: str):
        self.a, self.b, self.b_serial = a, b, b_serial

    def _pick(self, args):
        a = list(args)[1:]
        if a and a[0] == "-s":
            t = a[1]
            if t == self.b_serial or t in self.b.connected:
                return self.b
            return self.a
        if a and a[0] in ("connect", "disconnect"):
            return self.b if a[1].startswith(self.b.ip + ":") else self.a
        return None

    def __call__(self, args, timeout=15.0):
        args = list(args)
        if args[0] == "netsh":
            return self.a(args, timeout)
        target = self._pick(args)
        if target is self.b and args[1:3] == ["-s", self.b_serial]:
            args = [args[0], "-s", "RRCY1032Y6F", *args[3:]]  # the fake knows one serial name
        if target is not None:
            res = target(args, timeout)
            if target is self.b:
                res.stdout = res.stdout.replace("RRCY1032Y6F", self.b_serial)
            return res
        ra, rb = self.a(args, timeout), self.b(args, timeout)
        if args[1:] == ["devices"]:
            lines_b = rb.stdout.replace("RRCY1032Y6F", self.b_serial).splitlines()[1:]
            ra.stdout = ra.stdout.rstrip("\n") + "\n" + "\n".join(lines_b) + "\n"
        else:  # mdns services
            ra.stdout += rb.stdout.replace("RRCY1032Y6F", self.b_serial).split("\n", 1)[1]
        return ra


def test_two_phones_share_one_wifi_check():
    from autowirelessadb.core import controllers_for, watch_many

    galaxy = FakePhone(usb=False, wifi_enabled=True)
    infinix = FakePhone(usb=False, ip="192.168.1.52", tls_port=40001, tcp_port="5555")
    infinix.connected.add("192.168.1.52:5555")
    runner = TwoPhones(galaxy, infinix, "INFINIX01")
    clock = Clock()
    toasts = []
    cfg = Config(serial=SERIAL, adb_path=ADB, allowed_ssids=["HomeNet"], enable_timeout=10,
                 notify_target="pc", serials=[SERIAL, "INFINIX01"], names={"INFINIX01": "Infinix"})
    ctls = controllers_for(cfg, adb=Adb(ADB, runner), get_ssid=lambda: wifi.current_ssid(runner),
                           toast=lambda t, b: toasts.append((t, b)), sleep=clock.sleep, clock=clock)
    n = {"i": 0}

    def stop():
        n["i"] += 1
        return n["i"] > 1  # one loop

    watch_many(ctls, stop)
    titles = sorted(t for t, _ in toasts)
    assert titles == ["Wireless ADB connected", "Wireless ADB connected (Infinix)"]
    assert infinix.wifi_enabled  # TLS turned on through its plaintext link
    assert "192.168.1.52:40001" in infinix.connected
    assert len([c for c in galaxy.calls if c[0] == "netsh"]) == 1  # one netsh for both


# --- pause / off without a link -----------------------------------------------

def test_paused_watcher_touches_nothing():
    from autowirelessadb.core import watch_many

    phone = FakePhone()  # USB in, allowed Wi-Fi: normally it would enable
    ctl, toasts, _ = make(phone)
    n = {"i": 0}

    def stop():
        n["i"] += 1
        return n["i"] > 3

    watch_many([ctl], stop, paused=lambda: True, phone_paused=lambda s: False)
    assert phone.adb_calls() == [] and toasts == []


def test_resume_after_pause_works_again():
    from autowirelessadb.core import watch_many

    phone = FakePhone()
    ctl, _, _ = make(phone)
    state = {"i": 0}

    def stop():
        state["i"] += 1
        return state["i"] > 3

    watch_many([ctl], stop, paused=lambda: state["i"] < 2, phone_paused=lambda s: False)
    assert phone.wifi_enabled  # enabled once the pause ended


def test_off_reaches_phone_through_mdns_when_no_link():
    # The 2026-12-01 case: PC had no link, the phone still advertised TLS.
    phone = FakePhone(usb=False, wifi_enabled=True)
    ctl, _, _ = make(phone)
    done = ctl.turn_off()
    assert not phone.wifi_enabled
    assert "adb_wifi_enabled = 0" in done


def test_off_closes_plaintext_port_over_network():
    phone = FakePhone(usb=False, wifi_enabled=True, tcp_port="5555")
    phone.connected.add(f"{phone.ip}:5555")
    ctl, _, _ = make(phone)
    ctl.turn_off()
    assert not phone.wifi_enabled
    assert phone.tcp_port == ""  # adb usb ran over the ip:5555 link
    assert phone.connected == set()


def test_paused_phone_is_skipped_others_run():
    from autowirelessadb.core import watch_many

    phone = FakePhone()
    ctl, _, _ = make(phone)
    n = {"i": 0}

    def stop():
        n["i"] += 1
        return n["i"] > 2

    watch_many([ctl], stop, paused=lambda: False, phone_paused=lambda s: s == SERIAL)
    assert enabled_writes(phone) == []  # the paused phone was not touched
