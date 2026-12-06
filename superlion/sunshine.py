"""Adding games to Sunshine, the game streaming host that Moonlight connects to."""

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, GLib  # noqa: E402

from . import config as config_mod  # noqa: E402
from . import steam_control  # noqa: E402

FLATPAK_ID = "dev.lizardbyte.app.Sunshine"
# The RPM's unit, then the one the Flatpak's additional-install.sh sets up.
SERVICES = ("app-dev.lizardbyte.app.Sunshine.service", "sunshine.service")
COVERS_DIR = config_mod.data_dir() / "sunshine"
# Moonlight shows box art at 2:3.
COVER_SIZE = (600, 900)


def kind():
    """"native", "flatpak" or None, for how Sunshine is installed."""
    if shutil.which("sunshine"):
        return "native"
    try:
        subprocess.run(["flatpak", "info", FLATPAK_ID], capture_output=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return "flatpak"


def _config_dir():
    if kind() == "flatpak":
        return Path.home() / ".var" / "app" / FLATPAK_ID / "config" / "sunshine"
    return Path(GLib.get_user_config_dir()) / "sunshine"


def _apps_path():
    return _config_dir() / "apps.json"


def _conf_path():
    return _config_dir() / "sunshine.conf"


def _systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=10)


def _service():
    """The systemd user unit Sunshine runs as, or None when it has none."""
    for service in SERVICES:
        try:
            if _systemctl("show", "-p", "LoadState", "--value", service).stdout.strip() == "loaded":
                return service
        except (OSError, subprocess.SubprocessError):
            return None
    return None


def is_running():
    try:
        service = _service()
        if service:
            return _systemctl("is-active", service).returncode == 0
        if kind() == "flatpak":
            ps = subprocess.run(["flatpak", "ps", "--columns=application"], capture_output=True, text=True, timeout=5)
            return FLATPAK_ID in ps.stdout.split()
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def can_capture_hdr():
    """Whether Sunshine can capture the screen through KMS, which HDR needs.

    The Flatpak and AppImage cannot. A native install needs cap_sys_admin,
    which its package sets as a file capability.
    """
    path = shutil.which("sunshine")
    if not path:
        return False
    try:
        return bool(os.getxattr(os.path.realpath(path), "security.capability"))
    except OSError:
        return False


def is_streaming():
    """Whether a Moonlight client is connected, from the log of Sunshine's current run."""
    try:
        lines = (_config_dir() / "sunshine.log").read_text(errors="replace").splitlines()
    except OSError:
        return False
    for line in reversed(lines):
        if line.endswith("CLIENT DISCONNECTED"):
            return False
        if line.endswith("CLIENT CONNECTED"):
            return True
    return False


def problems():
    """Why games added to Sunshine would not stream properly, worst first:
    "missing", "stopped" or "no-hdr"."""
    if kind() is None:
        return ["missing"]
    issues = []
    if not is_running():
        issues.append("stopped")
    if not can_capture_hdr():
        issues.append("no-hdr")
    return issues


def _load():
    try:
        return json.loads(_apps_path().read_text())
    except (OSError, ValueError):
        return {"env": {}, "apps": []}


def _save(data):
    path = _apps_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=4))
    os.replace(tmp, path)


def _index(apps, game):
    """The position of the game's entry, found by the Steam link it starts."""
    uri = game.run_uri
    for i, app in enumerate(apps):
        if any(cmd.endswith(" " + uri) for cmd in app.get("detached", [])):
            return i
    return None


def has(game):
    return _index(_load().get("apps", []), game) is not None


def _superlion_command():
    if config_mod.DEVEL:
        return shlex.quote(str(Path(__file__).resolve().parent.parent / "run-dev.sh"))
    return "superlion"


def _cover(game):
    """A PNG of the game's cover for Moonlight, or "" without one. Sunshine only reads PNG."""
    if not game.props.cover:
        return ""
    COVERS_DIR.mkdir(parents=True, exist_ok=True)
    path = COVERS_DIR / f"{game.props.appid}.png"
    try:
        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(game.props.cover, *COVER_SIZE, False)
        pixbuf.savev(str(path), "png", [], [])
    except GLib.Error:
        return ""
    return str(path)


def _entry(config, game):
    # The Flatpak runs its commands in its sandbox, so they are handed to the host.
    host = "flatpak-spawn --host " if kind() == "flatpak" else ""
    superlion = host + _superlion_command()
    steam = shlex.split(config.steam_command) + steam_control.start_options(config) + [game.run_uri]
    return {
        "name": game.props.name,
        "image-path": _cover(game),
        # In its own scope, so a Steam started here survives Sunshine restarting.
        "detached": [host + shlex.join(["systemd-run", "--user", "--scope", "--collect", "--quiet", "--", *steam])],
        # Undone in reverse: the game is closed before the display is put back.
        "prep-cmd": [
            {"do": f"{superlion} --sunshine-prepare", "undo": f"{superlion} --sunshine-restore"},
            {"do": "", "undo": f"{superlion} --sunshine-close {game.props.appid}"},
        ],
        "auto-detach": True,
        "wait-all": True,
        "exit-timeout": 5,
    }


def add(config, game):
    """Add or update the game's entry. True if Sunshine was restarted to list it."""
    data = _load()
    apps = data.setdefault("apps", [])
    entry = _entry(config, game)
    index = _index(apps, game)
    if index is None:
        apps.append(entry)
    else:
        apps[index] = {**apps[index], **entry}
    _save(data)
    return _reload()


def remove(game):
    """Remove the game's entry. True if Sunshine was restarted."""
    data = _load()
    apps = data.get("apps", [])
    index = _index(apps, game)
    if index is None:
        return False
    del apps[index]
    _save(data)
    (COVERS_DIR / f"{game.props.appid}.png").unlink(missing_ok=True)
    return _reload()


def _reload():
    """Restart Sunshine so it reads apps.json again, unless that would end a stream."""
    service = _service()
    if not service or not is_running() or is_streaming():
        return False
    _systemctl("restart", "--no-block", service)
    return True


def set_output(connector):
    """Have Sunshine capture connector, or its first monitor for "". True if sunshine.conf changed.

    sunshine.conf holds one "name = value" setting per line.
    """
    try:
        lines = _conf_path().read_text().splitlines()
    except OSError:
        lines = []
    kept = [line for line in lines if line.split("=", 1)[0].strip() != "output_name"]
    if connector:
        kept.append(f"output_name = {connector}")
    if kept == lines:
        return False
    _conf_path().parent.mkdir(parents=True, exist_ok=True)
    _conf_path().write_text("".join(line + "\n" for line in kept))
    _reload()
    return True


def start():
    service = _service()
    if service:
        _systemctl("start", "--no-block", service)
    elif kind() == "flatpak":
        subprocess.Popen(["flatpak", "run", FLATPAK_ID], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
