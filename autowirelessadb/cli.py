"""Command line: watch, connect, off, status, install-startup, uninstall-startup."""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import sys
import time
from pathlib import Path

from . import config as _config
from . import startup as _startup
from .core import Controller, controllers_for, watch_many


def setup_logging(verbose: bool, to_file: bool) -> None:
    handlers: list[logging.Handler] = []
    # pythonw has no console; the launcher sends stderr to a file and sets this flag.
    if sys.stderr is not None and not os.environ.get("AWADB_NO_CONSOLE_LOG"):
        handlers.append(logging.StreamHandler())
    if to_file:
        d = _config.log_dir()
        d.mkdir(parents=True, exist_ok=True)
        handlers.append(
            logging.handlers.RotatingFileHandler(
                d / "watch.log", maxBytes=512_000, backupCount=2, encoding="utf-8"
            )
        )
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
        force=True,
    )


def acquire_watch_lock(path: Path | None = None):
    """Hold a lock file for the life of the watcher. None if another holds it.

    Windows frees the lock when the process dies, so a crash never leaves it stuck.
    """
    import msvcrt

    path = path or (_config.log_dir() / "watch.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    f.seek(0)
    try:
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        f.close()
        return None
    return f


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="autowirelessadb", description=__doc__)
    p.add_argument("--config", type=Path, help="config.toml path (default: %%APPDATA%%)")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument(
        "--fallback-tcpip",
        action="store_true",
        help="allow legacy `adb tcpip 5555` if TLS fails (plaintext; off by default)",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("watch", help="run the background watcher")
    w.add_argument(
        "--startup-delay", type=float, default=0,
        help="seconds to wait before the first check (lets Wi-Fi come up at logon)",
    )
    sub.add_parser("connect", help="one pass: connect now (enable over USB if needed)")
    sub.add_parser("off", help="set adb_wifi_enabled 0 and disconnect")
    sub.add_parser("status", help="show SSID, USB, mDNS and wireless state")
    sub.add_parser("install-startup", help="run `watch` at logon (Startup folder shortcut)")
    sub.add_parser("uninstall-startup", help="remove the Startup folder shortcut")
    sub.add_parser("config-path", help="print the config file path")
    pa = sub.add_parser("pause", help="stop watchers from touching phones, then turn wireless ADB off")
    pa.add_argument("phone", nargs="?", help="serial or name (default: all phones)")
    re_ = sub.add_parser("resume", help="let the watcher work again")
    re_.add_argument("phone", nargs="?", help="serial or name (default: all phones)")
    al = sub.add_parser("allow", help="add a Wi-Fi network (exact SSID) to the allowlist")
    al.add_argument("ssid")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.verbose, to_file=args.cmd == "watch")
    cfg_path = args.config or _config.default_config_path()

    if args.cmd == "config-path":
        print(cfg_path)
        return 0
    if args.cmd == "allow":
        ssids = _config.add_ssid(args.ssid, cfg_path)
        print(f"allowed_ssids = {ssids}  ({cfg_path})")
        print("Restart the watcher to use it (log off and on, or start the Startup shortcut).")
        return 0
    if args.cmd == "install-startup":
        res = _startup.install()
        print(res.stdout.strip() or res.stderr.strip())
        return res.returncode
    if args.cmd == "uninstall-startup":
        res = _startup.uninstall()
        print(res.stdout.strip() or res.stderr.strip())
        return res.returncode

    cfg = _config.load(cfg_path)
    if args.fallback_tcpip:
        cfg.fallback_tcpip = True
    if not cfg.allowed_ssids and args.cmd in ("watch", "connect"):
        print(f"No allowed_ssids set. Edit {cfg_path} first.", file=sys.stderr)
        if args.cmd == "connect":
            return 2
    ctls = controllers_for(cfg)

    if args.cmd == "status":
        # status is read-only: it never connects, enables or disconnects.
        ssid = ctls[0].get_ssid()
        for i, ctl in enumerate(ctls):
            if i:
                print()
            print("\n".join(_read_only_status(ctl, ssid)))
        return 0
    if args.cmd in ("pause", "resume"):
        serial = None
        if args.phone:
            serial = _config.resolve_phone(cfg, args.phone)
            if serial is None:
                print(f"Unknown phone {args.phone!r}. Use a serial or a name from [names].", file=sys.stderr)
                return 2
        if args.cmd == "resume":
            print("\n".join(resume_phones(cfg, serial)))
            print("A running watcher picks this up within 5 s;")
            print("the keep-alive task or the next logon starts one if none runs.")
            return 0
        # Set the flag first, so a running watcher cannot turn things back on.
        flag = _config.pause_flag(serial)
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text("paused by the user\n", encoding="utf-8")
        print(f"Paused {serial or 'all phones'} ({flag}). Run `resume` to undo.")
        time.sleep(cfg.poll_interval + 1)  # let a running watcher see the flag
        if serial:
            ctls = [c for c in ctls if c.serial == serial]
        args.cmd = "off"
    if args.cmd == "off":
        for ctl in ctls:
            for line in ctl.turn_off():
                print(f"[{ctl.serial}] {line}")
        return 0
    if args.cmd == "connect":
        ssid = ctls[0].get_ssid()
        ok = True
        for i, ctl in enumerate(ctls):
            st = ctl.tick(ssid, ssid_known=True)
            if i:
                print()
            for line in st.lines() + st.actions:
                print(line)
            ok = ok and bool(st.wireless)
        return 0 if ok else 1
    if args.cmd == "watch":
        lock = acquire_watch_lock()
        if lock is None:
            # The keep-alive task starts us every 10 min; one watcher is enough.
            logging.debug("another watcher is running; exiting")
            return 0
        try:
            if args.startup_delay > 0:
                logging.info("startup delay %ss", args.startup_delay)
                time.sleep(args.startup_delay)
            watch_many(ctls)
        except KeyboardInterrupt:
            pass
        return 0
    return 1


