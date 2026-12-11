"""Phase 4: two (or three) peers syncing through the host's sequencer, with the conflict rules.

Everything runs in one process: each peer is a fake Live song with the real Remote Script watcher/applier, a real
companion Bridge, and the real Host/Guest session logic, connected by in-memory channels instead of iroh.
"""

import asyncio
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (os.path.join(ROOT, "tests", "fakelive"), os.path.join(ROOT, "remote_script"), ROOT):
    if path not in sys.path:
        sys.path.insert(0, path)

import Live  # noqa: E402  (the fake)
from AbleShare.applier import Applier  # noqa: E402
from AbleShare.watcher import Watcher  # noqa: E402
from companion import net  # noqa: E402
from companion.bridge import Bridge  # noqa: E402
from companion.session import Guest, Host, RateLimit  # noqa: E402


class Pipe(net.Channel):
    """In-memory stand-in for an iroh channel."""

    def __init__(self, name):
        self.inbox = asyncio.Queue()
        self.file_inbox = asyncio.Queue()
        self.other = None
        self.remote = name
        self.tamper = None  # a test can change bytes on their way out
        net.Channel.__init__(self)

    async def _write(self, data):
        if self.other is not None and not self.other.closed:
            self.other.inbox.put_nowait(json.loads(data))

    async def recv(self):
        if self.closed and self.inbox.empty():
            return None
        return await self.inbox.get()

    async def send_file(self, header, path):
        with open(path, "rb") as f:
            data = f.read()
        if self.tamper:
            data = self.tamper(data)
        if self.other is not None and not self.other.closed:
            self.other.file_inbox.put_nowait((json.loads(json.dumps(header)), data))

    async def next_file(self):
        item = await self.file_inbox.get()
        if item is None:
            return None
        header, data = item

        async def chunks():
            for i in range(0, len(data), 4096):
                yield data[i:i + 4096]
        return header, chunks()

    def _close(self, reason):
        for pipe in (self, self.other):
            if pipe is not None:
                pipe.inbox.put_nowait(None)
                pipe.file_inbox.put_nowait(None)

    def route(self):
        return "direct"


def pipe_pair():
    a, b = Pipe("guest-node"), Pipe("host-node")
    a.other, b.other = b, a
    return a, b


def make_song():
    track = Live.Track("Bass")
    track.devices = [Live.Device("Synth", [Live.DeviceParameter("Device On", 1.0, is_quantized=True),
                                           Live.DeviceParameter("Cutoff", 0.5)])]
    clip = Live.MidiClip("Loop")
    clip.add_note(60, 0.0)
    clip.add_note(64, 1.0)
    track.clip_slots[0].set_clip(clip)
    return Live.Song([track])


class Peer(object):
    """One computer: Live (fake song + real Remote Script parts) and the companion's Bridge."""

    def __init__(self, peer, song):
        self.peer, self.song = peer, song
        self.watcher = Watcher(song, lambda text: None, peer)
        self.applier = Applier(self.watcher)
        self.bridge = Bridge(self, peer)
        self.connected = True
        self.issues = []  # everything this Live could not apply

    def send(self, msg):  # the Live link, companion -> script
        if not self.connected:
            return False
        self.applier.add(msg["ops"], msg.get("acked"))
        return True

    def tick(self):  # one update_display
        Live.deliver_listeners()
        self.watcher.process(1.0)
        self.applier.run(1.0)
        ops, self.watcher.outbox = self.watcher.outbox, []
        if ops:
            self.bridge.from_live(ops)
        issues, self.applier.issues = self.applier.issues, []  # as surface.py sends them
        if issues:
            self.issues.extend(issues)
            self.bridge.from_live_issues(issues)

    @property
    def volume(self):
        return self.song.tracks[0].mixer_device.volume.value


def shared_set():
    """Two copies of the same saved set: the second is the host's file reopened on the guest's PC."""
    host_song = make_song()
    Watcher(host_song, lambda text: None, "hhhh")  # host opens it first and stores IDs; then it's "saved and copied"
    return host_song, Live.reload(host_song)


