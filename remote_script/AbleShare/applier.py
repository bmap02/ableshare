"""Applier: writes incoming ops into Live within a per-tick time budget.

After each write it stores the value Live actually holds (Live rounds tempo and snaps some parameters), so the
late listener for our own write diffs to nothing and is never sent back. Before writing, any pending local edit
to the same key is diffed first, so it is reported rather than silently overwritten.
"""

import time
from collections import deque

from .model import Bad, ClipEntry, Missing, number, r
from .rules import filter_incoming
from .watcher import op_keys

MAX_QUEUE = 10000
MAX_NAME = 200
MAX_CLIP_BEATS = 100000.0


class Unsupported(Bad):
    """This Live can't do what the op asks (missing API, plugin, group track)."""


def text(value, what="name"):
    if not isinstance(value, str) or len(value) > MAX_NAME:
        raise Bad("%s must be text up to %d characters" % (what, MAX_NAME))
    return value


def new_object_id(op, index):
    ident = op.get("id")
    if not isinstance(ident, str) or not 3 <= len(ident) <= 64:
        raise Bad("new objects need a string id")
    if ident in index:
        raise Bad("%s already exists" % ident)  # e.g. a create delivered twice
    return ident


def call(obj, method, *args):
    fn = getattr(obj, method, None)
    if not callable(fn):
        raise Unsupported("this Live has no %s" % method)
    return fn(*args)


def clamp(value, param):
    return min(max(value, param.min), param.max)


class Ack(int):
    """Queue marker: my ops up to this lseq have been stamped by the host."""


