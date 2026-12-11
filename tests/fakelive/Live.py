"""Fake of Ableton's Live module for offline tests.

Listeners fire LATE, like Live's: a change queues its callbacks and tests deliver them with deliver_listeners().
Values are coerced the way Live does (tempo rounding, parameter clamping and quantizing), so echo tests are realistic.
"""

import copy
import os

_pending = []
_MISSING = object()


def deliver_listeners():
    """Run every queued listener callback (Live calls them some time after the change)."""
    while _pending:
        _pending.pop(0)()


class _Obj(object):
    """Base for fake LOM objects: attributes in _watched notify add_<prop>_listener callbacks when they change."""
    _watched = ()

    def __init__(self):
        object.__setattr__(self, "_listeners", {})

    def _coerce(self, name, value):
        return value

    def __setattr__(self, name, value):
        value = self._coerce(name, value)
        old = getattr(self, name, _MISSING)
        object.__setattr__(self, name, value)
        if name in self._watched and old is not _MISSING and old != value:
            self._notify(name)

    def _notify(self, prop):
        _pending.extend(self._listeners.get(prop, ()))

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        listeners = object.__getattribute__(self, "_listeners")
        for verb in ("add_", "remove_"):
            if name.startswith(verb) and name.endswith("_listener"):
                prop = name[len(verb):-len("_listener")]
                if verb == "add_":
                    return lambda cb: listeners.setdefault(prop, []).append(cb)
                return lambda cb: listeners[prop].remove(cb)
        if name.endswith("_has_listener"):
            prop = name[:-len("_has_listener")]
            return lambda cb: cb in listeners.get(prop, ())
        raise AttributeError(name)

    # Live 11+ per-object storage that is saved inside the .als
    def get_data(self, key, default):
        return object.__getattribute__(self, "_data").get(key, default) if "_data" in self.__dict__ else default

    def set_data(self, key, value):
        if "_data" not in self.__dict__:
            object.__setattr__(self, "_data", {})
        self._data[key] = value

    def listener_count(self):
        return sum(len(v) for v in self._listeners.values())


class DeviceParameter(_Obj):
    _watched = ("value",)

    def __init__(self, name="Param", value=0.0, min=0.0, max=1.0, is_quantized=False):
        _Obj.__init__(self)
        self.name, self.min, self.max, self.is_quantized = name, min, max, is_quantized
        self.is_enabled = True      # False: driven by a macro or modulator
        self.automation_state = 0   # 0 none, 1 playing, 2 overridden
        self.value = value

    def _coerce(self, name, value):
        if name == "value":
            if value < self.min or value > self.max:
                raise RuntimeError("Invalid value")  # Live refuses out-of-range values
            return float(round(value)) if self.is_quantized else float(value)
        return value


class Device(_Obj):
    get_data = set_data = None  # not offered on devices
    _watched = ("name", "parameters")  # parameters: the knob list changes when a plug-in's Configure is used

    def __init__(self, name="Device", parameters=None, class_name="FakeDevice"):
        _Obj.__init__(self)
        self.name, self.class_name, self.class_display_name = name, class_name, name
        self.parameters = parameters if parameters is not None else [DeviceParameter("Device On", 1.0, is_quantized=True)]


class Sample(object):
    def __init__(self, file_path):
        self.file_path = file_path


class SimplerDevice(Device):
    """Simpler: plays one sample, which replace_sample (Live 12) swaps."""
    _watched = Device._watched + ("sample",)

    def __init__(self, name="Simpler", parameters=None, class_name="OriginalSimpler"):
        Device.__init__(self, name, parameters, class_name)
        self.sample = None

    def replace_sample(self, path):
        if not os.path.isfile(path):
            raise RuntimeError("Invalid sample path")
        self.sample = Sample(path)


class MixerDevice(object):
    def __init__(self):
        self.volume = DeviceParameter("Volume", 0.85)
        self.panning = DeviceParameter("Pan", 0.0, -1.0, 1.0)


