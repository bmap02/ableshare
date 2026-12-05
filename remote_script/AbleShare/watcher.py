"""Watcher: Live listeners mark keys dirty; each tick the dirty keys are re-read and diffed against the model.

Listeners are only hints (Live sends them late and merges them, and the set must not be changed inside them).
The truth is the difference between Live and the model. Structural changes (tracks, devices, clips added or
removed) rebuild that part of the model silently in this phase; IDs of unchanged objects are kept (see model.py).
"""

import time

from .model import Model, r, user_driven
from .rules import edit_keys


def op_keys(op):
    """The model keys an op touches; used to diff pending local edits before a remote op overwrites them."""
    kind = op.get("op")
    if kind == "song.set":
        return [("song", "tempo")]
    if kind == "track.set":
        return [("track", op.get("track"), "mute")]
    if kind == "mixer.set":
        return [("mixer", op.get("track"), op.get("param"))]
    if kind == "param.set":
        return [("param", op.get("device"), op.get("index"))]
    if kind == "notes.edit":
        return [("notes", op.get("clip"))]
    return []


class Binder(object):
    """Adds Live listeners in named groups so a group can be removed when its objects are rebuilt."""

    def __init__(self):
        self.groups = {}

    def listen(self, group, obj, prop, callback):
        getattr(obj, "add_%s_listener" % prop)(callback)
        self.groups.setdefault(group, []).append((obj, prop, callback))

    def unbind(self, group):
        for obj, prop, callback in self.groups.pop(group, ()):
            try:
                if getattr(obj, "%s_has_listener" % prop)(callback):
                    getattr(obj, "remove_%s_listener" % prop)(callback)
            except Exception:
                pass  # the object may already be gone from the set

    def unbind_all(self):
        for group in list(self.groups):
            self.unbind(group)


class Watcher(object):

    def __init__(self, song, log, peer, clock=time.time):
        self.song, self.log, self.clock = song, log, clock
        self.binder = Binder()
        self.dirty = {}         # ordered set of value keys to re-read
        self.structure = set()  # "song" or a track id whose tracks/devices/clips changed
        self.outbox = []        # ops for the companion
        self.lseq = 0           # number of my last op; the companion reports back how far the host has stamped
        self.acked = 0
        self.touched = {}       # conflict key -> lseq of my last edit to it (until acked)
        self._reported = set()  # keys whose read failure was already logged
        self.model = Model(song, peer, log)
        self._bind_all()

    # ------------------------------------------------------------------ listeners

    def _marker(self, key):
        return lambda: self.dirty.__setitem__(key, None)

    def _structure_marker(self, what):
        return lambda: self.structure.add(what)

    def _bind_all(self):
        self.binder.unbind_all()
        self.binder.listen("song", self.song, "tempo", self._marker(("song", "tempo")))
        self.binder.listen("song", self.song, "tracks", self._structure_marker("song"))
        for entry in self.model.tracks:
            self._bind_track(entry)

    def _bind_track(self, entry):
        tid, track, listen = entry.id, entry.obj, self.binder.listen
        listen(tid, track, "mute", self._marker(("track", tid, "mute")))
        listen(tid, track.mixer_device.volume, "value", self._marker(("mixer", tid, "volume")))
        listen(tid, track.mixer_device.panning, "value", self._marker(("mixer", tid, "pan")))
        listen(tid, track, "devices", self._structure_marker(tid))
        listen(tid, track, "arrangement_clips", self._structure_marker(tid))
        for slot in track.clip_slots:
            listen(tid, slot, "has_clip", self._structure_marker(tid))
        for device in entry.devices:
            for i, param in enumerate(device.obj.parameters):
                listen(tid, param, "value", self._marker(("param", device.id, i)))
        for clip in entry.clips:
            listen(tid, clip.obj, "notes", self._marker(("notes", clip.id)))

    # ------------------------------------------------------------------ per tick

    def process(self, budget):
        """Diff dirty keys until the time budget runs out; ops go to self.outbox."""
        self._rebuild_structure()
        deadline = self.clock() + budget
        while self.dirty and self.clock() < deadline:
            key = next(iter(self.dirty))
            self._diff_key(key)

    def flush(self, keys):
        """Diff these keys now if they are dirty (a remote op is about to overwrite them)."""
        for key in keys:
            if key in self.dirty:
                self._diff_key(key)

    def close(self):
        self.binder.unbind_all()

    def ack(self, acked):
        """The host has stamped my ops up to lseq acked: those edits no longer hold off incoming ones."""
        if acked > self.acked:
            self.acked = acked
            self.touched = {k: v for k, v in self.touched.items() if v > acked}

    def pending(self, key):
        return self.touched.get(key, 0) > self.acked

    def _emit(self, op):
        self.lseq += 1
        op["lseq"] = self.lseq
        for key in edit_keys(op):
            self.touched[key] = self.lseq
        self.outbox.append(op)

    # ------------------------------------------------------------------ internals

    def _rebuild_structure(self):
        if not self.structure:
            return
        changed, self.structure = self.structure, set()
        if "song" in changed:
            self.model.build()
            self._bind_all()
            return
        for tid in changed:
            self.binder.unbind(tid)
            entry = self.model.rebuild_track(tid)
            if entry is not None:
                self._bind_track(entry)

    def _diff_key(self, key):
        del self.dirty[key]
        try:
            op = self._diff(key)
        except Exception as e:
            if key not in self._reported:
                self._reported.add(key)
                self.log("could not read %r: %s" % (key, e))
            return
        if op is not None:
            self._emit(op)

    def _diff(self, key):
        kind, model = key[0], self.model
        if kind == "song":
            value = r(self.song.tempo)
            if value != model.tempo:
                model.tempo = value
                return {"op": "song.set", "prop": "tempo", "value": value}
        elif kind == "track":
            entry = model.tracks_by_id.get(key[1])
            if entry is not None and bool(entry.obj.mute) != entry.mute:
                entry.mute = bool(entry.obj.mute)
                return {"op": "track.set", "track": entry.id, "prop": "mute", "value": entry.mute}
        elif kind == "mixer":
            entry = model.tracks_by_id.get(key[1])
            if entry is None:
                return None
            param = entry.mixer_param(key[2])
            value = r(param.value)
            if value != getattr(entry, key[2]):
                setattr(entry, key[2], value)
                if user_driven(param):
                    return {"op": "mixer.set", "track": entry.id, "param": key[2], "value": value}
        elif kind == "param":
            device, index = model.devices_by_id.get(key[1]), key[2]
            if device is None or index >= len(device.params):
                return None
            param = device.obj.parameters[index]
            value = r(param.value)
            if value != device.params[index]:
                device.params[index] = value
                if user_driven(param):
                    return {"op": "param.set", "device": device.id, "index": index, "value": value}
        elif kind == "notes":
            clip = model.clips_by_id.get(key[1])
            if clip is not None:
                return clip.diff()
        return None
