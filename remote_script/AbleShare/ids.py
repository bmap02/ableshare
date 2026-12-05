"""Peer ID and object IDs.

Every ID a peer creates is "<peer>.<random>", e.g. "k3f9.x7q2mz": random, so a restart can never reuse one and
there is no counter to save. The peer ID is per install, kept in %APPDATA%\\AbleShare\\peer_id.
"""

import os
import re
import secrets

ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"  # no 0/1/l/o: easy to read aloud
PEER_RE = re.compile(r"^[a-z2-9]{4,16}$")


def app_dir():
    base = os.environ.get("APPDATA") or os.path.expanduser("~/Library/Application Support")
    return os.path.join(base, "AbleShare")


def random_part(length=6):
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def peer_id(path=None):
    """This install's peer ID; created on first use. If the file can't be written, a fresh one is used this run."""
    path = path or os.path.join(app_dir(), "peer_id")
    try:
        with open(path, "r", encoding="utf-8") as f:
            existing = f.read().strip()
        if PEER_RE.match(existing):
            return existing
    except OSError:
        pass
    peer = random_part(4)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(peer)
    except OSError:
        pass
    return peer


def new_id(peer, taken):
    """A fresh "<peer>.<random>" not in taken (and added to it)."""
    while True:
        ident = "%s.%s" % (peer, random_part())
        if ident not in taken:
            taken.add(ident)
            return ident