class MidiNote(object):
    def __init__(self, note_id, pitch, start_time, duration, velocity=100.0, mute=False,
                 probability=1.0, velocity_deviation=0.0, release_velocity=64.0):
        self.note_id, self.pitch, self.start_time, self.duration = note_id, pitch, start_time, duration
        self.velocity, self.mute, self.probability = velocity, mute, probability
        self.velocity_deviation, self.release_velocity = velocity_deviation, release_velocity


class MidiNoteSpecification(object):
    def __init__(self, pitch, start_time, duration, velocity=100.0, mute=False,
                 probability=1.0, velocity_deviation=0.0, release_velocity=64.0):
        self.pitch, self.start_time, self.duration = pitch, start_time, duration
        self.velocity, self.mute, self.probability = velocity, mute, probability
        self.velocity_deviation, self.release_velocity = velocity_deviation, release_velocity


class WarpMarker(object):
    def __init__(self, sample_time=0.0, beat_time=0.0):
        self.sample_time, self.beat_time = sample_time, beat_time


class Clip(object):
    """Stands in for the Live.Clip module."""
    MidiNoteSpecification = MidiNoteSpecification
    WarpMarker = WarpMarker


CLIP_SETTINGS = ("looping", "loop_start", "loop_end", "start_marker", "end_marker", "muted", "color_index",
                 "launch_mode", "launch_quantization", "legato", "velocity_amount")
AUDIO_SETTINGS = ("warping", "warp_mode", "gain", "pitch_coarse", "pitch_fine")


class _ClipBase(_Obj):
    is_recording = False

    @property
    def end_time(self):  # an Arrangement clip can be shorter or longer on the timeline than its loop (`length`)
        return self.start_time + self.__dict__.get("timeline", self.length)

    def _settings(self, length):
        self.looping, self.loop_start, self.loop_end = False, 0.0, length
        self.start_marker, self.end_marker, self.muted, self.color_index = 0.0, length, False, 0
        self.launch_mode, self.launch_quantization, self.legato, self.velocity_amount = 0, 0, False, 0.0


class AudioClip(_ClipBase):
    """An audio clip: plays a file. Live names it after the file, and makes Arrangement ones the file's full length."""
    get_data = set_data = None
    _watched = ("name",) + CLIP_SETTINGS + AUDIO_SETTINGS
    is_midi_clip, is_audio_clip = False, True
    FILE_BEATS = 8.0  # every fake file is this long

    def __init__(self, file_path, start_time=0.0, length=FILE_BEATS, name=None):
        _Obj.__init__(self)
        self.file_path, self.start_time, self.length = file_path, start_time, length
        self.name = name if name is not None else os.path.splitext(os.path.basename(file_path))[0]
        self.warping, self.warp_mode, self.gain, self.pitch_coarse, self.pitch_fine = True, 0, 0.4, 0, 0.0
        self._settings(length)
        object.__setattr__(self, "_warp", [(0.0, 0.0)])  # (beat, seconds): Live's auto-warp of the file

    # warp markers, as Live 12: plus a tempo point after the last; a move never passes a neighbour
    @property
    def warp_markers(self):
        b, s = self._warp[-1]
        return tuple(WarpMarker(s2, b2) for b2, s2 in self._warp + [(b + 1 / 32.0, s + 1 / 64.0)])

    def _set_warp(self, pts):
        object.__setattr__(self, "_warp", sorted(pts))
        self._notify("warp_markers")

    def add_warp_marker(self, marker):
        if not isinstance(marker, WarpMarker):
            return  # Live 12 ignores anything else
        self._set_warp([p for p in self._warp if p[0] != marker.beat_time] + [(marker.beat_time, marker.sample_time)])

    def remove_warp_marker(self, beat):
        if len(self._warp) > 1:
            self._set_warp([p for p in self._warp if p[0] != beat])

    def move_warp_marker(self, beat, distance):
        i = [p[0] for p in self._warp].index(beat)
        to = beat + distance
        if (i > 0 and to <= self._warp[i - 1][0]) or (i + 1 < len(self._warp) and to >= self._warp[i + 1][0]):
            raise RuntimeError("Warp marker can't pass its neighbour")
        self._set_warp(self._warp[:i] + [(to, self._warp[i][1])] + self._warp[i + 1:])

    @staticmethod
    def check(path):
        if not os.path.isfile(path):
            raise RuntimeError("Invalid audio file path")