def resume_phones(cfg, serial: str | None) -> list[str]:
    """Remove pause flags. With a serial, keep every OTHER phone paused."""
    out = []
    glob = _config.pause_flag()
    if serial is None:
        glob.unlink(missing_ok=True)
        for s in cfg.serials:
            _config.pause_flag(s).unlink(missing_ok=True)
        return ["Resumed all phones."]
    if glob.exists():
        # Turn "all paused" into "each other phone paused", then drop the global flag.
        for s in cfg.serials:
            if s != serial:
                _config.pause_flag(s).write_text("paused by the user\n", encoding="utf-8")
                out.append(f"Still paused: {cfg.names.get(s, s)}")
        glob.unlink()
    _config.pause_flag(serial).unlink(missing_ok=True)
    out.insert(0, f"Resumed {cfg.names.get(serial, serial)}.")
    return out


def _read_only_status(ctl: Controller, ssid: str | None) -> list[str]:
    from .adb import tls_endpoint_for
    from .core import Status

    cfg = ctl.cfg
    st = Status(serial=ctl.serial, label=ctl.label)
    st.ssid = ssid
    st.ssid_allowed = cfg.ssid_allowed(st.ssid)
    devices = ctl.adb.devices()
    st.usb = devices.get(ctl.serial) == "device"
    tls, st.legacy = ctl.find_links(devices)
    st.wireless = tls or st.legacy
    st.tls_endpoint = tls_endpoint_for(ctl.adb.mdns_services(), ctl.serial)
    lines = st.lines()
    reach = ctl.serial if st.usb else st.wireless
    if reach:
        enabled = ctl.adb.wifi_debugging_enabled(reach)
        lines.append(f"adb_wifi_enabled: {enabled}")
        lines.append(f"Phone SSID   : {ctl.adb.phone_ssid(reach)}")
        port = ctl.adb.tcp_port(reach)
        if port:
            lines.append(f"WARNING      : legacy plaintext tcpip mode is on (port {port}); `off` resets it")
    return lines
