"""Sessions between companions. The host is the server: it approves joiners, stamps every op with the next
sequence number and relays it to everyone (the author too, as its acknowledgement).

Messages (one JSON object per line):
  guest -> host   {"type":"join","proto":1,"peer":"kngm","name":"Bob"}
  host  -> guest  {"type":"welcome","seq":100,"host":{"peer":..,"name":..},"peers":[..]}  or  {"type":"refused","reason":..}
  guest -> host   {"type":"submit","ops":[{..op..,"lseq":13}]}
  host  -> all    {"type":"ops","ops":[{..op..,"lseq":13,"by":"kngm","seq":101}]}
  host  -> all    {"type":"roster","peers":[{"peer":..,"name":..}]}
  guest -> host   {"type":"rejected","issues":[{"op":{..summary..},"error":..}]}   (its Live could not apply these)
  host  -> author {"type":"rejected","from":{"peer":..,"name":..},"issues":[..]}
  either          {"type":"ping","t":..}  {"type":"pong","t":..}
  host  -> all    {"type":"bye","reason":..}
"""

import asyncio
import json
import logging
import time

from .config import rules

PROTO = 1
JOIN_SECONDS = 10.0        # a joiner must say who it is this quickly
APPROVE_SECONDS = 300.0    # how long the host has to answer an approval prompt
PING_SECONDS = 5.0
SILENCE_SECONDS = 20.0
MAX_OPS_PER_MESSAGE = 1000
MAX_OP_BYTES = 4 * 1024 * 1024   # a clip.create carries every note of the clip
RATE = 500.0               # ops per second per peer, with bursts up to RATE * 4 (duplicating tracks is bursty)
MAX_ISSUES = 50            # per rejected message
SUMMARY_KEYS = ("op", "id", "track", "device", "clip", "class", "name", "prop", "by", "seq")

log = logging.getLogger("ableshare.session")


def summarize(issues):
    """Which op failed and why, without its notes or parameters; also cleans what a peer sent us."""
    out = []
    for issue in issues[:MAX_ISSUES] if isinstance(issues, list) else []:
        op = issue.get("op") if isinstance(issue, dict) else None
        if isinstance(op, dict):
            out.append({"op": {k: (v[:100] if isinstance(v, str) else v) for k, v in op.items()
                               if k in SUMMARY_KEYS and isinstance(v, (str, int, float, bool))},
                        "error": str(issue.get("error", ""))[:300]})
    return out


def show_rejected(reporter, issues):
    """Tell the user that someone's Live refused one of their edits."""
    name = (reporter.get("name") or reporter.get("peer")) if isinstance(reporter, dict) else None
    name = str(name or "someone")[:40]
    for issue in issues:
        op = issue["op"]
        label = op.get("class") or op.get("name") or op.get("id") or op.get("track") or op.get("device") or op.get("clip")
        log.warning("%s's Live could not apply your %s%s (edit #%s), so your sets now differ: %s", name, op.get("op"),
                    " %r" % label if label else "", op.get("seq"), issue["error"])


def clean_ops(ops):
    """Validate a peer's submitted ops; returns (good ops, problems). Never trusts seq/by from a peer."""
    if not isinstance(ops, list) or len(ops) > MAX_OPS_PER_MESSAGE:
        return [], ["ops must be a list of at most %d" % MAX_OPS_PER_MESSAGE]
    good, problems = [], []
    for op in ops:
        if not isinstance(op, dict) or op.get("op") not in rules.KNOWN_OPS:
            problems.append("unknown op %r" % (op.get("op") if isinstance(op, dict) else op,))
        elif not isinstance(op.get("lseq"), int) or isinstance(op.get("lseq"), bool):
            problems.append("op without lseq")
        elif len(json.dumps(op)) > MAX_OP_BYTES:
            problems.append("op too large")
        else:
            good.append({k: v for k, v in op.items() if k not in ("seq", "by")})
    return good, problems


class RateLimit(object):
    """Token bucket: refills at RATE per second."""

    def __init__(self, rate=RATE, clock=time.monotonic):
        self.rate, self.clock = rate, clock
        self.tokens, self.at = rate * 4, clock()

    def take(self, n):
        now = self.clock()
        self.tokens = min(self.rate * 4, self.tokens + (now - self.at) * self.rate)
        self.at = now
        if n > self.tokens:
            return False
        self.tokens -= n
        return True


