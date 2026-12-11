"""Phase 5: creating, deleting and renaming tracks, devices and MIDI clips."""

import asyncio
import unittest

import os, sys  # noqa: E401
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_session import Peer, SessionTest, make_song  # noqa: F401  (also sets up sys.path)
from test_sync import SyncTest

import Live  # noqa: E402  (the fake)


def kinds(ops):
    return [op["op"] for op in ops]


class ClipSettings(SyncTest):
    """Clip settings after creation, clips being recorded, and edges dragged in the Arrangement."""

    def setUp(self):
        SyncTest.setUp(self)
        self.clip = self.track.clip_slots[0].clip
        self.slot_id = self.cid(0, ("slot", 0))

    def audio_clip(self, **settings):
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        self.addCleanup(os.remove, path)
        self.song.create_audio_track(-1)
        self.tick()
        slot = self.song.tracks[-1].clip_slots[0]
        slot.create_audio_clip(path)
        for key, value in settings.items():
            object.__setattr__(slot.clip, key, value)
        self.tick()
        return slot.clip, self.watcher.model.tracks[-1].clips[0].id

    def test_a_peers_warped_arrangement_audio_clip_is_built_over_ticks_never_deleting_a_clip_made_that_tick(self):
        _, _ = self.audio_clip()  # an audio track with a clip in slot 0; slot 1 is free for the temporary clip
        track, tid = self.song.tracks[-1], self.watcher.model.tracks[-1].id
        path = track.clip_slots[0].clip.file_path
        seen = set()  # clips that existed at the end of the last tick: Live 12.1 crashed deleting any other

        def guarded(delete, current):
            def wrapped(*args):
                self.assertIn(id(args[0] if args else current()), seen, "deleted in the tick it was made")
                delete(*args)
            return wrapped
        object.__setattr__(track, "delete_clip", guarded(track.delete_clip, None))
        for slot in track.clip_slots:
            object.__setattr__(slot, "delete_clip", guarded(slot.delete_clip, lambda s=slot: s.clip))
        op = {"op": "clip.create", "id": "peer.a1", "track": tid, "place": ["arr", 8.0], "length": 16.0,
              "name": "Loop", "kind": "audio", "file": path, "props": {}}
        for n in range(12):
            self.assertEqual(self.tick([op] if n == 0 else None), [])  # the temporary clip is never reported
            seen = {id(c) for c in track.arrangement_clips} | {id(s.clip) for s in track.clip_slots if s.has_clip}
        self.assertEqual(self.applier.issues, [])
        [clip] = track.arrangement_clips
        self.assertEqual((clip.start_time, clip.end_time, clip.name), (8.0, 24.0, "Loop"))
        self.assertEqual(sum(s.has_clip for s in track.clip_slots), 1)  # the temporary clip is gone
        self.assertIs(self.watcher.model.clips_by_id["peer.a1"].obj, clip)

    def test_a_loop_change_in_live_is_sent(self):
        self.clip.loop_end = 8.0
        self.clip.looping = True
        ops = self.tick()
        self.assertIn({"op": "clip.set", "clip": self.slot_id, "prop": "loop_end", "value": 8.0}, ops)
        self.assertIn({"op": "clip.set", "clip": self.slot_id, "prop": "looping", "value": True}, ops)
        self.assertEqual(self.tick(), [])

    def test_a_peers_setting_is_applied_without_echo(self):
        self.assert_no_echo([{"op": "clip.set", "clip": self.slot_id, "prop": "muted", "value": True},
                             {"op": "clip.set", "clip": self.slot_id, "prop": "end_marker", "value": 2.0}])
        self.assertEqual((self.clip.muted, self.clip.end_marker), (True, 2.0))

    def test_launch_settings_sync_both_ways(self):
        self.clip.launch_mode, self.clip.legato = 2, True
        ops = self.tick()
        self.assertIn({"op": "clip.set", "clip": self.slot_id, "prop": "launch_mode", "value": 2}, ops)
        self.assertIn({"op": "clip.set", "clip": self.slot_id, "prop": "legato", "value": True}, ops)
        self.assert_no_echo([{"op": "clip.set", "clip": self.slot_id, "prop": "launch_quantization", "value": 4},
                             {"op": "clip.set", "clip": self.slot_id, "prop": "velocity_amount", "value": 0.5}])
        self.assertEqual((self.clip.launch_quantization, self.clip.velocity_amount), (4, 0.5))

    def test_bad_settings_are_refused(self):
        self.tick([{"op": "clip.set", "clip": self.slot_id, "prop": "muted", "value": "yes"},
                   {"op": "clip.set", "clip": self.slot_id, "prop": "gain", "value": 0.5},  # a MIDI clip has no gain
                   {"op": "clip.set", "clip": self.slot_id, "prop": "file_path", "value": "C:\\x.wav"}])
        self.assertEqual(len(self.applier.issues), 3)
        self.assertFalse(self.clip.muted)

    def test_audio_settings_are_sent(self):
        clip, cid = self.audio_clip()
        clip.gain, clip.pitch_coarse, clip.warp_mode = 0.8, 5, 4
        ops = self.tick()
        self.assertEqual(sorted((op["prop"], op["value"]) for op in ops),
                         [("gain", 0.8), ("pitch_coarse", 5), ("warp_mode", 4)])

    def test_warp_markers_are_sent_without_lives_tempo_point(self):
        clip, cid = self.audio_clip()
        clip.add_warp_marker(Live.Clip.WarpMarker(sample_time=1.0, beat_time=2.5))
        self.assertEqual(self.tick(), [{"op": "clip.set", "clip": cid, "prop": "warp_markers",
                                        "value": [[0.0, 0.0], [2.5, 1.0]]}])
        self.assertEqual(self.tick(), [])

    def test_a_peers_warp_markers_are_applied_past_neighbours_without_echo(self):
        clip, cid = self.audio_clip()
        for beat, seconds in ((1.0, 0.5), (2.0, 1.0), (3.0, 1.5)):
            clip.add_warp_marker(Live.Clip.WarpMarker(sample_time=seconds, beat_time=beat))
        self.tick()
        # every marker moves later, past where its right neighbour is now; one goes and a new one comes
        wanted = [[0.5, 0.0], [3.2, 0.5], [3.5, 1.5], [4.0, 1.75]]
        self.assert_no_echo([{"op": "clip.set", "clip": cid, "prop": "warp_markers", "value": wanted}])
        self.assertEqual([[m.beat_time, m.sample_time] for m in clip.warp_markers][:-1], wanted)

    def test_bad_warp_markers_are_refused(self):
        clip, cid = self.audio_clip()
        self.tick([{"op": "clip.set", "clip": cid, "prop": "warp_markers", "value": [[1.0, 1.0], [0.5, 2.0]]},
                   {"op": "clip.set", "clip": self.slot_id, "prop": "warp_markers", "value": [[0.0, 0.0]]}])
        self.assertEqual(len(self.applier.issues), 2)  # beats not rising; a MIDI clip has none

    def test_a_new_audio_clip_is_sent_with_its_warp_markers(self):
        self.song.create_audio_track(-1)
        self.tick()
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        self.addCleanup(os.remove, path)
        self.song.tracks[-1].clip_slots[0].create_audio_clip(path)
        ops = self.tick()
        self.assertEqual(kinds(ops), ["clip.create", "clip.set"])
        self.assertEqual((ops[1]["prop"], ops[1]["value"]), ("warp_markers", [[0.0, 0.0]]))

    def test_an_unwarped_clips_markers_moved_by_live_are_not_sent(self):
        clip, cid = self.audio_clip(warping=False)
        clip.end_marker, clip.loop_end = 3.1, 3.1  # Live rescales them itself after a tempo change
        self.assertEqual(self.tick(), [])
        clip.warping = True  # a person switching Warp on is an edit
        self.assertEqual(self.tick(), [{"op": "clip.set", "clip": cid, "prop": "warping", "value": True}])

    def test_a_clip_being_recorded_is_sent_once_recording_stops(self):
        slot = self.track.clip_slots[1]
        slot.create_clip(63072000.0)  # what Live reports while it doesn't know the length yet
        object.__setattr__(slot.clip, "is_recording", True)
        self.assertEqual((self.tick(), self.tick()), ([], []))
        object.__setattr__(slot.clip, "length", 8.0)
        slot.clip.add_note(60, 0.0)
        object.__setattr__(slot.clip, "is_recording", False)  # Live says nothing when recording stops
        [op] = self.tick()
        self.assertEqual((op["op"], op["length"], len(op["notes"])), ("clip.create", 8.0, 1))

    def test_overdubbing_into_a_known_clip_does_not_delete_it(self):
        object.__setattr__(self.clip, "is_recording", True)
        self.track.clip_slots[1].create_clip(4.0)  # something else changes on the track meanwhile
        ops = self.tick()
        self.assertEqual(kinds(ops), ["clip.create"])
        object.__setattr__(self.clip, "is_recording", False)
        self.clip.add_note(72, 2.0)
        self.assertEqual(kinds(self.tick() + self.tick()), ["notes.edit"])

    def test_dragging_an_arrangement_clips_edge_sends_it_once_when_done_with_its_timeline_length(self):
        verse = self.track.arrangement_clips[0]
        old_id = self.cid(0, ("arr", 0.0))
        for end in (3.5, 3.0, 2.5, 2.0):  # the right edge dragged in: Live reports it many times a second
            object.__setattr__(verse, "timeline", end)  # same Live clip; its loop (`length`) stays 4 beats
            verse._notify("end_time")
            self.assertEqual(self.tick(), [])  # nothing while the edge is moving
        ops = []
        for _ in range(6):
            ops += self.tick()
        self.assertEqual(kinds(ops), ["clip.delete", "clip.create"])
        self.assertEqual((ops[0]["id"], ops[1]["length"]), (old_id, 2.0))


    def unwarped_hits(self):
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        self.addCleanup(os.remove, path)
        self.song.create_audio_track(-1)
        self.tick()
        track, hits = self.song.tracks[-1], []
        for start in (8.0, 16.0):  # e.g. two kick hits, unwarped: they play for a fixed time
            clip = track.create_audio_clip(path, start)
            object.__setattr__(clip, "warping", False)
            object.__setattr__(clip, "timeline", 0.5)
            hits.append(clip)
        self.tick()
        self.tick()
        return hits

    def ticks(self, n, remote=None):
        ops = self.tick(remote)
        for _ in range(n - 1):
            ops += self.tick()
        return ops

    def test_a_tempo_drag_does_not_resend_unwarped_clips_but_a_real_trim_does(self):
        hits = self.unwarped_hits()
        for tempo, length in ((130.0, 0.55), (150.0, 0.62), (240.0, 1.0)):  # a drag: Live updates the lengths a tick
            self.song.tempo = tempo                                          # after the tempo, by its own rounding
            self.tick()
            for clip in hits:
                object.__setattr__(clip, "timeline", length)
                clip._notify("end_time")
        self.assertEqual(kinds(self.ticks(10)), [])  # just the tempo went out above: friends' Lives rescale their own
        self.ticks(20)  # well after the tempo change, someone really trims one
        object.__setattr__(hits[0], "timeline", 0.75)
        hits[0]._notify("end_time")
        ops = self.ticks(8)
        self.assertEqual(kinds(ops), ["clip.delete", "clip.create"])
        self.assertEqual(ops[1]["length"], 0.75)

    def test_playing_tempo_automation_is_not_sent_and_does_not_hide_trims(self):
        import types
        hits = self.unwarped_hits()
        tempo_param = types.SimpleNamespace(is_enabled=True, automation_state=1)  # 1: automation playing
        object.__setattr__(self.song, "master_track",
                           types.SimpleNamespace(mixer_device=types.SimpleNamespace(song_tempo=tempo_param)))
        self.song.tempo = self.song.tempo + 3  # the automation moves the tempo...
        self.assertEqual(self.ticks(2), [])    # ...which every Live plays itself
        object.__setattr__(hits[0], "timeline", 0.75)  # a real trim right after
        hits[0]._notify("end_time")
        self.assertEqual(kinds(self.ticks(8)), ["clip.delete", "clip.create"])

    def test_a_peers_tempo_change_does_not_send_my_rescaled_unwarped_clips_back(self):
        hits = self.unwarped_hits()
        self.tick([{"op": "song.set", "prop": "tempo", "value": self.song.tempo * 2}])
        for clip in hits:
            object.__setattr__(clip, "timeline", 1.0)
            clip._notify("end_time")
        self.assertEqual(self.ticks(10), [])


