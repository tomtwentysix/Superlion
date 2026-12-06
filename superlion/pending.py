"""Settings changes waiting for Steam to close."""

import json
import os

from . import config as config_mod
from . import game_collections, installer, steam_control, steam_settings

# Queue key for "sync Superlion's collections to Steam"; app ID 0 is never a game.
COLLECTIONS_KEY = 0
# Queue key for "Steam must restart to see a changed compatibilitytools.d"; written nowhere.
TOOLS_KEY = -1

# The account whose changes are queued; set by use_account().
_account = 0


def _path():
    return config_mod.data_dir() / "pending" / f"{_account}.json"


def use_account(config):
    """Queue changes for config's account. Each account keeps its own waiting changes."""
    global _account
    _account = config.account_id if config else 0
    legacy = config_mod.data_dir() / "pending.json"  # One queue for all, before 0.11.5.
    if _account and legacy.exists() and not _path().exists():
        _path().parent.mkdir(parents=True, exist_ok=True)
        legacy.replace(_path())


def load():
    """Queued changes as {appid: {"launch_options"?, "compat_tool"?}}."""
    try:
        raw = json.loads(_path().read_text())
    except (OSError, ValueError):
        return {}
    return {int(appid): changes for appid, changes in raw.items()}


def _save(queue):
    if not queue:
        _path().unlink(missing_ok=True)
        return
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({str(k): v for k, v in queue.items()}, indent=2))
    os.replace(tmp, path)


def add(appid, changes):
    """Queue changes for a game; later changes to the same setting replace earlier ones."""
    queue = load()
    queue.setdefault(int(appid), {}).update(changes)
    _save(queue)


def replace(appid, changes):
    """Queue changes for a game in place of everything already queued for it."""
    queue = load()
    queue[int(appid)] = changes
    _save(queue)


def get(appid):
    return load().get(int(appid), {})


def add_collections_sync(include_own=True):
    """Queue a collection sync; include_own also sends Superlion's own collections."""
    include_own = include_own or get(COLLECTIONS_KEY).get("include_own", False)
    add(COLLECTIONS_KEY, {"sync_collections": True, "include_own": include_own})


def add_tools_restart():
    add(TOOLS_KEY, {"compat_tools": True})


def only_tools_waiting():
    queue = load()
    return bool(queue) and set(queue) == {TOOLS_KEY}


def collections_waiting():
    return bool(load().get(COLLECTIONS_KEY))


def count():
    """Waiting changes: each game setting counts once, and a collection sync counts once."""
    if config_mod.SCREENSHOTS:
        return 0
    queue = load()
    collections = 1 if queue.pop(COLLECTIONS_KEY, None) else 0
    return collections + sum(len(changes) for changes in queue.values())


def apply_now(config):
    """Write every queued change and clear the queue. Steam must not be running.

    A change that fails is dropped rather than kept, so it cannot block the
    changes queued after it; the first failure is raised once the rest are written.
    """
    if config_mod.SCREENSHOTS:
        return 0
    use_account(config)
    queue = load()
    queue.pop(TOOLS_KEY, None)
    applied = len(queue)
    failures = []

    def attempt(write, *args, **kwargs):
        try:
            write(*args, **kwargs)
        except Exception as error:
            failures.append(error)

    sync = queue.pop(COLLECTIONS_KEY, None)
    if sync:
        # Queues saved before include_own existed meant a full sync.
        attempt(game_collections.sync_to_steam, config, include_own=sync.get("include_own", True))
        _save(queue)
    for appid in [a for a, changes in queue.items() if "install" in changes]:
        install = queue[appid].pop("install")
        attempt(installer.write_manifest, config, appid, install["library"], install["name"], install["installdir"])
        if not queue[appid]:
            del queue[appid]
        _save(queue)
    updates = {}
    for appid, changes in queue.items():
        update = {k: changes.pop(k) for k in ("start_update", "auto_update") if k in changes}
        if update:
            updates[appid] = update
    if updates:
        attempt(installer.update_manifests, config, updates)
    queue = {a: c for a, c in queue.items() if c}
    if queue:
        attempt(steam_settings.write_changes, config, queue)
    _save({})
    if failures:
        raise failures[0]
    return applied


def apply_if_closed(config):
    """Apply the queue when Steam is closed. Returns the number of queued items applied."""
    use_account(config)
    if not load() or steam_control.is_running(config):
        return 0
    return apply_now(config)
