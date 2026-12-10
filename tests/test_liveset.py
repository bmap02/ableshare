"""Sending the set: finding the host's .als, packing it with its samples, and a guest's copy that finds them."""

import asyncio
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (os.path.join(ROOT, "tests"), ROOT):
    if path not in sys.path:
        sys.path.insert(0, path)

from companion import liveset  # noqa: E402
from companion.bridge import Bridge  # noqa: E402
from companion.files import Files  # noqa: E402
from companion.session import Guest, Host  # noqa: E402
from test_session import pipe_pair  # noqa: E402


def fileref(kind, relative, path):
    return ('<FileRef>\n<RelativePathType Value="%s" />\n<RelativePath Value="%s" />\n<Path Value="%s" />\n'
            '<Type Value="1" />\n</FileRef>' % (kind, relative, path))


class SetFiles(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ableshare-set-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.project = os.path.join(self.tmp, "host", "Jam Project")
        self.outside = os.path.join(self.tmp, "host", "Kits")
        for folder in (os.path.join(self.project, "Samples", "Recorded"), self.outside,
                       os.path.join(self.tmp, "host", "Moved")):
            os.makedirs(folder)
        self.write(os.path.join(self.project, "Samples", "Recorded", "vox.wav"), b"vox")
        self.write(os.path.join(self.outside, "kick.wav"), b"kick")
        self.write(os.path.join(self.outside, "Kick & Snare.wav"), b"amp")  # & is escaped in the XML
        self.write(os.path.join(self.tmp, "host", "Moved", "hat.wav"), b"hat")
        os.makedirs(os.path.join(self.tmp, "other"))
        self.write(os.path.join(self.tmp, "other", "kick.wav"), b"another kick")  # same name, different file
        slash = lambda p: p.replace("\\", "/")
        self.xml = "<Ableton><LiveSet>%s</LiveSet></Ableton>" % "".join([
            fileref(3, "Samples/Recorded/vox.wav", "/Users/someone/Jam Project/Samples/Recorded/vox.wav"),  # a Mac
            fileref(1, "../Kits/kick.wav", slash(os.path.join(self.outside, "kick.wav"))),
            fileref(1, "../Kits/kick.wav", slash(os.path.join(self.outside, "kick.wav"))),  # used twice: sent once
            fileref(1, "../Kits/Kick &amp; Snare.wav", slash(os.path.join(self.outside, "Kick &amp; Snare.wav"))),
            fileref(1, "../Moved/hat.wav", "C:/gone/hat.wav"),  # moved since: Live finds it by its relative path
            fileref(1, "../other/kick.wav", slash(os.path.join(self.tmp, "other", "kick.wav"))),
            fileref(7, "Devices/Audio Effects/Reverb", "C:/ProgramData/Ableton/Reverb.wav"),  # Live's own
            fileref(1, "../Kits/missing.wav", "C:/nowhere/missing.wav"),
        ])
        self.als = os.path.join(self.project, "Jam.als")
        liveset.write(self.als, self.xml)

    def write(self, path, data):
        with open(path, "wb") as f:
            f.write(data)

    def test_finds_the_set_live_last_opened_with_that_name(self):
        log = os.path.join(self.tmp, "Log.txt")
        with open(log, "w", encoding="utf-8") as f:
            f.write('info: Loading document "C:\\old\\Jam.als"\ninfo: Loading document "%s"\n'
                    'info: Loading document "%s"\n' % (self.als, os.path.join(self.tmp, "Other.als")))
        self.assertEqual(liveset.find_set("Jam", [log]), self.als)
        self.assertIsNone(liveset.find_set("Nope", [log]))
        self.assertIsNone(liveset.find_set(None, [log]))

    def test_the_samples_a_friend_needs_and_where_they_go(self):
        found = liveset.samples(self.xml, self.project)
        places = sorted(place.replace("\\", "/") for _, place in found.values())
        self.assertEqual(places, ["Samples/Imported/Kick & Snare.wav", "Samples/Imported/hat.wav",
                                  "Samples/Imported/kick 2.wav", "Samples/Imported/kick.wav",
                                  "Samples/Recorded/vox.wav"])

    def test_same_set_means_most_of_the_hosts_track_ids(self):
        self.assertTrue(liveset.same_set(["a", "b", "c", "d"], ["a", "b", "x"]))
        self.assertFalse(liveset.same_set(["a", "b", "c", "d"], ["a", "x", "y"]))
        self.assertFalse(liveset.same_set(["a"], []))
        self.assertTrue(liveset.same_set([], ["x"]))

    async def test_a_packed_set_unpacks_where_the_friend_chose_and_finds_its_samples(self):
        host_files, guest_files = Files(os.path.join(self.tmp, "hs")), Files(os.path.join(self.tmp, "gs"))
        manifest = await liveset.pack(self.als, host_files.add)
        self.assertEqual(manifest["name"], "Jam")
        self.assertEqual(len(manifest["files"]), 5)

        async def get(digest):  # what the session does: the file arrives in the guest's store
            path = host_files.path(digest)
            if path is None:
                return None
            with open(path, "rb") as f:
                data = f.read()

            async def chunks():
                yield data
            return await guest_files.receive({"hash": digest, "name": os.path.basename(path), "size": len(data)},
                                             chunks())
        steps = []
        folder = os.path.join(self.tmp, "friend")
        als = await liveset.unpack(manifest, folder, get, lambda done, total: steps.append((done, total)))
        project = os.path.join(folder, "Jam Project")
        self.assertEqual(als, os.path.join(project, "Jam.als"))
        self.assertEqual(steps[-1][0], steps[-1][1])
        text = liveset.read(als)
        for place, data in (("Samples/Recorded/vox.wav", b"vox"), ("Samples/Imported/kick.wav", b"kick"),
                            ("Samples/Imported/kick 2.wav", b"another kick"), ("Samples/Imported/hat.wav", b"hat"),
                            ("Samples/Imported/Kick & Snare.wav", b"amp")):
            with open(os.path.join(project, *place.split("/")), "rb") as f:
                self.assertEqual(f.read(), data)
            xml_place = place.replace("&", "&amp;")
            self.assertIn('<RelativePath Value="%s" />' % xml_place, text)
            self.assertIn('<Path Value="%s/%s" />' % (project.replace("\\", "/"), xml_place), text)
        self.assertEqual(text.count('<RelativePathType Value="3" />'), 6)  # kick is used twice
        self.assertIn("C:/ProgramData/Ableton/Reverb.wav", text)  # Live's own: left alone
        self.assertIn("C:/nowhere/missing.wav", text)

    async def test_a_place_from_a_peer_cannot_leave_the_project_folder(self):
        for place in ("../evil.wav", "Samples/../../evil.wav", "C:/evil.wav", "/evil.wav", "a//b.wav", "a/b:c.wav"):
            self.assertFalse(liveset.place_ok(place), place)
        self.assertTrue(liveset.place_ok("Samples/Imported/kick.wav"))


class SetRequest(unittest.IsolatedAsyncioTestCase):

    async def test_the_guest_asks_and_gets_the_set_with_the_hosts_seq_at_saving(self):
        tmp = tempfile.mkdtemp(prefix="ableshare-setreq-")
        self.addCleanup(shutil.rmtree, tmp)
        als = os.path.join(tmp, "Jam.als")
        liveset.write(als, "<Ableton />")
        asked = []

        async def provide(guest_name, saved):
            asked.append(guest_name)
            host.submit([{"op": "song.set", "prop": "tempo", "value": 120, "lseq": 1}])  # before the save: in the file
            saved()
            host.submit([{"op": "song.set", "prop": "tempo", "value": 121, "lseq": 2}])  # after: sent as an edit
            return await liveset.pack(als, host.share)

        async def approve(info):
            return True
        host = Host("hhhh", "Alice", approve, lambda ops: None, Files(os.path.join(tmp, "hs")),
                    set_info=lambda: {"name": "Jam", "tracks": ["hhhh.1"]}, provide_set=provide)
        guest_end, host_end = pipe_pair()
        server = asyncio.ensure_future(host.serve(host_end))
        received = []
        bridge = Bridge(None, "gggg")
        guest = Guest("gggg", "Bob", guest_end, bridge.from_session, Files(os.path.join(tmp, "gs")))
        bridge.live = type("Live", (), {"send": lambda self, msg: received.append(msg) or True})()
        bridge.session = guest
        self.assertIsNone(await guest.join())
        self.assertEqual(guest.host_set, {"name": "Jam", "tracks": ["hhhh.1"]})
        runner = asyncio.ensure_future(guest.run())
        bridge.hold()
        manifest = await guest.request_set(timeout=5)
        self.assertEqual(asked, ["Bob"])
        self.assertEqual(manifest["name"], "Jam")
        self.assertEqual(manifest["after"], 1)
        path = await guest.get(manifest["als"]["hash"], timeout=5)
        self.assertEqual(liveset.read(path), "<Ableton />")
        await asyncio.sleep(0.05)
        self.assertEqual(received, [])  # held while the set downloads
        bridge.release(manifest["after"])
        self.assertEqual([op["value"] for msg in received for op in msg["ops"]], [121])
        guest_end.close()
        await asyncio.wait_for(asyncio.gather(runner, server, return_exceptions=True), 5)

    async def test_a_host_that_cant_send_says_why(self):
        async def approve(info):
            return True

        async def provide(guest_name, saved):
            return "the host didn't send its set"
        host = Host("hhhh", "Alice", approve, lambda ops: None, None, provide_set=provide)
        guest_end, host_end = pipe_pair()
        server = asyncio.ensure_future(host.serve(host_end))
        guest = Guest("gggg", "Bob", guest_end, lambda ops: None)
        self.assertIsNone(await guest.join())
        self.assertIsNone(guest.host_set)
        runner = asyncio.ensure_future(guest.run())
        self.assertEqual(await guest.request_set(timeout=5), "the host didn't send its set")
        guest_end.close()
        await asyncio.wait_for(asyncio.gather(runner, server, return_exceptions=True), 5)


class WholeFlow(unittest.IsolatedAsyncioTestCase):
    """The companion's glue: the host is asked to save, the guest to download and where, then Live opens the set."""

    async def test_download_open_and_then_the_edits_made_since_the_save(self):
        from unittest import mock
        from companion import __main__ as companion
        tmp = tempfile.mkdtemp(prefix="ableshare-flow-")
        self.addCleanup(shutil.rmtree, tmp)
        als = os.path.join(tmp, "Jam.als")
        liveset.write(als, "<Ableton />")
        host_live = type("Live", (), {"hello": {"tracks": ["hhhh.1", "hhhh.2"]}})()
        guest_live = type("Live", (), {"hello": {"tracks": ["gggg.9"]}, "sent": [],
                                       "send": lambda self, msg: self.sent.append(msg) or True})()
        asked = []

        class UI(object):
            def __init__(self, answers):
                self.answers = answers

            def ask(self, kind, info):
                asked.append(kind)
                future = asyncio.get_running_loop().create_future()
                if kind == "save":  # the host saves in Live a moment later
                    async def save():
                        await asyncio.sleep(0.1)
                        host.submit([{"op": "song.set", "prop": "tempo", "value": 90, "lseq": 1}])
                        os.utime(als, (1, 1))
                    asyncio.ensure_future(save())
                else:
                    future.set_result(self.answers[kind])
                return future

            def notify(self, kind, info):
                pass

        async def approve(info):
            return True
        with mock.patch.object(companion, "live_set_name", return_value="Jam"), \
                mock.patch.object(companion.config, "remember_set"), \
                mock.patch.object(companion.liveset, "find_set", return_value=als):
            host_ui = UI({})
            host = Host("hhhh", "Alice", approve, lambda ops: None, Files(os.path.join(tmp, "hs")),
                        set_info=lambda: companion.open_set(host_live),
                        provide_set=lambda g, saved: companion.provide_set(host_live, host.share, host_ui, g, saved))
            guest_end, host_end = pipe_pair()
            server = asyncio.ensure_future(host.serve(host_end))
            bridge = Bridge(guest_live, "gggg")
            guest = Guest("gggg", "Bob", guest_end, bridge.from_session, Files(os.path.join(tmp, "gs")))
            bridge.session = guest
            self.assertIsNone(await guest.join())
            runner = asyncio.ensure_future(guest.run())

            def opened(path):  # Live opens the set: its script says hello with the host's track IDs
                self.assertEqual(path, os.path.join(tmp, "friend", "Jam Project", "Jam.als"))
                guest_live.hello = {"tracks": ["hhhh.1", "hhhh.2"]}
                host.submit([{"op": "song.set", "prop": "tempo", "value": 100, "lseq": 2}])
            with mock.patch.object(companion.os, "startfile", opened, create=True):
                await asyncio.wait_for(companion.get_host_set(
                    guest, guest_live, bridge, UI({"download": True, "folder": os.path.join(tmp, "friend")})), 10)
        self.assertEqual(asked, ["save", "download", "folder"] if asked[0] == "save" else ["download", "folder", "save"])
        self.assertIsNone(bridge.held)
        await asyncio.sleep(0.05)
        tempos = [op["value"] for msg in guest_live.sent for op in msg.get("ops", [])]
        self.assertEqual(tempos, [100])  # 90 was in the saved file
        guest_end.close()
        await asyncio.wait_for(asyncio.gather(runner, server, return_exceptions=True), 5)


if __name__ == "__main__":
    unittest.main()
