"""The test guest tool: command parsing, fight/mirror replies and round-trip reporting."""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from companion.testguest import TestGuest, counter, parse  # noqa: E402


class FakeSession(object):
    def __init__(self):
        self.sent = []

    def submit(self, ops):
        self.sent.extend(ops)


class Commands(unittest.TestCase):

    def test_commands_become_ops(self):
        self.assertEqual(parse("tempo 128"), [{"op": "song.set", "prop": "tempo", "value": 128.0}])
        self.assertEqual(parse("vol abcd.x1 0.5"), [{"op": "mixer.set", "track": "abcd.x1", "param": "volume", "value": 0.5}])
        self.assertEqual(parse("pan abcd.x1 -0.2")[0]["param"], "pan")
        self.assertEqual(parse("mute abcd.x1 on")[0]["value"], True)
        self.assertEqual(parse("say  hi there "), ("say", "hi there"))
        self.assertEqual(parse("param abcd.d1 26 0.8"), [{"op": "param.set", "device": "abcd.d1", "index": 26, "value": 0.8}])
        self.assertEqual(parse("param abcd.d1 Filter Cutoff 0.8"),
                         [{"op": "param.set", "device": "abcd.d1", "index": 0, "name": "Filter Cutoff", "value": 0.8}])
        self.assertEqual(parse('raw {"op":"song.set","prop":"tempo","value":90}')[0]["value"], 90)
        self.assertEqual(parse("fight on"), ("fight", True))
        self.assertEqual(parse("sweep abcd.x1"), ("sweep", "abcd.x1", 3.0))

    def test_structure_commands(self):
        ids = iter(["t.1", "t.2"])
        [op] = parse("newtrack midi Keys", lambda: next(ids), "h.t0")
        self.assertEqual(op, {"op": "track.create", "id": "t.1", "kind": "midi", "after": "h.t0", "name": "Keys"})
        [op] = parse("newdevice h.t0 Auto Filter", lambda: next(ids))
        self.assertEqual((op["op"], op["class"], op["track"]), ("device.insert", "Auto Filter", "h.t0"))
        self.assertNotIn("source", op)
        [op] = parse("newdevice h.t0 max LFO", lambda: "t.3")
        self.assertEqual((op["name"], op["class"], op["source"]), ("LFO", "Max Audio Effect", "max"))
        [op] = parse("newdevice h.t0 plugin Pro-Q 3", lambda: "t.4")
        self.assertEqual((op["name"], op["source"]), ("Pro-Q 3", "plugin"))
        self.assertEqual(parse("newdevice h.t0 max", lambda: "t.5")[0]["name"], "max")  # a device called "max"
        self.assertEqual(parse('share "C:\\My Samples\\Kick 808.wav"'), ("share", "C:\\My Samples\\Kick 808.wav"))
        self.assertEqual(parse("get ABCDEF"), ("get", "abcdef"))
        self.assertEqual(parse('sample h.d1 "C:\\My Samples\\Kick.wav"'), ("sample", "h.d1", "C:\\My Samples\\Kick.wav"))
        self.assertEqual(parse('newaudio h.t1 2 "C:\\My Samples\\Loop.wav"', lambda: "t.9"),
                         ("newaudio", "h.t1", 2, "C:\\My Samples\\Loop.wav", "t.9"))
        self.assertEqual(parse("deltrack h.t0"), [{"op": "track.delete", "id": "h.t0"}])
        self.assertEqual(parse("newclip h.t0 2")[0]["place"], ["slot", 2])
        self.assertEqual(parse("rename clip h.c1 Big Drop"),
                         [{"op": "clip.set", "clip": "h.c1", "prop": "name", "value": "Big Drop"}])

    def test_bad_input_gives_a_hint(self):
        for line in ("tempo fast", "vol abcd.x1", "param abcd.d1 0.5", "param abcd.d1 x y", "dance", "newtrack group", "newclip t x"):
            with self.assertRaises(ValueError):
                parse(line)

    def test_counter_values_differ_and_stay_in_range(self):
        self.assertEqual(counter({"op": "mixer.set", "param": "volume", "value": 0.8})["value"], 0.55)
        self.assertEqual(counter({"op": "mixer.set", "param": "volume", "value": 0.1})["value"], 0.35)
        self.assertEqual(counter({"op": "mixer.set", "param": "pan", "value": 0.0})["value"], 0.5)
        self.assertEqual(counter({"op": "song.set", "prop": "tempo", "value": 120.0})["value"], 125.0)
        self.assertEqual(counter({"op": "track.set", "prop": "mute", "value": True})["value"], False)
        self.assertIsNone(counter({"op": "notes.edit", "clip": "c"}))


class Replies(unittest.TestCase):

    def setUp(self):
        self.lines, self.now = [], [0.0]
        self.tester = TestGuest("tttt", out=self.lines.append, clock=lambda: self.now[0])
        self.session = self.tester.session = FakeSession()

    def incoming(self, **op):
        self.tester.deliver([dict(op, by="hhhh", seq=7, lseq=3)])

    def test_a_friends_tempo_drag_is_one_line_that_counts_up(self):
        self.session.roster = [{"peer": "hhhh", "name": "bmap"}]
        for value in (122.0, 111.0, 95.0):
            self.incoming(op="song.set", prop="tempo", value=value)
        self.assertTrue(self.lines[0].endswith("bmap changed the tempo to 122"))
        self.assertTrue(self.lines[-1].startswith("\x1b[1A"))  # rewrites the line above...
        self.assertTrue(self.lines[-1].endswith("bmap changed the tempo to 95  (x3)"))  # ...with the count
        self.tester.handle("details on")
        self.incoming(op="song.set", prop="tempo", value=90.0)
        self.assertIn("song.set", self.lines[-1])  # the full form, for IDs and file hashes

    def test_round_trip_is_reported_on_ack(self):
        self.tester.handle("tempo 100")
        self.now[0] = 0.042
        self.tester.deliver([dict(self.session.sent[0], by="tttt", seq=8)])
        self.assertIn("in 42 ms", self.lines[-1])

    def test_fight_answers_with_a_different_value(self):
        self.tester.handle("fight on")
        self.incoming(op="mixer.set", track="hhhh.t1", param="volume", value=0.8)
        self.assertEqual(self.session.sent, [{"op": "mixer.set", "track": "hhhh.t1", "param": "volume", "value": 0.55, "lseq": 1}])

    def test_mirror_resends_under_its_own_name(self):
        self.tester.handle("mirror on")
        self.incoming(op="param.set", device="hhhh.d1", index=2, value=0.3)
        sent = self.session.sent[0]
        self.assertEqual((sent["device"], sent["value"]), ("hhhh.d1", 0.3))
        self.assertNotIn("by", sent)
        self.assertNotIn("seq", sent)

    def test_quiet_by_default_and_remembers_ids(self):
        self.incoming(op="mixer.set", track="hhhh.t1", param="volume", value=0.8)
        self.incoming(op="param.set", device="hhhh.d1", index=26, value=0.3)
        self.assertEqual(self.session.sent, [])
        self.tester.handle("ids")
        self.assertIn("hhhh.t1", self.lines[-1])
        self.assertIn("hhhh.d1  (parameters 26)", self.lines[-1])

    def test_quit(self):
        self.assertFalse(self.tester.handle("quit"))
        self.assertTrue(self.tester.handle("nonsense"))
        self.assertIn("unknown command", self.lines[-1])


if __name__ == "__main__":
    unittest.main()