class SimplerSamples(SyncTest):
    """A Simpler's sample travels like an audio clip's file: a device.set of prop sample, after the insert."""

    def wav(self):
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        self.addCleanup(os.remove, path)
        return path

    def test_a_simpler_with_a_sample_is_sent_with_it_and_a_new_sample_too(self):
        first, second = self.wav(), self.wav()
        self.track.insert_device("Simpler", 1)
        self.track.devices[1].replace_sample(first)
        ops = self.tick()
        did = self.did(0, 1)
        self.assertEqual(kinds(ops), ["device.insert", "device.set"])
        self.assertEqual(ops[1], {"op": "device.set", "device": did, "prop": "sample", "file": first})
        self.track.devices[1].replace_sample(second)
        self.assertEqual(self.tick(), [{"op": "device.set", "device": did, "prop": "sample", "file": second}])

    def test_a_peers_sample_waits_for_its_file_then_loads_without_echo(self):
        self.track.insert_device("Simpler", 1)
        self.tick()
        did, path = self.did(0, 1), self.wav()
        os.remove(path)
        self.tick([{"op": "device.set", "device": did, "prop": "sample", "file": path}])
        self.assertIsNone(self.track.devices[1].sample)  # still on its way
        open(path, "wb").close()
        for _ in range(6):
            self.assertEqual(self.tick(), [])
        self.assertEqual((self.track.devices[1].sample.file_path, self.applier.issues), (path, []))

    def test_a_sample_for_a_device_that_isnt_simpler_is_refused(self):
        self.tick([{"op": "device.set", "device": self.did(0, 0), "prop": "sample", "file": self.wav()}])
        self.assertIn("Unsupported", self.applier.issues[0]["error"])

    def test_the_bridge_shares_a_samples_file(self):
        from companion.bridge import carries_file
        self.assertTrue(carries_file({"op": "device.set", "prop": "sample", "file": "C:\\a.wav"}))
        self.assertFalse(carries_file({"op": "device.set", "prop": "name", "value": "x"}))


