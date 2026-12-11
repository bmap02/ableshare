"""Sessions between companions. The host is the server: it approves joiners, stamps every op with the next
sequence number and relays it to everyone (the author too, as its acknowledgement).

Messages (one JSON object per line):
  guest -> host   {"type":"join","proto":1,"peer":"kngm","name":"Bob"}
  host  -> guest  {"type":"welcome","seq":100,"host":{"peer":..,"name":..},"peers":[..],"set":{"name":..,"tracks":[..]}}
                  or  {"type":"refused","reason":..}     (set: the host's open set, so a guest can tell if it has it)
  guest -> host   {"type":"set.request"}   answered by {"type":"set","after":seq,"name":..,"als":{file},"files":[..]}
                  or {"type":"noset","reason":..}   (after: the host's last seq when it saved; files are fetched by hash)
  guest -> host   {"type":"submit","ops":[{..op..,"lseq":13}]}
  host  -> all    {"type":"ops","ops":[{..op..,"lseq":13,"by":"kngm","seq":101}]}
  host  -> all    {"type":"roster","peers":[{"peer":..,"name":..}]}
  guest -> host   {"type":"rejected","issues":[{"op":{..summary..},"error":..}]}   (its Live could not apply these)
  host  -> author {"type":"rejected","from":{"peer":..,"name":..},"issues":[..]}
  guest -> host   {"type":"have","files":[{"hash":..,"name":..,"size":..}]}   (the host fetches each at once)
  either          {"type":"get","hash":..}   answered by the file on a stream of its own, or {"type":"nofile","hash":..}
                  (the host fetches a file it lacks from a guest who has it, then passes it on)
  either          {"type":"ping","t":..}  {"type":"pong","t":..}
  host  -> all    {"type":"status","peers":{peer:{"ms":38,"relayed":false}}}   (each guest's ping to the host)
  guest -> host   {"type":"chat","text":..}   passed on as {"type":"chat","from":{"peer":..,"name":..},"text":..}
  host  -> all    {"type":"bye","reason":..}
"""

import asyncio
import json
import logging
import os
import time

from .config import rules
from .files import HASH_RE

PROTO = 1
JOIN_SECONDS = 10.0        # a joiner must say who it is this quickly
APPROVE_SECONDS = 300.0    # how long the host has to answer an approval prompt
PING_SECONDS = 5.0
SILENCE_SECONDS = 20.0
MAX_OPS_PER_MESSAGE = 1000
MAX_OP_BYTES = 4 * 1024 * 1024   # a clip.create carries every note of the clip
RATE = 500.0               # ops per second per peer, with bursts up to RATE * 4 (duplicating tracks is bursty)
MAX_ISSUES = 50            # per rejected message
MAX_HAVE = 1000            # files announced in one message
FETCH_SECONDS = 600.0      # how long to wait for a file (a big sample over a relay can take minutes)
SET_SECONDS = 1800.0       # how long a guest waits for the host to save and pack its set
MAX_CHAT = 500             # characters in one chat message
SUMMARY_KEYS = ("op", "id", "track", "device", "clip", "class", "name", "prop", "by", "seq")

log = logging.getLogger("ableshare.session")


def clean_name(name):
    """A person's name as shown to everyone: at most 40 characters, without the ", " and "(" that separate people
    in the session list."""
    return str(name or "?").replace(",", " ").replace("(", " ").replace(")", " ").strip()[:40] or "?"


def clean_chat(text):
    """A chat message as shown to everyone, or None if there's nothing to show."""
    text = " ".join(str(text).split())[:MAX_CHAT] if isinstance(text, str) else ""
    return text or None


def log_chat(name, text, mine):
    log.info("%s: %s", name, text)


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


def mb(size):
    return "%.1f MB" % (size / 1048576.0)


async def send_file(chan, files, digest):
    """Send a file we have to one peer, on its own stream."""
    path = files.path(digest)
    size = os.path.getsize(path)
    started = time.monotonic()
    try:
        await chan.send_file({"hash": digest, "name": os.path.basename(path), "size": size}, path)
        took = time.monotonic() - started
        log.info("sent %s (%s) to %s in %.1f s (%.1f MB/s)", os.path.basename(path), mb(size), chan.remote, took,
                 size / 1048576.0 / max(took, 1e-3))
    except Exception as e:
        log.warning("could not send %s to %s: %s", os.path.basename(path), chan.remote, e)


