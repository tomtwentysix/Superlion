"""Desktop launcher entries for games, in the format Steam's own Create Desktop Shortcut writes."""

import os
import re
from pathlib import Path

import gi
import requests

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, Gio, GLib  # noqa: E402

from . import appinfo, auth, library  # noqa: E402
from . import config as config_mod  # noqa: E402

ICON_URL = "https://shared.steamstatic.com/community_assets/images/apps/{appid}/{icon}.ico"
RUN_ID = re.compile(r"steam://rungameid/(\d+)")


def _applications_dir():
    return Path(GLib.get_user_data_dir()) / "applications"


def _game_id(game):
    """The ID in the game's steam://rungameid/ link, which a launcher entry for it contains."""
    return int(RUN_ID.search(game.run_uri).group(1))


def ids_in_launcher():
    """Game IDs, as in steam://rungameid/<ID>, that the desktop's launcher already has an entry for."""
    ids = set()
    for app in Gio.AppInfo.get_all():
        match = RUN_ID.search(app.get_commandline() or "")
        if match and app.should_show():
            ids.add(int(match.group(1)))
    return ids


def has(game):
    return _game_id(game) in ids_in_launcher()


def _theme_icon(appid):
    # Steam's own shortcuts install their icons into the theme under this name.
    name = f"steam_icon_{appid}"
    icons = Path(GLib.get_user_data_dir()) / "icons" / "hicolor"
    return name if any(icons.glob(f"*/apps/{name}.png")) else None


def custom_icon(game):
    path = config_mod.data_dir() / "icons" / "custom" / f"{game.props.appid}.png"
    return path if path.is_file() else None


def _save_png(data, target):
    loader = GdkPixbuf.PixbufLoader()
    loader.write(data)
    loader.close()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp")
    loader.get_pixbuf().savev(str(tmp), "png", [], [])
    os.replace(tmp, target)


def _icon(config, game):
    """An Icon= value: the chosen icon, Steam's own, the game's .ico from Steam as a PNG, or Steam's icon. Blocking."""
    custom = custom_icon(game)
    if custom:
        return str(custom)
    if game.props.non_steam:
        entry = library.read_shortcuts(config).get(game.props.appid, {})
        path = (library.field(entry, "icon") or "").strip('"')
        return path if path and os.path.isfile(path) else "steam"
    appid = game.props.appid
    name = _theme_icon(appid)
    if name:
        return name
    target = config_mod.data_dir() / "icons" / f"steam_icon_{appid}.png"
    if target.is_file():
        return str(target)
    icon = (appinfo.peek(config.root) or appinfo.load(config.root)).get(appid, {}).get("icon")
    if not icon:
        return "steam"
    try:
        response = requests.get(ICON_URL.format(appid=appid, icon=icon), timeout=auth.TIMEOUT)
        response.raise_for_status()
        _save_png(response.content, target)
    except (requests.RequestException, GLib.Error, OSError):
        return "steam"
    return str(target)


def _escape(value):
    return value.replace("\\", "\\\\").replace("\n", " ").replace("\r", " ")


def add(config, game):
    """Write a launcher entry that starts the game through Steam. Returns its path. Blocking."""
    name = game.props.name.strip() or f"Steam Game {game.props.appid}"
    lines = [
        "[Desktop Entry]",
        f"Name={_escape(name)}",
        "Comment=Play this game on Steam",
        f"Exec={config.steam_command} {game.run_uri}",
        f"Icon={_escape(_icon(config, game))}",
        "Terminal=false",
        "Type=Application",
        "Categories=Game;",
    ]
    if not game.props.non_steam:
        lines.append(f"StartupWMClass=steam_app_{game.props.appid}")
    folder = _applications_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name.replace('/', '-')}.desktop"
    if path.exists():
        path = folder / f"{name.replace('/', '-')} ({game.props.appid}).desktop"
    _write(path, "\n".join(lines) + "\n")
    return path


def _write(path, text):
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def set_icon(game, source):
    """Save an image as the game's icon and point its launcher entries at it. Returns how many entries changed."""
    target = config_mod.data_dir() / "icons" / "custom" / f"{game.props.appid}.png"
    try:
        _save_png(Path(source).read_bytes(), target)
    except GLib.Error as error:
        raise OSError(0, "The image could not be read") from error
    game_id, changed = _game_id(game), 0
    for path in _applications_dir().glob("*.desktop"):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        lines = text.splitlines()
        runs = any(
            line.startswith("Exec=") and (m := RUN_ID.search(line)) and int(m.group(1)) == game_id for line in lines
        )
        if not runs:
            continue
        # Only the [Desktop Entry] group's Icon=; actions keep their own.
        group = None
        for i, line in enumerate(lines):
            if line.startswith("["):
                group = line.strip()
            elif group == "[Desktop Entry]" and line.startswith("Icon="):
                lines[i] = f"Icon={_escape(str(target))}"
        _write(path, "\n".join(lines) + "\n")
        changed += 1
    return changed
