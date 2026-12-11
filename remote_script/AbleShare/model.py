"""In-memory model of the parts of the set AbleShare syncs: the last state we know Live has.

The watcher compares Live against this model to find local edits; the applier updates it right after every
remote edit, so Live's late notification of that edit finds nothing new (the echo guard).

Stable IDs
- Every object gets "<peer>.<random>" (see ids.py) the first time this model sees it.
- While Live runs, a rebuilt track matches its devices and clips to the old entries by Live object identity, so
  reordering or inserting never shifts an ID, and unchanged entries (with their pending model state) are reused.
- Across save and reload, IDs come back from the set itself: each track stores, under DATA_KEY, its own ID plus
  the IDs of its devices (in order, with device type) and clips (by Session slot, and Arrangement start).
- A track that arrives carrying an ID already in use (Duplicate, or copied from another set) gets a fresh one;
  the track we already knew keeps it.
- Notes keep their IDs while Live runs; on reload they are renumbered N0, N1... in start/pitch order.
"""

import json
import math

import Live

from .ids import new_id

DATA_KEY = "ableshare"

# our note field -> Live's MidiNote attribute
NOTE_FIELDS = (("pitch", "pitch"), ("start", "start_time"), ("dur", "duration"), ("vel", "velocity"), ("mute", "mute"),
               ("prob", "probability"), ("vdev", "velocity_deviation"), ("rvel", "release_velocity"))
NOTE_KEYS = tuple(key for key, _ in NOTE_FIELDS)
NOTE_DEFAULTS = {"vel": 100.0, "mute": False, "prob": 1.0, "vdev": 0.0, "rvel": 64.0}
NOTE_SPAN = 100000.0  # beats read per clip; notes beyond this are not synced
START_TOLERANCE = 1e-6
# Clip settings that sync (besides the name), in the order they are applied: the switches first, then the loop and
# markers end-first (moving a region later works), then the rest. Applying makes two passes for what the order refused.
CLIP_PROPS = ("looping", "loop_end", "loop_start", "end_marker", "start_marker", "muted", "color_index",
              "launch_mode", "launch_quantization", "legato", "velocity_amount")
AUDIO_ONLY = ("warping", "warp_mode", "gain", "pitch_coarse", "pitch_fine")
AUDIO_PROPS = AUDIO_ONLY[:2] + CLIP_PROPS + AUDIO_ONLY[2:]
# An unwarped audio clip's loop and markers are in seconds, and Live rewrites them itself when the tempo changes:
# those changes are not anyone's edit and are not sent (one tempo change would send an edit per unwarped clip).
TEMPO_DRIVEN = ("loop_end", "loop_start", "end_marker", "start_marker")
INT_PROPS = ("warp_mode", "pitch_coarse", "color_index", "launch_mode", "launch_quantization")
BOOL_PROPS = ("looping", "muted", "warping", "legato")


def clip_props(audio):
    return AUDIO_PROPS if audio else CLIP_PROPS


def clip_value(prop, value):
    """A peer's value for a clip setting, checked before it goes near Live."""
    if prop in BOOL_PROPS:
        if not isinstance(value, bool):
            raise Bad("%s must be true or false" % prop)
        return value
    if prop in INT_PROPS:
        if isinstance(value, bool) or not isinstance(value, int):
            raise Bad("%s must be a whole number" % prop)
        return value
    return number(value, prop)


class Bad(ValueError):
    """An incoming op that is malformed."""


class Missing(Bad):
    """An incoming op whose target doesn't exist here (e.g. deleted): ignored, so a delete beats edits."""


