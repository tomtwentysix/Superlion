"""Taking EasyEffects out of the way while Sunshine streams, and listing audio outputs."""

import os
import shutil
import subprocess
from pathlib import Path

from gi.repository import GLib

FLATPAK_ID = "com.github.wwmm.easyeffects"
# Present while a stream has EasyEffects stopped, so it is only started again if it was running.
STOPPED_PATH = Path(GLib.get_user_runtime_dir()) / "superlion" / "easyeffects-stopped"


# Sunshine's commands run inside its service, which systemd stops wholesale on
# restart, so anything that should outlive Sunshine gets its own scope.
def detached(command):
    subprocess.Popen(
        ["systemd-run", "--user", "--scope", "--collect", "--quiet", "--", *command],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _easyeffects():
    if shutil.which("easyeffects"):
        return ["easyeffects"]
    if shutil.which("flatpak") and subprocess.run(
        ["flatpak", "info", FLATPAK_ID], capture_output=True, timeout=5,
    ).returncode == 0:
        return ["flatpak", "run", "--command=easyeffects", FLATPAK_ID]
    return None


def installed():
    return _easyeffects() is not None


def _running():
    return subprocess.run(["pgrep", "-x", "easyeffects"], capture_output=True).returncode == 0


def bypass():
    """Quit EasyEffects, which mixes every app down to its own stereo sink."""
    command = _easyeffects()
    if command is None or not _running():
        return
    try:
        subprocess.run([*command, "--quit"], capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        pass  # It may still be quitting; restore() starts it again either way.
    STOPPED_PATH.parent.mkdir(parents=True, exist_ok=True)
    STOPPED_PATH.touch()


def restore():
    if not STOPPED_PATH.exists():
        return
    STOPPED_PATH.unlink()
    command = _easyeffects()
    if command and not _running():
        detached([*command, "--hide-window"])


def outputs():
    """Audio outputs as [(sink name, description)], leaving out the ones Sunshine adds while streaming."""
    # pactl's JSON output replaces any text with non-ASCII characters by "(null)",
    # so the plain listing is read, with its labels in English.
    try:
        result = subprocess.run(
            ["pactl", "list", "sinks"], capture_output=True, text=True, timeout=5,
            env={**os.environ, "LC_ALL": "C.UTF-8"},
        )
    except (OSError, subprocess.SubprocessError):
        return []
    sinks, name = [], None
    for line in result.stdout.splitlines():
        key, _sep, value = line.strip().partition(": ")
        if key == "Name":
            name = value
        elif key == "Description" and name:
            if not name.startswith("sink-sunshine-"):
                sinks.append((name, value or name))
            name = None
    return sinks
