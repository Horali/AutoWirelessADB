"""The watcher logic. One `tick()` checks one phone once and fixes what it can."""

from __future__ import annotations

import dataclasses
import logging
import time
from dataclasses import dataclass, field
from typing import Callable

from . import notify as _notify
from . import wifi as _wifi
from .adb import Adb, is_network_serial, tls_endpoint_for
from .config import Config

log = logging.getLogger(__name__)

ENABLE_BACKOFF = 60.0  # seconds between enable attempts while a control link exists
HEARTBEAT = 1800.0  # seconds between "alive" log lines in watch mode
LEGACY_PORT = ":5555"  # `adb tcpip 5555`: plaintext, not TLS


def is_legacy(net_serial: str) -> bool:
    return net_serial.endswith(LEGACY_PORT)


@dataclass
class Status:
    serial: str = ""
    label: str = ""
    ssid: str | None = None
    ssid_allowed: bool = False
    usb: bool = False
    wireless: str | None = None  # best network link: TLS if any, else legacy
    legacy: str | None = None  # plaintext ip:5555 link, if any
    tls_endpoint: str | None = None  # what mDNS advertises right now
    actions: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        kind = ""
        if self.wireless:
            kind = " (plaintext tcpip)" if is_legacy(self.wireless) else " (TLS)"
        return [
            f"Phone        : {self.label or self.serial} [{self.serial}]",
            f"Windows SSID : {self.ssid or '(none / hidden)'}"
            f" ({'allowed' if self.ssid_allowed else 'NOT allowed'})",
            f"USB          : {'connected' if self.usb else 'not connected'}",
            f"mDNS TLS     : {self.tls_endpoint or '(not advertised)'}",
            f"Wireless ADB : {(self.wireless or 'not connected') + kind}",
        ]


