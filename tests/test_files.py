"""Phase 6, step 1: files (samples) shared in a session, checked by SHA-256, relayed by the host."""

import asyncio
import hashlib
import os
import shutil
import tempfile
import unittest

import os as _os, sys  # noqa: E401
sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

from test_session import pipe_pair  # noqa: E402  (also sets up sys.path)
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


if __name__ == "__main__":
    unittest.main()
