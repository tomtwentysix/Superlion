import json
import os
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path

from gi.repository import GLib

from . import steam_paths

# Set by run-dev.sh, so a development copy keeps its own settings, keys and app ID.
DEVEL = os.environ.get("SUPERLION_DEVEL") == "1"
# Set by run-screenshots.sh: a development copy that never writes to Steam.
SCREENSHOTS = DEVEL and os.environ.get("SUPERLION_SCREENSHOTS") == "1"
APP_NAME = "superlion-screenshots" if SCREENSHOTS else "superlion-devel" if DEVEL else "superlion"
ICON_NAME = "uk.co.solarflareit.Superlion"
APP_ID = ICON_NAME + (".Devel" if DEVEL else "")


def config_dir():
    return Path(GLib.get_user_config_dir()) / APP_NAME


def data_dir():
    return Path(GLib.get_user_data_dir()) / APP_NAME


def cache_dir():
    return Path(GLib.get_user_cache_dir()) / APP_NAME


CONFIG_PATH = config_dir() / "config.json"


@dataclass
class Config:
    steam_root: str = ""
    steam_command: str = steam_paths.NATIVE_COMMAND
    account_id: int = 0
    # Store prices: automatic uses the signed-in account's country, otherwise the system language's.
    region_auto: bool = True
    region: str = "GB"  # Used only when region_auto is False.
    # Library folders from libraryfolders.vdf that the user turned off.
    disabled_libraries: list = field(default_factory=list)
    # Library folders added by hand in the wizard.
    extra_libraries: list = field(default_factory=list)
    sign_in_skipped: bool = False
    # Start Steam, hidden, when Superlion opens. Off for new installs: playing,
    # installing and streaming start Steam when needed.
    start_steam: bool = False
    # Sunshine streams: the connector games are shown on ("" for the primary monitor),
    # its resolution ("" to match the client, or such as "1920x1080"), whether games
    # play "direct" to Sunshine or through "easyeffects", and whether the dock and
    # notification banners are hidden. stream_display_off turns the stream display
    # off between streams, as a dummy plug comes back on by itself.
    stream_display: str = ""
    stream_display_off: bool = True
    stream_resolution: str = ""
    stream_audio: str = "direct"
    stream_quiet: bool = True

    @property
    def root(self):
        return Path(self.steam_root)

    @property
    def userdata(self):
        return steam_paths.userdata_dir(self.steam_root, self.account_id)

    @property
    def localconfig_path(self):
        return self.userdata / "config" / "localconfig.vdf"

    @property
    def steam_kind(self):
        return steam_paths.kind_for_root(self.steam_root)

    def library_folders(self):
        """Enabled library folders, in libraryfolders.vdf order, then extras, each library once."""
        duplicates = steam_paths.duplicate_libraries(self.steam_root, self.extra_libraries)
        folders = [
            path
            for path, _count in steam_paths.find_libraries(self.steam_root)
            if str(path) not in self.disabled_libraries and str(path) not in duplicates
        ]
        known = {str(p) for p in folders}
        extras = [Path(p) for p in self.extra_libraries]
        folders += [p for p in extras if str(p) not in known and str(p) not in duplicates]
        return folders

    def problems(self):
        """Human-readable reasons the saved configuration no longer works."""
        issues = []
        if not steam_paths.is_steam_root(self.steam_root):
            issues.append("Steam's data folder could not be found.")
        elif not self.account_id:
            issues.append("Sign in to Steam, then choose your account in Preferences.")
        elif not self.userdata.is_dir():
            issues.append("The selected Steam account has no data folder.")
        if not steam_paths.is_valid_command(self.steam_command):
            issues.append("The Steam command could not be found. Choose it again in Preferences.")
        for folder in self.library_folders():
            if not steam_paths.is_library_folder(folder):
                issues.append(f"The library folder {folder} is not available.")
        return issues


def load():
    """Return the saved configuration, or None when setup has not been run."""
    try:
        data = json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError):
        return None
    known = Config.__dataclass_fields__
    return Config(**{k: v for k, v in data.items() if k in known})


def seed_devel():
    """Give a new development copy a starting point from the installed app's settings."""
    if not DEVEL or config_dir().exists():
        return
    main = Path(GLib.get_user_config_dir()) / "superlion"
    config_dir().mkdir(parents=True)
    # collections.json is left out: it can hold edits still waiting to be synced to Steam.
    for name in ("config.json", "launch_presets.json", "mod_managers.json", "steam_matches.json"):
        if (main / name).is_file():
            shutil.copy2(main / name, config_dir() / name)


def save(config):
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(config), indent=2))
    os.replace(tmp, CONFIG_PATH)


def detect():
    """Best-guess configuration from what is installed, used to prefill the wizard."""
    config = Config()
    commands = steam_paths.command_candidates()

    def last_used(install):
        # A native folder left behind after moving to the Flatpak, or the reverse, is
        # skipped by preferring a Steam that can be started and was signed in to last.
        try:
            signed_in = (install.root / "config" / "loginusers.vdf").stat().st_mtime
        except OSError:
            signed_in = 0
        return install.command in commands, signed_in

    installs = sorted(steam_paths.find_installs(), key=last_used, reverse=True)
    if installs:
        config.steam_root = str(installs[0].root)
        config.steam_command = installs[0].command
        accounts = steam_paths.find_accounts(installs[0].root)
        if accounts:
            config.account_id = accounts[0].account_id
    return config