def r(value):
    """Normalise a Live value for comparison and sending."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        value = round(value, 6)
        return 0.0 if value == 0 else value
    return value


def number(value, what="value"):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise Bad("%s must be a number" % what)
    return float(value)


def user_driven(param):
    """False when Live, not a person, is moving the parameter: macro/modulator mapping or playing automation."""
    try:
        return bool(param.is_enabled) and param.automation_state != 1
    except Exception:
        return True


def param_name(param):
    """A knob's name as the plug-in or device gives it (original_name survives a rack's renamed macros). Positions
    differ between PCs, because each picks a plug-in's knobs with Configure; names don't."""
    return str(getattr(param, "original_name", None) or param.name)


def same(a, b):
    """Live hands out a new Python wrapper on every read; == compares the underlying object."""
    try:
        return a == b
    except Exception:
        return a is b


def find(entries, obj):
    for entry in entries:
        if same(entry.obj, obj):
            return entry
    return None


def read_data(obj):
    try:
        raw = obj.get_data(DATA_KEY, None)
        data = json.loads(raw) if isinstance(raw, str) else None
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def read_notes(clip):
    notes = clip.get_notes_extended(0, 128, 0.0, NOTE_SPAN)
    return {n.note_id: {key: r(getattr(n, attr)) for key, attr in NOTE_FIELDS} for n in notes}


def note_value(key, value):
    if key == "pitch":
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 127:
            raise Bad("pitch must be 0-127")
        return value
    if key == "mute":
        if not isinstance(value, bool):
            raise Bad("mute must be true or false")
        return value
    return number(value, key)


def read_props(clip, props):
    """A clip's settings that sync (loop, markers, mute, colour, launch; for audio also warp, gain, pitch)."""
    out = {}
    for key in props:
        try:
            out[key] = r(getattr(clip, key))
        except Exception:
            pass  # a setting this Live or this clip doesn't have
    return out


def read_warp(clip):
    """An audio clip's warp markers as [beat, seconds into the file], or None when Live can't say. Live lists one more
    point after the last marker, for the tempo after it: it moves with the markers, so it isn't sent."""
    try:
        pts = sorted([round(float(m.beat_time), 9), round(float(m.sample_time), 9)] for m in clip.warp_markers)
    except Exception:
        return None
    return pts[:-1] if len(pts) > 1 else pts


def warp_value(value):
    """A peer's warp markers, checked: [[beat, seconds], ...] with both rising."""
    if not isinstance(value, list) or not 0 < len(value) <= 10000:
        raise Bad("warp_markers must be a list of [beat, seconds]")
    pts = [[number(p[0], "beat"), number(p[1], "seconds")] for p in value if isinstance(p, list) and len(p) == 2]
    if len(pts) != len(value) or any(a[0] >= b[0] or a[1] >= b[1] for a, b in zip(pts, pts[1:])):
        raise Bad("warp_markers must be [beat, seconds] pairs, both rising")
    return pts


TEMPO_WINDOW_TICKS = 15  # ~1.5 s: Live rescales unwarped clips a little after the tempo moves, and we read them later


def tempo_rescaled(old, place, model):
    """True when an unwarped Arrangement clip's end moved only because the tempo just changed: it plays for a fixed
    time, so Live stretches its length in beats with the tempo while its start stays. Not anyone's edit, and each
    friend's Live does the same, so it isn't sent (one tempo drag used to re-send every such clip). Live updates
    lengths a tick or two after the tempo, so this goes by time since the tempo change, not by the ratio.
    shortcut: a real trim of an unwarped clip within ~1.5 s of a tempo change isn't sent; drift repair would fix it"""
    return (old.audio and old.props.get("warping") is False and old.place == place
            and model.tick - model.tempo_tick <= TEMPO_WINDOW_TICKS)


