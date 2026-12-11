"""Phase 3: stable IDs that survive reordering, save and reload, and carry the creating peer's prefix."""

import json
import os
import tempfile
import unittest

import os, sys  # noqa: E401
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_sync import SyncTest  # also puts the fake Live and the Remote Script on sys.path

import Live  # noqa: E402  (the fake)
from AbleShare.ids import peer_id  # noqa: E402
from AbleShare.model import DATA_KEY  # noqa: E402
from AbleShare.watcher import Watcher  # noqa: E402


def ids_of(model):
    return {
        "tracks": [t.id for t in model.tracks],
        "devices": [[d.id for d in t.devices] for t in model.tracks],
        "clips": [sorted((c.place, c.id) for c in t.clips) for t in model.tracks],
    }


class StableIds(SyncTest):

    def test_every_id_carries_the_peer_prefix_and_is_stored_in_the_set(self):
        everything = ids_of(self.watcher.model)
        flat = everything["tracks"] + sum(everything["devices"], []) + [cid for t in everything["clips"] for _, cid in t]
        self.assertTrue(flat and all(i.startswith("test.") for i in flat))
        self.assertEqual(len(flat), len(set(flat)))
        stored = json.loads(self.track.get_data(DATA_KEY, None))
        self.assertEqual(stored["id"], self.tid(0))
        self.assertEqual(stored["devices"][0][0], self.did(0, 0))

    def test_reordering_tracks_keeps_ids(self):
        bass, drums = self.song.tracks
        bass_id, drums_id = self.tid(0), self.tid(1)
        self.song.tracks = [drums, bass]
        self.assertEqual(self.tick(), [{"op": "track.move", "order": [drums_id, bass_id]}])  # nothing else changes
        self.assertEqual([t.id for t in self.watcher.model.tracks], [drums_id, bass_id])
        bass.mute = True  # local edit on the moved track still uses its ID
        self.assertEqual(self.tick(), [{"op": "track.set", "track": bass_id, "prop": "mute", "value": True}])
        self.tick([{"op": "track.set", "track": drums_id, "prop": "mute", "value": True}])  # and remote ops find it
        self.assertTrue(drums.mute)

    def test_inserting_and_reordering_devices_keeps_ids(self):
        synth = self.track.devices[0]
        synth_id = self.did(0, 0)
        eq = Live.Device("EQ", [Live.DeviceParameter("Gain", 0.5)], "Eq8")
        self.track.devices = [eq, synth]  # inserted in front: the synth moves to position 1
        self.tick()
        self.assertEqual(self.did(0, 1), synth_id)
        self.assertNotEqual(self.did(0, 0), synth_id)
        synth.parameters[1].value = 0.9
        self.assertEqual(self.tick(), [{"op": "param.set", "device": synth_id, "index": 1, "name": "Cutoff", "value": 0.9}])
        self.track.devices = [synth, eq]
        self.tick()
        self.assertEqual(self.did(0, 0), synth_id)

    def test_ids_survive_save_and_reload(self):
        self.tick([{"op": "notes.edit", "clip": self.cid(0, ("slot", 0)), "modify": [], "remove": [],
                    "add": [{"id": "other.n1", "pitch": 70, "start": 2.0, "dur": 1.0}]}])
        before = ids_of(self.watcher.model)
        reloaded = Live.reload(self.song)
        watcher = Watcher(reloaded, self.logs.append, "test")
        self.assertEqual(ids_of(watcher.model), before)
        notes = watcher.model.clips_by_id[self.cid(0, ("slot", 0))].notes
        self.assertEqual(sorted(notes), ["N0", "N1", "N2"])  # note IDs are renumbered on reload

    def test_reload_after_moving_tracks(self):
        before = ids_of(self.watcher.model)
        self.song.tracks = list(reversed(self.song.tracks))
        self.tick()
        watcher = Watcher(Live.reload(self.song), self.logs.append, "test")
        self.assertEqual(ids_of(watcher.model)["tracks"], list(reversed(before["tracks"])))

    def test_duplicated_track_gets_fresh_ids(self):
        original = self.track
        copy = Live.duplicate_track(original)
        self.assertEqual(json.loads(copy.get_data(DATA_KEY, None))["id"], self.tid(0))  # Live copies the stored ID
        known = ids_of(self.watcher.model)
        self.song.tracks = [original, copy, self.song.tracks[1]]
        ops = self.tick()
        now = ids_of(self.watcher.model)
        self.assertEqual([op["op"] for op in ops], ["track.create", "device.insert", "clip.create", "clip.create"])
        self.assertEqual(ops[0]["id"], now["tracks"][1])
        self.assertEqual(now["tracks"][0], known["tracks"][0])  # the track we knew keeps its ID
        self.assertNotIn(now["tracks"][1], known["tracks"])
        self.assertFalse(set(now["devices"][1]) & set(now["devices"][0]))
        self.assertEqual(json.loads(copy.get_data(DATA_KEY, None))["id"], now["tracks"][1])  # rewritten in the set

    def test_duplicate_ids_in_a_loaded_set_are_split(self):
        first = self.track
        second = Live.duplicate_track(first)
        watcher = Watcher(Live.Song([first, second]), self.logs.append, "test")
        a, b = watcher.model.tracks
        self.assertEqual(a.id, self.tid(0))
        self.assertNotEqual(b.id, a.id)
        self.assertFalse({d.id for d in a.devices} & {d.id for d in b.devices})

    def test_edit_pending_during_a_rebuild_is_not_lost(self):
        self.track.mixer_device.volume.value = 0.4
        self.track.devices = list(self.track.devices) + [Live.Device("Delay")]
        self.assertIn({"op": "mixer.set", "track": self.tid(0), "param": "volume", "value": 0.4}, self.tick())

    def test_set_is_only_written_when_ids_change(self):
        writes = []
        original = self.track.set_data
        self.track.set_data = lambda key, value: (writes.append(value), original(key, value))
        self.track.mute = True
        self.track.devices = list(self.track.devices)  # structure notification, same devices
        self.tick()
        self.assertEqual(writes, [])
        self.track.devices = list(self.track.devices) + [Live.Device("Delay")]
        self.tick()
        self.assertEqual(len(writes), 1)

    def test_storage_failure_is_logged_once_and_ids_still_work(self):
        def refuse(key, value):
            raise RuntimeError("no storage here")
        for name in ("New", "Newer"):  # new tracks need their IDs written; this Live refuses
            track = Live.Track(name)
            track.set_data = refuse
            self.song.tracks = list(self.song.tracks) + [track]
            self.tick()
        self.assertEqual(sum("could not store IDs" in l for l in self.logs), 1)
        self.assertEqual(len(self.watcher.model.tracks), 4)


class PeerId(unittest.TestCase):

    def test_created_once_then_reused_and_repaired_if_garbled(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "AbleShare", "peer_id")
            first = peer_id(path)
            self.assertRegex(first, r"^[a-z2-9]{4}$")
            self.assertEqual(peer_id(path), first)
            with open(path, "w", encoding="utf-8") as f:
                f.write("not a valid id!")
            self.assertNotEqual(peer_id(path), "not a valid id!")


if __name__ == "__main__":
    unittest.main()