class SessionTest(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        Live._pending.clear()
        host_song, guest_song = shared_set()
        self.host = Peer("hhhh", host_song)
        self.guest = Peer("gggg", guest_song)
        self.approvals = []
        self.answer = True

        async def approve(info):
            self.approvals.append(info)
            return self.answer
        self.session = Host("hhhh", "Hosty", approve, self.host.bridge.from_session)
        self.host.bridge.session = self.session
        self.tasks = []

    async def asyncTearDown(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def connect(self, peer, name="Guesty"):
        mine, theirs = pipe_pair()
        self.tasks.append(asyncio.ensure_future(self.session.serve(theirs)))
        guest = Guest(peer.peer, name, mine, peer.bridge.from_session)
        refused = await guest.join(timeout=2)
        if refused is None:
            peer.bridge.session = guest
            self.tasks.append(asyncio.ensure_future(guest.run()))
        return guest, refused

    async def settle(self, *peers):
        """Let ticks and messages flow until nothing is moving."""
        peers = peers or (self.host, self.guest)
        for _ in range(20):
            for peer in peers:
                peer.tick()
            await asyncio.sleep(0.005)


class Joining(SessionTest):

    async def test_join_is_approved_and_roster_is_shared(self):
        guest, refused = await self.connect(self.guest)
        self.assertIsNone(refused)
        self.assertEqual(self.approvals[0]["peer"], "gggg")
        self.assertEqual({p["peer"] for p in guest.roster}, {"hhhh", "gggg"})

    async def test_declined(self):
        self.answer = False
        _, refused = await self.connect(self.guest)
        self.assertEqual(refused, "the host declined")
        self.assertEqual(self.session.members, {})

    async def test_peer_id_clash_is_refused_without_asking(self):
        clash = Peer("hhhh", Live.reload(self.host.song))
        _, refused = await self.connect(clash)
        self.assertIn("already in this session", refused)
        self.assertEqual(self.approvals, [])

    async def test_host_leaving_ends_the_session_for_guests(self):
        guest, _ = await self.connect(self.guest)
        run = self.tasks[-1]
        await self.session.close()
        self.assertEqual(await asyncio.wait_for(run, 2), "the host ended the session")


class Syncing(SessionTest):

    async def asyncSetUp(self):
        await SessionTest.asyncSetUp(self)
        await self.connect(self.guest)

    async def test_edits_flow_both_ways(self):
        self.guest.song.tempo = 99
        self.host.song.tracks[0].devices[0].parameters[1].value = 0.8
        await self.settle()
        self.assertEqual(self.host.song.tempo, 99.0)
        self.assertEqual(self.guest.song.tracks[0].devices[0].parameters[1].value, 0.8)

    async def test_notes_flow_both_ways(self):
        self.guest.song.tracks[0].clip_slots[0].clip.add_note(72, 2.0)
        await self.settle()
        pitches = sorted(n.pitch for n in self.host.song.tracks[0].clip_slots[0].clip.get_notes_extended(0, 128, 0, 99))
        self.assertEqual(pitches, [60, 64, 72])

    async def test_my_ops_come_back_only_as_acknowledgements(self):
        self.guest.song.tempo = 101
        await self.settle()
        self.assertGreater(self.guest.watcher.acked, 0)
        self.assertEqual(self.guest.watcher.touched, {})  # nothing left pending
        self.assertEqual(self.guest.applier.skipped, 0)  # its own op was never offered back to apply

    async def test_both_move_the_same_fader_and_end_up_equal(self):
        for host_first, host_value, guest_value in ((True, 0.3, 0.6), (False, 0.2, 0.7)):
            self.host.song.tracks[0].mixer_device.volume.value = host_value
            self.guest.song.tracks[0].mixer_device.volume.value = guest_value
            first, second = (self.host, self.guest) if host_first else (self.guest, self.host)
            first.tick()   # reaches the host's sequencer first: lower seq
            await asyncio.sleep(0.02)  # (a guest's op has to travel; the host's own is stamped on the spot)
            second.tick()  # still before first's op has come back to second: a real clash
            await self.settle()
            # second's edit reached the sequencer later (higher seq), so it wins on both machines
            winner = guest_value if host_first else host_value
            self.assertEqual((self.host.volume, self.guest.volume), (winner, winner))

    async def test_simultaneous_edits_to_different_notes_both_survive(self):
        host_clip = self.host.song.tracks[0].clip_slots[0].clip
        guest_clip = self.guest.song.tracks[0].clip_slots[0].clip
        h = min(host_clip._notes.values(), key=lambda n: n.pitch)
        g = max(guest_clip._notes.values(), key=lambda n: n.pitch)
        h.velocity, g.velocity = 10.0, 20.0
        host_clip.apply_note_modifications([h])
        guest_clip.apply_note_modifications([g])
        self.host.tick()
        self.guest.tick()
        await self.settle()
        for clip in (host_clip, guest_clip):
            self.assertEqual(sorted((n.pitch, n.velocity) for n in clip._notes.values()), [(60, 10.0), (64, 20.0)])

    async def test_device_moves_reach_the_other_live(self):
        self.host.song.tracks[0].insert_device("Auto Filter", 1)
        await self.settle()
        host_track, guest_track = self.host.song.tracks[0], self.guest.song.tracks[0]
        self.assertEqual([d.name for d in guest_track.devices], ["Synth", "Auto Filter"])
        self.host.song.move_device(host_track.devices[1], host_track, 0)
        await self.settle()
        self.assertEqual([d.name for d in guest_track.devices], ["Auto Filter", "Synth"])
        self.assertEqual([d.id for d in self.guest.watcher.model.tracks[0].devices],
                         [d.id for d in self.host.watcher.model.tracks[0].devices])

    async def test_third_peer_sees_everything(self):
        third = Peer("tttt", Live.reload(self.host.song))
        await self.connect(third, "Thirdy")
        self.guest.song.tempo = 111
        await self.settle(self.host, self.guest, third)
        self.assertEqual(third.song.tempo, 111.0)

    async def test_live_reconnect_forgets_old_acknowledgements(self):
        self.guest.song.tempo = 100
        self.guest.tick()  # sent, not yet stamped back
        self.guest.bridge.live_connected({"peer": "gggg"})
        await self.settle()
        self.assertEqual(self.host.song.tempo, 100.0)  # the op still went through...
        self.assertEqual(self.guest.watcher.acked, 0)  # ...but its ack isn't applied to the new script session

    async def test_edits_while_live_is_away_are_counted(self):
        self.guest.connected = False
        self.host.song.tempo = 90
        await self.settle()
        self.assertEqual(self.guest.bridge.lost, 1)


class Rejections(SessionTest):
    """An edit someone's Live can't apply is reported to its author, not only on the PC where it failed."""

    async def asyncSetUp(self):
        await SessionTest.asyncSetUp(self)
        self.guest_session, _ = await self.connect(self.guest)

    @staticmethod
    def group_track(peer):  # every Live refuses this: group tracks can't be created through Live's API
        return {"op": "track.create", "id": peer + ".grp1", "kind": "group", "after": None, "name": "Drums", "lseq": 1}

    async def test_guest_hears_when_the_hosts_live_refuses_its_edit(self):
        self.guest_session.submit([self.group_track("gggg")])
        await self.settle()
        (reporter, issues), = self.guest_session.rejected
        self.assertEqual(reporter, {"peer": "hhhh", "name": "Hosty"})
        self.assertEqual((issues[0]["op"]["op"], issues[0]["op"]["by"]), ("track.create", "gggg"))
        self.assertIn("group tracks", issues[0]["error"])
        self.assertEqual(self.session.rejected, [])

    async def test_host_hears_when_a_guests_live_refuses_its_edit(self):
        self.session.submit([self.group_track("hhhh")])
        await self.settle()
        (reporter, issues), = self.session.rejected
        self.assertEqual(reporter, {"peer": "gggg", "name": "Guesty"})
        self.assertEqual(self.guest_session.rejected, [])

    async def test_a_refusal_goes_only_to_the_author(self):
        third = Peer("tttt", Live.reload(self.host.song))
        third_session, _ = await self.connect(third, "Thirdy")
        third_session.submit([self.group_track("tttt")])
        await self.settle(self.host, self.guest, third)
        self.assertEqual(sorted(r["name"] for r, _ in third_session.rejected), ["Guesty", "Hosty"])
        self.assertEqual((self.session.rejected, self.guest_session.rejected), ([], []))

    def test_summary_keeps_which_op_and_why_but_not_its_contents(self):
        from companion.session import summarize
        (s,) = summarize([{"op": {"op": "clip.create", "id": "a.b", "notes": [{"id": "N1"}], "name": "x" * 500,
                                  "by": "gggg", "seq": 3}, "error": "e" * 1000}])
        self.assertEqual(sorted(s["op"]), ["by", "id", "name", "op", "seq"])
        self.assertEqual((len(s["op"]["name"]), len(s["error"])), (100, 300))
        self.assertEqual((summarize("junk"), summarize([None, {"op": "x"}, {}])), ([], []))


class HostChecks(SessionTest):

    async def asyncSetUp(self):
        await SessionTest.asyncSetUp(self)
        self.guest_session, _ = await self.connect(self.guest)
        self.stamped = []
        original = self.host.bridge.from_session
        self.host.bridge.from_session = lambda ops: (self.stamped.extend(ops), original(ops))
        self.session.deliver = self.host.bridge.from_session

    async def test_bad_and_spoofed_ops_are_cleaned(self):
        self.guest_session.submit([
            {"op": "nuke.everything", "lseq": 1},
            {"op": "song.set", "prop": "tempo", "value": 80},                     # no lseq
            {"op": "song.set", "prop": "tempo", "value": 81, "lseq": 2, "by": "hhhh", "seq": 999},
        ])
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.stamped), 1)
        self.assertEqual(self.stamped[0]["by"], "gggg")    # the host decides who wrote it...
        self.assertNotEqual(self.stamped[0]["seq"], 999)   # ...and its number

    async def test_sequence_numbers_increase(self):
        self.host.song.tempo = 70
        self.guest.song.tempo = 75
        await self.settle()
        seqs = [op["seq"] for op in self.stamped]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(set(seqs)), len(seqs))

    async def test_flooding_peer_is_rate_limited(self):
        ops = [{"op": "song.set", "prop": "tempo", "value": 100, "lseq": i} for i in range(1, 2501)]
        self.guest_session.submit(ops[:1000])
        self.guest_session.submit(ops[1000:2000])
        self.guest_session.submit(ops[2000:])
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.stamped), 2000)  # the burst allowance; the rest is dropped
        self.assertEqual(self.session.members["gggg"].dropped, 500)

    def test_rate_limit_refills(self):
        now = [0.0]
        limit = RateLimit(rate=10, clock=lambda: now[0])
        self.assertTrue(limit.take(40))
        self.assertFalse(limit.take(1))
        now[0] += 1.0
        self.assertTrue(limit.take(10))


