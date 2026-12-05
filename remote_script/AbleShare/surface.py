"""AbleShare control surface: runs inside Live and drives the companion link and sync from Live's display tick."""

import time
import traceback

import Live
from _Framework.ControlSurface import ControlSurface

from .applier import Applier
from .ids import peer_id
from .link import Link
from .watcher import Watcher

VERSION = "0.5.0"
ERROR_REPEAT_SECONDS = 10.0  # the same traceback is logged at most this often, so a bad tick can't flood Log.txt
DIFF_BUDGET = 0.010          # seconds per tick for finding local edits
APPLY_BUDGET = 0.010         # seconds per tick for applying remote edits


def live_version():
    try:
        app = Live.Application.get_application()
        return "%d.%d.%d" % (app.get_major_version(), app.get_minor_version(), app.get_bugfix_version())
    except Exception:
        return "unknown"


def probe(song):
    """What this Live supports for stable IDs; logged once so we can check it in Log.txt."""
    def first(items):
        return items[0] if items else None
    track = first(list(song.tracks))
    device = first(list(track.devices)) if track else None
    clip = next((s.clip for t in song.tracks for s in t.clip_slots if s.has_clip), None)
    parts = []
    for name, obj in (("song", song), ("track", track), ("device", device), ("clip", clip)):
        parts.append("%s data %s" % (name, "?" if obj is None else ("yes" if callable(getattr(obj, "set_data", None)) else "no")))
    if track is not None:
        try:
            parts.append("equal reads %s" % ("yes" if song.tracks[0] == song.tracks[0] else "no"))
        except Exception as e:
            parts.append("equal reads failed: %s" % e)
    # what this Live offers for structural edits from peers
    apis = [("song", song, "create_midi_track"), ("song", song, "delete_track"), ("track", track, "insert_device"),
            ("track", track, "delete_device"), ("track", track, "create_midi_clip"), ("track", track, "delete_clip")]
    slot = track.clip_slots[0] if track is not None and len(track.clip_slots) else None
    apis += [("slot", slot, "create_clip"), ("slot", slot, "delete_clip")]
    missing = [name for _, obj, name in apis if obj is not None and not callable(getattr(obj, name, None))]
    parts.append("structure API: %s" % ("all present" if not missing else "missing " + " ".join(missing)))
    return ", ".join(parts)


class AbleShareSurface(ControlSurface):

    def __init__(self, c_instance):
        ControlSurface.__init__(self, c_instance)
        self._last_error, self._last_error_at = None, 0.0
        self.watcher = self.applier = None
        self.peer = peer_id()
        self.link = Link(self.log, self.on_message, {"script": VERSION, "live": live_version(), "peer": self.peer})
        self.safe(self._start_watching)
        self.log("started v%s" % VERSION)

    def log(self, text):
        self.log_message("AbleShare: " + text)

    def _start_watching(self):
        self.log("probe: " + probe(self.song()))
        self.watcher = Watcher(self.song(), self.log, self.peer)
        self.applier = Applier(self.watcher)
        self.log("peer %s, watching %d tracks" % (self.peer, len(self.watcher.model.tracks)))

    def update_display(self):
        ControlSurface.update_display(self)
        self.safe(self.link.tick)
        self.safe(self._sync_tick)

    def _sync_tick(self):
        if self.watcher is None:
            return
        self.watcher.process(DIFF_BUDGET)  # local edits first: they must not be overwritten unseen
        self.applier.run(APPLY_BUDGET)
        ops, self.watcher.outbox = self.watcher.outbox, []
        if ops:
            self.link.send({"type": "ops", "ops": ops})  # dropped while the companion is away
        issues, self.applier.issues = self.applier.issues, []
        if issues:
            for issue in issues:
                self.log("could not apply %s: %s" % ((issue["op"] or {}).get("op"), issue["error"]))
            self.link.send({"type": "issues", "issues": issues})

    def on_message(self, msg):
        if msg.get("type") == "ops" and isinstance(msg.get("ops"), list) and self.applier is not None:
            acked = msg.get("acked")
            valid = isinstance(acked, int) and not isinstance(acked, bool)
            self.applier.add(msg["ops"], acked if valid else None)

    def safe(self, fn, *args):
        """Run fn, never letting an exception reach Live."""
        try:
            return fn(*args)
        except Exception:
            text, now = traceback.format_exc(), time.time()
            if text != self._last_error or now - self._last_error_at > ERROR_REPEAT_SECONDS:
                self._last_error, self._last_error_at = text, now
                self.log("error\n" + text)

    def disconnect(self):
        if self.watcher is not None:
            self.safe(self.watcher.close)
        self.safe(self.link.close, "Live closed the script")
        ControlSurface.disconnect(self)