async def receive_files(chan, files, who):
    """Store every file this peer sends us, until it goes away."""
    while True:
        item = await chan.next_file()
        if item is None:
            return
        header, chunks = item
        started = time.monotonic()
        try:
            if files is None:
                raise ValueError("this companion doesn't take files")
            path = await files.receive(header, chunks)
            log.info("received %s from %s (%s in %.1f s)", os.path.basename(path), who,
                     mb(os.path.getsize(path)), time.monotonic() - started)
        except Exception as e:
            log.warning("could not receive a file from %s: %s", who, e)
            async for _ in chunks:  # read the rest so the stream ends cleanly
                pass


def file_hashes(entries):
    """The valid hashes in a peer's list of files."""
    out = []
    for entry in entries[:MAX_HAVE] if isinstance(entries, list) else []:
        digest = entry.get("hash") if isinstance(entry, dict) else None
        if isinstance(digest, str) and HASH_RE.match(digest):
            out.append(digest)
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
        self.route = None
        self.ms = None  # ping to this guest, from the connection


class Host(object):
    """approve(info) -> awaitable bool; deliver(stamped ops) hands every stamped op to the local Live bridge."""

    def __init__(self, peer, name, approve, deliver, files=None, set_info=None, provide_set=None, on_chat=None,
                 on_status=None):
        """set_info() -> {"name", "tracks"} of the host's open set or None; provide_set(guest name, saved) -> awaitable
        set manifest or a reason string (saved() is called when the set file is final, and returns the seq then)."""
        self.peer, self.name, self.approve, self.deliver, self.files = peer, clean_name(name), approve, deliver, files
        self.set_info, self.provide_set = set_info, provide_set
        self.packing = None  # the set being packed: one save prompt serves every guest asking meanwhile
        self.on_chat = on_chat or log_chat      # (name, text, mine): a chat message to show
        self.on_status = on_status or (lambda peers: None)  # {peer: {"ms", "relayed"}}: everyone's ping to the host
        self.status_at = 0.0
        self.seq = 0
        self.members = {}
        self.rejected = []  # rejections of the host's own edits: (reporter, issues)
        self.owners = {}    # file hash -> peers who said they have it
        self.asked = set()  # hashes we have asked a guest for and are waiting on
        self.wanted = {}    # file hash -> peers who asked before anyone had it: sent as soon as it arrives

    def roster(self):
        return [{"peer": self.peer, "name": self.name, "host": True}] + \
               [{"peer": m.peer, "name": m.name} for m in self.members.values()]

    def submit(self, ops):
        """The host's own Live edits go through the same sequencer."""
        self._relay(self._stamp(ops, self.peer))

    def chat(self, text, sender=None):
        """A chat message from the host (sender None) or a guest: shown here and passed to every other guest."""
        text = clean_chat(text)
        if text is None:
            return
        who = sender or Member(self.peer, self.name, None)
        msg = {"type": "chat", "from": {"peer": who.peer, "name": who.name}, "text": text}
        for member in self.members.values():
            if member is not sender:  # its author showed it already
                member.chan.send(msg)
        self.on_chat(who.name, text, sender is None)

    def _status(self):
        """Everyone's ping to the host, sent to all at most every few seconds (each guest pings every 5 s)."""
        now = time.monotonic()
        if now - self.status_at < PING_SECONDS / 2:
            return
        self.status_at = now
        peers = {m.peer: {"ms": m.ms, "relayed": m.route == "relay"} for m in self.members.values()}
        for member in self.members.values():
            member.chan.send({"type": "status", "peers": peers})
        self.on_status(peers)

    async def share(self, path):
        """Make a file on the host's PC available to guests; returns its {hash, name, size}."""
        info = await self.files.add(path)
        self.owners.setdefault(info["hash"], set()).add(self.peer)
        return info

    async def fetch(self, digest, timeout=FETCH_SECONDS):
        """A local path for this file, getting it from a guest who has it if needed; None if nobody can send it."""
        if self.files is None:
            return None
        if self.files.path(digest):
            return self.files.path(digest)
        owner = next((self.members[p] for p in self.owners.get(digest, ()) if p in self.members), None)
        if owner is None:
            return None
        future = self.files.wait(digest)
        if digest not in self.asked:
            self.asked.add(digest)
            owner.chan.send({"type": "get", "hash": digest})
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout)
        except asyncio.TimeoutError:
            log.warning("gave up waiting for file %s from %s", digest[:16], owner.name)
            return None
        finally:
            self.asked.discard(digest)

    def need(self, digest):
        """The host's Live will need this file (a guest's audio clip): fetch it in the background."""
        asyncio.ensure_future(self.fetch(digest))

    def _have(self, member, entries):
        for digest in file_hashes(entries):
            self.owners.setdefault(digest, set()).add(member.peer)
            if self.files is not None:
                asyncio.ensure_future(self._fetch_for_waiting(digest))

    async def _fetch_for_waiting(self, digest):
        """Get a newly announced file (the host's own Live will need it), then send it to anyone who asked early."""
        if await self.fetch(digest) is None:
            return
        for peer in self.wanted.pop(digest, set()):
            if peer in self.members:
                await send_file(self.members[peer].chan, self.files, digest)

    async def _serve_get(self, member, digest):
        path = await self.fetch(digest)
        if path is None:
            self.wanted.setdefault(digest, set()).add(member.peer)  # sent when someone announces it
            member.chan.send({"type": "nofile", "hash": digest})
        else:
            await send_file(member.chan, self.files, digest)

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
        member, receiver = None, None
        try:
            member = await self._admit(chan)
            if member is None:
                return
            receiver = asyncio.ensure_future(receive_files(chan, self.files, member.name))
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
                elif kind == "have":
                    self._have(member, msg.get("files"))
                elif kind == "get" and isinstance(msg.get("hash"), str) and HASH_RE.match(msg["hash"]):
                    if member.limit.take(1):
                        asyncio.ensure_future(self._serve_get(member, msg["hash"]))
                elif kind == "nofile":
                    self.owners.get(msg.get("hash"), set()).discard(member.peer)
                elif kind == "chat" and member.limit.take(1):
                    self.chat(msg.get("text"), member)
                elif kind == "set.request" and member.limit.take(1):
                    asyncio.ensure_future(self._send_set(member))
                elif kind == "ping":
                    chan.send({"type": "pong", "t": msg.get("t")})
                    if member is not None and chan.route() != member.route:
                        member.route = chan.route()
                        log.info("connection to %s: %s", member.name, member.route)
                    ms = chan.rtt_ms()
                    member.ms = round(ms) if isinstance(ms, (int, float)) else None
                    self._status()
        except asyncio.TimeoutError:
            log.info("%s went silent", member.name if member else chan.remote)
        except Exception as e:
            log.warning("connection from %s failed: %s", chan.remote, e)
        finally:
            if receiver is not None:
                receiver.cancel()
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
        peer, name = join.get("peer"), clean_name(join.get("name"))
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
                   "peers": self.roster(), "set": self.set_info() if self.set_info else None})
        log.info("%s (%s, node %s) joined", name, peer, chan.remote)
        self._broadcast_roster()
        return member

    async def _send_set(self, member):
        """Pack the host's set (asking the host to save it first) and send the list of its files to this guest."""
        if self.provide_set is None:
            return member.chan.send({"type": "noset", "reason": "the host can't send its set"})
        if self.packing is None or self.packing.done():
            self.packing = asyncio.ensure_future(self._pack(member.name))
        try:
            result = await asyncio.shield(self.packing)
        except Exception as e:
            log.warning("could not send the set to %s: %s", member.name, e)
            result = str(e)
        if isinstance(result, dict):
            log.info("sending the set %s to %s (%d files)", result.get("name"), member.name, len(result["files"]) + 1)
            member.chan.send(dict(result, type="set"))
        else:
            member.chan.send({"type": "noset", "reason": result or "the host didn't send its set"})

    async def _pack(self, guest_name):
        saved = {}

        def mark():
            saved["seq"] = self.seq
            return self.seq
        result = await self.provide_set(guest_name, mark)
        return dict(result, after=saved.get("seq", self.seq)) if isinstance(result, dict) else result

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

    def __init__(self, peer, name, chan, deliver, files=None, on_chat=None, on_status=None):
        self.peer, self.name, self.chan, self.deliver, self.files = peer, name, chan, deliver, files
        self.on_chat = on_chat or log_chat      # (name, text, mine): a chat message to show
        self.on_status = on_status or (lambda peers: None)  # {peer: {"ms", "relayed"}}: everyone's ping to the host
        self.requested = set()  # hashes we have asked the host for
        self.roster = []
        self.ended = None   # reason the session ended
        self.rtt = None
        self.rejected = []  # rejections of our edits: (reporter, issues)
        self.host_set = None  # {"name", "tracks"} of the host's open set, from its welcome
        self.set_reply = None  # future for the host's answer to set.request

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
        self.host_set = reply.get("set") if isinstance(reply.get("set"), dict) else None
        return None

    async def request_set(self, timeout=SET_SECONDS):
        """Ask the host for its set: the manifest {"name", "after", "als", "files"}, or the reason it didn't come.
        Needs run() to be running (it receives the answer)."""
        self.set_reply = asyncio.get_running_loop().create_future()
        self.chan.send({"type": "set.request"})
        try:
            return await asyncio.wait_for(asyncio.shield(self.set_reply), timeout)
        except asyncio.TimeoutError:
            return "the host didn't send its set in time"

    def submit(self, ops):
        return self.chan.send({"type": "submit", "ops": ops})

    def chat(self, text):
        text = clean_chat(text)
        if text is not None:
            self.chan.send({"type": "chat", "text": text})
            self.on_chat(clean_name(self.name), text, True)

    def report(self, issues):
        """Our Live could not apply these ops: the host passes each on to its author."""
        issues = summarize(issues)
        if issues:
            self.chan.send({"type": "rejected", "issues": issues})

    async def share(self, path):
        """Offer a file on this PC to the session (the host fetches it at once); returns its {hash, name, size}."""
        info = await self.files.add(path)
        self.chan.send({"type": "have", "files": [info]})
        return info

    def need(self, digest):
        """Our Live will need this file (someone's audio clip): fetch it in the background, once."""
        if digest not in self.requested:
            self.requested.add(digest)
            asyncio.ensure_future(self.get(digest))

    async def get(self, digest, timeout=FETCH_SECONDS):
        """A local path for this file, asking the host for it if needed; None if it doesn't come."""
        if self.files.path(digest):
            return self.files.path(digest)
        future = self.files.wait(digest)
        self.requested.add(digest)
        self.chan.send({"type": "get", "hash": digest})
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout)
        except asyncio.TimeoutError:
            return None

    async def run(self):
        """Receive from the host until the session ends; returns the reason."""
        pinger = asyncio.ensure_future(self._ping_loop())
        receiver = asyncio.ensure_future(receive_files(self.chan, self.files, "the host"))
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
                elif kind == "get" and isinstance(msg.get("hash"), str) and HASH_RE.match(msg["hash"]):
                    if self.files is not None and self.files.path(msg["hash"]):
                        asyncio.ensure_future(send_file(self.chan, self.files, msg["hash"]))
                    else:
                        self.chan.send({"type": "nofile", "hash": msg["hash"]})
                elif kind == "nofile":
                    log.info("nobody has shared file %s yet: it comes when someone does", str(msg.get("hash"))[:16])
                elif kind in ("set", "noset") and self.set_reply is not None and not self.set_reply.done():
                    self.set_reply.set_result(msg if kind == "set" and isinstance(msg.get("als"), dict) and
                                              isinstance(msg.get("files"), list) else str(msg.get("reason"))[:200])
                elif kind == "chat" and isinstance(msg.get("from"), dict) and clean_chat(msg.get("text")):
                    self.on_chat(clean_name(msg["from"].get("name")), clean_chat(msg.get("text")), False)
                elif kind == "status" and isinstance(msg.get("peers"), dict):
                    self.on_status({str(k)[:16]: v for k, v in list(msg["peers"].items())[:50] if isinstance(v, dict)})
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
            receiver.cancel()
            self.chan.close("bye")
            if self.set_reply is not None and not self.set_reply.done():
                self.set_reply.set_result(self.ended or "the session ended")
        return self.ended

    async def _ping_loop(self):
        while True:
            self.chan.send({"type": "ping", "t": time.monotonic()})
            await asyncio.sleep(PING_SECONDS)