class ClipEntry(object):
    """A clip. MIDI: its notes under shared note IDs mapped to this machine's Live note IDs. Audio: its file and
    settings (the file travels separately; see the companion)."""

    def __init__(self, cid, obj, new_note_id, note_map=None):
        """note_map: {Live note ID: shared note ID} for a clip just created from a peer's clip.create."""
        self.id, self.obj, self.new_note_id = cid, obj, new_note_id
        self.name = str(obj.name)
        self.place = None  # ("slot", index) or ("arr", start); set by the track
        self.notes, self.sid_of, self.live_of = {}, {}, {}
        self.audio = bool(getattr(obj, "is_audio_clip", False))
        self.props = read_props(obj, clip_props(self.audio))
        self.end = None  # an Arrangement clip's end; set by the track
        if self.audio:
            self.file = str(obj.file_path)
            self.warp = read_warp(obj)
            return
        current = read_notes(obj)
        for lid, sid in (note_map or {}).items():
            if lid in current:
                self._link(sid, lid, current[lid])
        rest = sorted((lid for lid in current if lid not in self.sid_of),
                      key=lambda lid: (current[lid]["start"], current[lid]["pitch"], lid))
        n = 0
        for lid in rest:
            while "N%d" % n in self.notes:
                n += 1
            self._link("N%d" % n, lid, current[lid])

    def note_list(self):
        """Every note with its ID, for clip.create."""
        return [dict(fields, id=sid) for sid, fields in sorted(self.notes.items(), key=lambda kv: (kv[1]["start"], kv[1]["pitch"]))]

    def _link(self, sid, lid, fields):
        self.notes[sid], self.sid_of[lid], self.live_of[sid] = fields, sid, lid

    def _unlink(self, sid):
        self.notes.pop(sid, None)
        self.sid_of.pop(self.live_of.pop(sid, None), None)

    def diff(self):
        """Compare Live's notes with the model; return a notes.edit op or None."""
        if self.audio:
            return None
        current = read_notes(self.obj)
        add, modify, seen = [], [], set()
        for lid in sorted(current, key=lambda lid: (current[lid]["start"], current[lid]["pitch"])):
            fields, sid = current[lid], self.sid_of.get(lid)
            if sid is None:
                sid = self.new_note_id(set(self.notes))
                self._link(sid, lid, fields)
                add.append(dict(fields, id=sid))
            else:
                changed = {k: v for k, v in fields.items() if self.notes[sid].get(k) != v}
                if changed:
                    self.notes[sid] = fields
                    modify.append(dict(changed, id=sid))
            seen.add(sid)
        remove = [sid for sid in self.notes if sid not in seen]
        for sid in remove:
            self._unlink(sid)
        if add or modify or remove:
            return {"op": "notes.edit", "clip": self.id, "add": add, "modify": modify, "remove": remove}
        return None

    def apply(self, op):
        """Apply a remote notes.edit, then store what Live actually holds for the notes it touched."""
        if self.audio:
            raise Bad("%s is an audio clip: it has no notes" % self.id)
        add, modify, remove = op.get("add") or [], op.get("modify") or [], op.get("remove") or []
        if not all(isinstance(x, list) for x in (add, modify, remove)):
            raise Bad("add, modify and remove must be lists")
        if not all(isinstance(m, dict) and isinstance(m.get("id"), str) for m in add + modify):
            raise Bad("every added or modified note needs a string id")
        mods = {m["id"]: {k: note_value(k, v) for k, v in m.items() if k in NOTE_KEYS}
                for m in modify if m["id"] in self.live_of}
        new = [a for a in add if a["id"] not in self.live_of]
        specs = [self._spec(a) for a in new]  # validate everything before touching Live
        gone = [self.live_of[sid] for sid in remove if sid in self.live_of]
        if gone:
            self.obj.remove_notes_by_id(tuple(gone))
        for sid in remove:
            self._unlink(sid)
        if mods:
            notes = self.obj.get_notes_extended(0, 128, 0.0, NOTE_SPAN)
            for n in notes:
                change = mods.get(self.sid_of.get(n.note_id)) or {}
                for key, attr in NOTE_FIELDS:
                    if key in change:
                        setattr(n, attr, change[key])
            self.obj.apply_note_modifications(notes)
        if specs:
            for a, lid in zip(new, self.obj.add_new_notes(tuple(specs))):
                self._link(a["id"], lid, {})
        touched = set(mods) | {a["id"] for a in new}
        if touched:
            current = read_notes(self.obj)
            for sid in touched:
                lid = self.live_of.get(sid)
                if lid in current:
                    self.notes[sid] = current[lid]
                else:
                    self._unlink(sid)

    @staticmethod
    def _spec(note):
        for key in ("pitch", "start", "dur"):
            if key not in note:
                raise Bad("a new note needs %s" % key)
        f = dict(NOTE_DEFAULTS)
        f.update({k: note_value(k, v) for k, v in note.items() if k in NOTE_KEYS})
        return Live.Clip.MidiNoteSpecification(
            pitch=f["pitch"], start_time=f["start"], duration=f["dur"], velocity=f["vel"], mute=f["mute"],
            probability=f["prob"], velocity_deviation=f["vdev"], release_velocity=f["rvel"])


def sample_file(device):
    """The file a Simpler plays, or None (any other device, or an empty Simpler)."""
    try:
        return str(device.sample.file_path) or None
    except Exception:
        return None


