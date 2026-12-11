"""Edits described in plain words, for the window's Activity feed and the test guest."""


def describe_ops(ops, who="You"):
    """Edits in plain words: [(merge key or None, text)], by "You" or a friend's name. Many at once become one
    summary line. The same key twice in a row means the same kind of edit again (the feed counts it up)."""
    return [(key, who + text[3:]) for key, text in _describe(ops)]  # every text starts with "You"


def _describe(ops):
    clip_ops = [op for op in ops if op.get("op", "").startswith(("clip.", "notes."))]
    creates = [op for op in ops if op.get("op") == "clip.create"]
    deletes = [op for op in ops if op.get("op") == "clip.delete"]
    if len(ops) > 4:  # a burst, e.g. many clips changing at once
        tracks = {op["track"] for op in creates if op.get("track")}
        if len(clip_ops) == len(ops):
            where = " on %d track%s" % (len(tracks), "" if len(tracks) == 1 else "s") if tracks else ""
            edited = {op.get("clip") for op in clip_ops if op["op"] not in ("clip.create", "clip.delete")}
            count = max(len(creates), len(deletes)) + len(edited - {op.get("id") for op in creates})
            return [(None, "You changed %d clips%s" % (count, where))]
        return [(None, "You made %d changes" % len(ops))]
    if len(creates) == 1 and len(deletes) == 1 and len(ops) == 2:  # Live replaces a clip that is moved or trimmed
        name = creates[0].get("name") or "a clip"
        return [(("move", name), 'You changed "%s"' % name)]  # moved, trimmed or replaced: the delete has no name
    return [describe_op(op) for op in ops]


def describe_op(op):
    kind, prop, value = op.get("op"), op.get("prop"), op.get("value")
    name = op.get("name")
    if kind == "song.set":
        if prop != "tempo":
            return None, "You changed the song's %s" % prop
        return ("tempo",), ("You changed the tempo to %g" % value if isinstance(value, (int, float))
                            else "You changed the tempo")
    if kind == "track.set":
        if prop == "mute":
            return None, "You %s a track" % ("muted" if value else "unmuted")
        return ("rename", op.get("track")), 'You renamed a track to "%s"' % value
    if kind == "mixer.set":
        return ("mixer", op.get("track"), op.get("param")), "You moved a track's %s" % op.get("param")
    if kind == "param.set":
        knob = op.get("name")
        return ("param", op.get("device"), knob or op.get("index")), \
            'You turned "%s"' % knob if knob else "You turned a device knob"
    if kind == "notes.edit":
        return ("notes", op.get("clip")), "You edited notes"
    if kind == "device.set" and prop == "sample":
        return ("sample", op.get("device")), "You loaded a sample into Simpler"
    if kind == "clip.set":
        return ("clip", op.get("clip"), prop), "You changed a clip's %s" % str(prop).replace("_", " ")
    return None, {"track.create": 'You added a track "%s"' % name, "track.delete": "You deleted a track",
                  "track.move": "You reordered tracks", "device.insert": "You added %s" % (name or "a device"),
                  "device.delete": "You removed a device", "device.move": "You reordered devices",
                  "device.set": 'You renamed a device to "%s"' % value, "clip.create": 'You added "%s"' % name,
                  "clip.delete": "You removed a clip"}.get(kind, "You made a change (%s)" % kind)