if __name__ == "__main__":
    unittest.main()


class ChatAndPings(unittest.IsolatedAsyncioTestCase):
    """Chat goes through the host to everyone; the host sends everyone's ping to all."""

    async def test_chat_reaches_everyone_once_and_pings_are_shared(self):
        said = {"host": [], "bob": [], "cy": []}
        pings = {"host": [], "bob": []}

        async def approve(info):
            return True
        host = Host("hhhh", "Alice", approve, lambda ops: None, on_chat=lambda *m: said["host"].append(m),
                    on_status=pings["host"].append)
        guests, runners, servers = [], [], []
        for peer, name in (("bbbb", "Bob"), ("cccc", "Cy")):
            guest_end, host_end = pipe_pair()
            host_end.rtt_ms = lambda: 37.6
            servers.append(asyncio.ensure_future(host.serve(host_end)))
            key = name.lower()
            guest = Guest(peer, name, guest_end, lambda ops: None, on_chat=lambda *m, k=key: said[k].append(m),
                          on_status=pings[key].append if key in pings else None)
            self.assertIsNone(await guest.join())
            runners.append(asyncio.ensure_future(guest.run()))
            guests.append((guest, guest_end))
        bob = guests[0][0]
        bob.chat("  hi   there ")
        await asyncio.sleep(0.05)
        host.chat("hey")
        bob.chat("   ")  # nothing to say: not sent
        await asyncio.sleep(0.05)
        self.assertEqual(said["host"], [("Bob", "hi there", False), ("Alice", "hey", True)])
        self.assertEqual(said["bob"], [("Bob", "hi there", True), ("Alice", "hey", False)])  # not echoed back
        self.assertEqual(said["cy"], [("Bob", "hi there", False), ("Alice", "hey", False)])
        self.assertEqual(pings["host"][-1]["bbbb"], {"ms": 38, "relayed": False})  # from the guests' first ping
        self.assertEqual(pings["bob"][-1], pings["host"][-1])
        for guest, end in guests:
            end.close()
        await asyncio.wait_for(asyncio.gather(*runners, *servers, return_exceptions=True), 5)
