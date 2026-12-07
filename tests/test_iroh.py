"""Phase 4: host and guest companions over a real iroh connection on this computer (relays off, so no internet)."""

import asyncio
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

try:
    import iroh  # noqa: F401
except ImportError:
    iroh = None

if iroh is not None:
    from companion import net
    from companion.session import Guest, Host


@unittest.skipIf(iroh is None, "iroh is not installed")
class IrohLoopback(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.host_end = await net.bind({"relay": "disabled"})
        self.guest_end = await net.bind({"relay": "disabled"})
        self.host_got, self.guest_got = [], []

        async def approve(info):
            return info["peer"] == "gggg"
        self.host = Host("hhhh", "Hosty", approve, self.host_got.extend)
        self.server = asyncio.ensure_future(self._serve())

    async def _serve(self):
        while True:
            chan = await net.accept(self.host_end)
            if chan is None:
                return
            asyncio.ensure_future(self.host.serve(chan))

    async def asyncTearDown(self):
        self.server.cancel()
        await asyncio.gather(self.server, return_exceptions=True)
        await self.guest_end.close()
        await self.host_end.close()

    async def wait_for(self, cond, seconds=5.0):
        for _ in range(int(seconds / 0.02)):
            if cond():
                return True
            await asyncio.sleep(0.02)
        return False

    async def test_join_sync_and_leave(self):
        chan = await net.dial(self.guest_end, net.ticket(self.host_end))
        guest = Guest("gggg", "Guesty", chan, self.guest_got.extend)
        self.assertIsNone(await guest.join(timeout=10))
        run = asyncio.ensure_future(guest.run())

        guest.submit([{"op": "song.set", "prop": "tempo", "value": 99, "lseq": 1}])
        self.assertTrue(await self.wait_for(lambda: self.host_got and self.guest_got))
        self.assertEqual((self.host_got[0]["by"], self.host_got[0]["seq"]), ("gggg", 1))
        self.assertEqual(self.guest_got[0]["seq"], 1)  # the guest's ack

        self.host.submit([{"op": "mixer.set", "track": "x", "param": "volume", "value": 0.5, "lseq": 1}])
        self.assertTrue(await self.wait_for(lambda: len(self.guest_got) == 2))
        self.assertEqual(self.guest_got[1]["by"], "hhhh")
        self.assertEqual(chan.route(), "direct")

        await self.host.close()
        self.assertEqual(await asyncio.wait_for(run, 5), "the host ended the session")

    async def test_a_sample_crosses_both_ways_on_its_own_stream(self):
        import hashlib, shutil, tempfile  # noqa: E401
        from companion.files import Files
        tmp = tempfile.mkdtemp(prefix="ableshare-iroh-")
        try:
            self.host.files = Files(os.path.join(tmp, "host"))
            chan = await net.dial(self.guest_end, net.ticket(self.host_end))
            guest = Guest("gggg", "Guesty", chan, self.guest_got.extend, Files(os.path.join(tmp, "guest")))
            self.assertIsNone(await guest.join(timeout=10))
            run = asyncio.ensure_future(guest.run())
            data = os.urandom(3 << 20) + b"end"  # several chunks, not a multiple of the chunk size
            src = os.path.join(tmp, "Loop 140.wav")
            with open(src, "wb") as f:
                f.write(data)
            info = await guest.share(src)  # guest -> host
            got = await asyncio.wait_for(self.host.files.wait(info["hash"]), 15)
            with open(got, "rb") as f:
                self.assertEqual(hashlib.sha256(f.read()).hexdigest(), info["hash"])
            guest.submit([{"op": "song.set", "prop": "tempo", "value": 98, "lseq": 1}])  # messages still flow
            self.assertTrue(await self.wait_for(lambda: self.host_got))
            other = os.path.join(tmp, "Pad.wav")  # host -> guest
            with open(other, "wb") as f:
                f.write(b"pad" * 1000)
            pad = await self.host.share(other)
            self.assertIsNotNone(await guest.get(pad["hash"], timeout=15))
            await self.host.close()
            await asyncio.wait_for(run, 5)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    async def test_wrong_ticket_is_a_clear_error(self):
        with self.assertRaises(ValueError):
            await net.dial(self.guest_end, "not-a-ticket")

    async def test_unapproved_guest_is_refused(self):
        chan = await net.dial(self.guest_end, net.ticket(self.host_end))
        guest = Guest("zzzz", "Stranger", chan, self.guest_got.extend)
        self.assertEqual(await guest.join(timeout=10), "the host declined")


if __name__ == "__main__":
    unittest.main()
