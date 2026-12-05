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
import secrets
import sys
import threading
import time

from . import net
from .config import ALPHABET, load_config
from .session import Guest

HELP = """commands:
  ids                          IDs seen so far (copy them into the commands below)
  tempo <bpm>                  set the tempo
  vol <track> <0..1>           track volume          pan <track> <-1..1>    track pan
  mute <track> on|off          track mute            param <device> <index> <value>
  sweep <track> [seconds]      move a track's volume smoothly (default 3 s, 10 edits per second)
  raw <json op>                send any op, e.g. raw {"op":"song.set","prop":"tempo","value":128}
  fight on|off                 answer every edit you make in Live with a different value for the same thing
  mirror on|off                send every edit you make back under the test guest's name (shows round trip)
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
        what = "%s param %s = %s" % (op.get("device"), op.get("index"), op.get("value"))
    elif kind == "notes.edit":
        what = "%s notes +%d ~%d -%d" % (op.get("clip"), len(op.get("add") or []), len(op.get("modify") or []),
                                        len(op.get("remove") or []))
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


def parse(line):
    """A console line -> list of ops to send, or a command tuple, or raises ValueError with a hint."""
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
    if cmd == "param" and len(args) == 3:
        try:
            index = int(args[1])
        except ValueError:
            raise ValueError("parameter index must be a whole number")
        return [{"op": "param.set", "device": args[0], "index": index, "value": num(args[2])}]
    if cmd == "raw" and args:
        op = json.loads(line.split(None, 1)[1])
        return op if isinstance(op, list) else [op]
    if cmd in ("fight", "mirror") and len(args) == 1 and args[0].lower() in ("on", "off"):
        return (cmd, args[0].lower() == "on")
    if cmd == "sweep" and args:
        return ("sweep", args[0], num(args[1]) if len(args) > 1 else 3.0)
    if cmd in ("ids", "help", "quit"):
        return (cmd,)
    raise ValueError("unknown command; type help")


class TestGuest(object):

    def __init__(self, peer, out=print, clock=time.monotonic):
        self.peer, self.out, self.clock = peer, out, clock
        self.session = None   # Guest
        self.lseq = 0
        self.sent = {}        # lseq -> time sent, to report the round trip
        self.fight = self.mirror = False
        self.tracks, self.devices, self.clips = set(), {}, set()

    def submit(self, ops):
        for op in ops:
            self.lseq += 1
            op["lseq"] = self.lseq
            self.sent[self.lseq] = self.clock()
        self.session.submit(ops)

    def deliver(self, stamped):
        for op in stamped:
            if op.get("by") == self.peer:
                started = self.sent.pop(op.get("lseq"), None)
                if started is not None:
                    self.out("   acked %s (seq %s) in %d ms" % (op.get("op"), op.get("seq"),
                                                               round((self.clock() - started) * 1000)))
                continue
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
        if op.get("track"):
            self.tracks.add(op["track"])
        if op.get("op") == "param.set":
            self.devices.setdefault(op.get("device"), set()).add(op.get("index"))
        if op.get("op") == "notes.edit":
            self.clips.add(op.get("clip"))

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
            result = parse(line)
        except ValueError as e:
            self.out("?? %s" % e)
            return True
        if isinstance(result, list):
            if result:
                for op in result:
                    self.out("-> %s" % describe(op))
                self.submit(result)
            return True
        cmd = result[0]
        if cmd == "quit":
            return False
        if cmd == "help":
            self.out(HELP)
        elif cmd == "ids":
            self.out(self.ids_text())
        elif cmd in ("fight", "mirror"):
            setattr(self, cmd, result[1])
            self.out("   %s %s" % (cmd, "on" if result[1] else "off"))
        elif cmd == "sweep":
            asyncio.ensure_future(self.sweep(result[1], result[2]))
        return True


async def run(args):
    settings = load_config()
    settings["relay"] = args.relay or settings["relay"]
    peer = "".join(secrets.choice(ALPHABET) for _ in range(4))  # its own identity, so it can join from the host's PC
    endpoint = await net.bind(settings)  # fresh node key each run
    tester = TestGuest(peer)
    try:
        print("connecting...", flush=True)
        chan = await net.dial(endpoint, args.ticket)
        guest = Guest(peer, args.name, chan, tester.deliver)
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
        await endpoint.close()


def main():
    parser = argparse.ArgumentParser(prog="python -m companion.testguest", description="AbleShare test guest")
    parser.add_argument("ticket")
    parser.add_argument("--name", default="Tester")
    parser.add_argument("--relay", help="default, disabled, or https URL of your own relay")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass
    except ValueError as e:
        print("error: %s" % e)


if __name__ == "__main__":
    main()
