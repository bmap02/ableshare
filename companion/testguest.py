"""Test guest: joins a host's session like a real guest, but with no Live behind it.

    python -m companion.testguest <ticket> [--name Tester] [--relay default|disabled|URL]

Runs on the host's own PC (second PowerShell window) or on any computer with Python, Ableton not needed.
It shows every edit it receives and can send edits of its own. Type `help` for commands.
"""

import argparse
import asyncio
import json
import logging
import math
import os
import secrets
import shutil
import sys
import tempfile
import threading
import time

from . import net
from .activity import describe_ops
from .config import ALPHABET, load_config
from .files import Files
from .session import Guest

HELP = """commands:
  ids                          IDs seen so far (copy them into the commands below)
  say <message>                send a chat message to everyone in the session
  tempo <bpm>                  set the tempo
  vol <track> <0..1>           track volume          pan <track> <-1..1>    track pan
  mute <track> on|off          track mute
  param <device> <index or knob name> <value>   turn a device knob, e.g. param <device> Filter Cutoff 0.8
  sweep <track> [seconds]      move a track's volume smoothly (default 3 s, 10 edits per second)
  newtrack midi|audio [name]   add a track (at the end)        deltrack <track>
  newdevice <track> [native|plugin|max] <Name>
                               add a device by its browser name, as a friend's Live would send it, e.g.
                               newdevice <track> native Auto Filter   newdevice <track> plugin Serum
                               newdevice <track> max LFO
  deldevice <device>           newclip <track> <slot> [beats]  delclip <clip>
  rename track|device|clip <id> <new name>
  order <track> <device> <device> ...   put a track's devices in this order (move one in Live first to see IDs)
  newaudio <track> <slot> <path to a .wav>
                               drop a sample into a Session slot of an audio track, as a friend would
  sample <device> <path to a .wav>   load a sample into a Simpler, as a friend would
  share <path to a file>       offer a file (e.g. a .wav) to the session: the host fetches it at once
  get <hash>                   fetch a file through the host (use the hash another test guest's share printed)
  raw <json op>                send any op, e.g. raw {"op":"song.set","prop":"tempo","value":128}
  fight on|off                 answer every edit you make in Live with a different value for the same thing
  mirror on|off                send every edit you make back under the test guest's name (shows round trip)
  details on|off               show each incoming edit in full (IDs, and the hash to get a file with)
  quit"""

log = logging.getLogger("ableshare.testguest")


def describe(op):
    kind = op.get("op")
    if kind == "song.set":
        what = "tempo = %s" % op.get("value")
    elif kind == "track.set":
        what = "%s %s = %s" % (op.get("track"), op.get("prop"), op.get("value"))
    elif kind == "mixer.set":
        what = "%s %s = %s" % (op.get("track"), op.get("param"), op.get("value"))
    elif kind == "param.set":
        what = "%s param %s = %s" % (op.get("device"), op.get("name") or op.get("index"), op.get("value"))
    elif kind == "notes.edit":
        what = "%s notes +%d ~%d -%d" % (op.get("clip"), len(op.get("add") or []), len(op.get("modify") or []),
                                        len(op.get("remove") or []))
    elif kind == "device.set" and op.get("prop") == "sample":
        info = op.get("file") if isinstance(op.get("file"), dict) else {}
        what = "%s sample %s, get it with: get %s" % (op.get("device"), info.get("name"), info.get("hash"))
    elif kind in ("device.set", "clip.set"):
        what = "%s %s = %s" % (op.get(kind.split(".")[0]), op.get("prop"), op.get("value"))
    elif kind == "track.create":
        what = "%s %s %r after %s" % (op.get("id"), op.get("kind"), op.get("name"), op.get("after"))
    elif kind == "device.insert":
        what = "%s %r (%s) on %s, %d params" % (op.get("id"), op.get("name"), op.get("class"), op.get("track"),
                                                len(op.get("params") or []))
    elif kind == "clip.create" and op.get("kind") == "audio":
        info = op.get("file") if isinstance(op.get("file"), dict) else {}
        what = "%s audio %r on %s at %s, file %s (%.1f MB), get it with: get %s" % (
            op.get("id"), op.get("name"), op.get("track"), op.get("place"), info.get("name"),
            (info.get("size") or 0) / 1048576.0, info.get("hash"))
    elif kind == "clip.create":
        what = "%s %r on %s at %s, %s beats, %d notes" % (op.get("id"), op.get("name"), op.get("track"), op.get("place"),
                                                         op.get("length"), len(op.get("notes") or []))
    elif kind in ("track.delete", "device.delete", "clip.delete"):
        what = op.get("id")
    elif kind == "device.move":
        what = "%s devices now: %s" % (op.get("track"), " ".join(op.get("order") or []))
    elif kind == "track.move":
        what = "tracks now: %s" % " ".join(op.get("order") or [])
    else:
        what = json.dumps(op)
    return "%s: %s" % (kind, what)


