"""Installing games into a chosen library folder without Steam's install dialog.

Superlion writes an app manifest that marks the game as needing its download,
as Steam does when an install starts. Steam reads manifests when it starts, so
the manifest is written while Steam is closed and Steam then downloads the game.
"""

import errno
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from . import appinfo, auth, downloads, steam_paths, vdf

# UpdateRequired (2) and UpdateStarted (1024): Steam resumes the download on start.
INSTALL_STATE = "1026"


@dataclass
class Library:
    path: Path
    free: int  # Bytes free on its drive, or 0 if unknown


def libraries(config):
    """Libraries a game can be installed to: ones Steam lists, as it reads only their
    manifests, and whose drive is there."""
    listed = {str(path) for path, _count in steam_paths.find_libraries(config.steam_root)}
    result = []
    for folder in config.library_folders():
        if str(folder) not in listed or not steam_paths.is_library_folder(folder):
            continue
        try:
            free = shutil.disk_usage(Path(folder) / "steamapps").free
        except OSError:
            free = 0
        result.append(Library(Path(folder), free))
    return result


def install_info(config, appid):
    """{"name", "installdir", "download_size"} from Steam's app data, or None if unknown."""
    info = appinfo.load(config.root).get(int(appid))
    if not info or not info.get("installdir"):
        return None
    return {"name": info.get("name", ""), "installdir": info["installdir"], "download_size": info.get("download_size", 0)}


def manifest_path(library, appid):
    return Path(library) / "steamapps" / f"appmanifest_{int(appid)}.acf"


def is_installed_anywhere(config, appid):
    return any(manifest_path(folder, appid).exists() for folder in config.library_folders())


def write_manifest(config, appid, library, name, installdir):
    """Write the manifest that makes Steam download the game. Steam must not be running."""
    if is_installed_anywhere(config, appid):
        return  # Steam already knows this game, so its own manifest is left alone.
    if not steam_paths.is_library_folder(library):
        raise FileNotFoundError(errno.ENOENT, "The library's drive is not connected", str(library))
    path = manifest_path(library, appid)
    state = {
        "AppState": {
            "appid": str(int(appid)),
            "universe": "1",
            "name": name,
            "StateFlags": INSTALL_STATE,
            "installdir": installdir,
            "LastUpdated": "0",
            "SizeOnDisk": "0",
            "buildid": "0",
            "LastOwner": auth.steamid64(config),
            "BytesToDownload": "0",
            "BytesDownloaded": "0",
            "AutoUpdateBehavior": "0",
            "AllowOtherDownloadsWhileRunning": "0",
            "ScheduledAutoUpdate": "0",
        }
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(vdf.dumps(state), encoding="utf-8")
    os.replace(tmp, path)


def started_flags(flags):
    """State flags that make Steam start the update on launch; a pause bit would hold it."""
    return (int(flags) | downloads.UPDATE_REQUIRED | downloads.UPDATE_STARTED) & ~downloads.UPDATE_PAUSED


def find_manifest(config, appid):
    for folder in config.library_folders():
        path = manifest_path(folder, appid)
        if path.exists():
            return path
    return None


def read_auto_update(config, appid):
    """AutoUpdateBehavior as Steam's string ("0" normal, "1" on launch, "2" high priority)."""
    path = find_manifest(config, appid)
    if path:
        try:
            return str(vdf.load(path).get("AppState", {}).get("AutoUpdateBehavior", "0"))
        except OSError:
            pass
    return "0"


def update_manifests(config, changes):
    """Apply {appid: {"start_update"?, "auto_update"?}} to existing manifests. Steam must not be running."""
    for appid, change in changes.items():
        path = find_manifest(config, appid)
        if not path:
            continue
        data = vdf.load(path)
        state = data.setdefault("AppState", {})
        flags = int(state.get("StateFlags", 0))
        # Steam may have finished the update since it was queued.
        if change.get("start_update") and flags & (downloads.UPDATE_REQUIRED | downloads.UPDATE_PAUSED):
            state["StateFlags"] = str(started_flags(flags))
            # Steam's scheduler ignores the flags until this time passes; 0 means now.
            state["ScheduledAutoUpdate"] = "0"
        if "auto_update" in change:
            state["AutoUpdateBehavior"] = str(change["auto_update"])
        tmp = path.with_suffix(".tmp")
        tmp.write_text(vdf.dumps(data), encoding="utf-8")
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
