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
        self.assertEqual(op["params"], [1.0, 0.5, 0.0])
        synth_id = self.did(0, 1)
        self.track.delete_device(1)
        self.assertEqual(self.tick(), [{"op": "device.delete", "id": synth_id}])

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
            {"op": "device.insert", "id": "peer.d1", "track": self.tid(0), "after": None, "name": "Serum",
             "class": "VST3: Serum", "params": []},
            {"op": "track.create", "id": self.tid(1), "kind": "midi", "after": None, "name": "dup"},  # ID exists
            {"op": "clip.create", "id": "peer.c1", "track": self.tid(0), "place": ["nowhere"], "length": 4, "notes": []},
        ])
        self.assertEqual(len(self.applier.issues), 4)
        self.assertEqual(len(self.song.tracks), 2)

    def test_missing_live_api_is_reported_not_crashed(self):
        self.track.create_midi_clip = None  # an older Live
        self.tick([{"op": "clip.create", "id": "peer.c1", "track": self.tid(0), "place": ["arr", 4.0], "length": 4,
                    "name": "", "notes": []}])
        self.assertIn("no create_midi_clip", self.applier.issues[0]["error"])

    def test_edits_to_a_deleted_object_are_ignored(self):
        tid = self.tid(0)
        self.tick([{"op": "track.delete", "id": tid},
                   {"op": "mixer.set", "track": tid, "param": "volume", "value": 0.1},
                   {"op": "track.delete", "id": tid}])  # deleted twice: the second is ignored too
        self.assertEqual((self.applier.missing, self.applier.issues), (2, []))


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