def counter(op):
    """A different value for the same thing (for fight mode); None for ops we don't fight."""
    kind, value = op.get("op"), op.get("value")
    if kind == "track.set" and isinstance(value, bool):
        return dict(op, value=not value)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    if kind == "song.set":
        new = value - 5 if value > 900 else value + 5
    elif kind == "mixer.set" and op.get("param") == "pan":
        new = -value if value else 0.5
    elif kind in ("mixer.set", "param.set"):
        new = value - 0.25 if value >= 0.5 else value + 0.25
    else:
        return None
    return dict(op, value=round(new, 6))


def parse(line, new_id=lambda: "test.%s" % secrets.token_hex(3), last_track=None):
    """A console line -> list of ops to send, or a command tuple, or raises ValueError with a hint.
    new_id makes IDs for objects the test guest creates; last_track is where a new track goes after."""
    words = line.split()
    if not words:
        return []
    cmd, args = words[0].lower(), words[1:]

    def num(text):
        try:
            return float(text)
        except ValueError:
            raise ValueError("%r is not a number" % text)

    if cmd == "tempo" and len(args) == 1:
        return [{"op": "song.set", "prop": "tempo", "value": num(args[0])}]
    if cmd in ("vol", "pan") and len(args) == 2:
        return [{"op": "mixer.set", "track": args[0], "param": "volume" if cmd == "vol" else "pan", "value": num(args[1])}]
    if cmd == "mute" and len(args) == 2 and args[1].lower() in ("on", "off"):
        return [{"op": "track.set", "track": args[0], "prop": "mute", "value": args[1].lower() == "on"}]
    if cmd == "param" and len(args) >= 3:
        knob = " ".join(args[1:-1])
        if knob.isdigit():
            return [{"op": "param.set", "device": args[0], "index": int(knob), "value": num(args[-1])}]
        return [{"op": "param.set", "device": args[0], "index": 0, "name": knob, "value": num(args[-1])}]  # by name
    if cmd == "newtrack" and args and args[0] in ("midi", "audio"):
        return [{"op": "track.create", "id": new_id(), "kind": args[0], "after": last_track or "end",
                 "name": " ".join(args[1:]) or "Test " + args[0]}]
    if cmd in ("deltrack", "deldevice", "delclip") and len(args) == 1:
        return [{"op": {"deltrack": "track", "deldevice": "device", "delclip": "clip"}[cmd] + ".delete", "id": args[0]}]
    if cmd == "newdevice" and len(args) >= 2:
        source = args[1] if args[1] in ("native", "plugin", "max") and len(args) >= 3 else None
        name = " ".join(args[2:] if source else args[1:])
        op = {"op": "device.insert", "id": new_id(), "track": args[0], "after": None, "name": name,
              "class": "Max Audio Effect" if source == "max" else name, "params": []}  # what a real Max device sends
        if source:
            op["source"] = source
        return [op]
    if cmd == "newclip" and len(args) in (2, 3):
        try:
            slot = int(args[1])
        except ValueError:
            raise ValueError("slot must be a whole number (0 = first scene)")
        return [{"op": "clip.create", "id": new_id(), "track": args[0], "place": ["slot", slot],
                 "length": num(args[2]) if len(args) == 3 else 4.0, "name": "Test clip", "notes": []}]
    if cmd == "newaudio" and len(args) >= 3:
        try:
            slot = int(args[1])
        except ValueError:
            raise ValueError("slot must be a whole number (0 = first scene)")
        return ("newaudio", args[0], slot, line.split(None, 3)[3].strip().strip('"'), new_id())
    if cmd == "sample" and len(args) >= 2:
        return ("sample", args[0], line.split(None, 2)[2].strip().strip('"'))
    if cmd == "share" and args:
        return ("share", line.split(None, 1)[1].strip().strip('"'))
    if cmd == "get" and len(args) == 1:
        return ("get", args[0].lower())
    if cmd == "order" and len(args) >= 2:
        return [{"op": "device.move", "track": args[0], "order": args[1:]}]
    if cmd == "rename" and len(args) >= 3 and args[0] in ("track", "device", "clip"):
        key = {"track": "track", "device": "device", "clip": "clip"}[args[0]]
        return [{"op": args[0] + ".set", key: args[1], "prop": "name", "value": " ".join(args[2:])}]
    if cmd == "raw" and args:
        op = json.loads(line.split(None, 1)[1])
        return op if isinstance(op, list) else [op]
    if cmd in ("fight", "mirror", "details") and len(args) == 1 and args[0].lower() in ("on", "off"):
        return (cmd, args[0].lower() == "on")
    if cmd == "sweep" and args:
        return ("sweep", args[0], num(args[1]) if len(args) > 1 else 3.0)
    if cmd == "say" and args:
        return ("say", line.split(None, 1)[1].strip())
    if cmd in ("ids", "help", "quit"):
        return (cmd,)
    raise ValueError("unknown command; type help")


