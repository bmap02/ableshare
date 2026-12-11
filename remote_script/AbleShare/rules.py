"""Conflict rules, shared by the Remote Script and the companion (this module must not import Live).

- The host stamps every op with an increasing sequence number and everyone applies ops in that order, so for any
  key the op with the highest number is applied last and wins.
- While my own edit to a key has not been stamped yet (its lseq is above my acked mark), incoming edits to that
  key are skipped: mine will get a later number and win everywhere, so applying theirs would only flicker.
- Creates are never skipped. An edit whose target no longer exists is ignored by the applier, so delete wins.
"""

EDIT_OPS = frozenset(("song.set", "track.set", "mixer.set", "param.set", "notes.edit", "device.set", "clip.set",
                      "device.move", "track.move"))
CREATE_OPS = frozenset(("track.create", "device.insert", "clip.create"))
DELETE_OPS = frozenset(("track.delete", "device.delete", "clip.delete"))  # never skipped either: delete wins
KNOWN_OPS = EDIT_OPS | CREATE_OPS | DELETE_OPS


def note_ids(op):
    ids = [n.get("id") for n in (op.get("add") or []) + (op.get("modify") or []) if isinstance(n, dict)]
    return ids + list(op.get("remove") or [])


def edit_keys(op):
    """The conflict keys an op edits."""
    kind = op.get("op")
    if kind == "song.set":
        return [("song", op.get("prop"))]
    if kind == "track.set":
        return [("track", op.get("track"), op.get("prop"))]
    if kind == "mixer.set":
        return [("mixer", op.get("track"), op.get("param"))]
    if kind == "param.set":  # by name: the same knob can sit at different positions on each PC
        return [("param", op.get("device"), op.get("name", op.get("index")))]
    if kind == "notes.edit":
        return [("note", op.get("clip"), nid) for nid in note_ids(op)]
    if kind == "device.set":
        return [("device", op.get("device"), op.get("prop"))]
    if kind == "clip.set":
        return [("clip", op.get("clip"), op.get("prop"))]
    if kind == "device.move":
        return [("order", op.get("track"))]  # a track's whole device order: the later reorder wins
    if kind == "track.move":
        return [("order", None)]
    return []  # creates and deletes edit no shared key


def filter_incoming(op, pending):
    """The part of an incoming op that doesn't clash with my unacknowledged edits; None to skip it entirely.

    pending(key) is True while my own edit to key is unacknowledged.
    """
    kind = op.get("op")
    if kind in CREATE_OPS:
        return op
    if kind == "notes.edit":
        clip = op.get("clip")

        def keep(nid):
            return not pending(("note", clip, nid))
        add = [n for n in op.get("add") or [] if not isinstance(n, dict) or keep(n.get("id"))]
        modify = [n for n in op.get("modify") or [] if not isinstance(n, dict) or keep(n.get("id"))]
        remove = [nid for nid in op.get("remove") or [] if keep(nid)]
        if not (add or modify or remove):
            return None
        return dict(op, add=add, modify=modify, remove=remove)
    if any(pending(key) for key in edit_keys(op)):
        return None
    return op