class Moves(SyncTest):
    """Reordering devices on a track syncs; reordering tracks can't be done by a script, so it is explained."""

    def setUp(self):
        SyncTest.setUp(self)
        self.track.insert_device("Auto Filter", 1)
        self.tick()
        self.synth, self.filter = self.track.devices
        self.synth_id, self.filter_id = self.did(0, 0), self.did(0, 1)

    def names(self):
        return [d.name for d in self.track.devices]

    def test_moving_a_device_in_live_sends_the_new_order(self):
        self.song.move_device(self.filter, self.track, 0)
        self.assertEqual(self.tick(), [{"op": "device.move", "track": self.tid(0), "order": [self.filter_id, self.synth_id]}])
        self.assertEqual((self.tick(), self.tick()), ([], []))

    def test_a_peers_move_is_applied_without_echo(self):
        self.assert_no_echo([{"op": "device.move", "track": self.tid(0), "order": [self.filter_id, self.synth_id]}])
        self.assertEqual(self.names(), ["Auto Filter", "Synth"])
        self.assertEqual((self.did(0, 0), self.did(0, 1)), (self.filter_id, self.synth_id))  # IDs move with them

    def test_unknown_devices_in_the_order_are_skipped(self):
        self.assert_no_echo([{"op": "device.move", "track": self.tid(0), "order": ["gone.x", self.filter_id, self.synth_id]}])
        self.assertEqual(self.names(), ["Auto Filter", "Synth"])

    def test_a_device_i_just_added_is_sent_and_stays_after(self):
        self.track.insert_device("Reverb", 2)  # not read yet when the peer's order arrives
        ops = self.tick([{"op": "device.move", "track": self.tid(0), "order": [self.filter_id, self.synth_id]}])
        self.assertEqual(kinds(ops), ["device.insert"])
        self.assertEqual(self.names(), ["Auto Filter", "Synth", "Reverb"])
        self.assertEqual(self.tick(), [])

    def test_my_unconfirmed_reorder_wins(self):
        self.song.move_device(self.filter, self.track, 0)  # mine: Auto Filter first
        ops = self.tick([{"op": "device.move", "track": self.tid(0), "order": [self.synth_id, self.filter_id]}])
        self.assertEqual(kinds(ops), ["device.move"])
        self.assertEqual((self.names(), self.applier.skipped), (["Auto Filter", "Synth"], 1))

    def test_a_move_live_refuses_is_explained_and_the_real_order_sent(self):
        self.track.insert_device("Reverb", 2)
        self.tick()
        reverb_id = self.did(0, 2)
        real = self.song.move_device

        def like_live(device, track, index):  # the instrument stays first: an effect moves as far as it may, then refuses
            if device is self.synth and index > 0:
                raise RuntimeError("Couldn't move device.")
            if device is not self.synth and index == 0:
                real(device, track, 1)
                raise RuntimeError("Couldn't move device.")
            real(device, track, index)
        self.song.move_device = like_live
        ops = self.tick([{"op": "device.move", "track": self.tid(0), "order": [reverb_id, self.synth_id, self.filter_id]}])
        self.assertEqual(self.names(), ["Synth", "Reverb", "Auto Filter"])  # the rest of the order was still applied
        self.assertEqual(ops, [{"op": "device.move", "track": self.tid(0), "order": [self.synth_id, reverb_id, self.filter_id]}])
        self.assertIn("Live wouldn't move Reverb, Synth there", self.applier.issues[0]["error"])
        self.assertEqual(self.tick(), [])

    def test_a_bad_order_is_reported(self):
        self.tick([{"op": "device.move", "track": self.tid(0), "order": "nope"}])
        self.assertIn("order must be a list", self.applier.issues[0]["error"])

    def test_track_moves_are_sent_and_explained_not_applied(self):
        bass, drums = self.song.tracks
        bass_id, drums_id = self.tid(0), self.tid(1)
        self.tick([{"op": "track.move", "order": [drums_id, bass_id]}])
        self.assertEqual(list(self.song.tracks), [bass, drums])
        self.assertIn("drag the tracks into this order: Drums, Bass", self.applier.issues[0]["error"])