class TestGuest(object):

    def __init__(self, peer, out=print, clock=time.monotonic):
        self.peer, self._print, self.clock = peer, out, clock
        self.last_key, self.count = None, 0  # the last edit line, so the same kind again updates it in place
        self.details = False  # "details on": the full op (IDs, file hashes for get) instead of the short line
        self.rewrite = out is not print or sys.stdout.isatty()  # rewriting a line needs a terminal
        self.session = None   # Guest
        self.lseq = 0
        self.sent = {}        # lseq -> time sent, to report the round trip
        self.fight = self.mirror = False
        self.tracks, self.devices, self.clips = set(), {}, set()
        self.last_track = None

    def out(self, line):
        self.last_key = None
        self._print(line)

    def show(self, stamped):
        """Friends' edits as short lines like the window's, e.g. "02:36:48  bmap changed the tempo to 140  (x26)"."""
        names = {p.get("peer"): p.get("name") for p in getattr(self.session, "roster", None) or []}
        foreign = [op for op in stamped if op.get("by") != self.peer]
        if not foreign or self.details:
            return
        who = names.get(foreign[0].get("by")) or foreign[0].get("by") or "someone"
        for key, text in describe_ops(foreign, who):
            line = "%s  %s" % (time.strftime("%H:%M:%S"), text)
            if key is not None and key == self.last_key and self.rewrite:
                self.count += 1
                self._print("\x1b[1A\x1b[2K%s  (x%d)" % (line, self.count))  # rewrite the line above
            else:
                self._print(line)
                self.count = 1
            self.last_key = key

    def submit(self, ops):
        for op in ops:
            self.lseq += 1
            op["lseq"] = self.lseq
            self.sent[self.lseq] = self.clock()
        self.session.submit(ops)

    def deliver(self, stamped):
        self.show(stamped)
        for op in stamped:
            if op.get("by") == self.peer:
                started = self.sent.pop(op.get("lseq"), None)
                if started is not None:
                    self.out("   acked %s (seq %s) in %d ms" % (op.get("op"), op.get("seq"),
                                                               round((self.clock() - started) * 1000)))
                continue
            if self.details:
                self.out("<- %s  %s  (seq %s)" % (op.get("by"), describe(op), op.get("seq")))
            self._remember(op)
            reply = []
            if self.fight:
                answer = counter(op)
                if answer is not None:
                    reply.append(self._clean(answer))
            if self.mirror:
                reply.append(self._clean(op))
            if reply:
                for r in reply:
                    self.out("-> %s" % describe(r))
                self.submit(reply)

    @staticmethod
    def _clean(op):
        return {k: v for k, v in op.items() if k not in ("seq", "by", "lseq")}

    def _remember(self, op):
        kind = op.get("op")
        if op.get("track"):
            self.tracks.add(op["track"])
        if kind == "param.set":
            self.devices.setdefault(op.get("device"), set()).add(str(op.get("name") or op.get("index")))
        elif kind == "notes.edit" or kind == "clip.set":
            self.clips.add(op.get("clip"))
        elif kind == "device.set":
            self.devices.setdefault(op.get("device"), set())
        elif kind == "track.create":
            self.tracks.add(op.get("id"))
            self.last_track = op.get("id")
        elif kind == "device.insert":
            self.devices.setdefault(op.get("id"), set())
        elif kind == "clip.create":
            self.clips.add(op.get("id"))
        elif kind == "track.delete":
            self.tracks.discard(op.get("id"))
        elif kind == "device.delete":
            self.devices.pop(op.get("id"), None)
        elif kind == "clip.delete":
            self.clips.discard(op.get("id"))
        elif kind == "device.move":
            for did in op.get("order") or []:
                self.devices.setdefault(did, set())
        elif kind == "track.move":
            self.tracks.update(op.get("order") or [])

    def ids_text(self):
        lines = ["tracks:  " + (" ".join(sorted(self.tracks)) or "(none yet: move a fader in Live)")]
        for did, indexes in sorted(self.devices.items()):
            lines.append("device:  %s  (parameters %s)" % (did, " ".join(str(i) for i in sorted(indexes))))
        if self.clips:
            lines.append("clips:   " + " ".join(sorted(self.clips)))
        return "\n".join(lines)

    async def sweep(self, track, seconds):
        steps = max(1, int(seconds * 10))
        for i in range(steps + 1):
            value = round(0.5 + 0.35 * math.sin(2 * math.pi * i / steps), 4)
            self.submit([{"op": "mixer.set", "track": track, "param": "volume", "value": value}])
            await asyncio.sleep(0.1)
        self.out("   sweep done")

    def handle(self, line):
        """Run one console line; returns False to quit."""
        try:
            result = parse(line, lambda: "%s.%s" % (self.peer, secrets.token_hex(3)), self.last_track)
        except ValueError as e:
            self.out("?? %s" % e)
            return True
        if isinstance(result, list):
            if result:
                for op in result:
                    self.out("-> %s" % describe(op))
                    self._remember(op)
                self.submit(result)
            return True
        cmd = result[0]
        if cmd == "quit":
            return False
        if cmd == "say":
            self.session.chat(result[1])
        elif cmd == "help":
            self.out(HELP)
        elif cmd == "ids":
            self.out(self.ids_text())
        elif cmd in ("fight", "mirror", "details"):
            setattr(self, cmd, result[1])
            self.out("   %s %s" % (cmd, "on" if result[1] else "off"))
        elif cmd == "sweep":
            asyncio.ensure_future(self.sweep(result[1], result[2]))
        elif cmd == "share":
            asyncio.ensure_future(self.share(result[1]))
        elif cmd == "newaudio":
            asyncio.ensure_future(self.new_audio(*result[1:]))
        elif cmd == "sample":
            asyncio.ensure_future(self.new_sample(*result[1:]))
        elif cmd == "get":
            asyncio.ensure_future(self.get(result[1]))
        return True

    async def share(self, path):
        if os.path.isdir(path):
            self.out("   %s is a folder: give the path of one file in it (e.g. a .wav)" % path)
            return
        try:
            info = await self.session.share(path)
        except OSError as e:
            self.out("   can't share %s: %s" % (path, e))
            return
        self.out("   shared %s (%.1f MB). Its hash, for get on another test guest:\n   %s"
                 % (info["name"], info["size"] / 1048576.0, info["hash"]))

    async def new_audio(self, track, slot, path, cid):
        """Drop a sample into a Session slot, as a friend would: share the file, then send the clip."""
        if not os.path.isfile(path):
            self.out("   %s is not a file" % path)
            return
        info = await self.session.share(path)
        op = {"op": "clip.create", "id": cid, "track": track, "place": ["slot", slot], "length": 4.0,
              "name": os.path.splitext(info["name"])[0], "kind": "audio", "file": info, "props": {}}
        self.out("-> %s" % describe(op))
        self._remember(op)
        self.submit([op])

    async def new_sample(self, device, path):
        """Load a sample into a Simpler, as a friend would: share the file, then send the change."""
        if not os.path.isfile(path):
            self.out("   %s is not a file" % path)
            return
        op = {"op": "device.set", "device": device, "prop": "sample", "file": await self.session.share(path)}
        self.out("-> %s" % describe(op))
        self._remember(op)
        self.submit([op])

    async def get(self, digest):
        started = self.clock()
        path = await self.session.get(digest)
        if path is None:
            self.out("   nobody sent %s" % digest[:16])
        else:
            self.out("   got %s in %.1f s" % (path, self.clock() - started))


