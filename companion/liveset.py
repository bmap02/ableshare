"""A Live set as files: finding the host's .als, the samples it uses, and a received copy that finds its samples.

An .als is gzipped XML. Each file it uses is a <FileRef> with an absolute <Path>, a <RelativePath> and a
<RelativePathType>: 3 is relative to the project folder (what Collect All and Save uses), 5 and 7 are Live's own
libraries, which every Live has. A received copy puts every sample in its own project folder and points its FileRefs
there with type 3, so Live finds them on any PC.
"""

import asyncio
import glob
import gzip
import html
import logging
import os
import re
import shutil

from .files import safe_name

SENT = {".wav", ".aif", ".aiff", ".flac", ".mp3", ".ogg", ".m4a", ".amxd"}  # samples and Max devices
LIVES_OWN = {"5", "7"}       # RelativePathType of Live's Core Library and built-in devices
LOG_TAIL = 8 << 20           # Live's Log.txt grows to tens of MB: the newest part is enough
FILEREF = re.compile(r"<FileRef(?: Id=\"\d+\")?>.*?</FileRef>", re.S)
PATH = re.compile(r'(<Path Value=")([^"]*)(")')
RELATIVE = re.compile(r'(<RelativePath Value=")([^"]*)(")')
RELATIVE_TYPE = re.compile(r'(<RelativePathType Value=")(\d+)(")')
LOADING = re.compile(r'Loading document "([^"]+\.als)"')

log = logging.getLogger("ableshare.set")


def find_set(name, logs=None):
    """The .als Live last opened that is called `name` (from Live's Log.txt), or None.
    A set saved under a new name ("Save As") isn't in the log until Live opens it again."""
    if not name:
        return None
    logs = logs if logs is not None else glob.glob(
        os.path.join(os.environ.get("APPDATA", ""), "Ableton", "Live 1*", "Preferences", "Log.txt"))
    for path in sorted(logs, key=lambda p: os.path.getmtime(p), reverse=True):
        try:
            with open(path, "rb") as f:
                f.seek(max(0, os.path.getsize(path) - LOG_TAIL))
                text = f.read().decode("utf-8", "replace")
        except OSError:
            continue
        for found in reversed(LOADING.findall(text)):
            if os.path.splitext(os.path.basename(found))[0] == name and os.path.isfile(found):
                return found
    return None


def read(path):
    with gzip.open(path, "rb") as f:
        return f.read().decode("utf-8")


def write(path, text):
    with gzip.open(path, "wb") as f:
        f.write(text.encode("utf-8"))


def samples(text, set_dir):
    """The files this set uses that a friend's Live may not have: {Path value as in the .als: (local path, place)}.
    place is where it goes in the friend's project folder: the same place for a file inside this project, else
    Samples/Imported, like Collect All and Save."""
    found, places = {}, set()
    for block in FILEREF.findall(text):
        path_match, kind = PATH.search(block), RELATIVE_TYPE.search(block)
        if not path_match or (kind and kind.group(2) in LIVES_OWN) or path_match.group(2) in found:
            continue
        path = os.path.normpath(html.unescape(path_match.group(2)))
        relative = RELATIVE.search(block)
        if not os.path.isfile(path) and relative and kind and kind.group(2) in ("1", "3"):
            path = os.path.normpath(os.path.join(set_dir, html.unescape(relative.group(2))))  # moved: Live looks here
        if os.path.splitext(path)[1].lower() not in SENT or not os.path.isfile(path):
            continue
        try:
            inside = os.path.relpath(path, set_dir)
        except ValueError:  # another drive
            inside = ".."
        place = os.path.join(*map(safe_name, inside.split(os.sep))) if not inside.startswith("..") and \
            not os.path.isabs(inside) else os.path.join("Samples", "Imported", safe_name(os.path.basename(path)))
        base, n = place, 1
        while place.lower() in places:  # two different files with the same name from different folders
            n += 1
            stem, ext = os.path.splitext(base)
            place = "%s %d%s" % (stem, n, ext)
        places.add(place.lower())
        found[path_match.group(2)] = (path, place)
    return found


def repoint(text, set_dir, places):
    """places: {Path value as in the host's .als: place in set_dir}. Every FileRef naming one points there now."""
    def fix(match):
        block = match.group(0)
        path_match = PATH.search(block)
        if not path_match or path_match.group(2) not in places:
            return block
        place = places[path_match.group(2)].replace("\\", "/")
        full = html.escape(os.path.join(set_dir, place).replace("\\", "/"))
        block = PATH.sub(lambda m: m.group(1) + full + m.group(3), block, 1)
        block = RELATIVE.sub(lambda m: m.group(1) + html.escape(place) + m.group(3), block, 1)
        return RELATIVE_TYPE.sub(lambda m: m.group(1) + "3" + m.group(3), block, 1)
    return FILEREF.sub(fix, text)


def same_set(theirs, mine):
    """Whether my open set is (a copy of) theirs: most of their tracks' AbleShare IDs are in mine.
    IDs are random per track and saved inside the set, so another set never shares them."""
    theirs = set(theirs or ())
    if not theirs:
        return True  # nothing to compare: an empty set, or a host whose Live isn't connected
    return len(theirs & set(mine or ())) * 2 >= len(theirs)


async def pack(path, share):
    """Everything a friend needs to open this set: {"name", "als": {hash, name, size}, "files": [{hash, name, size,
    "ref", "place"}]}. share(path) -> {hash, name, size} offers one file to the session."""
    text = await asyncio.to_thread(read, path)
    files = []
    for ref, (local, place) in (await asyncio.to_thread(samples, text, os.path.dirname(path))).items():
        try:
            files.append(dict(await share(local), ref=ref, place=place.replace("\\", "/")))
        except OSError as e:
            log.warning("could not share %s: %s (it won't be in your friend's copy)", local, e)
    return {"name": os.path.splitext(os.path.basename(path))[0], "als": await share(path), "files": files}


def place_ok(place):
    """A place a peer sent: a relative path inside the project folder, made of safe names."""
    parts = str(place).replace("\\", "/").split("/")
    return all(part and part not in (".", "..") and safe_name(part) == part for part in parts) and len(parts) <= 12


async def unpack(manifest, folder, get, progress=None):
    """Download a set the host packed into folder/<name> Project/ and return its .als path (None if the .als never
    came). get(hash) -> local path or None. progress(done bytes, total bytes) after each file.
    Samples that don't arrive are left out: Live shows them as missing."""
    name = safe_name(manifest.get("name") or "Set")
    project = os.path.join(folder, name + " Project")
    entries = [e for e in manifest.get("files") or [] if isinstance(e, dict) and place_ok(e.get("place"))]
    total = sum(int(e.get("size") or 0) for e in entries + [manifest.get("als") or {}])
    done, places, missing = 0, {}, 0
    als = await get((manifest.get("als") or {}).get("hash"))
    if als is None:
        return None
    done += os.path.getsize(als)
    if progress:
        progress(done, total)
    for entry in entries:
        local = await get(entry.get("hash"))
        if local is None:
            missing += 1
            continue
        target = os.path.join(project, *entry["place"].split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        await asyncio.to_thread(shutil.copyfile, local, target)
        places[entry["ref"]] = entry["place"]
        done += os.path.getsize(local)
        if progress:
            progress(done, total)
    if missing:
        log.warning("%d samples of %s didn't arrive: Live will show them as missing", missing, name)
    os.makedirs(project, exist_ok=True)
    target = os.path.join(project, name + ".als")
    text = repoint(await asyncio.to_thread(read, als), project, places)
    await asyncio.to_thread(write, target, text)
    return target
