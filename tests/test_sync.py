"""Phase 2: watching local edits and applying remote ones without echo, against the fake Live.

Live's listeners fire late here (Live.deliver_listeners), so every echo test applies a remote op, lets the late
notifications arrive, and checks that nothing is sent back.
"""

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (os.path.join(ROOT, "tests", "fakelive"), os.path.join(ROOT, "remote_script")):
    if path not in sys.path:
        sys.path.insert(0, path)

import Live  # noqa: E402  (the fake)
import AbleShare  # noqa: E402
from AbleShare.applier import Applier  # noqa: E402
from AbleShare.watcher import Watcher  # noqa: E402


class StepClock(object):
    """Each reading advances 1 ms, so budgets are deterministic."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 0.001
        return self.now


def make_song():
    track = Live.Track("Bass")
    synth = Live.Device("Synth", [Live.DeviceParameter("Device On", 1.0, is_quantized=True),
                                  Live.DeviceParameter("Cutoff", 0.5),
                                  Live.DeviceParameter("Mode", 1.0, 0.0, 3.0, is_quantized=True)])
    track.devices = [synth]
    session = Live.MidiClip("Loop")
    session.add_note(60, 0.0)
    session.add_note(64, 1.0)
    track.clip_slots[0].set_clip(session)
    arrangement = Live.MidiClip("Verse")
    arrangement.add_note(48, 0.0, 1.0)
    track.arrangement_clips = [arrangement]
    return Live.Song([track, Live.Track("Drums")])


class SyncTest(unittest.TestCase):

    def setUp(self):
        Live._pending.clear()
        self.song = make_song()
        self.logs = []
        self.watcher = Watcher(self.song, self.logs.append, "test")
        self.applier = Applier(self.watcher)
        Live.deliver_listeners()  # setup noise
        self.tick()

    # IDs are random now: look them up by position in the model
    def tid(self, t):
        return self.watcher.model.tracks[t].id

    def did(self, t, d):
        return self.watcher.model.tracks[t].devices[d].id

    def cid(self, t, place):
        return next(c.id for c in self.watcher.model.tracks[t].clips if c.place == place)

    @property
    def track(self):
        return self.song.tracks[0]

    def tick(self, remote=None, budget=1.0, ack=True):
        """One update_display: late listeners arrive, local edits are diffed, remote ops applied. Returns ops sent
        (without lseq). ack: acknowledge them at once, like the companion does when there is no session."""
        Live.deliver_listeners()
        self.watcher.process(budget)
        if remote:
            self.applier.add(remote)
        self.applier.run(budget)
        ops, self.watcher.outbox = self.watcher.outbox, []
        if ack and ops:
            self.watcher.ack(ops[-1]["lseq"])
        return [{k: v for k, v in op.items() if k != "lseq"} for op in ops]

    def assert_no_echo(self, remote):
        self.assertEqual(self.tick(remote), [])
        self.assertEqual(self.applier.issues, [])
        for _ in range(3):  # the late listeners for our own writes, then a couple of quiet ticks
            self.assertEqual(self.tick(), [])


class LocalEdits(SyncTest):

    def test_tempo(self):
        self.song.tempo = 128
        self.assertEqual(self.tick(), [{"op": "song.set", "prop": "tempo", "value": 128.0}])
        self.assertEqual(self.tick(), [])

    def test_mute_volume_pan(self):
        self.track.mute = True
        self.track.mixer_device.volume.value = 0.5
        self.track.mixer_device.panning.value = -0.25
        ops = self.tick()
        self.assertIn({"op": "track.set", "track": self.tid(0), "prop": "mute", "value": True}, ops)
        self.assertIn({"op": "mixer.set", "track": self.tid(0), "param": "volume", "value": 0.5}, ops)
        self.assertIn({"op": "mixer.set", "track": self.tid(0), "param": "pan", "value": -0.25}, ops)
        self.assertEqual(len(ops), 3)

    def test_device_parameter(self):
        self.track.devices[0].parameters[1].value = 0.75
        self.assertEqual(self.tick(), [{"op": "param.set", "device": self.did(0, 0), "index": 1, "name": "Cutoff", "value": 0.75}])

    def test_many_changes_to_one_key_in_a_tick_send_one_op(self):
        for v in (0.1, 0.2, 0.3, 0.4):
            self.track.devices[0].parameters[1].value = v
        self.assertEqual(self.tick(), [{"op": "param.set", "device": self.did(0, 0), "index": 1, "name": "Cutoff", "value": 0.4}])

    def test_notes_add_modify_remove_in_session_clip(self):
        clip = self.track.clip_slots[0].clip
        first, second = sorted(n.note_id for n in clip.get_notes_extended(0, 128, 0.0, 100.0))
        clip.add_note(67, 2.0)
        moved = clip.note(first)
        moved.velocity = 80.0
        clip.apply_note_modifications([moved])
        clip.remove_notes_by_id([second])
        [op] = self.tick()
        self.assertEqual(op["op"], "notes.edit")
        self.assertEqual(op["clip"], self.cid(0, ("slot", 0)))
        self.assertEqual([(n["pitch"], n["start"]) for n in op["add"]], [(67, 2.0)])
        self.assertTrue(op["add"][0]["id"].startswith("test."))  # notes a peer creates carry its prefix
        self.assertEqual(op["modify"], [{"id": "N0", "vel": 80.0}])
        self.assertEqual(op["remove"], ["N1"])

    def test_notes_in_arrangement_clip(self):
        self.track.arrangement_clips[0].add_note(50, 4.0)
        [op] = self.tick()
        self.assertEqual((op["clip"], op["add"][0]["pitch"]), (self.cid(0, ("arr", 0.0)), 50))

    def test_macro_driven_and_automated_parameters_are_ignored(self):
        cutoff, mode = self.track.devices[0].parameters[1], self.track.devices[0].parameters[2]
        cutoff.is_enabled = False
        cutoff.value = 0.9
        mode.automation_state = 1
        mode.value = 2.0
        self.assertEqual(self.tick(), [])
        cutoff.is_enabled, mode.automation_state = True, 0
        cutoff.value = 0.1  # a real edit later is still reported
        self.assertEqual(self.tick(), [{"op": "param.set", "device": self.did(0, 0), "index": 1, "name": "Cutoff", "value": 0.1}])

    def test_new_device_is_reported_then_watched(self):
        self.track.devices = self.track.devices + [Live.Device("Delay", [Live.DeviceParameter("Feedback", 0.3)])]
        [op] = self.tick()
        self.assertEqual((op["op"], op["class"], op["params"]), ("device.insert", "Delay", [0.3]))
        self.track.devices[1].parameters[0].value = 0.6
        self.assertEqual(self.tick(), [{"op": "param.set", "device": self.did(0, 1), "index": 0, "name": "Feedback", "value": 0.6}])

    def test_new_clip_is_reported_then_watched(self):
        clip = Live.MidiClip("New")
        self.song.tracks[1].clip_slots[2].set_clip(clip)
        [op] = self.tick()
        self.assertEqual((op["op"], op["place"], op["name"]), ("clip.create", ["slot", 2], "New"))
        clip.add_note(72, 0.0)
        [op] = self.tick()
        self.assertEqual(op["clip"], self.cid(1, ("slot", 2)))

    def test_listeners_are_removed_on_rebuild(self):
        param = self.track.devices[0].parameters[1]
        before = param.listener_count()
        self.track.devices = list(self.track.devices)  # same devices, structure notification
        self.tick()
        self.assertEqual(param.listener_count(), before)


class PluginKnobs(SyncTest):
    """Each PC picks a plug-in's knobs with Configure, so the same knob can sit at another position: knobs go by name."""

    def test_a_knob_at_another_position_here_is_found_by_name(self):
        self.assert_no_echo([{"op": "param.set", "device": self.did(0, 0), "index": 2, "name": "Cutoff", "value": 0.9}])
        self.assertEqual([p.value for p in self.track.devices[0].parameters], [1.0, 0.9, 1.0])  # Mode untouched

    def test_a_knob_this_pc_doesnt_show_is_reported_and_no_other_knob_turns(self):
        self.tick([{"op": "param.set", "device": self.did(0, 0), "index": 1, "name": "Resonance", "value": 0.9}])
        [issue] = self.applier.issues
        self.assertIn("Configure", issue["error"])
        self.assertEqual([p.value for p in self.track.devices[0].parameters], [1.0, 0.5, 1.0])

    def test_a_knob_the_plugin_renamed_after_loading_is_still_found(self):  # seen with Serum: Live says nothing
        self.track.devices[0].parameters[1].name = "A Octave"
        self.assert_no_echo([{"op": "param.set", "device": self.did(0, 0), "index": 0, "name": "A Octave", "value": 0.2}])
        self.assertEqual(self.track.devices[0].parameters[1].value, 0.2)

    def test_knobs_added_with_configure_are_watched_from_then_on(self):
        device = self.track.devices[0]
        device.parameters = list(device.parameters) + [Live.DeviceParameter("Resonance", 0.2)]
        self.assertEqual(self.tick(), [])  # the new knob list is read, not reported as an edit
        device.parameters[3].value = 0.6
        self.assertEqual(self.tick(), [{"op": "param.set", "device": self.did(0, 0), "index": 3, "name": "Resonance",
                                        "value": 0.6}])
        self.assert_no_echo([{"op": "param.set", "device": self.did(0, 0), "index": 9, "name": "Resonance", "value": 0.1}])
        self.assertEqual(device.parameters[3].value, 0.1)

    def test_the_same_knob_conflicts_with_itself_whatever_its_position(self):
        from AbleShare.rules import edit_keys
        here = {"op": "param.set", "device": "d", "index": 1, "name": "Cutoff", "value": 0}
        self.assertEqual(edit_keys(here), edit_keys(dict(here, index=7)))
        self.assertNotEqual(edit_keys(here), edit_keys(dict(here, name="Mode")))


