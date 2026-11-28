"""Start the watcher at logon with a shortcut in the user's Startup folder.

A Task Scheduler ONLOGON task needs admin rights; a Startup shortcut does not.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from . import runner as _runner

SHORTCUT_NAME = "AutoWirelessADB.lnk"
# A time-based task needs no admin rights (unlike ONLOGON). It only restarts a
# dead watcher: the watch lock makes extra copies exit at once.
KEEPALIVE_TASK = "AutoWirelessADB-keepalive"
LAUNCHER = Path(__file__).resolve().parent.parent / "awadb_watch.pyw"


def startup_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def shortcut_path() -> Path:
    return startup_dir() / SHORTCUT_NAME


def pythonw_path(executable: str = sys.executable) -> str:
    exe = Path(executable)
    candidate = exe.with_name("pythonw.exe")
    return str(candidate if candidate.exists() else exe)


def task_command(executable: str = sys.executable, launcher: Path = LAUNCHER) -> str:
    return f'"{pythonw_path(executable)}" "{launcher}"'


def _ps_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def shortcut_script(
    lnk: Path, executable: str = sys.executable, launcher: Path = LAUNCHER
) -> str:
    return (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut("
        f"{_ps_quote(str(lnk))}); "
        f"$s.TargetPath = {_ps_quote(pythonw_path(executable))}; "
        f"$s.Arguments = {_ps_quote(chr(34) + str(launcher) + chr(34))}; "
        f"$s.WorkingDirectory = {_ps_quote(str(launcher.parent))}; "
        "$s.Description = 'AutoWirelessADB watcher'; "
        "$s.Save()"
    )


def install(run: _runner.Runner = _runner.run, lnk: Path | None = None) -> _runner.Result:
    lnk = lnk or shortcut_path()
    lnk.parent.mkdir(parents=True, exist_ok=True)
    res = run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", shortcut_script(lnk)],
        30,
    )
    if not res.ok:
        return res
    lines = [f"Startup shortcut created: {lnk}"]
    ka = run(
        ["schtasks", "/Create", "/F", "/TN", KEEPALIVE_TASK, "/SC", "MINUTE", "/MO", "10",
         "/TR", task_command()],
        30,
    )
    if ka.ok:
        lines.append(f"Keep-alive task '{KEEPALIVE_TASK}' created (restarts the watcher within 10 min).")
    else:
        lines.append(f"Keep-alive task not created: {(ka.stdout + ka.stderr).strip()}")
    return _runner.Result(0, "\n".join(lines))


def uninstall(run: _runner.Runner = _runner.run, lnk: Path | None = None) -> _runner.Result:
    lnk = lnk or shortcut_path()
    lines = []
    if lnk.exists():
        lnk.unlink()
        lines.append(f"Removed {lnk}")
    else:
        lines.append("No startup shortcut found")
    ka = run(["schtasks", "/Delete", "/F", "/TN", KEEPALIVE_TASK], 30)
    lines.append("Removed keep-alive task" if ka.ok else "No keep-alive task found")
    return _runner.Result(0, "\n".join(lines))