class MidiClip(_ClipBase):
    _next_note_id = [1000]  # Live note IDs are per machine; start high so they never look like ours
    get_data = set_data = None  # not offered on clips
    _watched = ("name",) + CLIP_SETTINGS
    is_audio_clip = False

    def __init__(self, name="Clip", is_midi_clip=True, start_time=0.0, length=4.0):
        _Obj.__init__(self)
        self.name, self.is_midi_clip, self.start_time, self.length = name, is_midi_clip, start_time, length
        self._settings(length)
        self._notes = {}

    def _new_id(self):
        MidiClip._next_note_id[0] += 1
        return MidiClip._next_note_id[0]

    # test helpers (a person editing in Live)
    def add_note(self, pitch, start, duration=0.25, velocity=100.0):
        return self.add_new_notes((MidiNoteSpecification(pitch, start, duration, velocity),))[0]

    def note(self, note_id):
        return self._notes[note_id]

    # Live 11+ notes API
    def get_notes_extended(self, from_pitch, pitch_span, from_time, time_span):
        return [copy.copy(n) for n in self._notes.values()
                if from_pitch <= n.pitch < from_pitch + pitch_span and from_time <= n.start_time < from_time + time_span]

    def add_new_notes(self, specs):
        ids = []
        for s in specs:
            nid = self._new_id()
            self._notes[nid] = MidiNote(nid, s.pitch, s.start_time, s.duration, s.velocity, s.mute,
                                        s.probability, s.velocity_deviation, s.release_velocity)
            ids.append(nid)
        self._notify("notes")
        return ids

    def apply_note_modifications(self, notes):
        for n in notes:
            if n.note_id in self._notes:
                self._notes[n.note_id] = copy.copy(n)
        self._notify("notes")

    def remove_notes_by_id(self, ids):
        for nid in ids:
            self._notes.pop(nid, None)
        self._notify("notes")


class ClipSlot(_Obj):
    _watched = ("has_clip",)

    def __init__(self, clip=None):
        _Obj.__init__(self)
        self.clip = clip
        self.has_clip = clip is not None

    def set_clip(self, clip):
        self.clip = clip
        self.has_clip = clip is not None

    def create_clip(self, length):
        if self.has_clip:
            raise RuntimeError("slot already has a clip")
        self.set_clip(MidiClip("", length=length))

    def create_audio_clip(self, path):
        if self.has_clip or getattr(self, "_midi", True):
            raise RuntimeError("only an empty slot on an audio track can take an audio clip")
        AudioClip.check(path)
        self.set_clip(AudioClip(path))

    def delete_clip(self):
        self.set_clip(None)


class View(object):
    """Track.view / Song.view: what the user has selected."""

    def __init__(self):
        self.selected_device = None
        self.selected_track = None

    def select_device(self, device):
        if self.selected_track is not None:
            self.selected_track.view.selected_device = device


def new_device(name):
    return (SimplerDevice if name == "Simpler" else Device)(name, [DeviceParameter("Device On", 1.0, is_quantized=True),
                         DeviceParameter("A", 0.5), DeviceParameter("B", 0.0)], name.replace(" ", ""))