class LocalStructure(SyncTest):
    """Structural edits made in Live become ops."""

    def test_new_track(self):
        self.song.create_midi_track(1)
        [op] = self.tick()
        self.assertEqual((op["op"], op["kind"], op["after"]), ("track.create", "midi", self.tid(0)))
        self.assertEqual(op["id"], self.tid(1))
        self.assertTrue(op["id"].startswith("test."))

    def test_new_track_at_the_top_and_audio(self):
        self.song.create_audio_track(0)
        [op] = self.tick()
        self.assertEqual((op["kind"], op["after"]), ("audio", None))

    def test_deleted_track_sends_only_the_track(self):
        tid = self.tid(0)
        self.song.delete_track(0)
        self.assertEqual(self.tick(), [{"op": "track.delete", "id": tid}])

    def test_renames(self):
        self.track.name = "Sub Bass"
        self.track.devices[0].name = "Wobble"
        self.track.clip_slots[0].clip.name = "Drop"
        ops = self.tick()
        self.assertIn({"op": "track.set", "track": self.tid(0), "prop": "name", "value": "Sub Bass"}, ops)
        self.assertIn({"op": "device.set", "device": self.did(0, 0), "prop": "name", "value": "Wobble"}, ops)
        self.assertIn({"op": "clip.set", "clip": self.cid(0, ("slot", 0)), "prop": "name", "value": "Drop"}, ops)

    def test_device_insert_and_delete(self):
        self.track.insert_device("Auto Filter", 0)
        [op] = self.tick()
        self.assertEqual((op["op"], op["class"], op["after"], op["track"]), ("device.insert", "Auto Filter", None, self.tid(0)))
        self.assertEqual((op["params"], op["source"]), ([1.0, 0.5, 0.0], "native"))
        synth_id = self.did(0, 1)
        self.track.delete_device(1)
        self.assertEqual(self.tick(), [{"op": "device.delete", "id": synth_id}])

    def test_device_source_comes_from_lives_class_name(self):
        from AbleShare.watcher import device_source
        self.assertEqual([device_source(c) for c in ("PluginDevice", "AuPluginDevice", "MxDeviceAudioEffect",
                                                     "MxDeviceInstrument", "AutoFilter", "OriginalSimpler")],
                         ["plugin", "plugin", "max", "max", "native", "native"])

    def test_arrangement_clip_with_notes(self):
        clip = self.track.create_midi_clip(8.0, 4.0)
        clip.name = "Fill"
        clip.add_note(62, 0.5)
        [op] = self.tick()
        self.assertEqual((op["op"], op["place"], op["length"], op["name"]), ("clip.create", ["arr", 8.0], 4.0, "Fill"))
        self.assertEqual([(n["pitch"], n["start"]) for n in op["notes"]], [(62, 0.5)])
        self.track.delete_clip(clip)
        self.assertEqual(kinds(self.tick()), ["clip.delete"])


