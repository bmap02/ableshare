"""The window's Current session box: which activity lines it reads, and how it splits the list of people."""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from companion.gui import describe_ops, parse_roster, read_line  # noqa: E402
from companion.session import clean_name  # noqa: E402


class SessionBox(unittest.TestCase):

    def test_reads_the_set_and_the_people_from_their_own_lines(self):
        self.assertEqual(read_line("01:24:17  Live set: Esso VIP"), ("set", "Esso VIP"))
        self.assertEqual(read_line("01:53:17  in session: bmap (kngm), Tester (mmka)"),
                         ("people", "bmap (kngm), Tester (mmka)"))
        self.assertEqual(read_line("01:59:55  joined. In session: bmap (kngm), shiftics (v7p9)"),
                         ("people", "bmap (kngm), shiftics (v7p9)"))

    def test_an_edit_that_mentions_the_markers_is_not_read_as_either(self):
        self.assertEqual(read_line('01:00:00  Live op: {"prop": "name", "value": "Jam in session: 2"}'), (None, None))
        self.assertEqual(read_line('01:00:00  Live op: {"value": "Live set: fake"}'), (None, None))

    def test_the_host_comes_first_and_you_are_marked(self):
        self.assertEqual(parse_roster("bmap (kngm), Tester (u4qh)", "u4qh"),
                         [("bmap", ["host"], "kngm"), ("Tester", ["you"], "u4qh")])
        self.assertEqual(parse_roster("bmap (kngm)", "kngm"), [("bmap", ["host", "you"], "kngm")])
        self.assertEqual(parse_roster("", "kngm"), [])

    def test_a_name_cannot_fake_extra_people(self):
        name = clean_name("Sam (kngm), Bob")
        self.assertEqual(parse_roster("bmap (kngm), %s (zz9k)" % name, "kngm"),
                         [("bmap", ["host", "you"], "kngm"), (name, [], "zz9k")])
        self.assertEqual(clean_name(""), "?")
        self.assertLessEqual(len(clean_name("x" * 100)), 40)


class EditFeed(unittest.TestCase):
    """Your edits as short lines: repeats share a key (so the window counts them), bursts become one line."""

    def test_a_tempo_drag_and_a_knob_turn_repeat_under_one_key(self):
        a = describe_ops([{"op": "song.set", "prop": "tempo", "value": 138.0}])
        b = describe_ops([{"op": "song.set", "prop": "tempo", "value": 82.0}])
        self.assertEqual(a[0][0], b[0][0])
        self.assertEqual(b[0][1], "You changed the tempo to 82")
        knob = [{"op": "param.set", "device": "d1", "index": 3, "value": 0.5}]
        other = [{"op": "param.set", "device": "d1", "index": 4, "value": 0.5}]
        self.assertNotEqual(describe_ops(knob)[0][0], describe_ops(other)[0][0])

    def test_a_moved_clip_is_one_line_not_a_delete_and_a_create(self):
        self.assertEqual(describe_ops([{"op": "clip.delete", "id": "a"},
                                       {"op": "clip.create", "id": "b", "track": "t", "name": "Kick"}]),
                         [(("move", "Kick"), 'You changed "Kick"')])

    def test_a_knob_is_named_when_the_edit_says_which(self):
        self.assertEqual(describe_ops([{"op": "param.set", "device": "d", "index": 3, "name": "Cutoff", "value": 1}]),
                         [(("param", "d", "Cutoff"), 'You turned "Cutoff"')])
        self.assertEqual(describe_ops([{"op": "param.set", "device": "d", "index": 3, "value": 1}]),
                         [(("param", "d", 3), "You turned a device knob")])  # from an older AbleShare

    def test_a_tempo_that_is_not_a_number_still_reads_as_a_sentence(self):
        self.assertEqual(describe_ops([{"op": "song.set", "prop": "tempo", "value": "fast"}], "bmap"),
                         [(("tempo",), "bmap changed the tempo")])

    def test_many_changes_at_once_become_one_summary(self):
        ops = [{"op": "clip.delete", "id": str(i)} for i in range(16)] + \
              [{"op": "clip.create", "id": "n%d" % i, "track": "t%d" % (i % 4), "name": "Kick"} for i in range(16)]
        self.assertEqual(describe_ops(ops), [(None, "You changed 16 clips on 4 tracks")])
        gains = [{"op": "clip.set", "clip": "c%d" % i, "prop": "gain", "value": 0.5} for i in range(8)]
        self.assertEqual(describe_ops(gains), [(None, "You changed 8 clips")])  # not "0 clips"
        self.assertEqual(describe_ops(ops[:2] + ops[16:18] + gains), [(None, "You changed 10 clips on 2 tracks")])
        mixed = ops + [{"op": "song.set", "prop": "tempo", "value": 120.0}]
        self.assertEqual(describe_ops(mixed), [(None, "You made 33 changes")])


if __name__ == "__main__":
    unittest.main()
