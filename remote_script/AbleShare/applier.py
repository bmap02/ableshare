"""Applier: writes incoming ops into Live within a per-tick time budget.

After each write it stores the value Live actually holds (Live rounds tempo and snaps some parameters), so the
late listener for our own write diffs to nothing and is never sent back. Before writing, any pending local edit
to the same key is diffed first, so it is reported rather than silently overwritten.
"""

import os
import time
import types
from collections import deque

import Live

from .model import (Bad, ClipEntry, Missing, clip_props, clip_value, number, param_name, r, read_props, read_warp,
                    same, sample_file, warp_value)
from .rules import filter_incoming
from .watcher import op_keys

MAX_QUEUE = 10000
MAX_NAME = 200
LOAD_TICKS = 50          # how long (display ticks, ~5 s) to wait for a device Live loads from its browser
# Browser sections searched for a peer's device, with how many folder levels below each are read. Reading the whole
# browser in one tick crashed Live 12.1.0 (internal assert in Utilities.cpp), so it is read one folder per tick.
LIVE_SECTIONS = (("audio_effects", 0), ("instruments", 0), ("midi_effects", 0),
                 ("drums", 1))  # Drums holds DS Kick etc. one level down, beside thousands of samples: no deeper
PLUGIN_SECTIONS = (("plugins", 4),)       # Plug-Ins / VST3 / maker / plug-in
MAX_SECTIONS = (("max_for_live", 4),)
MAX_FOLDERS = 400        # most folders one search reads (one per tick: ~40 s)
# shortcut: a plug-in installed as both AU and VST3 loads whichever is found first; prefer the peer's format
# (PluginDevice vs AuPluginDevice) if Mac users join.
START_TOLERANCE = 1e-3   # Live keeps clip start times to limited precision
PARK = "park"            # a multi-tick op yields this while it waits: the ops behind it keep flowing
MAX_CLIP_BEATS = 100000.0
SAMPLE_SETTLE_TICKS = 3   # Simpler resets its knobs for a new sample a tick or two after replace_sample
FILE_TICKS = 6000        # how long (~10 min) a peer's audio clip waits for its file to arrive on this PC
SETTLE_TICKS = 5         # ~0.5 s for Live to finish with a new audio clip before its temporary source is deleted


class Unsupported(Bad):
    """This Live can't do what the op asks (missing API, plugin, group track)."""


def set_clip_props(clip, props):
    """A peer's clip settings, best effort. Live refuses a marker or loop end that would pass the other one, so a
    second pass sets whatever the first refused because of the order. Values that aren't valid are skipped."""
    if not isinstance(props, dict):
        return
    for _ in range(2):
        for key in clip_props(bool(getattr(clip, "is_audio_clip", False))):
            if key not in props:
                continue
            try:
                setattr(clip, key, clip_value(key, props[key]))
            except Exception:
                pass


WARP_PASSES = 6  # Live moves one marker at a time and never past its neighbour: what one pass refused, the next can do


def warp_marker(beat, seconds):
    maker = getattr(getattr(Live, "Clip", None), "WarpMarker", None)  # Live 12 takes only this, a dict is ignored
    return maker(sample_time=seconds, beat_time=beat) if maker else {"beat_time": beat, "sample_time": seconds}


