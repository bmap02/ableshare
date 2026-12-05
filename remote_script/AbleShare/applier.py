"""Applier: writes incoming ops into Live within a per-tick time budget.

After each write it stores the value Live actually holds (Live rounds tempo and snaps some parameters), so the
late listener for our own write diffs to nothing and is never sent back. Before writing, any pending local edit
to the same key is diffed first, so it is reported rather than silently overwritten.
"""

import time
from collections import deque

from .model import Bad, Missing, number, r
from .rules import filter_incoming
from .watcher import op_keys

MAX_QUEUE = 10000


def clamp(value, param):
    return min(max(value, param.min), param.max)


class Ack(int):
    """Queue marker: my ops up to this lseq have been stamped by the host."""


class Applier(object):

    def __init__(self, watcher, clock=time.time):
        self.watcher, self.clock = watcher, clock
        self.queue = deque()
        self.issues = []  # ops that could not be applied, for the companion
        self.skipped = 0  # incoming edits held off by my own unacknowledged edit to the same key
        self.missing = 0  # incoming edits whose target is gone

    @property
    def model(self):
        return self.watcher.model

    def add(self, ops, acked=None):
        """Queue incoming ops. acked (how far the host has stamped my own ops) is queued after them: it must not
        take effect before the ops that were stamped before it, or those would slip past my pending edits."""
        for i, op in enumerate(ops):
            if len(self.queue) >= MAX_QUEUE:
                self.issues.append({"op": None, "error": "queue full: dropped %d ops" % (len(ops) - i)})
                break
            self.queue.append(op)
        if acked is not None:
            self.queue.append(Ack(acked))

    def run(self, budget):
        deadline = self.clock() + budget
        while self.queue and self.clock() < deadline:
            op = self.queue.popleft()
            if isinstance(op, Ack):
                self.watcher.ack(int(op))
                continue
            try:
                if not isinstance(op, dict):
                    raise Bad("op must be an object")
                handler = getattr(self, "op_" + str(op.get("op")).replace(".", "_"), None)
                if handler is None:
                    raise Bad("unknown op %r" % (op.get("op"),))
                self.watcher.flush(op_keys(op))  # a pending local edit to the same thing is sent first...
                op = filter_incoming(op, self.watcher.pending)  # ...and then wins over this one
                if op is None:
                    self.skipped += 1
                    continue
                handler(op)
            except Missing:
                self.missing += 1
            except Exception as e:  # a bad op is reported and skipped; the rest keep flowing
                self.issues.append({"op": op, "error": "%s: %s" % (type(e).__name__, e)})

    # ------------------------------------------------------------------ ops

    def op_song_set(self, op):
        if op.get("prop") != "tempo":
            raise Bad("song.set supports prop tempo")
        song = self.watcher.song
        song.tempo = min(max(number(op.get("value")), 20.0), 999.0)
        self.model.tempo = r(song.tempo)

    def op_track_set(self, op):
        if op.get("prop") != "mute" or not isinstance(op.get("value"), bool):
            raise Bad("track.set supports prop mute with a true/false value")
        entry = self.model.track(op.get("track"))
        entry.obj.mute = op["value"]
        entry.mute = bool(entry.obj.mute)

    def op_mixer_set(self, op):
        name = op.get("param")
        if name not in ("volume", "pan"):
            raise Bad("mixer.set supports volume and pan")
        entry = self.model.track(op.get("track"))
        param = entry.mixer_param(name)
        param.value = clamp(number(op.get("value")), param)
        setattr(entry, name, r(param.value))

    def op_param_set(self, op):
        device, index = self.model.device(op.get("device")), op.get("index")
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(device.params):
            raise Bad("no parameter %r on %s" % (index, device.id))
        param = device.obj.parameters[index]
        if not param.is_enabled:
            raise Bad("parameter %d on %s is driven by a macro or modulator" % (index, device.id))
        param.value = clamp(number(op.get("value")), param)
        device.params[index] = r(param.value)

    def op_notes_edit(self, op):
        self.model.clip(op.get("clip")).apply(op)
