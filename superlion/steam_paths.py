"""Detection of Steam installations, accounts and library folders.

Everything here only proposes candidates; the setup wizard and config module
decide which ones are used.
"""

import functools
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import vdf

STEAMID64_BASE = 76561197960265728
FLATPAK_ID = "com.valvesoftware.Steam"

NATIVE_COMMAND = "steam"
FLATPAK_COMMAND = f"flatpak run {FLATPAK_ID}"


@dataclass
class SteamInstall:
    root: Path
    kind: str  # "native" or "flatpak"

    @property
    def command(self):
        return FLATPAK_COMMAND if self.kind == "flatpak" else NATIVE_COMMAND


@dataclass
class SteamAccount:
    steamid64: int
    account_name: str
    persona_name: str
    timestamp: int

    @property
    def account_id(self):
        return self.steamid64 - STEAMID64_BASE

    @property
    def label(self):
        if self.persona_name and self.account_name:
            return f"{self.persona_name} ({self.account_name})"
        return self.persona_name or self.account_name or str(self.steamid64)


def is_steam_root(path):
    path = Path(path)
    return (path / "steamapps" / "libraryfolders.vdf").is_file() and (
        path / "config" / "config.vdf"
    ).is_file()


def find_installs():
    home = Path.home()
    candidates = [
        (home / ".local/share/Steam", "native"),
        (home / ".steam/steam", "native"),
        (home / ".steam/root", "native"),
        (home / f".var/app/{FLATPAK_ID}/.local/share/Steam", "flatpak"),
        (home / f".var/app/{FLATPAK_ID}/data/Steam", "flatpak"),
        # The Snap keeps Steam under its own home folder and puts "steam" on the PATH.
        (home / "snap/steam/common/.local/share/Steam", "native"),
    ]
    seen, found = set(), []
    for path, kind in candidates:
        if not is_steam_root(path):
            continue
        real = path.resolve()
        if real in seen:
            continue
        seen.add(real)
        found.append(SteamInstall(real, kind))
    return found


def home_for_root(root):
    """The home folder Steam ran with: the Snap's own for a Snap install, otherwise the user's."""
    root = Path(root)
    snap = Path.home() / "snap" / "steam" / "common"
    return snap if root.is_relative_to(snap) else Path.home()


def kind_for_root(root):
    return "flatpak" if f"/.var/app/{FLATPAK_ID}/" in str(root) else "native"


def command_candidates():
    found = []
    if shutil.which("steam"):
        found.append(NATIVE_COMMAND)
    if shutil.which("flatpak") and (
        Path(f"/var/lib/flatpak/app/{FLATPAK_ID}").exists()
        or (Path.home() / f".local/share/flatpak/app/{FLATPAK_ID}").exists()
    ):
        found.append(FLATPAK_COMMAND)
    return found


# Package managers asked who owns the Steam command, in order.
PACKAGE_QUERIES = [
    (["rpm", "-qf"], "RPM Package"),
    (["dpkg", "-S"], "Debian Package"),
    (["pacman", "-Qo"], "Arch Package"),
]


@functools.cache
def package_type(command):
    """What kind of package the Steam command comes from, such as "RPM Package" or "Flatpak"."""
    words = command.split()
    if not words:
        return "Other"
    if words[0] == "flatpak":
        return "Flatpak"
    path = shutil.which(words[0])
    if not path:
        return "Not Found"
    if path.startswith("/snap/"):
        return "Snap"
    for query, label in PACKAGE_QUERIES:
        if shutil.which(query[0]):
            try:
                if subprocess.run([*query, path], capture_output=True, timeout=5).returncode == 0:
                    return label
            except subprocess.SubprocessError:
                pass
    return "Other"


def is_valid_command(command):
    words = command.split()
    if not words:
        return False
    first = words[0]
    if os.sep in first:
        return os.access(first, os.X_OK)
    return shutil.which(first) is not None