def set_warp(clip, wanted):
    """Make the clip's warp markers the peer's: each marker is known by its place in the file (seconds), which a
    move keeps. Extra markers go, missing ones are added, the rest moved to their beat. True when they match."""
    def raw():  # Live's exact beats: remove and move find a marker by its beat
        pts = sorted((float(m.beat_time), float(m.sample_time)) for m in clip.warp_markers)
        return pts[:-1] if len(pts) > 1 else pts

    def key(seconds):
        return round(seconds, 6)

    def matches():
        have = raw()
        return len(have) == len(wanted) and all(abs(a - c) < 1e-6 and abs(b - d) < 1e-6
                                                for (a, b), (c, d) in zip(have, wanted))
    want_at = {key(s): b for b, s in wanted}
    for _ in range(WARP_PASSES):
        if matches():
            return True
        for beat, seconds in reversed(raw()):
            if key(seconds) not in want_at and len(raw()) > 1:
                try:
                    clip.remove_warp_marker(beat)
                except Exception:
                    pass
        mine = {key(s): b for b, s in raw()}
        for beat, seconds in wanted:
            here = mine.get(key(seconds))
            try:
                if here is None:
                    clip.add_warp_marker(warp_marker(beat, seconds))
                elif abs(here - beat) > 1e-9:
                    clip.move_warp_marker(here, beat - here)
            except Exception:
                pass  # in a neighbour's way: the next pass, once the neighbour has moved
    return matches()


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

    def __init__(self, watcher, clock=time.time, app=None):
        self.watcher, self.clock = watcher, clock
        self.app = app if app is not None else Live.Application.get_application()
        self.queue = deque()
        self.parked = []        # [generator, op, waiting ids] ops that take several ticks
        self.held = []          # ops that refer to an object a parked op is still creating
        self._browser = None    # {(class, name): browser item or None}, filled as searches finish
        self.issues = []  # ops that could not be applied, for the companion
        self.skipped = 0  # incoming edits held off by my own unacknowledged edit to the same key
        self.missing = 0  # incoming edits whose target is gone
        self._logged_missing = set()  # targets already logged as missing (each once, so a sweep can't flood the log)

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
        for item in list(self.parked):  # each waiting op gets one step per tick
            self._step(item)
        while self.queue and self.clock() < deadline:
            op = self.queue.popleft()
            if isinstance(op, Ack):
                self.watcher.ack(int(op))
                continue
            if isinstance(op, dict) and self._waiting_on(op):
                self.held.append(op)  # e.g. a param.set for a device that is still loading
                continue
            try:
                if not isinstance(op, dict):
                    raise Bad("op must be an object")
                handler = getattr(self, "op_" + str(op.get("op")).replace(".", "_"), None)
                if handler is None:
                    raise Bad("unknown op %r" % (op.get("op"),))
                if op.get("op") == "param.set":  # this PC's position for the knob, so the right one is flushed
                    op = dict(op, index=self.model.device(op.get("device")).knob(op))
                self.watcher.flush(op_keys(op))  # a pending local edit to the same thing is sent first...
                if op.get("op") == "device.move":
                    self.watcher.flush_structure(op.get("track"))
                op = filter_incoming(op, self.watcher.pending)  # ...and then wins over this one
                if op is None:
                    self.skipped += 1
                    continue
                result = handler(op)
                if isinstance(result, types.GeneratorType):
                    self._step([result, op, {op.get("id")}], first=True)
            except Missing as e:
                self._dropped(op, e)
            except Exception as e:  # a bad op is reported and skipped; the rest keep flowing
                self.issues.append({"op": op, "error": "%s: %s" % (type(e).__name__, e)})

    def _dropped(self, op, error):
        """An op whose target isn't here is dropped: right when a peer deleted it (delete wins), but when it was never
        here (IDs drifted, e.g. a set reopened unsaved) this log line is the only sign the sets differ."""
        self.missing += 1
        why = str(error)
        if why not in self._logged_missing and len(self._logged_missing) < 1000:
            self._logged_missing.add(why)
            self.watcher.log("ignored %s: %s" % (op.get("op") if isinstance(op, dict) else "an op", why))

    def _waiting_on(self, op):
        refs = {op.get(k) for k in ("id", "device", "track", "clip")}
        return any(refs & item[2] for item in self.parked)

    def _step(self, item, first=False):
        """Advance a multi-tick op; when it ends, ops held for it go back to the front of the queue."""
        generator, op = item[0], item[1]
        done = True
        try:
            done = next(generator) != PARK
        except StopIteration:
            pass
        except Missing as e:
            self._dropped(op, e)
        except Exception as e:
            self.issues.append({"op": op, "error": "%s: %s" % (type(e).__name__, e)})
        if not done:
            if first:
                self.parked.append(item)
            return
        if item in self.parked:
            self.parked.remove(item)
        released = [h for h in self.held if not self._waiting_on(h)]
        self.held = [h for h in self.held if h not in released]
        self.queue.extendleft(reversed(released))

    # ------------------------------------------------------------------ ops

    def op_song_set(self, op):
        if op.get("prop") != "tempo":
            raise Bad("song.set supports prop tempo")
        song = self.watcher.song
        song.tempo = min(max(number(op.get("value")), 20.0), 999.0)
        self.model.tempo, self.model.tempo_tick = r(song.tempo), self.model.tick  # its unwarped clips rescale next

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
        if op.get("prop") == "sample":
            return self._load_sample(entry, op.get("file"))
        if op.get("prop") != "name":
            raise Bad("device.set supports name and sample")
        entry.obj.name = text(op.get("value"))
        entry.name = str(entry.obj.name)

    def op_clip_set(self, op):
        entry, prop = self.model.clip(op.get("clip")), op.get("prop")
        if prop == "name":
            entry.obj.name = text(op.get("value"))
            entry.name = str(entry.obj.name)
            return
        if prop == "warp_markers" and entry.audio:
            wanted = warp_value(op.get("value"))
            done = set_warp(entry.obj, wanted)
            entry.warp = read_warp(entry.obj)
            if not done:
                raise Bad("Live placed %s's warp markers differently: %s, not %s" % (entry.id, entry.warp, wanted))
            return
        if prop not in clip_props(entry.audio):
            raise Bad("clip.set supports name and %s" % ", ".join(clip_props(entry.audio)))
        try:
            setattr(entry.obj, prop, clip_value(prop, op.get("value")))
        except Bad:
            raise
        except Exception as e:
            raise Bad("Live refused %s = %r on %s: %s" % (prop, op.get("value"), entry.id, e))
        # one setting can move others (a loop end can move the end marker): remember all of them as Live has them
        entry.props = read_props(entry.obj, clip_props(entry.audio))
        if entry.place[0] == "arr":
            entry.place, entry.end = ("arr", r(entry.obj.start_time)), r(entry.obj.end_time)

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
        names = op.get("names")
        if isinstance(names, list) and len(names) == len(params):  # the sender's knobs by name: positions differ
            params = [(str(n), v) for n, v in zip(names, params)]
        after = op.get("after")
        ids = [d.id for d in track.devices]
        index = 0 if after is None else (ids.index(after) + 1 if after in ids else len(ids))
        source = op.get("source") if op.get("source") in ("native", "plugin", "max") else None
        # insert_device (Live 12.3+) takes only Live's own devices. Never give it a Max for Live type such as
        # "Max Audio Effect": that would make the empty template, not the peer's device.
        if source == "plugin" or source == "max" or not callable(getattr(track.obj, "insert_device", None)):
            return self._load_from_browser(track, did, cls, name, params, index, source)
        before = list(track.obj.devices)
        try:
            track.obj.insert_device(cls, index)
        except Exception:
            pass  # not one of Live's own devices after all (an op from an older peer): try the browser
        obj = next((d for d in track.obj.devices if not any(same(d, b) for b in before)), None)
        if obj is None:
            return self._load_from_browser(track, did, cls, name, params, index, source)
        self._finish_device(obj, name, params)
        self.watcher.rebuild_track(track.id, expect=[(obj, did, None)])

    @staticmethod
    def _finish_device(obj, name, params):
        if name and name != str(obj.name):
            try:
                obj.name = name
            except Exception:
                pass  # some devices can't be renamed; the parameters matter more
        if params and isinstance(params[0], tuple):  # (name, value): match each knob by name
            here = {}
            for param in obj.parameters:
                here.setdefault(param_name(param), param)
            pairs = [(here[n], v) for n, v in params if n in here]
        else:
            pairs = zip(obj.parameters, params)
        for param, value in pairs:
            try:
                if param.is_enabled and value != r(param.value):
                    param.value = clamp(number(value), param)
            except Exception:
                pass  # a parameter Live refuses keeps its default; drift repair can catch it later

    def _load_from_browser(self, track, did, cls, name, params, index, source=None):
        """Insert a device the way a double-click in Live's browser does: the only way to add plug-ins and Max for
        Live devices on any Live version, and Live's own devices before 12.3.

        Live remembers the target track the moment load_item is called, so the user's selection is put back at once.
        The device appears a few ticks later: until then this op is parked (other ops keep flowing) and the model
        holds a claim, so whenever the new device shows up it gets the peer's ID and isn't reported as a local edit.
        """
        log = self.watcher.log  # each step is logged before it runs: if Live crashes, Log.txt shows where
        item = yield from self._find_in_browser(cls, name, source)
        if item is None:
            raise Unsupported("%s is not installed on this computer (not found in Live's browser)" % (name or cls))
        before = list(track.obj.devices)
        self.model.claims.setdefault(track.id, []).append(did)
        try:
            view = self.watcher.song.view
            saved_track = view.selected_track
            saved_device = getattr(saved_track.view, "selected_device", None) if saved_track is not None else None
            try:
                if not same(saved_track, track.obj):
                    log("browser: selecting track %s" % track.id)
                    view.selected_track = track.obj
                anchor = next((d for d in reversed(before) if not getattr(d, "can_have_chains", False)), None)
                if anchor is not None:
                    log("browser: selecting device %s" % anchor.name)
                    view.select_device(anchor)  # load after a plain device, never into a rack
                log("browser: loading %s" % item.name)
                self.app.browser.load_item(item)
                log("browser: load_item returned")
            finally:
                self._restore_selection(view, saved_track, saved_device, track.obj)
            obj = None
            for waited in range(LOAD_TICKS):
                obj = next((d for d in track.obj.devices if not any(same(d, b) for b in before)), None)
                if obj is not None:
                    log("browser: %s appeared after %d ticks" % (item.name, waited))
                    break
                yield PARK
            if obj is None:
                raise Unsupported("%s did not load" % cls)
            if index < len(before) and callable(getattr(self.watcher.song, "move_device", None)):
                try:
                    self.watcher.song.move_device(obj, track.obj, index)
                except Exception:
                    pass  # it stays at the end of the chain; the IDs still line up
            self._finish_device(obj, name, params)
            self.watcher.rebuild_track(track.id, expect=[(obj, did, None)])
            entry = self.model.devices_by_id.get(did)
            if entry is not None:  # the watcher may have claimed it before the parameters were set
                entry.name = str(obj.name)
                entry.params = [r(p.value) for p in obj.parameters]
                entry.names = [param_name(p) for p in obj.parameters]
        finally:
            claims = self.model.claims.get(track.id, [])
            if did in claims:
                claims.remove(did)

    def _restore_selection(self, view, saved_track, saved_device, target):
        """Put back only what we changed, and leave it if the user has already moved somewhere else."""
        log = self.watcher.log
        try:
            current = view.selected_track
            if not same(current, saved_track) and same(current, target):
                log("browser: restoring the selected track")
                view.selected_track = saved_track
            if saved_device is not None and not same(getattr(view.selected_track.view, "selected_device", None), saved_device):
                log("browser: restoring the selected device")
                view.select_device(saved_device)
        except Exception as e:
            log("browser: could not restore the selection: %s" % e)

    def _find_in_browser(self, cls, name="", source=None):
        """The browser item for a device, searched where that kind of device lives and by the names that identify it:
          native   Live's sections, by type (renamed devices keep it: a Simpler is renamed after its sample), then name
          plugin   the Plug-Ins folder, by name, then type
          max      Live's sections (Live's own LFO, Shaper, DS Kick... are Max devices), then the Max for Live folder,
                   by name only: the type ("Max Audio Effect") is the empty template, not the peer's device
          None     an op from an older peer: everywhere, by type then name, never by a Max type
        Reads one folder per tick, logging each first, so if Live ever chokes Log.txt names the folder. A best match
        ends the search; a weaker one is kept while the rest is read. Results are cached for this Live session."""
        if self._browser is None:
            self._browser = {}
        key = (source, cls, name)
        if key in self._browser:
            return self._browser[key]
        if source == "native":
            sections, titles = LIVE_SECTIONS, [cls, name]
        elif source == "plugin":
            sections, titles = PLUGIN_SECTIONS, [name, cls]
        elif source == "max":
            sections, titles = LIVE_SECTIONS + MAX_SECTIONS, [name]
        else:
            sections, titles = LIVE_SECTIONS + PLUGIN_SECTIONS + MAX_SECTIONS, [t for t in (cls, name) if not t.startswith("Max ")]
        titles = [t for i, t in enumerate(titles) if t and t not in titles[:i]]
        log = self.watcher.log
        best, rank, folders = None, len(titles), 0
        for section, max_depth in sections:
            root = getattr(self.app.browser, section, None)
            todo = deque([(root, section, 0)] if root is not None else [])
            while todo and rank > 0 and folders < MAX_FOLDERS:
                node, path, depth = todo.popleft()
                folders += 1
                log("browser: looking in %s" % path)
                for child in node.children:
                    if child.is_loadable:  # a loadable item's own folder holds its presets: not searched
                        title = child.name[:-5] if child.name.endswith(".amxd") else child.name
                        if title in titles[:rank]:
                            best, rank = child, titles.index(title)
                    elif child.is_folder and depth < max_depth:
                        todo.append((child, path + "/" + child.name, depth + 1))
                yield PARK  # never read two folders in one tick, and never load in the tick we read
        if best is not None:
            log("browser: found %s" % best.name)
        self._browser[key] = best
        return best

    def op_device_move(self, op):
        """Put a track's devices in a peer's order. Devices the peer didn't list (one I just added) end up after."""
        track = self.model.track(op.get("track"))
        order = op.get("order")
        if not isinstance(order, list) or not all(isinstance(d, str) for d in order):
            raise Bad("order must be a list of device ids")
        mine = {d.id: d for d in track.devices}
        wanted = [mine[d].obj for d in order if d in mine]  # a device that moved to another track isn't here
        refused = []
        for target, obj in enumerate(wanted):
            current = next(i for i, d in enumerate(track.obj.devices) if same(d, obj))
            if current != target:
                try:
                    call(self.watcher.song, "move_device", obj, track.obj, target)
                except Unsupported:
                    raise  # this Live has no move_device at all
                except Exception:
                    refused.append(str(obj.name))  # Live's rules, e.g. an audio effect before the instrument
        if not refused:
            self.watcher.rebuild_track(track.id, order_ok=True)
            return
        # Live may have moved a refused device part of the way: send the order it really has, so everyone matches it
        self.watcher.rebuild_track(track.id)
        raise Unsupported("Live wouldn't move %s there (for example, audio effects can't go before a MIDI track's "
                          "instrument); everyone now gets the order this Live has" % ", ".join(refused))

    def op_track_move(self, op):
        """Live's API has no way to move a track, so say what order to drag them into by hand."""
        order = op.get("order")
        if not isinstance(order, list):
            raise Bad("order must be a list of track ids")
        names = [self.model.tracks_by_id[t].name for t in order if t in self.model.tracks_by_id]
        raise Unsupported("a script can't move tracks in Live; to match, drag the tracks into this order: %s"
                          % ", ".join(names))

    def op_device_delete(self, op):
        device = self.model.device(op.get("id"))
        track = self.model.track(device.track)
        call(track.obj, "delete_device", track.devices.index(device))
        self.watcher.rebuild_track(track.id, gone={device.id})

    def op_clip_create(self, op):
        if op.get("kind") == "audio":
            return self._audio_clip_create(op)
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
            if callable(getattr(track.obj, "create_midi_clip", None)):
                track.obj.create_midi_clip(start, length)
            else:
                self._arrangement_clip_via_session(track, start, length)
            obj = next((c for c in track.obj.arrangement_clips if abs(c.start_time - start) < START_TOLERANCE), None)
            if obj is None:
                raise Bad("Live did not create the Arrangement clip at %s" % start)
        else:
            raise Bad("place must be [\"slot\", index] or [\"arr\", start]")
        name = text(op.get("name", ""))
        if name:
            obj.name = name
        set_clip_props(obj, op.get("props"))
        note_map = {}
        if specs:
            for note, lid in zip(notes, obj.add_new_notes(tuple(specs))):
                note_map[lid] = note["id"]
        self.watcher.rebuild_track(track.id, expect=[(obj, cid, note_map)])

    def _load_sample(self, entry, path):
        """A peer's Simpler sample: like an audio clip's file, it is waited for (parked) until it has arrived."""
        if not isinstance(path, str) or not os.path.isabs(path):
            raise Bad("a sample needs the local path of its file")
        if not callable(getattr(entry.obj, "replace_sample", None)):
            raise Unsupported("your Live version is not supported for loading a friend's sample into Simpler: "
                              "update to the newest version of Live to use this feature")
        yield from self._wait_for_file(path, "sample")
        entry = self.model.device(entry.id)  # it may have been deleted while we waited
        entry.obj.replace_sample(path)
        entry.file = sample_file(entry.obj)
        for _ in range(SAMPLE_SETTLE_TICKS):
            yield PARK
        # Simpler sets its knobs for the new sample a moment later: the friend's own knob values follow as param.set
        # shortcut: a knob the friend turns within ~0.3 s of loading may be overwritten by our echo of Simpler's reset
        entry.params = [r(p.value) for p in entry.obj.parameters]
        entry.name = str(entry.obj.name)

    def _wait_for_file(self, path, what):
        name = os.path.basename(path)
        for waited in range(FILE_TICKS):
            if os.path.isfile(path):
                return
            if waited == 0:
                self.watcher.log("waiting for %s to arrive" % name)
            yield PARK
        raise Unsupported("%s did not arrive in time, so this %s was not added" % (name, what))

    def _audio_clip_create(self, op):
        """A peer's audio clip. The companion has put the local path of its file in "file"; the file appears there
        only once it has arrived complete, so this op waits (parked: other ops keep flowing, edits to this clip
        wait for it) until then."""
        cid = new_object_id(op, self.model.clips_by_id)
        self.model.track(op.get("track"))
        place, path, length = op.get("place"), op.get("file"), number(op.get("length"), "length")
        props = op.get("props") if isinstance(op.get("props"), dict) else {}
        if not isinstance(path, str) or not os.path.isabs(path):
            raise Bad("an audio clip needs the local path of its file")
        slot = isinstance(place, list) and len(place) == 2 and place[0] == "slot" and isinstance(place[1], int)
        if not slot and not (isinstance(place, list) and len(place) == 2 and place[0] == "arr"):
            raise Bad("place must be [\"slot\", index] or [\"arr\", start]")
        start = None if slot else number(place[1], "start")
        yield from self._wait_for_file(path, "audio clip")
        track = self.model.track(op.get("track"))  # it may have been deleted while we waited
        self.watcher.busy.add(track.id)  # the watcher must not report the half-built clips as my edits
        try:
            if slot:
                slots = list(track.obj.clip_slots)
                free = [i for i in range(max(0, place[1]), len(slots)) if not slots[i].has_clip]
                if not free:
                    raise Bad("no free clip slot from %d down on %s" % (place[1], track.id))
                call(slots[free[0]], "create_audio_clip", path)
                obj = slots[free[0]].clip
            else:
                obj = yield from self._arrangement_audio_clip(track, path, start, length, props)
            set_clip_props(obj, props)
            clip_name = text(op.get("name", ""))
            if clip_name:
                obj.name = clip_name
            yield PARK  # Live applies some settings (warping) a tick later: read them settled, or they'd echo back
        finally:
            self.watcher.busy.discard(track.id)
        self.watcher.rebuild_track(track.id, expect=[(obj, cid, None)])

    def _arrangement_audio_clip(self, track, path, start, length, props):
        """An Arrangement audio clip `length` beats long on the timeline. Live makes one from a file as long as the
        file, and neither loop nor markers change that later. So a temporary Session clip that loops over exactly
        `length` beats is copied into the Arrangement (the copy is as long as the loop) and removed; the peer's real
        loop and markers are set on the copy afterwards (they don't change its length). Each step gets its own
        ticks: Live 12.1 crashed when an audio clip was deleted in the tick it was made."""
        temp = next((s for s in track.obj.clip_slots if not s.has_clip), None)
        if props.get("warping") is False or temp is None or \
                not callable(getattr(track.obj, "duplicate_clip_to_arrangement", None)):
            # unwarped: its length follows the file in seconds, not beats. shortcut: with no free Session slot a
            # warped clip stays file length; drift repair can fix it
            call(track.obj, "create_audio_clip", path, start)
            return self._arrangement_clip_at(track, start)
        temp.create_audio_clip(path)
        try:
            yield PARK
            clip = temp.clip
            clip.warping, clip.looping, clip.loop_start, clip.start_marker = True, True, 0.0, 0.0
            clip.loop_end = length
            track.obj.duplicate_clip_to_arrangement(clip, start)
            for _ in range(SETTLE_TICKS):
                yield PARK
        finally:
            if temp.has_clip:
                temp.delete_clip()
        return self._arrangement_clip_at(track, start)

    @staticmethod
    def _arrangement_clip_at(track, start):
        obj = min((c for c in track.obj.arrangement_clips if abs(c.start_time - start) < START_TOLERANCE),
                  key=lambda c: abs(c.start_time - start), default=None)
        if obj is None:
            raise Bad("Live did not create the Arrangement clip at %s" % start)
        return obj

    @staticmethod
    def _arrangement_clip_via_session(track, start, length):
        """Live without create_midi_clip: make an empty clip in a free Session slot, copy it into the Arrangement,
        then remove the temporary one. Notes and name are added to the copy afterwards."""
        slot = next((s for s in track.obj.clip_slots if not s.has_clip), None)
        if slot is None:
            raise Unsupported("this Live needs a free Session slot on the track to create an Arrangement clip")
        slot.create_clip(length)
        try:
            call(track.obj, "duplicate_clip_to_arrangement", slot.clip, start)
        finally:
            slot.delete_clip()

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
        device = self.model.device(op.get("device"))
        index = device.knob(op)
        param = device.obj.parameters[index]
        if not param.is_enabled:
            raise Bad("parameter %d on %s is driven by a macro or modulator" % (index, device.id))
        param.value = clamp(number(op.get("value")), param)
        device.params[index] = r(param.value)

    def op_notes_edit(self, op):
        self.model.clip(op.get("clip")).apply(op)