class RemoteEditsDoNotEcho(SyncTest):

    def test_tempo(self):
        self.assert_no_echo([{"op": "song.set", "prop": "tempo", "value": 140}])
        self.assertEqual(self.song.tempo, 140.0)

    def test_tempo_that_live_rounds(self):
        self.assert_no_echo([{"op": "song.set", "prop": "tempo", "value": 128.123456}])
        self.assertEqual(self.song.tempo, 128.123)
        self.assertEqual(self.watcher.model.tempo, 128.123)

    def test_mute_volume_pan(self):
        self.assert_no_echo([{"op": "track.set", "track": self.tid(1), "prop": "mute", "value": True},
                             {"op": "mixer.set", "track": self.tid(1), "param": "volume", "value": 0.3},
                             {"op": "mixer.set", "track": self.tid(1), "param": "pan", "value": 0.5}])
        drums = self.song.tracks[1]
        self.assertEqual((drums.mute, drums.mixer_device.volume.value, drums.mixer_device.panning.value), (True, 0.3, 0.5))

    def test_parameter_including_one_live_snaps(self):
        self.assert_no_echo([{"op": "param.set", "device": self.did(0, 0), "index": 1, "value": 0.25},
                             {"op": "param.set", "device": self.did(0, 0), "index": 2, "value": 1.6}])
        self.assertEqual(self.track.devices[0].parameters[2].value, 2.0)  # quantized

    def test_out_of_range_value_is_clamped_not_echoed(self):
        self.assert_no_echo([{"op": "mixer.set", "track": self.tid(0), "param": "pan", "value": 7}])
        self.assertEqual(self.track.mixer_device.panning.value, 1.0)

    def test_notes(self):
        clip = self.track.clip_slots[0].clip
        self.assert_no_echo([{"op": "notes.edit", "clip": self.cid(0, ("slot", 0)),
                              "add": [{"id": "N9", "pitch": 72, "start": 3.0, "dur": 0.5, "vel": 90.0}],
                              "modify": [{"id": "N0", "pitch": 61}],
                              "remove": ["N1"]}])
        pitches = sorted(n.pitch for n in clip.get_notes_extended(0, 128, 0.0, 100.0))
        self.assertEqual(pitches, [61, 72])

    def test_local_note_after_remote_note_gets_a_fresh_id(self):
        self.assert_no_echo([{"op": "notes.edit", "clip": self.cid(0, ("slot", 0)), "add": [{"id": "N9", "pitch": 72, "start": 3.0, "dur": 0.5}],
                              "modify": [], "remove": []}])
        self.track.clip_slots[0].clip.add_note(40, 5.0)
        [op] = self.tick()
        self.assertTrue(op["add"][0]["id"].startswith("test."))
        self.assertNotEqual(op["add"][0]["id"], "N9")

    def test_arrangement_notes(self):
        self.assert_no_echo([{"op": "notes.edit", "clip": self.cid(0, ("arr", 0.0)), "add": [], "remove": [],
                              "modify": [{"id": "N0", "dur": 2.0, "mute": True}]}])
        note = self.track.arrangement_clips[0].get_notes_extended(0, 128, 0.0, 100.0)[0]
        self.assertEqual((note.duration, note.mute), (2.0, True))


