"""API keys, kept in the keyring, or in a file if the user chooses that when no keyring can store them."""

import json
import os

import gi

gi.require_version("Secret", "1")
from gi.repository import GLib, Secret  # noqa: E402

from . import config as config_mod  # noqa: E402

# {kind attribute: key}, such as {"steamgriddb-api-key": "..."}, readable only by the user.
FILE_PATH = config_mod.config_dir() / "keys.json"


def _read_file():
    try:
        return json.loads(FILE_PATH.read_text())
    except (OSError, ValueError):
        return {}


def _write_file(keys):
    if not keys:
        FILE_PATH.unlink(missing_ok=True)
        return
    FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = FILE_PATH.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
        json.dump(keys, fh)
    os.replace(tmp, FILE_PATH)


def load(schema, attributes):
    try:
        key = Secret.password_lookup_sync(schema, attributes, None)
    except GLib.Error:
        key = None
    return key or _read_file().get(attributes["kind"], "")


def save(schema, attributes, label, key, in_file=False):
    """Raises GLib.Error when the keyring cannot store the key and in_file is False."""
    keys = _read_file()
    if in_file:
        keys[attributes["kind"]] = key
    else:
        Secret.password_store_sync(schema, attributes, Secret.COLLECTION_DEFAULT, label, key, None)
        keys.pop(attributes["kind"], None)
    _write_file(keys)


def clear(schema, attributes):
    try:
        Secret.password_clear_sync(schema, attributes, None)
    except GLib.Error:
        pass
    keys = _read_file()
    if keys.pop(attributes["kind"], None) is not None:
        _write_file(keys)
