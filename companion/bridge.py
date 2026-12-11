"""Bridge between the Live link and the session.

Audio clips and Simpler samples: our clip's local file path is replaced by the file's {hash, name, size} and the file is shared before
the op goes out (later ops wait, so the order holds). A peer's clip gets the path where its file is, or will be once
fetched, on this PC.

Ops from Live carry the script's lseq. We renumber them with our own increasing number (the script restarts
counting when Live reloads it) and remember which script lseq each one was. When the host's stamped copy of one of
our ops comes back, we tell the script how far it has been acknowledged; ops by others are passed on to apply.
With no session, everything is acknowledged at once.
"""

import asyncio
import logging

from .files import HASH_RE

log = logging.getLogger("ableshare.bridge")


def carries_file(op):
    """An audio clip, or a Simpler's sample."""
    return "file" in op and (op.get("kind") == "audio" or op.get("prop") == "sample")


class Bridge(object):

    def __init__(self, live, peer):
        self.live, self.peer = live, peer
        self.session = None      # object with submit(ops), share(path), need(hash), files; None when solo
        self.cseq = 0
        self.sent = {}           # our number -> script lseq, for the current Live connection
        self.lost = 0            # ops from others that arrived while Live was away
        self.outgoing = []       # batches waiting for their files to be shared, sent in order
        self.worker = None
        self.held = None         # while this Live doesn't have the host's set open: others' edits wait here

    def live_connected(self, hello):
        self.sent = {}           # acknowledgements for an earlier Live connection mean nothing to this one
        if hello.get("peer") and hello.get("peer") != self.peer:
            log.warning("Live uses peer %s but this companion is %s", hello.get("peer"), self.peer)

    def from_live(self, ops):
        out = []
        for op in ops:
            if not isinstance(op, dict) or not isinstance(op.get("lseq"), int):
                continue
            self.cseq += 1
            self.sent[self.cseq] = op["lseq"]
            out.append(dict(op, lseq=self.cseq))
        if not out:
            return
        if self.session is None or self.held is not None:  # alone, or a set that isn't the session's: not sent
            self.live.send({"type": "ops", "ops": [], "acked": self.sent.pop(out[-1]["lseq"])})
            self.sent.clear()
        elif self.outgoing or any(carries_file(op) for op in out):
            self.outgoing.append(out)  # a file must be shared first; later batches wait so the order holds
            if self.worker is None or self.worker.done():
                self.worker = asyncio.ensure_future(self._send_in_order())
        else:
            self.session.submit(out)

    async def _send_in_order(self):
        while self.outgoing:
            batch = self.outgoing[0]
            for op in batch:
                if carries_file(op):
                    op["file"] = await self._share(op["file"])
            self.outgoing.pop(0)
            if self.session is not None:
                self.session.submit(batch)

    async def _share(self, path):
        """Our clip's file -> {hash, name, size} for the op, shared with the session. The local path never leaves."""
        try:
            return await self.session.share(path)
        except (OSError, AttributeError, TypeError) as e:
            log.warning("could not share %s: %s (friends won't get this clip)", path, e)
            return None

    def _localize(self, op):
        """A peer's audio clip: point it at where its file is (or will be) on this PC, and start fetching it.
        A path a peer sent is never passed to Live."""
        info, files = op.get("file"), getattr(self.session, "files", None)
        if not isinstance(info, dict) or files is None or not HASH_RE.match(str(info.get("hash"))):
            return dict(op, file=None)
        digest = info["hash"]
        path = files.path(digest)
        if path is None:
            path = files.target(digest, info.get("name"))
            self.session.need(digest)
        return dict(op, file=path)

    def from_live_issues(self, issues):
        """Our Live could not apply some ops: let their authors know (our own edits never come back to us)."""
        others = [i for i in issues if isinstance(i, dict) and isinstance(i.get("op"), dict)
                  and i["op"].get("by") not in (None, self.peer)] if isinstance(issues, list) else []
        if others and self.session is not None:
            self.session.report(others)

    def hold(self):
        """Keep others' edits until release(): this Live has another set open (the host's is on its way)."""
        if self.held is None:
            self.held = []

    def release(self, after=None):
        """Apply the kept edits, only those the host stamped after `after` (its set file already has the rest)."""
        held, self.held = self.held or [], None
        if after is not None:
            held = [op for op in held if isinstance(op.get("seq"), int) and op["seq"] > after]
        if held:
            self.from_session(held)

    def from_session(self, stamped):
        if self.held is not None:
            self.held.extend(op for op in stamped if op.get("by") != self.peer)
            return
        acked, foreign = None, []
        for op in stamped:
            if op.get("by") == self.peer:
                lseq = self.sent.pop(op.get("lseq"), None)
                if lseq is not None:
                    acked = lseq
            else:
                foreign.append(self._localize(op) if carries_file(op) else op)
        msg = {"type": "ops", "ops": foreign}
        if acked is not None:
            msg["acked"] = acked
        if (foreign or acked is not None) and not self.live.send(msg) and foreign:
            self.lost += len(foreign)
            log.warning("Live is not connected: %d edits from others were not applied", len(foreign))