class Safety(SyncTest):

    def test_pending_local_edit_is_sent_and_wins_over_an_incoming_one(self):
        self.song.tempo = 100  # the person's edit; its listener has not been delivered/diffed yet
        Live.deliver_listeners()
        self.applier.add([{"op": "song.set", "prop": "tempo", "value": 150}])
        self.applier.run(1.0)
        self.assertEqual(self.watcher.outbox, [{"op": "song.set", "prop": "tempo", "value": 100.0, "lseq": 1}])
        self.assertEqual(self.song.tempo, 100.0)  # unacknowledged local edit holds the incoming one off
        self.assertEqual(self.applier.skipped, 1)

    def test_bad_ops_are_reported_and_skipped(self):
        ops = self.tick([{"op": "param.set", "device": "T9.D0", "index": 0, "value": 1},
                         {"op": "song.set", "prop": "tempo", "value": "fast"},
                         {"op": "track.set", "track": self.tid(0), "prop": "mute", "value": 1},
                         {"op": "explode"},
                         "not an op",
                         {"op": "notes.edit", "clip": self.cid(0, ("slot", 0)), "add": [{"id": "N5", "pitch": 300, "start": 0, "dur": 1}],
                          "modify": [], "remove": []},
                         {"op": "song.set", "prop": "tempo", "value": 99}])
        self.assertEqual(ops, [])
        self.assertEqual(len(self.applier.issues), 5)
        self.assertEqual(self.applier.missing, 1)  # the edit to a device that doesn't exist is ignored quietly
        self.assertEqual(self.song.tempo, 99.0)  # the good op after the bad ones still applied

    def test_macro_driven_target_is_refused(self):
        self.track.devices[0].parameters[1].is_enabled = False
        self.tick([{"op": "param.set", "device": self.did(0, 0), "index": 1, "value": 0.9}])
        self.assertEqual(len(self.applier.issues), 1)
        self.assertEqual(self.track.devices[0].parameters[1].value, 0.5)

    def test_unreadable_key_does_not_stop_others(self):
        class Unreadable(object):
            is_enabled, automation_state = True, 0

            @property
            def value(self):
                raise RuntimeError("Live refused the read")
        self.track.devices[0].parameters[1] = Unreadable()
        self.watcher.dirty[("param", self.did(0, 0), 1)] = None
        self.track.mute = True
        ops = self.tick()
        self.assertIn({"op": "track.set", "track": self.tid(0), "prop": "mute", "value": True}, ops)
        self.assertEqual(len(self.logs), 1)

    def test_diff_budget_spreads_work_over_ticks(self):
        clock = StepClock()
        self.watcher.clock = clock
        for i in range(2000):
            self.watcher.dirty[("param", self.did(0, 0), 1, i)] = None  # keys with no target: cheap but still work
        rounds = 0
        while self.watcher.dirty:
            left = len(self.watcher.dirty)
            self.watcher.process(0.010)
            self.assertLessEqual(left - len(self.watcher.dirty), 10)  # 10 ms at 1 ms per key
            rounds += 1
        self.assertGreaterEqual(rounds, 200)

    def test_apply_budget_spreads_work_over_ticks(self):
        self.applier.clock = StepClock()
        self.applier.add([{"op": "song.set", "prop": "tempo", "value": 100 + i % 50} for i in range(100)])
        self.applier.run(0.010)
        self.assertGreater(len(self.applier.queue), 80)


class SurfaceSync(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_appdata = os.environ.get("APPDATA")
        os.environ["APPDATA"] = self.tmp.name  # the peer_id file goes here, not in the real AppData
        Live._pending.clear()
        self.song = make_song()
        Live.Application.get_application().document = self.song

    def tearDown(self):
        Live.Application.get_application().document = Live.Song()
        if self.old_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self.old_appdata
        self.tmp.cleanup()

    def test_surface_applies_incoming_ops_and_survives_a_crash(self):
        surface = AbleShare.create_instance(None)
        self.assertTrue(any("watching 2 tracks" in l for l in surface.logged))
        surface.on_message({"type": "ops", "ops": [{"op": "song.set", "prop": "tempo", "value": 133}]})
        surface.update_display()
        self.assertEqual(self.song.tempo, 133.0)
        surface.watcher.process = lambda budget: 1 / 0
        surface.update_display()  # must not raise
        self.assertTrue(any("ZeroDivisionError" in l for l in surface.logged))
        surface.disconnect()
        self.assertEqual(self.song.tracks[0].devices[0].parameters[1].listener_count(), 0)


if __name__ == "__main__":
    unittest.main()
