"""Files shared in a session (samples, later presets and the set itself), named by their SHA-256.

A file someone shares stays where it is; a file we receive goes to <root>/<first 16 hex of its hash>/<its name>, so
Live shows the original sample name. Received bytes are written to a .part file and checked against the hash before
the final name appears, so a path that exists is always a complete, correct file. index.json remembers every hash ->
path across restarts.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil

CHUNK = 1 << 20
MAX_FILE = 4 << 30            # 4 GB: bigger than any sample, small enough to refuse nonsense
DISK_RESERVE = 300 << 20      # never fill the disk: keep this much free after a download
HASH_RE = re.compile(r"^[0-9a-f]{64}$")

log = logging.getLogger("ableshare.files")


def default_root():
    return os.path.join(os.path.expanduser("~"), "Documents", "AbleShare", "Samples")


def hash_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_name(name):
    """A peer's file name, made safe to use as one: no folders, no characters Windows refuses, never empty."""
    name = os.path.basename(str(name).replace("\\", "/"))
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name[:120] or "file"


def check_header(header):
    """A peer's description of a file it is about to send: (hash, name, size), or ValueError."""
    if not isinstance(header, dict):
        raise ValueError("bad file header")
    digest, size = header.get("hash"), header.get("size")
    if not isinstance(digest, str) or not HASH_RE.match(digest):
        raise ValueError("bad file hash")
    if not isinstance(size, int) or isinstance(size, bool) or not 0 <= size <= MAX_FILE:
        raise ValueError("bad file size")
    return digest, safe_name(header.get("name")), size


class Files(object):

    def __init__(self, root=None):
        self.root = root or default_root()
        os.makedirs(self.root, exist_ok=True)
        self.index_path = os.path.join(self.root, "index.json")
        self.paths = {}       # hash -> path of a complete copy on this PC
        self.waiting = {}     # hash -> Future set when it arrives
        self.hashed = {}      # (path, size, modified time) -> hash of a file we share: unchanged files aren't re-read
        try:
            with open(self.index_path, encoding="utf-8") as f:
                saved = json.load(f)
            self.paths.update({h: p for h, p in saved.items() if HASH_RE.match(h) and isinstance(p, str)})
        except (OSError, ValueError):
            pass

    def path(self, digest):
        """A complete local copy of this file, or None."""
        found = self.paths.get(digest)
        return found if found and os.path.isfile(found) else None

    def target(self, digest, name):
        return os.path.join(self.root, digest[:16], safe_name(name))

    async def add(self, path):
        """Share a file that is on this PC: returns its {hash, name, size}. It is not copied."""
        path = os.path.abspath(path)
        st = os.stat(path)
        key = (path, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)  # a replaced file differs in one
        digest = self.hashed.get(key)
        if digest is None:  # moving or trimming a clip shares the same file again: don't re-read it
            digest = self.hashed[key] = await asyncio.to_thread(hash_file, path)
        self._remember(digest, path)
        return {"hash": digest, "name": safe_name(os.path.basename(path)), "size": st.st_size}

    def wait(self, digest):
        """A future that is set to the local path when this file is complete here."""
        future = self.waiting.get(digest)
        if future is None or future.done():
            future = asyncio.get_running_loop().create_future()
            if self.path(digest):
                future.set_result(self.path(digest))
            else:
                self.waiting[digest] = future
        return future

    async def receive(self, header, chunks):
        """Store a file a peer is sending; returns its path. Raises ValueError (and keeps nothing) if anything's off."""
        digest, name, size = check_header(header)
        if self.path(digest):
            async for _ in chunks:
                pass  # already have it: read the stream to its end and ignore it
            return self.path(digest)
        if shutil.disk_usage(self.root).free < size + DISK_RESERVE:
            raise ValueError("not enough disk space for %s (%d MB)" % (name, size >> 20))
        final = self.target(digest, name)
        os.makedirs(os.path.dirname(final), exist_ok=True)
        part = final + ".part"
        hasher, got = hashlib.sha256(), 0
        try:
            with open(part, "wb") as f:
                async for chunk in chunks:
                    got += len(chunk)
                    if got > size:
                        raise ValueError("%s is longer than announced" % name)
                    hasher.update(chunk)
                    f.write(chunk)
            if got != size or hasher.hexdigest() != digest:
                raise ValueError("%s arrived damaged (%d of %d bytes, hash %s)" % (name, got, size,
                                 "ok" if hasher.hexdigest() == digest else "wrong"))
            os.replace(part, final)
        except BaseException:
            try:
                os.remove(part)
            except OSError:
                pass
            raise
        self._remember(digest, final)
        return final

    def _remember(self, digest, path):
        self.paths[digest] = path
        future = self.waiting.pop(digest, None)
        if future is not None and not future.done():
            future.set_result(path)
        try:
            tmp = self.index_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.paths, f, indent=0)
            os.replace(tmp, self.index_path)
        except OSError as e:
            log.warning("could not save the file index: %s", e)
