"""Watcher: Live listeners mark keys dirty; each tick the dirty keys are re-read and diffed against the model.

Listeners are only hints (Live sends them late and merges them, and the set must not be changed inside them).
The truth is the difference between Live and the model. Structural changes (tracks, devices, clips added or
removed) rebuild that part of the model; whatever the rebuild finds that the applier didn't create or delete
for a peer is a local edit and becomes create/delete ops. IDs of unchanged objects are kept (see model.py).
"""

import time

from .model import TEMPO_DRIVEN, Model, clip_props, param_name, r, read_warp, sample_file, user_driven

EDGE_SETTLE_TICKS = 5  # ~0.5 s without the edges moving
from .rules import edit_keys


def device_source(class_name):
    """Where a device comes from, by Live's class name: Max for Live (Mx...), a plug-in (PluginDevice,
    AuPluginDevice) or Live itself. The receiving side searches for it differently for each."""
    if class_name.startswith("Mx"):
        return "max"
    return "plugin" if "Plugin" in class_name else "native"


def op_keys(op):
    """The model keys an op touches; used to diff pending local edits before a remote op overwrites them."""
    kind = op.get("op")
    if kind == "song.set":
        return [("song", "tempo")]
    if kind == "track.set":
        return [("track", op.get("track"), op.get("prop"))]
    if kind == "mixer.set":
        return [("mixer", op.get("track"), op.get("param"))]
    if kind == "param.set":
        return [("param", op.get("device"), op.get("index"))]
    if kind == "notes.edit":
        return [("notes", op.get("clip"))]
    if kind == "device.set":
        return [("device", op.get("device"), op.get("prop"))]
    if kind == "clip.set":
        return [("clip", op.get("clip"), op.get("prop"))]
    return []  # device.move: a local reorder waiting to be read is in Watcher.structure (see flush_structure)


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
        self.settling = {}      # track id -> ticks until an Arrangement clip edge being dragged counts as done
        self.busy = set()       # track ids the applier is building a clip on over several ticks: read them after
        # shortcut: a peer's structural op applied to a busy track in those ~0.7 s still rebuilds it and would report
        # the temporary clip; hold such ops back if that is ever seen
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
        listen(tid, track, "name", self._marker(("track", tid, "name")))
        listen(tid, track.mixer_device.volume, "value", self._marker(("mixer", tid, "volume")))
        listen(tid, track.mixer_device.panning, "value", self._marker(("mixer", tid, "pan")))
        listen(tid, track, "devices", self._structure_marker(tid))
        if entry.kind != "group":  # a group track has no Arrangement clips: Live raises if asked
            listen(tid, track, "arrangement_clips", self._structure_marker(tid))
        for slot in track.clip_slots:
            listen(tid, slot, "has_clip", self._structure_marker(tid))
        for device in entry.devices:
            listen(tid, device.obj, "name", self._marker(("device", device.id, "name")))
            self._listen_if_offered(tid, device.obj, "parameters", self._structure_marker(tid))  # Configure
            self._listen_if_offered(tid, device.obj, "sample", self._marker(("device", device.id, "sample")))  # Simpler
            for i, param in enumerate(device.obj.parameters):
                listen(tid, param, "value", self._marker(("param", device.id, i)))
        for clip in entry.clips:
            if not clip.audio:
                listen(tid, clip.obj, "notes", self._marker(("notes", clip.id)))
            else:
                self._listen_if_offered(tid, clip.obj, "warp_markers", self._marker(("clip", clip.id, "warp_markers")))
            listen(tid, clip.obj, "name", self._marker(("clip", clip.id, "name")))
            for prop in clip_props(clip.audio):
                self._listen_if_offered(tid, clip.obj, prop, self._marker(("clip", clip.id, prop)))
            if clip.place[0] == "arr":  # an edge dragged in the Arrangement changes these, not the clip list
                self._listen_if_offered(tid, clip.obj, "start_time", self._edge_marker(tid))
                self._listen_if_offered(tid, clip.obj, "end_time", self._edge_marker(tid))

    def _edge_marker(self, tid):
        """Live reports an edge drag many times a second: the track is read once the edges have been still a while."""
        return lambda: self.settling.__setitem__(tid, EDGE_SETTLE_TICKS)

    def _listen_if_offered(self, group, obj, prop, callback):
        """For settings a Live version may not offer a listener for: without one, that setting just isn't watched."""
        try:
            self.binder.listen(group, obj, prop, callback)
        except Exception:
            if prop not in self._reported:
                self._reported.add(prop)
                self.log("this Live can't watch clip %s" % prop)

    # ------------------------------------------------------------------ per tick

    def process(self, budget):
        """Diff dirty keys until the time budget runs out; ops go to self.outbox."""
        self.model.tick += 1
        for tid in list(self.settling):
            self.settling[tid] -= 1
            if self.settling[tid] <= 0:
                del self.settling[tid]
                self.structure.add(tid)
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

    def flush_structure(self, tid):
        """Read this track's structure now if it changed (a peer's reorder is about to be applied over it)."""
        if "song" in self.structure and not self.busy:
            self.structure = set()
            self.rebuild_song()  # covers every track
        elif tid in self.structure and tid not in self.busy:
            self.structure.discard(tid)
            self.rebuild_track(tid)

    def close(self):
        self.binder.unbind_all()

    def ack(self, acked):
        """The host has stamped my ops up to lseq acked: those edits no longer hold off incoming ones."""
        if acked > self.acked:
            self.acked = acked
            self.touched = {k: v for k, v in self.touched.items() if v > acked}

    def pending(self, key):
        return self.touched.get(key, 0) > self.acked

    def rebuild_song(self, expect=(), gone=()):
        """Rebuild after the track list changed. expect/gone: what the applier just created/deleted for a peer."""
        changes = self.model.build(expect, gone)
        self._bind_all()
        self._report(changes)
        self.structure.update(t.id for t in self.model.tracks if t.recording)

    def rebuild_track(self, tid, expect=(), gone=(), order_ok=False):
        changes = self.model.rebuild_track(tid, expect, gone, order_ok)
        self.binder.unbind(tid)
        entry = self.model.tracks_by_id.get(tid)
        if entry is not None:
            self._bind_track(entry)
            if entry.recording:
                self.structure.add(tid)  # look again next tick: Live says nothing when recording stops
        self._report(changes)

    # ------------------------------------------------------------------ internals

    def _emit(self, op):
        self.lseq += 1
        op["lseq"] = self.lseq
        for key in edit_keys(op):
            self.touched[key] = self.lseq
        self.outbox.append(op)

    def _rebuild_structure(self):
        if not self.structure:
            return
        if "song" in self.structure and self.busy:
            return  # a song rebuild covers the busy tracks too: wait until they're done
        changed, self.structure = self.structure, set()
        if "song" in changed:
            self.rebuild_song()  # covers every track
            return
        for tid in changed:
            if tid in self.busy:
                self.structure.add(tid)
            else:
                self.rebuild_track(tid)

    def _report(self, changes):
        """Local structural edits -> ops. A new track is sent with its devices and clips."""
        if not changes:
            return
        for tid in changes.gone_tracks:
            self._emit({"op": "track.delete", "id": tid})
        gone_tracks = set(changes.gone_tracks)
        for did in changes.gone_devices:
            self._emit({"op": "device.delete", "id": did})
        for cid in changes.gone_clips:
            self._emit({"op": "clip.delete", "id": cid})
        for entry in changes.new_tracks:
            self._emit(self._track_create(entry))
            for device in entry.devices:
                self._emit_device(entry, device)
            for clip in entry.clips:
                self._emit_clip(clip)
        new_track_ids = {t.id for t in changes.new_tracks}
        for device in changes.new_devices:
            if device.track not in new_track_ids and device.track not in gone_tracks:
                self._emit_device(self.model.tracks_by_id[device.track], device)
        for clip in changes.new_clips:
            if clip.track not in new_track_ids and clip.track not in gone_tracks:
                self._emit_clip(clip)
        for entry in changes.reordered:  # after the creates, so the order can name new devices too
            if entry.id not in new_track_ids and entry.id not in gone_tracks:
                self._emit({"op": "device.move", "track": entry.id, "order": [d.id for d in entry.devices]})
        if changes.tracks_reordered:
            self._emit({"op": "track.move", "order": [t.id for t in self.model.tracks]})

    def _track_create(self, entry):
        i = self.model.tracks.index(entry)
        after = self.model.tracks[i - 1].id if i > 0 else None
        return {"op": "track.create", "id": entry.id, "kind": entry.kind, "after": after, "name": entry.name}

    def _emit_device(self, track, device):
        self._emit(self._device_insert(track, device))
        if device.file:  # a Simpler's sample goes after it, as a change of sample, so the file is shared like a clip's
            self._emit(self._sample_set(device))

    @staticmethod
    def _sample_set(device):
        return {"op": "device.set", "device": device.id, "prop": "sample", "file": device.file}

    @staticmethod
    def _device_insert(track, device):
        i = track.devices.index(device)
        obj = device.obj
        return {"op": "device.insert", "id": device.id, "track": track.id,
                "after": track.devices[i - 1].id if i > 0 else None, "name": device.name,
                "class": getattr(obj, "class_display_name", None) or obj.class_name,
                "source": device_source(str(obj.class_name)), "params": list(device.params),
                "names": list(device.names)}

    def _emit_clip(self, clip):
        self._emit(self._clip_create(clip))
        if clip.audio and clip.warp and clip.props.get("warping"):  # the friend's Live warps the file its own way
            self._emit({"op": "clip.set", "clip": clip.id, "prop": "warp_markers", "value": clip.warp})

    @staticmethod
    def _clip_create(clip):
        # an Arrangement clip's length is how long it is on the timeline (it may loop several times), not its loop
        length = r(clip.obj.end_time - clip.obj.start_time) if clip.place[0] == "arr" else r(clip.obj.length)
        op = {"op": "clip.create", "id": clip.id, "track": clip.track, "place": list(clip.place),
              "length": length, "name": clip.name, "props": dict(clip.props)}
        if clip.audio:  # the companion swaps this local path for the file's hash and shares the file
            op.update(kind="audio", file=clip.file)
        else:
            op["notes"] = clip.note_list()
        return op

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
                tempo = getattr(getattr(getattr(self.song, "master_track", None), "mixer_device", None), "song_tempo", None)
                if tempo is not None and not user_driven(tempo):
                    return None  # playing tempo automation: everyone's Live plays its own, and trims must still go out
                model.tempo_tick = model.tick
                return {"op": "song.set", "prop": "tempo", "value": value}
        elif kind == "track":
            entry, prop = model.tracks_by_id.get(key[1]), key[2]
            if entry is None:
                return None
            value = bool(entry.obj.mute) if prop == "mute" else str(entry.obj.name)
            if value != getattr(entry, prop):
                setattr(entry, prop, value)
                return {"op": "track.set", "track": entry.id, "prop": prop, "value": value}
        elif kind == "clip" and key[2] != "name":
            clip, prop = model.clips_by_id.get(key[1]), key[2]
            if clip is not None and prop == "warp_markers":
                value = read_warp(clip.obj)
                if value and value != clip.warp:
                    clip.warp = value
                    if clip.props.get("warping"):  # an unwarped clip's markers don't play, and Live moves them itself
                        return {"op": "clip.set", "clip": clip.id, "prop": prop, "value": value}
                return None
            if clip is None or prop not in clip.props:
                return None
            value = r(getattr(clip.obj, prop))
            if value != clip.props[prop]:
                clip.props[prop] = value
                if not (clip.audio and clip.props.get("warping") is False and prop in TEMPO_DRIVEN):
                    return {"op": "clip.set", "clip": clip.id, "prop": prop, "value": value}
        elif kind in ("device", "clip"):
            entry = (model.devices_by_id if kind == "device" else model.clips_by_id).get(key[1])
            if entry is not None and key[2] == "sample":
                file = sample_file(entry.obj)
                if file and file != entry.file:
                    entry.file = file
                    return self._sample_set(entry)
            elif entry is not None and str(entry.obj.name) != entry.name:
                entry.name = str(entry.obj.name)
                return {"op": kind + ".set", kind: entry.id, "prop": "name", "value": entry.name}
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
                    return {"op": "param.set", "device": device.id, "index": index, "name": param_name(param),
                            "value": value}
        elif kind == "notes":
            clip = model.clips_by_id.get(key[1])
            if clip is not None:
                return clip.diff()
        return None
