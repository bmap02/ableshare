"""Bridge between the Live link and the session.

Ops from Live carry the script's lseq. We renumber them with our own increasing number (the script restarts
counting when Live reloads it) and remember which script lseq each one was. When the host's stamped copy of one of
our ops comes back, we tell the script how far it has been acknowledged; ops by others are passed on to apply.
With no session, everything is acknowledged at once.
"""

import logging

log = logging.getLogger("ableshare.bridge")


class Bridge(object):

    def __init__(self, live, peer):
        self.live, self.peer = live, peer
        self.session = None      # object with submit(ops); None when solo
        self.cseq = 0
        self.sent = {}           # our number -> script lseq, for the current Live connection
        self.lost = 0            # ops from others that arrived while Live was away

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
        if self.session is None:
            self.live.send({"type": "ops", "ops": [], "acked": self.sent.pop(out[-1]["lseq"])})
            self.sent.clear()
        else:
            self.session.submit(out)

    def from_live_issues(self, issues):
        """Our Live could not apply some ops: let their authors know (our own edits never come back to us)."""
        others = [i for i in issues if isinstance(i, dict) and isinstance(i.get("op"), dict)
                  and i["op"].get("by") not in (None, self.peer)] if isinstance(issues, list) else []
        if others and self.session is not None:
            self.session.report(others)

    def from_session(self, stamped):
        acked, foreign = None, []
        for op in stamped:
            if op.get("by") == self.peer:
                lseq = self.sent.pop(op.get("lseq"), None)
                if lseq is not None:
                    acked = lseq
            else:
                foreign.append(op)
        msg = {"type": "ops", "ops": foreign}
        if acked is not None:
            msg["acked"] = acked
        if (foreign or acked is not None) and not self.live.send(msg) and foreign:
            self.lost += len(foreign)
            log.warning("Live is not connected: %d edits from others were not applied", len(foreign))
