"""Phase 1: Remote Script <-> companion link, tested without Ableton.

Run from the ableshare folder:  python -m unittest discover -s tests -v
"""

import asyncio
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (os.path.join(ROOT, "tests", "fakelive"), os.path.join(ROOT, "remote_script"), ROOT):
    if path not in sys.path:
        sys.path.insert(0, path)

import AbleShare  # noqa: E402  (the Remote Script, loaded against the fake Live)
from AbleShare.link import Link  # noqa: E402
from companion.live_link import MAX_LINE, LiveLink  # noqa: E402


class Companion(object):
    """A LiveLink running on its own event loop thread, like the real companion process."""

    def __init__(self, session_path=None):
        self.got = []
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.link = LiveLink(on_message=self.got.append, session_path=session_path)
        self.call(self.link.start())

    def call(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(5)

    def send(self, msg):
        self.loop.call_soon_threadsafe(self.link.send, msg)

    def stop(self):
        self.call(self.link.stop())
        self.loop.call_soon_threadsafe(self.loop.stop)
        while self.loop.is_running():
            time.sleep(0.001)
        self.loop.close()


def wait_for(cond, tick=None, seconds=3.0):
    end = time.time() + seconds
    while time.time() < end:
        if tick:
            tick()
        if cond():
            return True
        time.sleep(0.01)
    return False


def raw_exchange(port, data):
    """Send raw bytes to the companion and return everything it says before closing."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        sock.sendall(data)
    except OSError:
        pass  # the companion may close before we finish sending
    out = b""
    try:
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            out += chunk
    except OSError:
        pass
    sock.close()
    return out


class LinkTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_appdata = os.environ.get("APPDATA")
        os.environ["APPDATA"] = self.tmp.name  # never touch the real session file
        self.companion = Companion()
        self.logs, self.received = [], []

    def tearDown(self):
        self.companion.stop()
        if self.old_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self.old_appdata
        self.tmp.cleanup()

    def make_link(self, path=None):
        link = Link(self.logs.append, self.received.append, {"script": "test"}, path=path)
        link.retry_seconds = 0.05
        self.addCleanup(link.close, "test over")
        return link

    def test_session_file_has_port_and_token(self):
        with open(self.companion.link.session_path, encoding="utf-8") as f:
            info = json.load(f)
        self.assertEqual(info["port"], self.companion.link.port)
        self.assertEqual(len(info["token"]), 64)

    def test_handshake_and_messages_both_ways(self):
        link = self.make_link()
        self.assertTrue(wait_for(link.ready, link.tick))
        self.assertTrue(wait_for(self.companion.link.connected))
        link.send({"type": "hi_from_live"})
        self.assertTrue(wait_for(lambda: self.companion.got, link.tick))
        self.assertEqual(self.companion.got[0]["type"], "hi_from_live")
        self.companion.send({"type": "hi_from_companion"})
        self.assertTrue(wait_for(lambda: self.received, link.tick))
        self.assertEqual(self.received[0]["type"], "hi_from_companion")

    def test_wrong_token_is_refused(self):
        fake = os.path.join(self.tmp.name, "wrong.json")
        with open(fake, "w", encoding="utf-8") as f:
            json.dump({"port": self.companion.link.port, "token": "0" * 64}, f)
        link = self.make_link(fake)
        self.assertTrue(wait_for(lambda: any("bad_token" in l for l in self.logs), link.tick))
        self.assertFalse(link.ready())
        self.assertGreaterEqual(self.companion.link.rejected, 1)

    def test_browser_http_request_is_refused(self):
        reply = raw_exchange(self.companion.link.port, b"POST / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n{}\n")
        self.assertIn(b"bad_hello", reply)
        self.assertNotIn(b"welcome", reply)

    def test_oversized_line_is_refused(self):
        reply = raw_exchange(self.companion.link.port, b'{"type":"hello","token":"' + b"a" * (MAX_LINE + 10) + b'"}\n')
        self.assertNotIn(b"welcome", reply)
        self.assertTrue(wait_for(lambda: self.companion.link.rejected >= 1))

    def test_second_live_is_refused(self):
        first, second = self.make_link(), self.make_link()
        self.assertTrue(wait_for(first.ready, first.tick))
        self.assertTrue(wait_for(lambda: any("busy" in l for l in self.logs), lambda: (first.tick(), second.tick())))
        self.assertTrue(first.ready())
        self.assertFalse(second.ready())

    def test_reconnects_after_companion_restart(self):
        link = self.make_link()
        self.assertTrue(wait_for(link.ready, link.tick))
        self.companion.stop()
        self.assertTrue(wait_for(lambda: not link.ready(), link.tick))
        self.companion = Companion()  # new port, new token
        self.assertTrue(wait_for(link.ready, link.tick))

    def test_silent_companion_triggers_reconnect(self):
        link = self.make_link()
        self.assertTrue(wait_for(link.ready, link.tick))
        link.last_heard -= link.silence_seconds + 1
        link.tick()
        self.assertFalse(link.ready())
        self.assertTrue(any("stopped answering" in l for l in self.logs))

    def test_missing_companion_is_quiet_and_harmless(self):
        link = self.make_link(os.path.join(self.tmp.name, "nothing-here.json"))
        for _ in range(100):
            link.tick()
            time.sleep(0.001)
        self.assertFalse(link.ready())
        self.assertEqual(sum("not running" in l for l in self.logs), 1)


class SurfaceTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_appdata = os.environ.get("APPDATA")
        os.environ["APPDATA"] = self.tmp.name

    def tearDown(self):
        if self.old_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self.old_appdata
        self.tmp.cleanup()

    def test_loads_and_logs_with_prefix(self):
        surface = AbleShare.create_instance(None)
        self.assertTrue(surface.logged)
        self.assertTrue(all(line.startswith("AbleShare:") for line in surface.logged))
        self.assertIn("12.1.5", surface.link.hello["live"])

    def test_connects_through_update_display(self):
        companion = Companion()
        try:
            surface = AbleShare.create_instance(None)
            self.assertTrue(wait_for(surface.link.ready, surface.update_display))
            surface.disconnect()
        finally:
            companion.stop()

    def test_a_set_the_script_cannot_watch_is_reported_to_the_companion(self):
        import time
        import AbleShare.surface as surface_module
        real = surface_module.Watcher

        def broken(*args, **kwargs):
            raise RuntimeError("Main, Group and Return Tracks have no arrangement clips")
        surface_module.Watcher = broken
        try:
            surface = AbleShare.create_instance(None)
        finally:
            surface_module.Watcher = real
        self.assertIs(surface.link.hello["watching"], False)
        companion = Companion()
        try:
            with self.assertLogs("ableshare.live", "WARNING") as logs:
                self.assertTrue(wait_for(surface.link.ready, surface.update_display))
                for _ in range(100):
                    if logs.output:
                        break
                    time.sleep(0.01)
            self.assertIn("could not start watching this set", logs.output[0])
            surface.disconnect()
        finally:
            companion.stop()

    def test_exception_in_tick_never_reaches_live(self):
        surface = AbleShare.create_instance(None)

        def boom():
            raise RuntimeError("kaboom")
        surface.link.tick = boom
        for _ in range(5):
            surface.update_display()  # must not raise
        errors = [l for l in surface.logged if "kaboom" in l]
        self.assertEqual(len(errors), 1)  # same traceback is rate-limited
        self.assertTrue(errors[0].startswith("AbleShare: error"))


if __name__ == "__main__":
    unittest.main()
