"""Companion settings and identities, all in %APPDATA%\\AbleShare.

config.json (optional):   {"name": "Bob", "relay": "default"}
    relay: "default" (n0's public relays), "disabled" (direct connections only), or the https URL of your own relay.
peer_id:  this install's short peer ID, shared with the Remote Script (which creates it if missing).
node_key: this install's iroh secret key, so the node ID (what the host approves) stays the same across runs.
"""

import importlib.util
import json
import os
import re
import secrets

from .live_link import app_dir

ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"
PEER_RE = re.compile(r"^[a-z2-9]{4,16}$")
DEFAULTS = {"name": None, "relay": "default"}


def _path(name):
    return os.path.join(app_dir(), name)


def load_config():
    config = dict(DEFAULTS)
    try:
        with open(_path("config.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            config.update({k: v for k, v in data.items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    if not config["name"]:
        config["name"] = os.environ.get("USERNAME") or os.environ.get("USER") or "someone"
    return config


def save_name(name):
    """Remember the name typed at the exe's prompt in config.json, keeping its other settings."""
    data = {}
    try:
        with open(_path("config.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        pass
    data = data if isinstance(data, dict) else {}
    data["name"] = name
    os.makedirs(app_dir(), exist_ok=True)
    with open(_path("config.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)


def known_set(name):
    """The .als the host pointed AbleShare at for a set of this name, if it's still there."""
    try:
        with open(_path("sets.json"), "r", encoding="utf-8") as f:
            path = json.load(f).get(name)
        return path if isinstance(path, str) and os.path.isfile(path) else None
    except (OSError, ValueError, AttributeError):
        return None


def remember_set(name, path):
    data = {}
    try:
        with open(_path("sets.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        pass
    data = data if isinstance(data, dict) else {}
    data[name] = path
    os.makedirs(app_dir(), exist_ok=True)
    with open(_path("sets.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)


def peer_id():
    """Same file and format as the Remote Script's ids.peer_id()."""
    try:
        with open(_path("peer_id"), "r", encoding="utf-8") as f:
            existing = f.read().strip()
        if PEER_RE.match(existing):
            return existing
    except OSError:
        pass
    peer = "".join(secrets.choice(ALPHABET) for _ in range(4))
    os.makedirs(app_dir(), exist_ok=True)
    with open(_path("peer_id"), "w", encoding="utf-8") as f:
        f.write(peer)
    return peer


def node_key():
    """32 secret bytes for the iroh endpoint, created once."""
    try:
        with open(_path("node_key"), "r", encoding="utf-8") as f:
            key = bytes.fromhex(f.read().strip())
        if len(key) == 32:
            return key
    except (OSError, ValueError):
        pass
    key = secrets.token_bytes(32)
    os.makedirs(app_dir(), exist_ok=True)
    with open(_path("node_key"), "w", encoding="utf-8") as f:
        f.write(key.hex())
    return key


def _load_rules():
    """The conflict rules live with the Remote Script (one copy for both sides); it has no Live imports."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "remote_script", "AbleShare", "rules.py")
    spec = importlib.util.spec_from_file_location("ableshare_rules", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rules = _load_rules()
