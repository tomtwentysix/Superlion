"""Protontricks, installed natively or from Flathub, run on a game's Proton prefix."""

import os
import shutil
import subprocess

FLATPAK_ID = "com.github.Matoking.protontricks"


def command(steam_root):
    """The command that starts Protontricks for the Steam install at steam_root, or None."""
    if shutil.which("protontricks"):
        return ["protontricks"]
    try:
        subprocess.run(["flatpak", "info", FLATPAK_ID], capture_output=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return ["flatpak", "run", f"--env=STEAM_DIR={steam_root}", FLATPAK_ID]


def run(config, appid):
    # --no-term shows errors in a dialog. Arguments after the App ID go to Winetricks,
    # whose --gui opens its own window for the prefix.
    args = command(config.steam_root) + ["--no-term", str(appid), "--gui"]
    subprocess.Popen(args, env=os.environ | {"STEAM_DIR": config.steam_root}, start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