class RemoteStructure(SyncTest):
    """Structural ops from a peer are applied with the peer's IDs and never echoed."""

    def test_build_a_track_from_ops(self):
        self.assert_no_echo([
            {"op": "track.create", "id": "peer.t1", "kind": "midi", "after": self.tid(0), "name": "Keys"},
            {"op": "device.insert", "id": "peer.d1", "track": "peer.t1", "after": None, "name": "Pad",
             "class": "Operator", "params": [1.0, 0.8, 0.25]},
            {"op": "clip.create", "id": "peer.c1", "track": "peer.t1", "place": ["slot", 1], "length": 8.0,
             "name": "Chords", "notes": [{"id": "N0", "pitch": 60, "start": 0, "dur": 2},
                                         {"id": "peer.n9", "pitch": 64, "start": 0, "dur": 2, "vel": 90.0}]},
            {"op": "clip.create", "id": "peer.c2", "track": "peer.t1", "place": ["arr", 16.0], "length": 4.0,
             "name": "", "notes": []},
        ])
        keys = self.song.tracks[1]
        self.assertEqual((keys.name, keys.has_midi_input), ("Keys", True))
        self.assertEqual(keys.devices[0].name, "Pad")
        self.assertEqual([p.value for p in keys.devices[0].parameters], [1.0, 0.8, 0.25])
        clip = keys.clip_slots[1].clip
        self.assertEqual((clip.name, clip.length), ("Chords", 8.0))
        self.assertEqual(sorted((n.pitch, n.velocity) for n in clip._notes.values()), [(60, 100.0), (64, 90.0)])
        self.assertEqual(keys.arrangement_clips[0].start_time, 16.0)
        model = self.watcher.model
        self.assertEqual(model.tracks[1].id, "peer.t1")
        self.assertIn("peer.d1", model.devices_by_id)
        self.assertEqual(sorted(model.clips_by_id["peer.c1"].notes), ["N0", "peer.n9"])  # the sender's note IDs
        # and the new objects are watched like any other
        clip.add_note(67, 4.0)
        self.assertEqual(self.tick()[0]["clip"], "peer.c1")

    def test_deletes_and_renames(self):
        self.assert_no_echo([
            {"op": "clip.delete", "id": self.cid(0, ("slot", 0))},
            {"op": "clip.delete", "id": self.cid(0, ("arr", 0.0))},
            {"op": "device.delete", "id": self.did(0, 0)},
            {"op": "track.set", "track": self.tid(1), "prop": "name", "value": "Percussion"},
            {"op": "track.delete", "id": self.tid(0)},
        ])
        self.assertEqual([t.name for t in self.song.tracks], ["Percussion"])

    def test_create_after_a_missing_track_goes_to_the_end(self):
        self.assert_no_echo([{"op": "track.create", "id": "peer.t1", "kind": "audio", "after": "gone.x", "name": "Vox"}])
        self.assertEqual(self.song.tracks[-1].name, "Vox")
        self.assertFalse(self.song.tracks[-1].has_midi_input)

    def test_clip_into_an_occupied_slot_takes_the_next_free_one(self):
        self.assert_no_echo([{"op": "clip.create", "id": "peer.c1", "track": self.tid(0), "place": ["slot", 0],
                              "length": 4.0, "name": "Mine too", "notes": []}])
        self.assertEqual(self.track.clip_slots[1].clip.name, "Mine too")

    def test_unsupported_and_bad_creates_are_reported(self):
        self.tick([
            {"op": "track.create", "id": "peer.g1", "kind": "group", "after": None, "name": "Drums"},
            {"op": "track.create", "id": self.tid(1), "kind": "midi", "after": None, "name": "dup"},  # ID exists
            {"op": "clip.create", "id": "peer.c1", "track": self.tid(0), "place": ["nowhere"], "length": 4, "notes": []},
        ])
        self.assertEqual(len(self.applier.issues), 3)
        self.assertEqual(len(self.song.tracks), 2)

    def test_plugins_fall_back_to_the_browser(self):  # Live 12.3+'s insert_device takes only Live's own devices
        self.applier.app = app = Live._App()
        app.document = self.song
        self.tick([{"op": "device.insert", "id": "peer.d1", "track": self.tid(0), "after": None, "name": "Serum",
                    "class": "Serum", "params": []}])
        for _ in range(12):
            self.tick()
        self.assertEqual((app.browser.loads[0][0], self.applier.issues), ("Serum", []))
        self.assertEqual(self.did(0, 0), "peer.d1")  # first in the chain, as asked (this Live has move_device)

    def test_a_new_devices_knobs_are_set_by_name(self):  # the sender's knob order can differ from this PC's
        self.tick([{"op": "device.insert", "id": "peer.d1", "track": self.tid(0), "after": None, "name": "Auto Filter",
                    "class": "Auto Filter", "source": "native", "params": [1.0, 0.3, 0.7, 0.4],
                    "names": ["Device On", "B", "A", "Not here"]}])
        for _ in range(3):
            self.tick()
        new = self.track.devices[0]
        self.assertEqual([(p.name, p.value) for p in new.parameters], [("Device On", 1.0), ("A", 0.7), ("B", 0.3)])
        self.assertEqual(self.applier.issues, [])

    def test_max_devices_never_go_to_insert_device(self):  # it would make the empty "Max Audio Effect" template
        self.applier.app = app = Live._App()
        app.document = self.song
        self.tick([{"op": "device.insert", "id": "peer.d1", "track": self.tid(0), "after": None, "name": "LFO",
                    "class": "Max Audio Effect", "source": "max", "params": []}])
        for _ in range(12):
            self.tick()
        self.assertEqual([l[0] for l in app.browser.loads], ["LFO"])
        self.assertNotIn("Max Audio Effect", [d.name for d in self.track.devices])

    def test_missing_live_api_is_reported_not_crashed(self):
        self.track.create_midi_clip = self.track.duplicate_clip_to_arrangement = None  # a very old Live
        self.tick([{"op": "clip.create", "id": "peer.c1", "track": self.tid(0), "place": ["arr", 4.0], "length": 4,
                    "name": "", "notes": []}])
        self.assertIn("no duplicate_clip_to_arrangement", self.applier.issues[0]["error"])
        self.assertFalse(self.track.clip_slots[1].has_clip)  # the temporary Session clip was removed

    def test_edits_to_a_deleted_object_are_ignored(self):
        tid = self.tid(0)
        self.tick([{"op": "track.delete", "id": tid},
                   {"op": "mixer.set", "track": tid, "param": "volume", "value": 0.1},
                   {"op": "track.delete", "id": tid}])  # deleted twice: the second is ignored too
        self.assertEqual((self.applier.missing, self.applier.issues), (2, []))

    def test_edits_for_an_unknown_target_are_logged_once_each(self):
        sweep = [{"op": "mixer.set", "track": "stale.id", "param": "volume", "value": v / 10} for v in range(5)]
        self.tick(sweep + [{"op": "clip.set", "clip": "gone.clip", "prop": "muted", "value": True}])
        ignored = [l for l in self.logs if l.startswith("ignored ")]
        self.assertEqual(ignored, ["ignored mixer.set: no track 'stale.id'", "ignored clip.set: no clip 'gone.clip'"])
        self.assertEqual(self.applier.missing, 6)


