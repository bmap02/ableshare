"""Phase 6, step 1: files (samples) shared in a session, checked by SHA-256, relayed by the host."""

import asyncio
import hashlib
import os
import shutil
import tempfile
import unittest

import os as _os, sys  # noqa: E401
sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

from test_session import Peer, make_song, pipe_pair  # noqa: E402  (also sets up sys.path)
import Live  # noqa: E402  (the fake)
from AbleShare.watcher import Watcher  # noqa: E402
from companion.bridge import Bridge  # noqa: E402
from companion.files import Files, safe_name  # noqa: E402
from companion.session import Guest, Host  # noqa: E402


def chunks_of(data, size=7):
    async def gen():
        for i in range(0, len(data), size):
            yield data[i:i + size]
    return gen()


class TempDirs(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ableshare-test-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def sample(self, name="Kick 808.wav", data=b"RIFF....WAVEfmt " * 1000):
        path = os.path.join(self.dir, "src", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return path, hashlib.sha256(data).hexdigest(), data

    def store(self, who):
        return Files(os.path.join(self.dir, who))


class Store(TempDirs):

    async def test_a_received_file_keeps_its_name_and_is_checked(self):
        _, digest, data = self.sample()
        files = self.store("me")
        path = await files.receive({"hash": digest, "name": "Kick 808.wav", "size": len(data)}, chunks_of(data))
        self.assertEqual(os.path.basename(path), "Kick 808.wav")
        self.assertEqual(os.path.basename(os.path.dirname(path)), digest[:16])
        with open(path, "rb") as f:
            self.assertEqual(f.read(), data)
        self.assertEqual(Files(files.root).path(digest), path)  # remembered across restarts

    async def test_damaged_or_wrong_files_are_refused_and_nothing_is_left(self):
        _, digest, data = self.sample()
        files = self.store("me")
        for header, body in (({"hash": digest, "name": "a.wav", "size": len(data)}, data[:-1] + b"x"),  # damaged
                             ({"hash": digest, "name": "a.wav", "size": len(data)}, data[:-5]),         # cut short
                             ({"hash": digest, "name": "a.wav", "size": 10}, data),                     # too long
                             ({"hash": "nothex", "name": "a.wav", "size": len(data)}, data),
                             ({"hash": digest, "name": "a.wav", "size": -1}, data)):
            with self.assertRaises(ValueError):
                await files.receive(header, chunks_of(body))
        self.assertIsNone(files.path(digest))
        leftovers = [n for _, _, names in os.walk(files.root) for n in names if n != "index.json"]
        self.assertEqual(leftovers, [])

    def test_names_from_peers_cannot_escape_the_folder(self):
        self.assertEqual(safe_name("..\\..\\Windows\\evil.dll"), "evil.dll")
        self.assertEqual(safe_name("../../etc/passwd"), "passwd")
        self.assertEqual(safe_name('a<b>:"c|?*.wav'), "a_b___c___.wav")
        self.assertEqual(safe_name(""), "file")
        self.assertEqual(safe_name(".."), "file")

    async def test_sharing_a_file_does_not_copy_it(self):
        path, digest, data = self.sample()
        files = self.store("me")
        info = await files.add(path)
        self.assertEqual(info, {"hash": digest, "name": "Kick 808.wav", "size": len(data)})
        self.assertEqual(files.path(digest), os.path.abspath(path))


    async def test_sharing_the_same_unchanged_file_again_does_not_re_read_it(self):
        import companion.files as files_module
        path, digest, _ = self.sample()
        files, reads = self.store("me"), []
        real = files_module.hash_file
        files_module.hash_file = lambda p: reads.append(p) or real(p)
        try:
            for _ in range(3):  # e.g. a clip moved twice in the Arrangement
                self.assertEqual((await files.add(path))["hash"], digest)
            self.assertEqual(len(reads), 1)
            with open(path, "ab") as f:  # the file changed: it must be read again
                f.write(b"more")
            os.utime(path, ns=(1, 2))
            self.assertNotEqual((await files.add(path))["hash"], digest)
            self.assertEqual(len(reads), 2)
        finally:
            files_module.hash_file = real


class Transfers(TempDirs):
    """A host and guests with real session logic over in-memory connections."""

    async def asyncSetUp(self):
        async def approve(info):
            return True
        self.host = Host("hhhh", "Hosty", approve, lambda ops: None, self.store("host"))
        self.tasks = []

    async def asyncTearDown(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def join(self, peer, name):
        mine, theirs = pipe_pair()
        self.tasks.append(asyncio.ensure_future(self.host.serve(theirs)))
        guest = Guest(peer, name, mine, lambda ops: None, self.store(name))
        self.assertIsNone(await guest.join(timeout=2))
        self.tasks.append(asyncio.ensure_future(guest.run()))
        return guest, mine

    async def test_a_guests_sample_reaches_the_host_at_once_and_another_guest_through_it(self):
        alice, _ = await self.join("aaaa", "Alice")
        bob, _ = await self.join("bbbb", "Bob")
        path, digest, data = self.sample()
        await alice.share(path)
        host_copy = await asyncio.wait_for(self.host.files.wait(digest), 2)  # fetched without anyone asking
        got = await asyncio.wait_for(bob.get(digest), 2)
        for copy in (host_copy, got):
            with open(copy, "rb") as f:
                self.assertEqual(f.read(), data)
        self.assertEqual(os.path.basename(got), "Kick 808.wav")

    async def test_a_guest_can_ask_before_the_host_has_it(self):
        alice, _ = await self.join("aaaa", "Alice")
        bob, _ = await self.join("bbbb", "Bob")
        path, digest, _ = self.sample()
        info = await alice.files.add(path)  # Alice has it but hasn't announced it yet
        asking = asyncio.ensure_future(bob.get(digest, timeout=2))
        await asyncio.sleep(0.05)
        alice.chan.send({"type": "have", "files": [info]})
        self.assertIsNotNone(await asking)

    async def test_the_hosts_own_file_reaches_guests(self):
        bob, _ = await self.join("bbbb", "Bob")
        path, digest, _ = self.sample()
        await self.host.share(path)
        self.assertIsNotNone(await asyncio.wait_for(bob.get(digest), 2))

    async def test_a_file_nobody_has_is_answered_not_waited_for_forever(self):
        bob, _ = await self.join("bbbb", "Bob")
        self.assertIsNone(await bob.get("ab" * 32, timeout=0.3))

    async def test_a_damaged_transfer_is_dropped(self):
        alice, alice_pipe = await self.join("aaaa", "Alice")
        alice_pipe.tamper = lambda data: data[:-1] + b"?"
        path, digest, _ = self.sample()
        await alice.share(path)
        await asyncio.sleep(0.1)
        self.assertIsNone(self.host.files.path(digest))


class AudioClips(TempDirs):
    """Two PCs with fake Lives running the real Remote Script code, companions, sessions and file transfer."""

    async def asyncSetUp(self):
        Live._pending.clear()
        song = make_song()
        song.tracks = song.tracks + [Live.Track("Loops", midi=False)]
        Watcher(song, lambda text: None, "hhhh")  # the host's saved set, copied to the guest's PC
        self.host, self.guest = Peer("hhhh", song), Peer("gggg", Live.reload(song))

        async def approve(info):
            return True
        self.host.bridge.session = Host("hhhh", "Hosty", approve, self.host.bridge.from_session, self.store("host"))
        mine, theirs = pipe_pair()
        self.tasks = [asyncio.ensure_future(self.host.bridge.session.serve(theirs))]
        guest = Guest("gggg", "Guesty", mine, self.guest.bridge.from_session, self.store("guest"))
        self.assertIsNone(await guest.join(timeout=2))
        self.tasks.append(asyncio.ensure_future(guest.run()))
        self.guest.bridge.session = guest

    async def asyncTearDown(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def settle(self, rounds=40):
        for _ in range(rounds):
            for peer in (self.host, self.guest):
                peer.tick()
            await asyncio.sleep(0.005)

    @staticmethod
    def loops(peer):
        return peer.song.tracks[1]

    async def test_my_session_audio_clip_and_its_sample_reach_a_friend(self):
        path, digest, data = self.sample("Drum Loop 140.wav")
        self.loops(self.host).clip_slots[0].create_audio_clip(path)
        await self.settle()
        clip = self.loops(self.guest).clip_slots[0].clip
        self.assertIsNotNone(clip)
        self.assertEqual((clip.is_audio_clip, clip.name), (True, "Drum Loop 140"))
        self.assertNotEqual(clip.file_path, path)  # the friend's own copy...
        with open(clip.file_path, "rb") as f:
            self.assertEqual(f.read(), data)       # ...of the same file
        self.assertTrue(clip.file_path.startswith(self.guest.bridge.session.files.root))
        self.assertEqual((self.host.issues, self.guest.issues), ([], []))
        self.assertEqual(self.guest.watcher.model.tracks[1].clips[0].id, self.host.watcher.model.tracks[1].clips[0].id)

    async def test_a_friends_trimmed_arrangement_clip_keeps_its_length_and_settings(self):
        path, _, _ = self.sample("Vox.wav")
        clip = self.loops(self.guest).create_audio_clip(path, 16.0)
        for key, value in (("length", 4.0), ("end_marker", 4.0), ("loop_end", 4.0), ("gain", 0.7), ("pitch_coarse", -3)):
            object.__setattr__(clip, key, value)  # trimmed and tuned before the listener is heard
        await self.settle()
        [got] = self.loops(self.host).arrangement_clips
        self.assertEqual((got.start_time, got.length, got.end_marker, got.gain, got.pitch_coarse), (16.0, 4.0, 4.0, 0.7, -3))
        self.assertFalse(any(s.has_clip for s in self.loops(self.host).clip_slots))  # the trimming slot was cleaned up
        self.assertEqual((self.host.issues, self.guest.issues), ([], []))

    async def test_a_clip_stretched_to_loop_twice_arrives_as_long_on_the_timeline(self):
        path, _, _ = self.sample("Hat Loop.wav")
        clip = self.loops(self.guest).create_audio_clip(path, 8.0)  # 8 beats of file...
        object.__setattr__(clip, "looping", True)
        object.__setattr__(clip, "timeline", 16.0)                 # ...dragged out to play twice
        await self.settle()
        [got] = self.loops(self.host).arrangement_clips
        self.assertEqual((got.start_time, got.end_time, got.looping, got.loop_end), (8.0, 24.0, True, 8.0))
        self.assertEqual((self.host.issues, self.guest.issues), ([], []))

    async def test_moving_an_arrangement_audio_clip_moves_it_for_friends(self):
        path, _, _ = self.sample()
        track = self.loops(self.host)
        first = track.create_audio_clip(path, 0.0)
        await self.settle()
        track.delete_clip(first)  # what Live does when a clip is dragged: a new clip at the new place
        track.create_audio_clip(path, 32.0)
        await self.settle()
        self.assertEqual([c.start_time for c in self.loops(self.guest).arrangement_clips], [32.0])

    def test_a_path_a_peer_sends_never_reaches_live(self):
        bridge = Bridge(None, "me")
        bridge.session = type("S", (), {"files": self.store("me"), "need": lambda self, h: None})()
        for bad in ("C:\\Windows\\evil.wav", {"hash": "nothex", "name": "x.wav"}, None):
            self.assertIsNone(bridge._localize({"op": "clip.create", "kind": "audio", "file": bad})["file"])
        good = bridge._localize({"op": "clip.create", "kind": "audio", "file": {"hash": "a" * 64, "name": "..\\..\\x.wav"}})
        self.assertEqual(good["file"], os.path.join(bridge.session.files.root, "a" * 16, "x.wav"))


if __name__ == "__main__":
    unittest.main()