async def run(args):
    settings = load_config()
    settings["relay"] = args.relay or settings["relay"]
    peer = "".join(secrets.choice(ALPHABET) for _ in range(4))  # its own identity, so it can join from the host's PC
    endpoint = await net.bind(settings)  # fresh node key each run
    tester = TestGuest(peer)

    def end_counted_line(record):  # a logged status line in between ends the line being counted
        tester.last_key = None
        return True
    handlers = list(logging.getLogger().handlers)
    for handler in handlers:
        handler.addFilter(end_counted_line)
    store = tempfile.mkdtemp(prefix="ableshare-testguest-")  # its own files, apart from the host's, gone at the end
    try:
        print("connecting...", flush=True)
        chan = await net.dial(endpoint, args.ticket)
        guest = Guest(peer, args.name, chan, tester.deliver, Files(store))
        tester.session = guest
        print("waiting for the host to approve %s (peer %s)..." % (args.name, peer), flush=True)
        refused = await guest.join()
        if refused:
            print("could not join: %s" % refused)
            return
        print("joined (%s). Type help for commands." % chan.route(), flush=True)
        loop = asyncio.get_running_loop()
        done = loop.create_future()

        def on_line(line):
            if not tester.handle(line) and not done.done():
                done.set_result("quit")

        def read():
            for line in sys.stdin:
                loop.call_soon_threadsafe(on_line, line.strip())
            loop.call_soon_threadsafe(lambda: done.done() or done.set_result("input closed"))
        threading.Thread(target=read, daemon=True).start()
        session = asyncio.ensure_future(guest.run())
        await asyncio.wait([session, done], return_when=asyncio.FIRST_COMPLETED)
        if session.done():
            print("session ended: %s" % session.result())
        else:
            chan.close("bye")
            session.cancel()
    finally:
        for handler in handlers:
            handler.removeFilter(end_counted_line)
        await endpoint.close()
        shutil.rmtree(store, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(prog="python -m companion.testguest", description="AbleShare test guest")
    parser.add_argument("ticket")
    parser.add_argument("--name", default="Tester")
    parser.add_argument("--relay", help="default, disabled, or https URL of your own relay")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s", datefmt="%H:%M:%S")  # like the window
    if os.name == "nt":
        os.system("")  # turns on the Windows console's escape codes, so a repeated edit can rewrite its line
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass
    except ValueError as e:
        print("error: %s" % e)


if __name__ == "__main__":
    main()