class Track(_Obj):
    _watched = ("mute", "devices", "arrangement_clips", "name")

    def __init__(self, name="Track", slots=4, midi=True):
        _Obj.__init__(self)
        self.name = name
        self.mute = False
        self.solo = False
        self.has_midi_input = midi
        self.is_foldable = False
        self.view = View()
        self.mixer_device = MixerDevice()
        self.devices = []
        self.clip_slots = [ClipSlot() for _ in range(slots)]
        for slot in self.clip_slots:
            object.__setattr__(slot, "_midi", midi)
        self.arrangement_clips = []

    # Live 12 API
    def insert_device(self, device_name, index):
        if device_name.startswith("VST") or device_name == "Serum":
            raise RuntimeError("only native devices can be inserted")  # as Live 12.3+: no plug-ins
        # a Max type such as "Max Audio Effect" is NOT refused here: like an empty template, it would be created
        device = new_device(device_name)
        self.devices = self.devices[:index] + [device] + self.devices[index:]
        return device

    def delete_device(self, index):
        self.devices = self.devices[:index] + self.devices[index + 1:]

    def create_midi_clip(self, start_time, length):
        clip = MidiClip("", start_time=start_time, length=length)
        self.arrangement_clips = sorted(self.arrangement_clips + [clip], key=lambda c: c.start_time)
        return clip

    def create_audio_clip(self, path, position):
        if self.has_midi_input:
            raise RuntimeError("audio clips go on audio tracks")
        AudioClip.check(path)
        clip = AudioClip(path, position)
        self.arrangement_clips = sorted(self.arrangement_clips + [clip], key=lambda c: c.start_time)
        return clip

    def delete_clip(self, clip):
        self.arrangement_clips = [c for c in self.arrangement_clips if c is not clip]

    def duplicate_clip_to_arrangement(self, clip, start_time):
        if clip.is_audio_clip:  # as long on the timeline as the loop, or the markers if it doesn't loop
            span = clip.loop_end - clip.loop_start if clip.looping else clip.end_marker - clip.start_marker
            copy_ = AudioClip(clip.file_path, start_time, span, clip.name)
            for key in CLIP_SETTINGS + AUDIO_SETTINGS:
                object.__setattr__(copy_, key, getattr(clip, key))
            self.arrangement_clips = sorted(self.arrangement_clips + [copy_], key=lambda c: c.start_time)
            return copy_
        copy_ = MidiClip(clip.name, clip.is_midi_clip, start_time, clip.length)
        for n in clip._notes.values():
            copy_.add_new_notes((MidiNoteSpecification(n.pitch, n.start_time, n.duration, n.velocity),))
        self.arrangement_clips = sorted(self.arrangement_clips + [copy_], key=lambda c: c.start_time)
        return copy_


def old_live(song):
    """Make a song behave like Live 12.1.0: no insert_device or create_midi_clip on its tracks (now or new)."""
    for track in song.tracks:
        track.insert_device = track.create_midi_clip = None
    original = song._insert

    def insert(track, index):
        track.insert_device = track.create_midi_clip = None
        return original(track, index)
    song._insert = insert



class GroupTrack(Track):
    """A group track: like Live's, it refuses any question about Arrangement clips."""

    def __init__(self, name="Group"):
        Track.__init__(self, name, midi=False)
        object.__setattr__(self, "is_foldable", True)
        object.__setattr__(self, "_ready", True)

    @property
    def arrangement_clips(self):
        if self.__dict__.get("_ready"):
            raise RuntimeError("Main, Group and Return Tracks have no arrangement clips")
        return []

    @arrangement_clips.setter
    def arrangement_clips(self, value):
        pass

    def add_arrangement_clips_listener(self, callback):
        raise RuntimeError("Main, Group and Return Tracks have no arrangement clips")

class Song(_Obj):
    _watched = ("tempo", "tracks")

    def __init__(self, tracks=None):
        _Obj.__init__(self)
        self.view = View()
        self.tempo = 120.0
        self.tracks = tracks if tracks is not None else []

    def create_midi_track(self, index=-1):
        return self._insert(Track("%d-MIDI" % (len(self.tracks) + 1)), index)

    def create_audio_track(self, index=-1):
        return self._insert(Track("%d-Audio" % (len(self.tracks) + 1), midi=False), index)

    def _insert(self, track, index):
        index = len(self.tracks) if index < 0 else index
        self.tracks = self.tracks[:index] + [track] + self.tracks[index:]
        return track

    def delete_track(self, index):
        self.tracks = self.tracks[:index] + self.tracks[index + 1:]

    def move_device(self, device, track, index):
        devices = [d for d in track.devices if d is not device]
        track.devices = devices[:index] + [device] + devices[index:]

    def _coerce(self, name, value):
        if name == "tempo":
            return round(min(max(float(value), 20.0), 999.0), 3)  # Live stores tempo with limited precision
        return value