class Member(object):
    def __init__(self, peer, name, chan):
        self.peer, self.name, self.chan = peer, name, chan
        self.limit = RateLimit()
        self.heard = time.monotonic()
        self.dropped = 0


class Host(object):
    """approve(info) -> awaitable bool; deliver(stamped ops) hands every stamped op to the local Live bridge."""

    def __init__(self, peer, name, approve, deliver):
        self.peer, self.name, self.approve, self.deliver = peer, name, approve, deliver
        self.seq = 0
        self.members = {}
        self.rejected = []  # rejections of the host's own edits: (reporter, issues)

    def roster(self):
        return [{"peer": self.peer, "name": self.name, "host": True}] + \
               [{"peer": m.peer, "name": m.name} for m in self.members.values()]

    def submit(self, ops):
        """The host's own Live edits go through the same sequencer."""
        self._relay(self._stamp(ops, self.peer))

    def report(self, issues):
        """The host's Live could not apply these ops: tell each op's author."""
        self._route(summarize(issues), {"peer": self.peer, "name": self.name})

    def _route(self, issues, reporter):
        by_author = {}
        for issue in issues:
            by_author.setdefault(issue["op"].get("by"), []).append(issue)
        for author, items in by_author.items():
            if author == reporter["peer"]:
                continue  # a peer's own edits are applied by its own Live, never sent back to it
            if author == self.peer:
                self.rejected.append((reporter, items))
                show_rejected(reporter, items)
            elif author in self.members:
                self.members[author].chan.send({"type": "rejected", "from": reporter, "issues": items})

    def _stamp(self, ops, by):
        stamped = []
        for op in ops:
            self.seq += 1
            stamped.append(dict(op, by=by, seq=self.seq))
        return stamped

    def _relay(self, stamped):
        if not stamped:
            return
        for member in list(self.members.values()):
            member.chan.send({"type": "ops", "ops": stamped})
        self.deliver(stamped)

    def _broadcast_roster(self):
        msg = {"type": "roster", "peers": self.roster()}
        for member in self.members.values():
            member.chan.send(msg)
        log.info("in session: %s", ", ".join("%s (%s)" % (p["name"], p["peer"]) for p in msg["peers"]))

    async def serve(self, chan):
        """Handle one guest connection from join to goodbye."""
        member = None
        try:
            member = await self._admit(chan)
            if member is None:
                return
            while True:
                msg = await asyncio.wait_for(chan.recv(), SILENCE_SECONDS)
                if msg is None:
                    break
                member.heard = time.monotonic()
                kind = msg.get("type")
                if kind == "submit":
                    self._submit(member, msg.get("ops"))
                elif kind == "rejected":
                    issues = summarize(msg.get("issues"))
                    if member.limit.take(len(issues)):
                        self._route(issues, {"peer": member.peer, "name": member.name})
                elif kind == "ping":
                    chan.send({"type": "pong", "t": msg.get("t")})
        except asyncio.TimeoutError:
            log.info("%s went silent", member.name if member else chan.remote)
        except Exception as e:
            log.warning("connection from %s failed: %s", chan.remote, e)
        finally:
            await chan.finish("bye")  # a refusal must reach the joiner before we hang up
            if member is not None and self.members.get(member.peer) is member:
                del self.members[member.peer]
                log.info("%s (%s) left", member.name, member.peer)
                self._broadcast_roster()

    async def _admit(self, chan):
        try:
            join = await asyncio.wait_for(chan.recv(), JOIN_SECONDS)
        except asyncio.TimeoutError:
            join = None
        if not join or join.get("type") != "join":
            return self._refuse(chan, "expected a join message")
        peer, name = join.get("peer"), str(join.get("name") or "?")[:40]
        if join.get("proto") != PROTO:
            return self._refuse(chan, "different AbleShare version (protocol %s, host speaks %d)" % (join.get("proto"), PROTO))
        if not isinstance(peer, str) or not rules_peer_ok(peer):
            return self._refuse(chan, "bad peer id")
        if peer == self.peer or peer in self.members:
            return self._refuse(chan, "peer id %s is already in this session; delete %%APPDATA%%\\AbleShare\\peer_id on "
                                      "one of the two computers and restart it" % peer)
        info = {"peer": peer, "name": name, "node": chan.remote}
        try:
            ok = await asyncio.wait_for(self.approve(info), APPROVE_SECONDS)
        except asyncio.TimeoutError:
            ok = False
        if not ok:
            return self._refuse(chan, "the host declined")
        if peer in self.members:  # same peer joined twice while we were asking
            return self._refuse(chan, "already joined")
        member = Member(peer, name, chan)
        self.members[peer] = member
        chan.send({"type": "welcome", "seq": self.seq, "host": {"peer": self.peer, "name": self.name},
                   "peers": self.roster()})
        log.info("%s (%s, node %s) joined", name, peer, chan.remote)
        self._broadcast_roster()
        return member

    def _refuse(self, chan, reason):
        log.info("refused %s: %s", chan.remote, reason)
        chan.send({"type": "refused", "reason": reason})
        return None

    def _submit(self, member, ops):
        ops, problems = clean_ops(ops)
        if problems:
            log.warning("%s sent %d bad ops (%s)", member.name, len(problems), problems[0])
        if ops and not member.limit.take(len(ops)):
            member.dropped += len(ops)
            log.warning("%s is sending too fast: dropped %d ops", member.name, len(ops))
            return
        self._relay(self._stamp(ops, member.peer))

    async def close(self, reason="the host ended the session"):
        for member in list(self.members.values()):
            member.chan.send({"type": "bye", "reason": reason})
        await asyncio.gather(*(m.chan.finish("bye") for m in list(self.members.values())))