class DeviceEntry(object):
    def __init__(self, did, obj, tid):
        self.id, self.obj, self.track = did, obj, tid
        self.name = str(obj.name)
        self.file = sample_file(obj)
        self.params = [r(p.value) for p in obj.parameters]
        self.names = [param_name(p) for p in obj.parameters]

    def knob(self, op):
        """The index here of the knob a param.set means: by name when it has one (the sender's index may be another
        knob here), else by index. Raises Bad when this device doesn't show that knob."""
        name, index = op.get("name"), op.get("index")
        if name is not None:
            if isinstance(index, int) and 0 <= index < len(self.names) and self.names[index] == name:
                return index
            if name not in self.names:  # plug-ins rename knobs after loading, and Live says nothing: read them again
                self.names = [param_name(p) for p in self.obj.parameters]
                if len(self.names) != len(self.params):
                    self.params = [r(p.value) for p in self.obj.parameters]
            if name in self.names:
                return self.names.index(name)
            raise Bad("%s doesn't show the knob %r here: pick it with Configure in Live" % (self.name, name))
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(self.params):
            raise Bad("no parameter %r on %s" % (index, self.id))
        return index


def moved(before, after):
    """Did the IDs present in both lists change their order? (Adding or removing items is not a move.)"""
    both = set(before) & set(after)
    return [i for i in before if i in both] != [i for i in after if i in both]


def find_expected(expect, obj):
    """expect: [(Live object, ID, extra)] objects the applier just created for a peer."""
    for item in expect:
        if same(item[0], obj):
            return item
    return None


class TrackEntry(object):
    """A track and the IDs of its devices and clips.

    prev: the entry for the same track before a rebuild. expect: objects just created for a peer (they keep the
    peer's IDs and are not reported as local changes). fresh_devices / fresh_clips: new here, to report.
    """

    def __init__(self, model, tid, obj, prev, stored, taken, expect=()):
        self.id, self.obj = tid, obj
        self.name = str(obj.name)
        if prev is not None:  # keep the model's last known values: pending local edits must still diff
            self.mute, self.volume, self.pan, self.name = prev.mute, prev.volume, prev.pan, prev.name
        else:
            self.mute = bool(obj.mute)
            self.volume = r(obj.mixer_device.volume.value)
            self.pan = r(obj.mixer_device.panning.value)
        self.fresh_devices, self.fresh_clips = [], []
        self.recording = False  # a clip on this track is being recorded (left out until it's done)
        stored = stored if prev is None else {}  # saved IDs are only for a freshly loaded set
        self.devices = self._devices(model, prev, stored.get("devices"), taken, expect)
        self.clips = self._clips(model, prev, stored, taken, expect)

    @property
    def kind(self):
        if getattr(self.obj, "is_foldable", False):
            return "group"
        return "midi" if self.obj.has_midi_input else "audio"

    def _devices(self, model, prev, stored, taken, expect):
        stored = stored if isinstance(stored, list) else []
        entries = []
        for i, obj in enumerate(self.obj.devices):
            old = find(prev.devices, obj) if prev else None
            if old is not None:
                taken.add(old.id)
                names = [param_name(p) for p in obj.parameters]
                if names != old.names:  # Configure changed which knobs Live shows: read the new list
                    old.params, old.names = [r(p.value) for p in obj.parameters], names
                entries.append(old)
                continue
            expected = find_expected(expect, obj)
            claim = next((c for c in model.claims.get(self.id, ()) if c not in taken), None)
            saved = stored[i] if i < len(stored) and isinstance(stored[i], list) and len(stored[i]) == 2 else None
            if expected is None and claim is not None:
                expected = (obj, claim, None)  # a device Live is loading for a peer (see Applier: browser loading)
            if expected is not None:
                did = expected[1]
                taken.add(did)
            elif saved and saved[1] == obj.class_name and isinstance(saved[0], str) and saved[0] not in taken:
                taken.add(saved[0])
                did = saved[0]
            else:
                did = new_id(model.peer, taken)
            entry = DeviceEntry(did, obj, self.id)
            if expected is None and prev is not None:
                self.fresh_devices.append(entry)
            entries.append(entry)
        return entries

    def _clips(self, model, prev, stored, taken, expect):
        slots = stored.get("slots") if isinstance(stored.get("slots"), dict) else {}
        arr = stored.get("arr") if isinstance(stored.get("arr"), list) else []
        entries = []

        def entry_for(obj, saved_id, place, end=None):
            old = find(prev.clips, obj) if prev else None
            if getattr(obj, "is_recording", False):
                self.recording = True  # its length and notes aren't final: it is read once recording stops
                if old is not None:  # overdubbing into a clip we know: keep it as it was, don't report it gone
                    taken.add(old.id)
                    entries.append(old)
                return
            if old is not None and place[0] == "arr" and (old.place != place or old.end is None
                                                          or abs(old.end - end) > START_TOLERANCE) \
                    and not tempo_rescaled(old, place, model):
                old = None  # same Live clip, but an edge was dragged: sent as a new clip (the old one goes)
            if old is None:
                expected = find_expected(expect, obj)
                if expected is not None:
                    cid, note_map = expected[1], expected[2]
                elif isinstance(saved_id, str) and saved_id not in taken:
                    cid, note_map = saved_id, None
                else:
                    cid, note_map = new_id(model.peer, taken), None
                old = ClipEntry(cid, obj, model.new_note_id, note_map)
                if expected is None and prev is not None:
                    self.fresh_clips.append(old)
            taken.add(old.id)
            old.place, old.track, old.end = place, self.id, end
            entries.append(old)

        for i, slot in enumerate(self.obj.clip_slots):
            if slot.has_clip:
                entry_for(slot.clip, slots.get(str(i)), ("slot", i))
        for i, clip in enumerate(self.obj.arrangement_clips if self.kind != "group" else ()):  # Live refuses for groups
            saved = arr[i] if i < len(arr) and isinstance(arr[i], list) and len(arr[i]) == 2 else None
            matches = saved and isinstance(saved[1], (int, float)) and abs(saved[1] - clip.start_time) < START_TOLERANCE
            entry_for(clip, saved[0] if matches else None, ("arr", r(clip.start_time)), r(clip.end_time))
        return entries

    def stored(self):
        """What this track keeps in the set so IDs survive save and reload."""
        return {"id": self.id,
                "devices": [[d.id, d.obj.class_name] for d in self.devices],
                "slots": {str(c.place[1]): c.id for c in self.clips if c.place[0] == "slot"},
                "arr": [[c.id, c.place[1]] for c in self.clips if c.place[0] == "arr"]}

    def mixer_param(self, name):
        return self.obj.mixer_device.volume if name == "volume" else self.obj.mixer_device.panning