class Applier(object):

    def __init__(self, watcher, clock=time.time):
        self.watcher, self.clock = watcher, clock
        self.queue = deque()
        self.issues = []  # ops that could not be applied, for the companion
        self.skipped = 0  # incoming edits held off by my own unacknowledged edit to the same key
        self.missing = 0  # incoming edits whose target is gone

    @property
    def model(self):
        return self.watcher.model

    def add(self, ops, acked=None):
        """Queue incoming ops. acked (how far the host has stamped my own ops) is queued after them: it must not
        take effect before the ops that were stamped before it, or those would slip past my pending edits."""
        for i, op in enumerate(ops):
            if len(self.queue) >= MAX_QUEUE:
                self.issues.append({"op": None, "error": "queue full: dropped %d ops" % (len(ops) - i)})
                break
            self.queue.append(op)
        if acked is not None:
            self.queue.append(Ack(acked))

    def run(self, budget):
        deadline = self.clock() + budget
        while self.queue and self.clock() < deadline:
            op = self.queue.popleft()
            if isinstance(op, Ack):
                self.watcher.ack(int(op))
                continue
            try:
                if not isinstance(op, dict):
                    raise Bad("op must be an object")
                handler = getattr(self, "op_" + str(op.get("op")).replace(".", "_"), None)
                if handler is None:
                    raise Bad("unknown op %r" % (op.get("op"),))
                self.watcher.flush(op_keys(op))  # a pending local edit to the same thing is sent first...
                op = filter_incoming(op, self.watcher.pending)  # ...and then wins over this one
                if op is None:
                    self.skipped += 1
                    continue
                handler(op)
            except Missing:
                self.missing += 1
            except Exception as e:  # a bad op is reported and skipped; the rest keep flowing
                self.issues.append({"op": op, "error": "%s: %s" % (type(e).__name__, e)})

    # ------------------------------------------------------------------ ops

    def op_song_set(self, op):
        if op.get("prop") != "tempo":
            raise Bad("song.set supports prop tempo")
        song = self.watcher.song
        song.tempo = min(max(number(op.get("value")), 20.0), 999.0)
        self.model.tempo = r(song.tempo)

    def op_track_set(self, op):
        entry, prop, value = self.model.track(op.get("track")), op.get("prop"), op.get("value")
        if prop == "mute" and isinstance(value, bool):
            entry.obj.mute = value
            entry.mute = bool(entry.obj.mute)
        elif prop == "name":
            entry.obj.name = text(value)
            entry.name = str(entry.obj.name)
        else:
            raise Bad("track.set supports mute (true/false) and name")

    def op_device_set(self, op):
        entry = self.model.device(op.get("device"))
        if op.get("prop") != "name":
            raise Bad("device.set supports name")
        entry.obj.name = text(op.get("value"))
        entry.name = str(entry.obj.name)

    def op_clip_set(self, op):
        entry = self.model.clip(op.get("clip"))
        if op.get("prop") != "name":
            raise Bad("clip.set supports name")
        entry.obj.name = text(op.get("value"))
        entry.name = str(entry.obj.name)

    # ------------------------------------------------------------------ structure
    # Each creates/deletes in Live, then rebuilds that part of the model at once, telling it what was created
    # (with the peer's IDs) or deleted, so Live's later notifications find nothing new and nothing is echoed.

    def op_track_create(self, op):
        tid = new_object_id(op, self.model.tracks_by_id)
        kind, name = op.get("kind"), text(op.get("name", ""))
        if kind == "group":
            raise Unsupported("group tracks can't be created through Live's API")
        if kind not in ("midi", "audio"):
            raise Bad("kind must be midi or audio")
        after = op.get("after")
        if after is None:
            index = 0
        elif after in self.model.tracks_by_id:
            index = self.model.track_index(self.model.tracks_by_id[after]) + 1
        else:
            index = len(self.watcher.song.tracks)  # the track it followed is gone here: put it at the end
        call(self.watcher.song, "create_midi_track" if kind == "midi" else "create_audio_track", index)
        obj = self.watcher.song.tracks[index]
        if name:
            obj.name = name
        self.watcher.rebuild_song(expect=[(obj, tid, None)])

    def op_track_delete(self, op):
        entry = self.model.track(op.get("id"))
        call(self.watcher.song, "delete_track", self.model.track_index(entry))
        self.watcher.rebuild_song(gone={entry.id})

    def op_device_insert(self, op):
        did = new_object_id(op, self.model.devices_by_id)
        track = self.model.track(op.get("track"))
        cls, name, params = text(op.get("class"), "class"), text(op.get("name", "")), op.get("params") or []
        if not isinstance(params, list) or len(params) > 2000:
            raise Bad("params must be a list")
        after = op.get("after")
        ids = [d.id for d in track.devices]
        index = 0 if after is None else (ids.index(after) + 1 if after in ids else len(ids))
        call(track.obj, "insert_device", cls, index)
        obj = track.obj.devices[index]
        if name and name != str(obj.name):
            try:
                obj.name = name
            except Exception:
                pass  # some devices can't be renamed; the parameters matter more
        for param, value in zip(obj.parameters, params):
            try:
                if param.is_enabled and value != r(param.value):
                    param.value = clamp(number(value), param)
            except Exception:
                pass  # a parameter Live refuses keeps its default; drift repair can catch it later
        self.watcher.rebuild_track(track.id, expect=[(obj, did, None)])

    def op_device_delete(self, op):
        device = self.model.device(op.get("id"))
        track = self.model.track(device.track)
        call(track.obj, "delete_device", track.devices.index(device))
        self.watcher.rebuild_track(track.id, gone={device.id})

    def op_clip_create(self, op):
        cid = new_object_id(op, self.model.clips_by_id)
        track = self.model.track(op.get("track"))
        place, length = op.get("place"), number(op.get("length"), "length")
        if not 0 < length <= MAX_CLIP_BEATS:
            raise Bad("length must be between 0 and %d beats" % MAX_CLIP_BEATS)
        notes = op.get("notes") or []
        if not isinstance(notes, list) or not all(isinstance(n, dict) and isinstance(n.get("id"), str) for n in notes):
            raise Bad("notes must be a list of notes with ids")
        specs = [ClipEntry._spec(n) for n in notes]  # validate before touching Live
        if isinstance(place, list) and len(place) == 2 and place[0] == "slot" and isinstance(place[1], int):
            slots = list(track.obj.clip_slots)
            free = [i for i in range(max(0, place[1]), len(slots)) if not slots[i].has_clip]
            if not free:
                raise Bad("no free clip slot from %d down on %s" % (place[1], track.id))
            call(slots[free[0]], "create_clip", length)
            obj = slots[free[0]].clip
        elif isinstance(place, list) and len(place) == 2 and place[0] == "arr":
            start = number(place[1], "start")
            call(track.obj, "create_midi_clip", start, length)
            obj = next((c for c in track.obj.arrangement_clips if abs(c.start_time - start) < 1e-6), None)
            if obj is None:
                raise Bad("Live did not create the Arrangement clip at %s" % start)
        else:
            raise Bad("place must be [\"slot\", index] or [\"arr\", start]")
        name = text(op.get("name", ""))
        if name:
            obj.name = name
        note_map = {}
        if specs:
            for note, lid in zip(notes, obj.add_new_notes(tuple(specs))):
                note_map[lid] = note["id"]
        self.watcher.rebuild_track(track.id, expect=[(obj, cid, note_map)])

    def op_clip_delete(self, op):
        clip = self.model.clip(op.get("id"))
        track = self.model.track(clip.track)
        if clip.place[0] == "slot":
            call(track.obj.clip_slots[clip.place[1]], "delete_clip")
        else:
            call(track.obj, "delete_clip", clip.obj)
        self.watcher.rebuild_track(track.id, gone={clip.id})

    def op_mixer_set(self, op):
        name = op.get("param")
        if name not in ("volume", "pan"):
            raise Bad("mixer.set supports volume and pan")
        entry = self.model.track(op.get("track"))
        param = entry.mixer_param(name)
        param.value = clamp(number(op.get("value")), param)
        setattr(entry, name, r(param.value))

    def op_param_set(self, op):
        device, index = self.model.device(op.get("device")), op.get("index")
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(device.params):
            raise Bad("no parameter %r on %s" % (index, device.id))
        param = device.obj.parameters[index]
        if not param.is_enabled:
            raise Bad("parameter %d on %s is driven by a macro or modulator" % (index, device.id))
        param.value = clamp(number(op.get("value")), param)
        device.params[index] = r(param.value)

    def op_notes_edit(self, op):
        self.model.clip(op.get("clip")).apply(op)
