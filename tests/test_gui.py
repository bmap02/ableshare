"""The window's Current session box: which activity lines it reads, and how it splits the list of people."""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from companion.gui import parse_roster, read_line  # noqa: E402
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
                         [("bmap", ["host"]), ("Tester", ["you"])])
        self.assertEqual(parse_roster("bmap (kngm)", "kngm"), [("bmap", ["host", "you"])])
        self.assertEqual(parse_roster("", "kngm"), [])

    def test_a_name_cannot_fake_extra_people(self):
        name = clean_name("Sam (kngm), Bob")
        self.assertEqual(parse_roster("bmap (kngm), %s (zz9k)" % name, "kngm"),
                         [("bmap", ["host", "you"]), (name, [])])
        self.assertEqual(clean_name(""), "?")
        self.assertLessEqual(len(clean_name("x" * 100)), 40)


if __name__ == "__main__":
    unittest.main()
