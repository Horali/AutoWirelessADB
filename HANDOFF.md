# HANDOFF: AutoWirelessADB

Windows watcher that moves Android phones to TLS wireless ADB on allowed
Wi-Fi. Phones: Galaxy S25+ (RRCY1032Y6F, SM-S936B, rooted) and Infinix
X6815D (0953925324001286, Android 13, not rooted). Repo: github.com/Horali/AutoWirelessADB
(private, `main`).

## Active tasks

(none)

## Current state

- Running again since 2026-12-02 02:20 (pause removed). Infinix connected.
  Galaxy wireless debugging was turned off by mistake on 2026-12-01; it needs
  one USB plug-in (or the user turns Wireless debugging on) to come back.
- v0.1.0 works. 60 unit tests pass (`py -3.12 -m pytest -q`).
- Live `status` against the real phone is correct (USB + TLS link seen).
- Allowlist (local config): "Pribadi", "Kos gk atas" (exact, case-sensitive).
- Notifications go to the phone (`notify_target = "phone"`), PC toast as fallback. Verified live.
- "Disconnected" notification on link loss: phone over USB, else PC toast.
- Plugging in USB while wireless works re-posts "Safe to unplug USB".
- Keep-alive: schtasks `AutoWirelessADB-keepalive` every 10 min (no admin
  needed); `watch.lock` keeps one watcher.
- Startup shortcut installed and watcher running (log: `%LOCALAPPDATA%\AutoWirelessADB\watch.log`).
- USB enable flow worked live (log 2026-11-27 11:23).
- Multi-phone: `serials` + `[names]` in the real config. Infinix TLS was
  turned on through its plaintext ip:5555 link, live, 2026-12-01.
- Logon watcher looked "silent" twice: cause found. The agent's tool shell sees
  a sandboxed copy of %APPDATA%/%LOCALAPPDATA%; the real config had an empty
  allowlist. Fixed in the real file via the user's terminal on 2026-11-27.

## Next steps

1. After the next logon, check (from the user's terminal) that `watch.log`
   has "watching" with both SSIDs, and the phone gets the notification.
2. Optional: single-instance guard so a manual `watch` does not run twice.
3. Optional: tray icon (needs `pystray` + `Pillow`), behind a flag.

## Decisions and lessons (keep)

- Over Wi-Fi, `adb get-serialno` returns `ip:port`. Use `getprop ro.serialno`.
- mDNS TLS name is `adb-<serial>-<random>`; match the serial prefix so other
  phones on the network are ignored.
- Security: fail closed. Both the Windows SSID and the phone SSID must be in
  the allowlist before `adb_wifi_enabled 1`. Legacy tcpip is opt-in only.
- Toasts use WinRT through PowerShell (no extra packages).
- No USB but a plaintext ip:5555 link: it is a control link; enable TLS
  through it (same phone-SSID check). The ip:5555 link stays open; `off`
  only resets tcpip over USB.
- adb work runs in a Haiku subagent (user rule).
- `pause [phone]` / `resume [phone]` (serial or name). The user wants the
  Galaxy ALWAYS on; confirm which phone before any pause.
- `pause` flag beats every watcher (Startup shortcut and keep-alive too);
  killing the process alone is not enough, the shortcut starts a new one.
- Phone notifications: `cmd notification post`. Android drops posts from root,
  so post as uid 2000 (`su 2000 -c`). Samsung Game Booster may hide them in games.
- `status` must stay read-only.
- A watcher started from the app's terminal panel dies when the app restarts
  (seen 2026-11-28). Start it with `schtasks /Run /TN AutoWirelessADB-keepalive`.
- Agent tools (Bash/PowerShell/Write, even with the sandbox off) see a SANDBOX
  copy of AppData. Read or edit the real config/logs only through the user's
  terminal (run_in_terminal), or ask the user. Empty allowlist now warns.
- schtasks ONLOGON needs admin (Access is denied); use a Startup folder shortcut.
- Config and logs stay outside the repo (`%APPDATA%`, `%LOCALAPPDATA%`).

## Where to look

- `autowirelessadb/core.py`: the `tick()` state machine, enable flow, `off`.
- `autowirelessadb/adb.py`: adb calls and output parsers.
- `tests/fakes.py`: fake phone used by all tests.