class OldLive(SyncTest):
    """Live 12.1.0: no insert_device (devices load through the browser) and no create_midi_clip."""

    def setUp(self):
        SyncTest.setUp(self)
        Live.old_live(self.song)
        self.app = Live._App()
        self.app.document = self.song
        self.applier.app = self.app
        self.song.view.selected_track = self.song.tracks[1]  # the user is looking at Drums

    def insert(self, **extra):
        op = {"op": "device.insert", "id": "peer.d1", "track": self.tid(0), "after": self.did(0, 0), "name": "Sweep",
              "class": "Auto Filter", "params": [1.0, 0.7, 0.2]}
        op.update(extra)
        return op

    def test_device_loads_through_the_browser_without_echo(self):
        self.assertEqual(self.tick([self.insert()]), [])
        self.assertEqual(len(self.applier.parked), 1)
        self.assertEqual(self.app.browser.loads, [])  # first tick: found in the browser, not loaded yet
        self.assertEqual(self.tick(), [])
        self.assertEqual(len(self.applier.parked), 1)          # waiting for Live to load it
        self.assertIs(self.song.view.selected_track, self.song.tracks[1])  # selection put back at once
        self.assertEqual(self.app.browser.loads[0][:2], ("Auto Filter", self.track))
        self.assertTrue(any("browser: loading Auto Filter" in l for l in self.logs))
        for _ in range(4):
            self.assertEqual(self.tick(), [])                   # appears, gets the peer's ID, never echoed
        device = self.track.devices[1]
        self.assertEqual((device.name, [p.value for p in device.parameters]), ("Sweep", [1.0, 0.7, 0.2]))
        self.assertEqual(self.did(0, 1), "peer.d1")
        self.assertEqual((self.applier.parked, self.applier.issues, self.watcher.model.claims[self.tid(0)]), ([], [], []))

    def test_edits_to_a_loading_device_wait_for_it(self):
        self.tick([self.insert(), {"op": "param.set", "device": "peer.d1", "index": 1, "value": 0.33},
                   {"op": "song.set", "prop": "tempo", "value": 101}])
        self.assertEqual(self.song.tempo, 101.0)               # other ops didn't wait
        self.assertEqual(len(self.applier.held), 1)
        for _ in range(4):
            self.tick()
        self.assertEqual(self.track.devices[1].parameters[1].value, 0.33)
        self.assertEqual(self.applier.missing, 0)

    def test_device_lands_in_its_position(self):
        self.tick([self.insert(after=None)])  # should go first, but the browser loads it after the synth
        for _ in range(3):
            self.tick()
        self.assertEqual(self.did(0, 0), "peer.d1")

    def load(self, **extra):
        self.tick([self.insert(**extra)])
        for _ in range(12):
            self.tick()

    def test_plugins_load_from_their_folder_one_folder_per_tick(self):
        self.tick([self.insert(**{"class": "Serum", "name": "Serum"})])
        ticks = 1
        while not self.app.browser.loads and ticks < 20:
            self.tick()
            ticks += 1
        looked = [l.split("looking in ")[1] for l in self.logs if "looking in" in l]
        self.assertEqual(looked, ["audio_effects", "instruments", "midi_effects", "drums", "drums/Drum Synths",
                                  "drums/Kick", "plugins", "plugins/VST3", "plugins/VST3/Xfer Records"])  # no "source"
        self.assertEqual(ticks, len(looked) + 1)  # one folder per tick, then the load on a tick of its own
        for _ in range(4):
            self.tick()
        self.assertEqual((self.track.devices[1].name, self.did(0, 1), self.applier.issues), ("Serum", "peer.d1", []))

    def max_device(self, name, **extra):
        return dict({"class": "Max Audio Effect", "name": name, "source": "max"}, **extra)

    def test_max_for_live_devices_are_found_by_name_never_as_the_empty_template(self):
        self.load(**self.max_device("Wobble"))
        self.assertEqual([l[0] for l in self.app.browser.loads], ["Wobble.amxd"])
        self.assertEqual((self.track.devices[1].name, self.applier.issues), ("Wobble", []))

    def test_a_missing_max_device_is_reported_not_replaced_by_the_template(self):
        self.load(**self.max_device("Nope"))
        self.assertEqual(self.app.browser.loads, [])
        self.assertIn("Nope is not installed", self.applier.issues[0]["error"])

    def test_lives_own_max_devices_come_from_lives_sections(self):
        self.load(**self.max_device("LFO"))
        self.load(id="peer.d2", **self.max_device("DS Kick", **{"class": "Max Instrument"}))
        self.assertEqual([l[0] for l in self.app.browser.loads], ["LFO", "DS Kick"])
        self.assertFalse(any("Kick 808" in l or "drums/Kick/" in l for l in self.logs))  # samples aren't searched

    def test_an_older_peers_op_never_matches_a_max_type(self):
        self.load(**{"class": "Max Audio Effect", "name": "Wobble"})  # no "source"
        self.assertEqual([l[0] for l in self.app.browser.loads], ["Wobble.amxd"])

    def test_plugins_search_only_the_plug_in_folders(self):
        self.load(**{"class": "Serum", "name": "Serum", "source": "plugin"})
        looked = [l.split("looking in ")[1] for l in self.logs if "looking in" in l]
        self.assertEqual(looked, ["plugins", "plugins/VST3", "plugins/VST3/Xfer Records"])

    def test_presets_inside_live_device_folders_are_not_searched(self):
        self.load(**{"class": "Hidden", "name": ""})  # exists only inside a subfolder of Audio Effects
        self.assertEqual(len(self.applier.issues), 1)
        self.assertFalse(any("audio_effects/" in l for l in self.logs))

    def test_a_search_is_done_once(self):
        self.load(**{"class": "Serum", "name": "Serum"})
        self.load(id="peer.d2", **{"class": "Serum", "name": "Serum"})
        self.assertEqual(sum("looking in plugins/VST3/Xfer Records" in l for l in self.logs), 1)
        self.assertEqual(len(self.app.browser.loads), 2)

    def test_missing_or_failed_loads_are_reported(self):
        self.app.browser.never_loads.add("Reverb")
        self.tick([self.insert(**{"class": "Nonexistent"}), self.insert(id="peer.d2", **{"class": "Reverb"})])
        for _ in range(60):
            self.tick()
        errors = [i["error"] for i in self.applier.issues]
        self.assertTrue(any("is not installed on this computer" in e for e in errors))
        self.assertTrue(any("did not load" in e for e in errors))
        self.assertEqual(self.applier.parked, [])

    def test_arrangement_clip_through_a_temporary_session_clip(self):
        self.assert_no_echo([{"op": "clip.create", "id": "peer.c1", "track": self.tid(0), "place": ["arr", 32.0],
                              "length": 4.0, "name": "Outro", "notes": [{"id": "peer.n1", "pitch": 50, "start": 1, "dur": 1}]}])
        clip = self.track.arrangement_clips[-1]
        self.assertEqual((clip.start_time, clip.name, [n.pitch for n in clip._notes.values()]), (32.0, "Outro", [50]))
        self.assertEqual(sum(s.has_clip for s in self.track.clip_slots), 1)  # only the clip that was there before
        self.assertEqual(list(self.watcher.model.clips_by_id["peer.c1"].notes), ["peer.n1"])

    def test_arrangement_clip_needs_a_free_slot(self):
        for slot in self.track.clip_slots:
            if not slot.has_clip:
                slot.create_clip(1.0)
        self.tick()
        self.tick([{"op": "clip.create", "id": "peer.c1", "track": self.tid(0), "place": ["arr", 32.0], "length": 4.0,
                    "name": "", "notes": []}])
        self.assertIn("free Session slot", self.applier.issues[0]["error"])


