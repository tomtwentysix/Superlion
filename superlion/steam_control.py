"""Starting, stopping and sending links to the Steam client."""

import os
import platform
import shlex
import shutil
import signal
import subprocess
import time
from pathlib import Path

from gi.repository import Gio, GLib

from . import config as config_mod
from . import steam_paths

SHUTDOWN_TIMEOUT = 60  # seconds
POLL_INTERVAL = 500  # milliseconds


def _cmdline(pid):
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0")
    except OSError:
        return []


def _is_steam_process(pid):
    try:
        exe = os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return False
    if os.path.basename(exe) == "steam":
        return True
    # On aarch64, FEX runs Steam, so the program is the emulator and Steam is its argument.
    return any(os.path.basename(arg) == "steam" for arg in _cmdline(pid)[:2])


def _muvm_steam_running():
    # Under muvm, Steam runs in a virtual machine, and its pid file names a process there.
    if platform.machine() != "aarch64":
        return False
    for entry in Path("/proc").iterdir():
        args = _cmdline(entry.name) if entry.name.isdigit() else []
        if args and os.path.basename(args[0]) == "muvm" and any(os.path.basename(a) == "steam" for a in args[1:]):
            return True
    return False


def _flatpak_running():
    try:
        result = subprocess.run(
            ["flatpak", "ps", "--columns=application"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return steam_paths.FLATPAK_ID in result.stdout.split()


def is_running(config):
    # Flatpak Steam's pid file holds a PID from inside its sandbox, so flatpak is asked instead.
    if config.steam_kind == "flatpak":
        return _flatpak_running()
    for pid_file in (Path.home() / ".steam" / "steam.pid", steam_paths.home_for_root(config.root) / ".steam" / "steam.pid"):
        try:
            pid = int(pid_file.read_text().strip())
        except (OSError, ValueError):
            continue
        if _is_steam_process(pid):
            return True
    return _muvm_steam_running()


def _spawn(config, *args):
    if not steam_paths.is_valid_command(config.steam_command):
        raise GLib.Error.new_literal(
            GLib.file_error_quark(), f"{config.steam_command or 'Steam'} was not found", GLib.FileError.NOENT,
        )
    # Steam gets its own session and scope, so it and its games outlive Superlion
    # and are not counted as Superlion's memory by systemd-oomd.
    command = [*shlex.split(config.steam_command), *args]
    if shutil.which("systemd-run"):
        command = ["systemd-run", "--user", "--scope", "--collect", "--quiet", "--", *command]
    subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


# Links that do their work without Steam's window, such as starting a game.
BACKGROUND_LINKS = ("steam://rungameid/", "steam://run/", "steam://launch/", "steam://uninstall/")


def open_uri(config, uri):
    # With both native and Flatpak Steam installed, the desktop's default handler
    # may be the other one, so the configured command is used.
    if not is_running(config):
        if uri.startswith(BACKGROUND_LINKS):
            _spawn(config, *start_options(config), uri)
        else:
            _spawn(config, uri)
    elif len(steam_paths.command_candidates()) > 1:
        _spawn(config, uri)
    else:
        Gio.AppInfo.launch_default_for_uri(uri, None)


def start_options(config):
    """Options Superlion starts Steam with, which keep its window hidden."""
    return ["-silent"]


def start(config):
    # A command that is missing is reported by config.problems().
    if not config_mod.SCREENSHOTS:
        try:
            _spawn(config, *start_options(config))
        except GLib.Error:
            pass


def show(config):
    """Start Steam, or bring its window forward if it is running."""
    try:
        _spawn(config)
    except GLib.Error:
        pass


def start_if_needed(config):
    """Start Steam hidden if it is not running; True if it was started."""
    if is_running(config):
        return False
    start(config)
    return True


def shutdown(config, callback):
    """Ask Steam to exit; callback(True) once it has, or callback(False) on timeout."""
    if not is_running(config):
        callback(True)
        return
    _spawn(config, "-shutdown")
    deadline = time.monotonic() + SHUTDOWN_TIMEOUT

    def poll():
        if not is_running(config):
            callback(True)
            return GLib.SOURCE_REMOVE
        if time.monotonic() > deadline:
            callback(False)
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    GLib.timeout_add(POLL_INTERVAL, poll)


def relaunch(config, while_closed, callback):
    """Close Steam, run while_closed(), then start Steam again; callback(error) gets None or a message."""
    if config_mod.SCREENSHOTS:
        callback(None)
        return

    def closed(ok):
        if not ok:
            callback("Steam did not close within a minute. Your changes are still waiting.")
            return
        error = None
        try:
            while_closed()
        except Exception as exc:  # Reported to the user; Steam must still restart.
            error = f"The changes could not be written: {exc}"
        # Give Steam a moment to release its files before it starts again.
        GLib.timeout_add(1000, lambda: (start(config), callback(error), GLib.SOURCE_REMOVE)[-1])

    shutdown(config, closed)


def _children(pid):
    try:
        tasks = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return []
    found = []
    for task in tasks:
        try:
            found += [int(c) for c in Path(f"/proc/{pid}/task/{task}/children").read_text().split()]
        except OSError:
            pass
    return found


def running_games():
    """{app ID: reaper PID}; Steam runs each game under "reaper SteamLaunch AppId=<id>".

    Non-Steam games use their 32-bit shortcut ID here.
    """
    games = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            args = Path(f"/proc/{entry}/cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if len(args) < 3 or os.path.basename(args[0]) != b"reaper":
            continue
        for arg in args:
            if arg.startswith(b"AppId="):
                try:
                    games[int(arg[6:])] = int(entry)
                except ValueError:
                    pass
    return games


def _game_tree(reaper):
    pids, queue = [], [reaper]
    while queue:
        pid = queue.pop()
        pids.append(pid)
        queue += _children(pid)
    return pids


STOP_WAIT = 10  # Seconds a game has to close after SIGTERM before it is killed.


def _start_time(pid):
    """The process's start time, or None once it has ended (zombies included)."""
    try:
        # The fields after the command name, which can hold spaces and brackets.
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None
    return None if fields[0] == "Z" else fields[19]


def _signal_all(pids, sig):
    for pid in reversed(pids):
        try:
            os.kill(pid, sig)
        except OSError:
            pass


def stop_game(appid):
    """End a game Steam started, as Steam's own Stop does. Blocking."""
    reaper = running_games().get(appid)
    if reaper is None:
        return
    # Start times tell a process that is still running from a new one given the same PID.
    started = {pid: _start_time(pid) for pid in _game_tree(reaper)}
    _signal_all(list(started), signal.SIGTERM)
    deadline = time.monotonic() + STOP_WAIT
    while True:
        left = [pid for pid, start in started.items() if start is not None and _start_time(pid) == start]
        if not left or time.monotonic() >= deadline:
            break
        time.sleep(0.25)
    _signal_all(left, signal.SIGKILL)