class Controller:
    """Watches one phone (cfg.serial)."""

    def __init__(
        self,
        cfg: Config,
        adb: Adb | None = None,
        get_ssid: Callable[[], str | None] | None = None,
        toast: Callable[[str, str], object] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.cfg = cfg
        self.adb = adb or Adb(cfg.adb_path)
        self.get_ssid = get_ssid or _wifi.current_ssid
        self._toast = toast or _notify.toast
        self.sleep = sleep
        self.clock = clock
        self._serial_cache: dict[str, str | None] = {}
        self._last_enable: float | None = None
        self._announced: str | None = None
        self._was_allowed: bool | None = None
        self._last_usb: bool | None = None

    @property
    def serial(self) -> str:
        return self.cfg.serial

    @property
    def label(self) -> str:
        return self.cfg.names.get(self.serial, "")

    # --- helpers ----------------------------------------------------------
    def notify(self, title: str, body: str, serial: str | None = None) -> None:
        """Notify on the phone (through `serial`), the PC, or both."""
        if self.label:
            title = f"{title} ({self.label})"
        log.info("notify: %s - %s", title, body)
        if not self.cfg.notifications:
            return
        target = self.cfg.notify_target
        on_phone = False
        if target in ("phone", "both") and serial:
            on_phone = self.adb.post_notification(serial, title, body)
            if not on_phone:
                log.warning("phone notification failed; using PC toast")
        if target in ("pc", "both") or not on_phone:
            self._toast(title, body)

    def _owner(self, net_serial: str) -> str | None:
        if net_serial not in self._serial_cache:
            self._serial_cache[net_serial] = self.adb.get_serialno(net_serial)
        return self._serial_cache[net_serial]

    def find_links(self, devices: dict[str, str]) -> tuple[str | None, str | None]:
        """(TLS link, legacy ip:5555 link) that belong to this phone."""
        tls = legacy = None
        for serial, state in devices.items():
            if state == "device" and is_network_serial(serial) and self._owner(serial) == self.serial:
                if is_legacy(serial):
                    legacy = legacy or serial
                else:
                    tls = tls or serial
        return tls, legacy

    def find_wireless(self, devices: dict[str, str]) -> str | None:
        """Best network link of this phone: TLS first, else legacy."""
        tls, legacy = self.find_links(devices)
        return tls or legacy

    def _forget(self, net_serial: str) -> None:
        # _announced is left alone on purpose: _finish() uses it to notice a lost link.
        self._serial_cache.pop(net_serial, None)

    def _connect_verified(self, endpoint: str) -> bool:
        if not self.adb.connect(endpoint):
            log.info("connect %s failed", endpoint)
            return False
        self._serial_cache.pop(endpoint, None)
        if self._owner(endpoint) != self.serial or not self.adb.responds(endpoint):
            log.warning("%s connected but is not %s or does not respond", endpoint, self.serial)
            self.adb.disconnect(endpoint)
            self._forget(endpoint)
            return False
        return True

    def _announce(self, endpoint: str, usb: bool) -> None:
        if self._announced == endpoint:
            return
        self._announced = endpoint
        # Post through the wireless link: that also proves it carries commands.
        if usb:
            self.notify("Wireless ADB connected", f"Safe to unplug USB. ({endpoint})", endpoint)
        else:
            self.notify("Wireless ADB connected", endpoint, endpoint)

    # --- main step --------------------------------------------------------
    def tick(self, ssid: str | None = None, ssid_known: bool = False) -> Status:
        """One check. Pass `ssid` with ssid_known=True to share one netsh call."""
        st = Status(serial=self.serial, label=self.label)
        st.ssid = ssid if ssid_known else self.get_ssid()
        st.ssid_allowed = self.cfg.ssid_allowed(st.ssid)
        devices = self.adb.devices()
        st.usb = devices.get(self.serial) == "device"
        tls, st.legacy = self.find_links(devices)
        st.wireless = tls or st.legacy
        # A link that can run shell commands: USB, else the plaintext tcpip link.
        control = self.serial if st.usb else st.legacy

        if st.ssid_allowed != self._was_allowed:
            log.info("[%s] SSID %r allowed=%s", self.serial, st.ssid, st.ssid_allowed)
            self._was_allowed = st.ssid_allowed
        if control is None:
            self._last_enable = None  # a new USB plug-in gets a fresh attempt

        if not st.ssid_allowed:
            if self.cfg.disconnect_on_untrusted:
                for link in {tls, st.legacy} - {None}:
                    self.adb.disconnect(link)
                    self._forget(link)
                    st.actions.append(f"disconnected {link} (untrusted Wi-Fi)")
                st.wireless = st.legacy = None
            return self._finish(st, control if st.usb else None)

        st.tls_endpoint = tls_endpoint_for(self.adb.mdns_services(), self.serial)

        # adb's own mDNS auto-connect names the device "adb-<serial>-..."; that counts.
        auto_named = bool(tls and tls.startswith("adb-"))
        if st.tls_endpoint and tls != st.tls_endpoint and not auto_named:
            # Not connected yet, or the IP / TLS port rotated.
            old = tls
            if self._connect_verified(st.tls_endpoint):
                st.actions.append(f"connected {st.tls_endpoint}")
                if old:
                    self.adb.disconnect(old)
                    self._forget(old)
                    st.actions.append(f"dropped stale {old}")
                tls = st.tls_endpoint
        elif not tls and control and self._may_enable():
            endpoint = self.enable_wireless(control)
            if endpoint:
                st.actions.append(f"enabled and connected {endpoint}")
                if not is_legacy(endpoint):
                    tls = endpoint
                else:
                    st.legacy = endpoint
        st.wireless = tls or st.legacy
        return self._finish(st, control)

    def _finish(self, st: Status, control: str | None) -> Status:
        """Notify on a new link, or on the loss of the link we announced."""
        plugged_in = st.usb and self._last_usb is False
        self._last_usb = st.usb
        if st.wireless:
            if plugged_in and self._announced == st.wireless:
                # USB plugged in while wireless already works: say so again,
                # so the user knows the cable is not needed.
                self.notify(
                    "Wireless ADB connected",
                    f"Safe to unplug USB. ({st.wireless})",
                    st.wireless,
                )
            self._announce(st.wireless, st.usb)
        elif self._announced:
            lost, self._announced = self._announced, None
            if not st.ssid:
                why = "The PC has no Wi-Fi."
            elif not st.ssid_allowed:
                why = f"Wi-Fi {st.ssid!r} is not on the allowlist."
            else:
                why = f"The link to {lost} stopped."
            st.actions.append(f"lost {lost}")
            # Only a remaining link (usually USB) can still reach the phone.
            # With none, notify() falls back to the PC toast.
            self.notify("Wireless ADB disconnected", why, control)
        return st

    def _may_enable(self) -> bool:
        now = self.clock()
        if self._last_enable is not None and now - self._last_enable < ENABLE_BACKOFF:
            return False
        self._last_enable = now
        return True

    # --- control link -> TLS wireless ---------------------------------------
    def enable_wireless(self, control: str | None = None) -> str | None:
        """Turn on Wireless debugging through `control` (USB or legacy tcpip),
        then connect over TLS. Returns the connected endpoint, or None.
        """
        control = control or self.serial
        phone_ssid = self.adb.phone_ssid(control)
        if not self.cfg.ssid_allowed(phone_ssid):
            log.warning("[%s] phone Wi-Fi %r is not allowed; not enabling", self.serial, phone_ssid)
            return None

        log.info("[%s] enabling adb_wifi_enabled via %s", self.serial, control)
        if not self.adb.set_wifi_debugging(control, True):
            log.warning("[%s] could not set adb_wifi_enabled", self.serial)
            return None

        deadline = self.clock() + self.cfg.enable_timeout
        while self.clock() < deadline:
            endpoint = tls_endpoint_for(self.adb.mdns_services(), self.serial)
            if endpoint and self._connect_verified(endpoint):
                return endpoint
            self.sleep(2)

        if self.cfg.fallback_tcpip and control == self.serial:
            return self._fallback_tcpip()
        log.warning("[%s] TLS endpoint did not come up in %ss", self.serial, self.cfg.enable_timeout)
        return None

    def _fallback_tcpip(self) -> str | None:
        ip = self.adb.wlan_ip(self.serial)
        if not ip:
            log.warning("fallback: no wlan0 IP")
            return None
        log.warning("fallback: legacy adb tcpip 5555 (plaintext)")
        if not self.adb.tcpip(self.serial, 5555):
            return None
        self.sleep(3)
        endpoint = f"{ip}:5555"
        return endpoint if self._connect_verified(endpoint) else None

    # --- off ----------------------------------------------------------------
    def turn_off(self) -> list[str]:
        """Disable Wireless debugging on the phone and drop PC connections."""
        done: list[str] = []
        devices = self.adb.devices()
        tls, legacy = self.find_links(devices)
        usb = devices.get(self.serial) == "device"
        if not (usb or tls or legacy):
            # No link yet: reach the phone through what it advertises on mDNS.
            for endpoint in self._advertised():
                if self._connect_verified(endpoint):
                    if is_legacy(endpoint):
                        legacy = endpoint
                    else:
                        tls = endpoint
                    break
        # Prefer USB for the shell; fall back to a network link.
        target = self.serial if usb else (tls or legacy)
        if target is None:
            done.append("phone not reachable over USB or Wi-Fi; nothing changed on the phone")
        else:
            tcp_on = bool(self.adb.tcp_port(target))
            if self.adb.set_wifi_debugging(target, False):
                done.append("adb_wifi_enabled = 0")
            if tcp_on:
                # Restart adbd in USB-only mode: closes the plaintext port 5555.
                # Over a network link this drops that link, which is the point.
                via = target if usb else (legacy or target)
                if self.adb.usb(via):
                    done.append("legacy tcpip mode off (adb usb)")
        for link in (tls, legacy):
            if link:
                self.adb.disconnect(link)
                self._forget(link)
                done.append(f"disconnected {link}")
        return done

    def _advertised(self) -> list[str]:
        """This phone's mDNS endpoints: TLS first, then plaintext _adb._tcp."""
        prefix = f"adb-{self.serial}-"
        services = [s for s in self.adb.mdns_services() if s.name.startswith(prefix)]
        tls = [s.endpoint for s in services if s.service == "_adb-tls-connect._tcp"]
        plain = [s.endpoint for s in services if s.service == "_adb._tcp"]
        return tls + plain

    def watch(self, stop: Callable[[], bool] = lambda: False) -> None:
        watch_many([self], stop)


def controllers_for(cfg: Config, **kw) -> list[Controller]:
    """One Controller per phone in cfg.serials, sharing one Adb."""
    adb = kw.pop("adb", None) or Adb(cfg.adb_path)
    return [Controller(dataclasses.replace(cfg, serial=s), adb=adb, **kw) for s in cfg.serials]


def _pause_file_exists(serial: str | None = None) -> bool:
    from .config import pause_flag

    return pause_flag(serial).exists()


def watch_many(
    ctls: list[Controller],
    stop: Callable[[], bool] = lambda: False,
    paused: Callable[[], bool] = _pause_file_exists,
    phone_paused: Callable[[str], bool] = _pause_file_exists,
) -> None:
    first = ctls[0]
    cfg = first.cfg
    log.info("watching %s (allowed SSIDs: %s)", [c.serial for c in ctls], cfg.allowed_ssids)
    if not cfg.allowed_ssids:
        # Without this the watcher idles forever and nobody notices.
        log.warning("allowed_ssids is empty: wireless ADB will never be used")
        first.notify("AutoWirelessADB is idle", "No allowed Wi-Fi in config.toml. Run: autowirelessadb allow <SSID>")
    next_heartbeat = first.clock()
    was_paused = False
    while not stop():
        try:
            if paused():
                # Paused by the user (`pause`): touch nothing on any phone.
                if not was_paused:
                    log.info("paused: not touching any phone until `resume`")
                    was_paused = True
                first.sleep(cfg.poll_interval)
                continue
            if was_paused:
                log.info("resumed")
                was_paused = False
            ssid = first.get_ssid()  # one netsh call for all phones
            states = []
            for ctl in ctls:
                if phone_paused(ctl.serial):
                    continue  # this phone is paused; leave it alone
                try:
                    st = ctl.tick(ssid, ssid_known=True)
                except Exception:  # one bad phone must not stop the others
                    log.exception("[%s] tick failed", ctl.serial)
                    continue
                for action in st.actions:
                    log.info("[%s] %s", ctl.serial, action)
                states.append(st)
            if first.clock() >= next_heartbeat:
                # Proof of life, so a silent log means a real problem.
                for st in states:
                    log.info("alive: [%s] ssid=%r usb=%s wireless=%s", st.serial, st.ssid, st.usb, st.wireless)
                next_heartbeat = first.clock() + HEARTBEAT
        except Exception:  # keep the watcher alive
            log.exception("tick failed")
        first.sleep(cfg.poll_interval)
