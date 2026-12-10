"""Finding a newer AbleShare on GitHub and swapping the exe for it.

The running exe can be renamed but not overwritten on Windows, so an update downloads AbleShare.exe.new, renames the
running exe to AbleShare.exe.old, puts the new one in its place and starts it. The next start removes the .old file.
"""

import hashlib
import json
import os
import subprocess
import sys
import urllib.request

from . import VERSION

LATEST = "https://api.github.com/repos/bmap02/ableshare/releases/latest"
RELEASES = "https://github.com/bmap02/ableshare/releases/latest"
ASSET = "AbleShare.exe"


def parse(version):
    """"v0.6.17" -> (0, 6, 17); anything else -> None."""
    try:
        return tuple(int(part) for part in version.lstrip("v").split("."))
    except (AttributeError, ValueError):
        return None


def latest(current=VERSION, fetch=None):
    """The newest release if it is newer than this one: {"version", "url", "size", "sha256"}, else None.
    Any network or format problem is None too: no update check must stop AbleShare from starting."""
    try:
        data = fetch() if fetch else _get_json(LATEST)
        version = data["tag_name"].lstrip("v")
        if not parse(version) or not parse(current) or parse(version) <= parse(current):
            return None
        asset = next(a for a in data["assets"] if a["name"] == ASSET)
        digest = asset.get("digest") or ""
        return {"version": version, "url": asset["browser_download_url"], "size": asset["size"],
                "sha256": digest[7:] if digest.startswith("sha256:") else None}
    except Exception:
        return None


def _get_json(url):
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                                   "User-Agent": "AbleShare/" + VERSION})
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)


def install_update(release, exe=None):
    """Download the release next to the running exe, check it, swap it in and start it. Raises on any failure,
    leaving the running exe where it was."""
    exe = exe or sys.executable
    new, old = exe + ".new", exe + ".old"
    digest = hashlib.sha256()
    with urllib.request.urlopen(urllib.request.Request(release["url"], headers={"User-Agent": "AbleShare/" + VERSION}),
                                timeout=30) as response, open(new, "wb") as f:
        for chunk in iter(lambda: response.read(1 << 16), b""):
            digest.update(chunk)
            f.write(chunk)
    try:
        if os.path.getsize(new) != release["size"]:
            raise OSError("the download is incomplete")
        if release["sha256"] and digest.hexdigest() != release["sha256"]:
            raise OSError("the download doesn't match the release")
        if os.path.exists(old):
            os.remove(old)
        os.replace(exe, old)
    except Exception:
        os.remove(new)
        raise
    try:
        os.replace(new, exe)
    except OSError:
        os.replace(old, exe)  # put the running one back
        raise
    # a fresh onefile process of its own, not a child of this one's unpacked files
    subprocess.Popen([exe], env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"), close_fds=True)


def remove_old(exe=None):
    """The exe an update replaced, once it is no longer running."""
    try:
        os.remove((exe or sys.executable) + ".old")
    except OSError:
        pass