def rules_peer_ok(peer):
    return 4 <= len(peer) <= 16 and all(c in "abcdefghijkmnpqrstuvwxyz23456789" for c in peer)


class Guest(object):
    """deliver(stamped ops) hands every op from the host to the local Live bridge."""

    def __init__(self, peer, name, chan, deliver):
        self.peer, self.name, self.chan, self.deliver = peer, name, chan, deliver
        self.roster = []
        self.ended = None   # reason the session ended
        self.rtt = None
        self.rejected = []  # rejections of our edits: (reporter, issues)

    async def join(self, timeout=APPROVE_SECONDS + JOIN_SECONDS):
        """Ask to join; returns None when welcomed, else the reason we weren't."""
        self.chan.send({"type": "join", "proto": PROTO, "peer": self.peer, "name": self.name})
        try:
            reply = await asyncio.wait_for(self.chan.recv(), timeout)
        except asyncio.TimeoutError:
            reply = None
        if reply is None:
            return "no answer from the host"
        if reply.get("type") == "refused":
            return reply.get("reason") or "refused"
        if reply.get("type") != "welcome":
            return "unexpected reply from the host"
        self.roster = reply.get("peers") or []
        return None

    def submit(self, ops):
        return self.chan.send({"type": "submit", "ops": ops})

    def report(self, issues):
        """Our Live could not apply these ops: the host passes each on to its author."""
        issues = summarize(issues)
        if issues:
            self.chan.send({"type": "rejected", "issues": issues})

    async def run(self):
        """Receive from the host until the session ends; returns the reason."""
        pinger = asyncio.ensure_future(self._ping_loop())
        route = None
        try:
            while True:
                msg = await asyncio.wait_for(self.chan.recv(), SILENCE_SECONDS)
                if msg is None:
                    self.ended = self.ended or "lost the connection to the host"
                    break
                kind = msg.get("type")
                if kind == "ops" and isinstance(msg.get("ops"), list):
                    self.deliver(msg["ops"])
                elif kind == "rejected":
                    issues = summarize(msg.get("issues"))
                    if issues:
                        reporter = msg.get("from") if isinstance(msg.get("from"), dict) else {}
                        self.rejected.append((reporter, issues))
                        show_rejected(reporter, issues)
                elif kind == "roster":
                    self.roster = msg.get("peers") or []
                    log.info("in session: %s", ", ".join("%s (%s)" % (p.get("name"), p.get("peer")) for p in self.roster))
                elif kind == "pong" and isinstance(msg.get("t"), (int, float)):
                    self.rtt = round((time.monotonic() - msg["t"]) * 1000)
                    now = self.chan.route()
                    if now != route:
                        route = now
                        log.info("connected to the host: %s, ping %s ms", route, self.rtt)
                elif kind == "ping":
                    self.chan.send({"type": "pong", "t": msg.get("t")})
                elif kind == "bye":
                    self.ended = msg.get("reason") or "the host ended the session"
                    break
        except asyncio.TimeoutError:
            self.ended = "the host stopped answering"
        finally:
            pinger.cancel()
            self.chan.close("bye")
        return self.ended

    async def _ping_loop(self):
        while True:
            self.chan.send({"type": "ping", "t": time.monotonic()})
            await asyncio.sleep(PING_SECONDS)