def find_accounts(root):
    """Accounts from loginusers.vdf that have a userdata folder, newest first."""
    path = Path(root) / "config" / "loginusers.vdf"
    if not path.is_file():
        return []
    users = vdf.get_path(vdf.load(path), "users") or {}
    accounts = []
    for sid, info in users.items():
        if not sid.isdigit() or not isinstance(info, dict):
            continue
        account = SteamAccount(
            steamid64=int(sid),
            account_name=info.get("AccountName", ""),
            persona_name=info.get("PersonaName", ""),
            timestamp=int(info.get("timestamp", "0") or 0),
        )
        if userdata_dir(root, account.account_id).is_dir():
            accounts.append(account)
    accounts.sort(
        key=lambda a: (users[str(a.steamid64)].get("MostRecent") == "1", a.timestamp),
        reverse=True,
    )
    return accounts


def parse_account_id(text):
    """Accept either a SteamID64 or a 32-bit account ID; return the account ID."""
    text = text.strip()
    if not text.isdigit():
        return None
    value = int(text)
    return value - STEAMID64_BASE if value >= STEAMID64_BASE else value


def userdata_dir(root, account_id):
    return Path(root) / "userdata" / str(account_id)


def _library_entries(root):
    """(folder, content ID or None) for each library in libraryfolders.vdf."""
    path = Path(root) / "steamapps" / "libraryfolders.vdf"
    if not path.is_file():
        return []
    data = vdf.get_path(vdf.load(path), "libraryfolders") or {}
    return [
        (Path(entry["path"]), entry.get("contentid"))
        for entry in data.values()
        if isinstance(entry, dict) and "path" in entry
    ]


def find_libraries(root):
    """Library folder paths listed in libraryfolders.vdf, with their app counts."""
    return [(folder, count_manifests(folder)) for folder, _content_id in _library_entries(root)]


def _folder_identity(folder):
    # Device and inode match however the drive is mounted; None if it cannot be reached.
    try:
        info = (Path(folder) / "steamapps").stat()
    except OSError:
        return None
    return info.st_dev, info.st_ino


def _marker_content_id(folder):
    # Each library other than Steam's own folder keeps its content ID in libraryfolder.vdf.
    try:
        return vdf.get_path(vdf.load(Path(folder) / "libraryfolder.vdf"), "libraryfolder", "contentid")
    except (OSError, ValueError):
        return None


def duplicate_libraries(root, extras=()):
    """{folder: the folder used instead} for paths that lead to a library listed under another path.

    Steam keeps an entry per path, so a drive reached through two mount points, such
    as /run/media/<user>/<label> before it was given a fixed one, is listed twice.
    """
    candidates = _library_entries(root) + [(Path(p), None) for p in extras]
    checked = []
    for index, (folder, listed_id) in enumerate(candidates):
        identity = _folder_identity(folder)
        content_id = (_marker_content_id(folder) or listed_id) if identity else listed_id
        # Kept first: folders that can be reached, then those with a fixed mount point.
        rank = (identity is None, str(folder).startswith("/run/media/"), index)
        checked.append((rank, folder, identity, content_id))
    duplicates, by_identity, by_content_id = {}, {}, {}
    for _rank, folder, identity, content_id in sorted(checked, key=lambda c: c[0]):
        kept = by_identity.get(identity) if identity else None
        kept = kept or (by_content_id.get(content_id) if content_id else None)
        if kept is not None and kept != folder:
            duplicates[str(folder)] = kept
            continue
        if identity:
            by_identity.setdefault(identity, folder)
        if content_id:
            by_content_id.setdefault(content_id, folder)
    return duplicates


def unregister_library(root, folder):
    """Take folder out of Steam's library lists. Steam must be closed, or it writes them back."""
    # Steam keeps the same list in two places and reads either.
    for path in (Path(root) / "steamapps" / "libraryfolders.vdf", Path(root) / "config" / "libraryfolders.vdf"):
        if not path.is_file():
            continue
        data = vdf.load(path)
        entries = vdf.get_path(data, "libraryfolders")
        if not isinstance(entries, dict):
            continue
        target = Path(folder).resolve()
        kept = [e for e in entries.values() if not (isinstance(e, dict) and Path(e.get("path", "")).resolve() == target)]
        if len(kept) == len(entries):
            continue
        # Steam numbers the entries from 0 with no gaps.
        entries.clear()
        entries.update({str(i): e for i, e in enumerate(kept)})
        vdf.dump(data, path)


def count_manifests(folder):
    try:
        return sum(1 for _ in (Path(folder) / "steamapps").glob("appmanifest_*.acf"))
    except OSError:
        return 0


def is_library_folder(path):
    return (Path(path) / "steamapps").is_dir()