class Changes(object):
    """What a rebuild found that nobody told us about: local structural edits to report."""

    def __init__(self):
        self.new_tracks = []        # TrackEntry (with all its devices and clips)
        self.gone_tracks = []       # IDs
        self.new_devices = []       # DeviceEntry on a track that already existed
        self.gone_devices = []      # IDs
        self.new_clips = []         # ClipEntry on a track that already existed
        self.gone_clips = []        # IDs
        self.reordered = []         # TrackEntry whose devices that were already there changed order
        self.tracks_reordered = False  # tracks that were already there changed order

    def __bool__(self):
        return any((self.new_tracks, self.gone_tracks, self.new_devices, self.gone_devices, self.new_clips, self.gone_clips,
                    self.reordered, self.tracks_reordered))

    __nonzero__ = __bool__


class Model(object):

    def __init__(self, song, peer, log=lambda text: None):
        self.song, self.peer, self.log = song, peer, log
        self.tick, self.tempo_tick = 0, -1000  # watcher ticks, and the tick the tempo last changed (mine or a peer's)
        self.tracks = []
        self.claims = {}  # track ID -> [device IDs] of devices being loaded for a peer: the next new ones get them
        self._store_failed = False
        self._built = False
        self.build()

    def new_note_id(self, taken):
        return new_id(self.peer, set(taken))

    def build(self, expect=(), gone=()):
        """(Re)build every track. Tracks we already knew keep their IDs, then expected ones, then saved IDs, then
        fresh ones. Returns Changes: anything new or removed that wasn't expected (none on the first build)."""
        first, self._built = not self._built, True
        old = list(self.tracks)
        self.tempo = r(self.song.tempo)
        objs = list(self.song.tracks)
        prevs = [find(old, obj) for obj in objs]
        expected = [find_expected(expect, obj) if prev is None else None for obj, prev in zip(objs, prevs)]
        stored = [read_data(obj) if prev is None else {} for obj, prev in zip(objs, prevs)]
        taken = {ident for p in prevs if p is not None for ident in self._ids(p)}  # known objects claim first
        taken.update(e[1] for e in expected if e is not None)
        tids = []
        for prev, exp, data in zip(prevs, expected, stored):
            if prev is not None:
                tids.append(prev.id)
            elif exp is not None:
                tids.append(exp[1])
            elif isinstance(data.get("id"), str) and data["id"] not in taken:
                taken.add(data["id"])
                tids.append(data["id"])
            else:
                tids.append(new_id(self.peer, taken))
        self.tracks = [TrackEntry(self, tid, obj, prev, data, taken, expect)
                       for tid, obj, prev, data in zip(tids, objs, prevs, stored)]
        self._index()
        for entry in self.tracks:
            self._store(entry)
        changes = Changes()
        if not first:
            known = {p.id for p in prevs if p is not None}
            for entry, prev, exp in zip(self.tracks, prevs, expected):
                if prev is None and exp is None:
                    changes.new_tracks.append(entry)
                elif prev is not None:
                    self._track_changes(entry, prev, changes, gone)
            changes.gone_tracks = [t.id for t in old if t.id not in known and t.id not in gone]
            changes.tracks_reordered = moved([t.id for t in old], [t.id for t in self.tracks])
        return changes

    def rebuild_track(self, tid, expect=(), gone=(), order_ok=False):
        """order_ok: the applier just put this track's devices in a peer's order; that isn't a local edit."""
        changes = Changes()
        for i, entry in enumerate(self.tracks):
            if entry.id == tid:
                taken = {ident for other in self.tracks if other is not entry for ident in self._ids(other)}
                taken.add(tid)
                taken.update(e[1] for e in expect)
                self.tracks[i] = TrackEntry(self, tid, entry.obj, entry, {}, taken, expect)
                self._index()
                self._store(self.tracks[i])
                self._track_changes(self.tracks[i], entry, changes, gone)
                if order_ok:
                    changes.reordered = []
                break
        return changes

    @staticmethod
    def _track_changes(entry, prev, changes, gone):
        changes.new_devices.extend(entry.fresh_devices)
        changes.new_clips.extend(entry.fresh_clips)
        now_devices, now_clips = {d.id for d in entry.devices}, {c.id for c in entry.clips}
        changes.gone_devices.extend(d.id for d in prev.devices if d.id not in now_devices and d.id not in gone)
        changes.gone_clips.extend(c.id for c in prev.clips if c.id not in now_clips and c.id not in gone)
        if moved([d.id for d in prev.devices], [d.id for d in entry.devices]):
            changes.reordered.append(entry)

    @staticmethod
    def _ids(entry):
        return [entry.id] + [d.id for d in entry.devices] + [c.id for c in entry.clips]

    def _store(self, entry):
        data = entry.stored()
        if read_data(entry.obj) == data:
            return  # unchanged: don't touch the set
        try:
            entry.obj.set_data(DATA_KEY, json.dumps(data, sort_keys=True, separators=(",", ":")))
        except Exception as e:
            if not self._store_failed:
                self._store_failed = True
                self.log("could not store IDs in the set (they will not survive a reload): %s" % e)

    def _index(self):
        self.tracks_by_id = {t.id: t for t in self.tracks}
        self.devices_by_id = {d.id: d for t in self.tracks for d in t.devices}
        self.clips_by_id = {c.id: c for t in self.tracks for c in t.clips}

    # lookups for incoming ops: a missing target is the sender's problem, not a crash
    def track(self, tid):
        if tid not in self.tracks_by_id:
            raise Missing("no track %r" % (tid,))
        return self.tracks_by_id[tid]

    def device(self, did):
        if did not in self.devices_by_id:
            raise Missing("no device %r" % (did,))
        return self.devices_by_id[did]

    def track_index(self, entry):
        """Where a track is in Live's track list right now."""
        for i, obj in enumerate(self.song.tracks):
            if same(obj, entry.obj):
                return i
        raise Missing("track %s is gone" % entry.id)

    def clip(self, cid):
        if cid not in self.clips_by_id:
            raise Missing("no clip %r" % (cid,))
        return self.clips_by_id[cid]