def reload(song):
    """Simulate saving the set and opening it again: all new objects (and new Live note IDs), same content and data."""
    def clip_copy(clip):
        if clip.is_audio_clip:
            return copy.copy(clip)  # shallow is enough: no notes, and a fresh object identity
        new = MidiClip(clip.name, clip.is_midi_clip, clip.start_time, clip.length)
        for n in sorted(clip._notes.values(), key=lambda n: n.note_id):
            new.add_new_notes((MidiNoteSpecification(n.pitch, n.start_time, n.duration, n.velocity, n.mute,
                                                     n.probability, n.velocity_deviation, n.release_velocity),))
        return new

    tracks = []
    for t in song.tracks:
        new = Track(t.name, len(t.clip_slots), t.has_midi_input)
        new.mute = t.mute
        new.mixer_device.volume.value = t.mixer_device.volume.value
        new.mixer_device.panning.value = t.mixer_device.panning.value
        new.devices = [Device(d.name, [DeviceParameter(p.name, p.value, p.min, p.max, p.is_quantized) for p in d.parameters],
                              d.class_name) for d in t.devices]
        for slot, old in zip(new.clip_slots, t.clip_slots):
            slot.set_clip(clip_copy(old.clip) if old.has_clip else None)
        new.arrangement_clips = [clip_copy(c) for c in t.arrangement_clips]
        for key, value in t.__dict__.get("_data", {}).items():
            new.set_data(key, value)
        tracks.append(new)
    fresh = Song(tracks)
    fresh.tempo = song.tempo
    del _pending[:]
    return fresh


def duplicate_track(track):
    """Like Live's Duplicate: a new track with the same content, including its stored data."""
    holder = Song([track])
    holder.tempo = 120.0
    return reload(holder).tracks[0]


class BrowserItem(object):
    def __init__(self, name, children=(), loadable=True):
        self.name, self.children = name, list(children)
        self.is_loadable, self.is_folder = loadable, not loadable


class Browser(object):
    """Live's browser: loading puts the device on the selected track, a moment later (when listeners are delivered)."""

    def __init__(self, app):
        self.app = app
        self.loads = []
        self.instruments = BrowserItem("Instruments", [BrowserItem("Operator"), BrowserItem("Wavetable")], False)
        self.audio_effects = BrowserItem("Audio Effects", [BrowserItem("Auto Filter"), BrowserItem("Reverb"),
                                                           BrowserItem("LFO"),  # Live's own, built with Max for Live
                                                           BrowserItem("Presets", [BrowserItem("Hidden")], False)], False)
        self.midi_effects = BrowserItem("MIDI Effects", [BrowserItem("Arpeggiator")], False)
        self.drums = BrowserItem("Drums", [BrowserItem("Drum Synths", [BrowserItem("DS Kick")], False),
                                           BrowserItem("Kick", [BrowserItem("Kick 808.wav")], False)], False)
        self.plugins = BrowserItem("Plug-Ins", [BrowserItem("VST3", [
            BrowserItem("Xfer Records", [BrowserItem("Serum")], False)], False)], False)
        self.max_for_live = BrowserItem("Max for Live", [BrowserItem("Max Audio Effect"),  # the empty template
                                                         BrowserItem("Mine", [BrowserItem("Wobble.amxd")], False)], False)
        self.never_loads = set()  # names that "fail to load" in a test

    def load_item(self, item):
        song = self.app.document
        target = song.view.selected_track
        anchor = target.view.selected_device if target is not None else None
        self.loads.append((item.name, target, anchor))
        if target is None or item.name in self.never_loads:
            return

        def appear():
            devices = list(target.devices)
            at = devices.index(anchor) + 1 if anchor in devices else len(devices)
            target.devices = devices[:at] + [new_device(item.name)] + devices[at:]
        _pending.append(appear)


class _App(object):
    def __init__(self):
        self.document = Song()
        self.browser = Browser(self)

    def get_document(self):
        return self.document

    def get_major_version(self):
        return 12

    def get_minor_version(self):
        return 1

    def get_bugfix_version(self):
        return 5


class Application(object):
    _app = _App()

    @staticmethod
    def get_application():
        return Application._app