class GroupTracks(unittest.TestCase):
    """A set with a group track (Live refuses to list a group's Arrangement clips): it must still be watched."""

    def test_a_set_with_a_group_track_is_watched_and_edits_are_sent(self):
        from AbleShare.watcher import Watcher
        Live._pending.clear()
        song = make_song()
        group = Live.GroupTrack("Drums")
        song.tracks = [group] + song.tracks
        watcher = Watcher(song, lambda text: None, "test")
        Live.deliver_listeners()
        watcher.process(1.0)
        watcher.outbox = []
        self.assertEqual(watcher.model.tracks[0].kind, "group")
        group.mute = True
        song.tracks[1].mute = True
        Live.deliver_listeners()
        watcher.process(1.0)
        ops = [(op["op"], op["track"], op["value"]) for op in watcher.outbox]
        self.assertEqual(ops, [("track.set", watcher.model.tracks[0].id, True),
                               ("track.set", watcher.model.tracks[1].id, True)])


class TwoPeers(SessionTest):

    async def asyncSetUp(self):
        await SessionTest.asyncSetUp(self)
        await self.connect(self.guest)

    def ids(self, peer):
        return [(t.id, [d.id for d in t.devices], sorted(c.id for c in t.clips)) for t in peer.watcher.model.tracks]

    async def test_guest_builds_a_track_and_host_gets_the_same(self):
        song = self.guest.song
        track = song.create_midi_track(1)
        track.name = "Lead"
        await self.settle()
        device = track.insert_device("Operator", 0)
        device.parameters[1].value = 0.9
        track.clip_slots[2].create_clip(4.0)
        track.clip_slots[2].clip.add_note(72, 1.0)
        await self.settle()
        host_track = self.host.song.tracks[1]
        self.assertEqual(host_track.name, "Lead")
        self.assertEqual(host_track.devices[0].parameters[1].value, 0.9)
        self.assertEqual([n.pitch for n in host_track.clip_slots[2].clip._notes.values()], [72])
        self.assertEqual(self.ids(self.host), self.ids(self.guest))
        self.assertEqual(self.host.applier.issues, [])

    async def test_duplicated_track_arrives_with_its_content(self):
        song = self.host.song
        song.tracks = song.tracks + [Live.duplicate_track(song.tracks[0])]
        await self.settle()
        copy = self.guest.song.tracks[1]
        self.assertEqual([d.class_name for d in copy.devices], ["Synth".replace(" ", "")])
        self.assertEqual(sorted(n.pitch for n in copy.clip_slots[0].clip._notes.values()), [60, 64])
        self.assertEqual(self.ids(self.host), self.ids(self.guest))

    async def test_both_create_tracks_at_once(self):
        self.host.song.create_midi_track(1).name = "Host's"
        self.guest.song.create_audio_track(1).name = "Guest's"
        self.host.tick()
        self.guest.tick()
        await self.settle()
        names = lambda peer: sorted(t.name for t in peer.song.tracks)  # noqa: E731
        self.assertEqual(names(self.host), ["Bass", "Guest's", "Host's"])
        self.assertEqual(names(self.guest), names(self.host))
        self.assertEqual(sorted(self.ids(self.host)), sorted(self.ids(self.guest)))

    async def test_delete_beats_a_simultaneous_edit(self):
        self.guest.song.tracks[0].mixer_device.volume.value = 0.2
        self.host.song.delete_track(0)
        self.host.tick()
        self.guest.tick()
        await self.settle()
        self.assertEqual((len(self.host.song.tracks), len(self.guest.song.tracks)), (0, 0))
        self.assertEqual((self.host.applier.issues, self.guest.applier.issues), ([], []))

    async def test_both_delete_the_same_track(self):
        self.host.song.delete_track(0)
        self.guest.song.delete_track(0)
        self.host.tick()
        self.guest.tick()
        await self.settle()
        self.assertEqual((len(self.host.song.tracks), len(self.guest.song.tracks)), (0, 0))
        self.assertEqual((self.host.applier.issues, self.guest.applier.issues), ([], []))


if __name__ == "__main__":
    unittest.main()
