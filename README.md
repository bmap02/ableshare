# AbleShare

Real-time collaborative editing of one Ableton Live 12 set between friends, peer to peer. The host's own PC is the
server.

> **Status:** work in progress. Phases 1–5 are built, pass their offline tests, and are confirmed in Live with the
> test guest on one PC. Next: a real session with a friend's own Live across two networks, then samples (Phase 6).
> See [Progress](#progress).

---

## How it works

```
 Ableton Live                     Companion app (Python 3)                  Other peers
┌──────────────────┐  TCP 127.0.0.1   ┌──────────────────────┐  iroh / QUIC   ┌──────────────┐
│ Remote Script    │◄────────────────►│ Live link · Bridge   │◄──────────────►│ companion    │
│ "AbleShare"      │  JSON lines +    │ Session (host/guest) │  invite ticket │ (+ its Live) │
│ watch · apply    │  per-launch token│                      │  host approves │              │
└──────────────────┘                  └──────────────────────┘                └──────────────┘
```

- **Remote Script** (`remote_script/AbleShare`, runs inside Live's Python 3.11): watches the set and applies
  incoming edits. Live's listeners are only hints; the truth is a diff against an in-memory model, so applying a
  remote edit is never echoed back. Work is capped per display tick and every exception is caught.
- **Companion** (`companion/`, Python 3.11+): bridges Live and the network.
  - **Live link**: newline-delimited JSON over TCP on `127.0.0.1`, on a random port. The companion writes the port
    and a fresh random token to `%APPDATA%\AbleShare\session.json`; the script must send that token first.
  - **Peers**: [iroh](https://iroh.computer) QUIC connections dialled with an invite ticket. The host approves each
    joiner. Connections go direct when possible, otherwise through n0's public relays, or your own relay.
- **Sync**: the host stamps every edit with an increasing sequence number and relays it to everyone.

### Conflict rules
1. The host's sequence number orders all edits; for anything edited twice, the higher number wins everywhere.
2. While my own edit to something is not yet stamped by the host, incoming edits to that same thing are skipped
   (mine will be stamped later and win anyway, so this avoids flicker). Notes are checked one note at a time.
3. Creates are never dropped.
4. A delete beats edits: an edit to something that no longer exists is ignored. Live's log gets one line per unknown
   target (`AbleShare: ignored mixer.set: no track 'kngm.x7q2mz'`), since a target that was never there means the
   sets' IDs have drifted (e.g. a set reopened without saving).

### IDs
Every track, device, MIDI clip and new note gets an ID like `kngm.x7q2mz`: the creating install's peer ID plus
random characters. Track IDs, and each track's device and clip IDs, are saved inside the set, so they survive
moving things, saving and reopening. Duplicated tracks get fresh IDs.

---

## Requirements

- Windows 10/11, Ableton Live 12 (tested with 12.1)
- Only when running from source: Python 3.11 or newer ([python.org](https://www.python.org/downloads/)), with
  "Add to PATH" ticked. AbleShare.exe needs nothing else.

## Install

### The easy way: AbleShare.exe

1. Download **AbleShare.exe** from the [latest release](https://github.com/bmap02/ableshare/releases/latest).
   No Python needed. Windows may say "Windows protected your PC" because the exe isn't signed: click
   **More info → Run anyway**.
2. Double-click it. It puts the Remote Script in Live's User Library (and updates it whenever a newer exe runs),
   then opens the AbleShare window: pick **Host a session** or **Join a session**, enter your name (and the invite to
   join). The host gets a **Copy** button for the invite and a popup for each person who wants to join.
3. Set up Live once: see [Set up in Ableton](#set-up-in-ableton).

The terminal commands below (`host`, `join`, `install`) are for running from source.

### From source (developers)

```powershell
git clone https://github.com/bmap02/ableshare.git
cd ableshare
python -m pip install -r requirements.txt
```

Make Live see the Remote Script by linking it into your User Library. Run this from inside the `ableshare` folder,
in a normal (not Administrator) PowerShell, which starts in `C:\Windows\System32` and would link to nothing. Check
the User Library's location in Live (Settings → Library) and adjust the path if it is elsewhere, e.g. in OneDrive:

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\Documents\Ableton\User Library\Remote Scripts"
cmd /c mklink /J "$env:USERPROFILE\Documents\Ableton\User Library\Remote Scripts\AbleShare" "$PWD\remote_script\AbleShare"
Get-ChildItem "$env:USERPROFILE\Documents\Ableton\User Library\Remote Scripts\AbleShare"   # should list surface.py etc.
```

Then set up Live: see [Set up in Ableton](#set-up-in-ableton).

## Set up in Ableton

Do this once on every PC, after AbleShare.exe has run once (or after linking the script, from source).

1. **Restart Live** (quit it fully). Live only looks for control surfaces when it starts.
2. Open **Settings** (`Ctrl+,`) → **Link, Tempo & MIDI**.
3. In the first free **Control Surface** row, pick **AbleShare**. Leave its **Input** and **Output** on **None**.
4. Close Settings. Live remembers this, so it's on in every set from now on.

**Check it works:** start hosting or joining in AbleShare. Its window (or terminal) shows
`Live connected (… script 0.6.x, Live 12.x)` within a few seconds.

**Before every session:**
- **Everyone opens the same set.** AbleShare matches tracks by IDs it stores inside the set, so each friend needs a
  copy of the host's saved set, not their own version of it. The host uses **File → Collect All and Save** (so the
  samples are inside the project folder), zips the project folder and sends it; friends unzip it and open the `.als`.
  (A later version will send the set automatically when someone joins.)
- **Make changes only while connected.** Anything changed while someone is not in the session makes the sets differ.
- **Save now and then** (`Ctrl+S`), on every PC, so new tracks keep their IDs if someone reopens the set.

**Updating:** after a new AbleShare.exe (or a `git pull`), restart Live so it loads the new script; the version in
`Live connected (… script …)` should match.

**If AbleShare isn't in the Control Surface list:**
- Restart Live fully, then look again.
- Check where Live's User Library is (**Settings → Library → Location of User Library**). AbleShare.exe installs into
  that one; from source, link the script into that folder's `Remote Scripts`.
- Live's log says what happened: `%APPDATA%\Ableton\Live 12.x\Preferences\Log.txt`, lines with `AbleShare:`.

## Use

### Two PCs with AbleShare.exe
1. Both: set up Live ([Set up in Ableton](#set-up-in-ableton)) and open the same set.
2. **Host**: open AbleShare, pick **Host a session**, click **Start hosting**, then **Copy** the invite and send it.
3. **Guest**: open AbleShare, pick **Join a session**, paste the invite, click **Connect to host**.
4. **Host**: click **Yes** when asked whether to let them in.

### Two PCs from source
1. **Host**: save the set. Copy the `.als` and its samples to the guest's PC; both open it in Live.
   (Phase 6 will send the set automatically.)
2. **Host**:
   ```powershell
   python -m companion host --name Alice
   ```
   It prints an invite ticket (also saved in `%APPDATA%\AbleShare\invite.txt`). Send it to the guest.
3. **Guest**:
   ```powershell
   python -m companion join <ticket> --name Bob
   ```
4. **Host**: answer `y` to `Bob (peer …) wants to join. Approve? [y/n]`.
5. Edit away: tempo, track mute/volume/pan, device parameters and MIDI notes sync both ways, and so does adding,
   deleting and renaming tracks, devices and MIDI clips (Session and Arrangement).
   The guest's console shows `connected to the host: direct|relay, ping N ms`.

If the host quits, the session ends for everyone. Windows may ask to let Python through the firewall the first time.

### Test guest (no second Ableton needed)
A stand-in guest with no Live behind it. Run it in a second PowerShell window on the host's PC, or on any other
computer with Python (Ableton not needed) to test a real connection across networks.

1. Start the host as above (`python -m companion host`), with Live open.
2. In another window: `python -m companion.testguest <ticket>`, then approve it in the host window.
3. Type `help` in the test guest. Useful commands:
   - `ids` — IDs it has seen (move a fader or knob in Live first)
   - `tempo 140`, `vol <track> 0.3`, `pan <track> -0.5`, `mute <track> on`, `param <device> <index> <value>`
     — send an edit to Live as if a friend made it
   - `sweep <track>` — moves that track's volume smoothly for 3 s
   - `fight on` — answers every edit you make in Live with a different value for the same thing (a real clash:
     both sides must settle on the same value)
   - `mirror on` — sends your edits back under its own name; `acked … in N ms` shows the round trip
   - `newtrack midi Keys`, `deltrack <track>`, `newdevice <track> [native|plugin|max] <name>` (e.g.
     `newdevice <track> plugin Serum`, `newdevice <track> max LFO`), `deldevice <device>`,
     `newclip <track> <slot>`, `delclip <clip>`, `rename track|device|clip <id> <new name>` — structural edits
   - `order <track> <device> <device> …` — put a track's devices in this order (move a device in Live first: the
     test guest prints the IDs)
   - `newaudio <track> <slot> <path to a .wav>` — drop a sample into a Session slot of an audio track, as a friend
     would (your Live gets the file, then the clip)
   - `share <path to a file>` — offer a file to the session (the host fetches it at once and logs `received …`);
     `get <hash>` — fetch a file through the host (with two test guests: one shares, the other gets)
   - `quit`

It uses its own temporary identity and its own temporary folder for files each run, so it can join from the same PC
as the host.

### Solo (testing one PC)
```powershell
python -m companion
```
Every edit you make in Live is logged as `Live op: …`. Typing an op as one line of JSON sends it to Live as if a
collaborator made it, for example:

```json
{"op":"song.set","prop":"tempo","value":128}
{"op":"mixer.set","track":"<track id>","param":"volume","value":0.5}
{"op":"param.set","device":"<device id>","index":1,"value":0.25}
{"op":"notes.edit","clip":"<clip id>","add":[{"id":"N99","pitch":60,"start":0,"dur":1}],"modify":[],"remove":[]}
```
Copy IDs from the `Live op:` lines. Live should change and nothing should be logged back.

### Settings
`%APPDATA%\AbleShare\config.json` (optional):

```json
{"name": "Alice", "relay": "default"}
```
`relay`: `"default"` (n0's public relays), `"disabled"` (direct connections only), or the `https://` URL of your own
iroh relay. Command-line `--name` and `--relay` override it.

Files in `%APPDATA%\AbleShare`: `peer_id` (this install's short ID), `node_key` (its iroh identity — keep private),
`session.json` (Live link port and token, while the companion runs), `invite.txt`, `companion.log`.

Files received from others (samples) go in `Documents\AbleShare\Samples\<first 16 characters of the file's
SHA-256>\<original name>`, so Live shows the original sample name; `index.json` there remembers what is where. A file
you share yourself is not copied. Use Live's **File → Collect All and Save** to copy them into your project.

### Checking the Remote Script
Live's log shows what the script is doing:

```powershell
Select-String -Path "$env:APPDATA\Ableton\Live 12*\Preferences\Log.txt" -Pattern "AbleShare:" | Select-Object -Last 10
```
At startup it logs `started vX`, `probe: …` (which Live objects can store IDs) and `peer …, watching N tracks`.

---

## Development

```powershell
python -m unittest discover -s tests -v
```
All tests run offline without Ableton: `tests/fakelive` is a fake `Live` module whose listeners fire late (like
Live's) and whose values are rounded and clamped like Live's. `tests/test_iroh.py` uses real iroh connections on
this PC with relays turned off.

| Path | What |
|---|---|
| `remote_script/AbleShare/surface.py` | Control surface: ties the link, watcher and applier to Live's display tick |
| `remote_script/AbleShare/link.py` | Non-blocking TCP client to the companion |
| `remote_script/AbleShare/model.py` | In-memory model of the set, stable IDs, notes |
| `remote_script/AbleShare/watcher.py` | Listeners → dirty keys → diffs → ops |
| `remote_script/AbleShare/applier.py` | Applies incoming ops within a time budget, without echo |
| `remote_script/AbleShare/rules.py` | Conflict rules (shared with the companion) |
| `remote_script/AbleShare/ids.py` | Peer ID and ID generation |
| `companion/live_link.py` | Token-checked local server for the Remote Script |
| `companion/bridge.py` | Between Live and the session; acknowledgements |
| `companion/session.py` | Host sequencer and guest session |
| `companion/net.py` | iroh transport |
| `companion/config.py` | Settings, peer ID, node key |
| `companion/testguest.py` | Test guest: joins a session without Live, sends and fights edits |
| `tests/` | Offline tests and the fake Live |

The Remote Script must stay compatible with Live's Python 3.11 and use only the standard library.

### Releases

`.github/workflows/build.yml` runs the tests and builds `AbleShare.exe` (PyInstaller, `packaging/build.ps1`) on every
push and pull request. To publish a release, bump `VERSION` in `companion/__init__.py` and
`remote_script/AbleShare/surface.py`, commit, then push a tag:

```powershell
git tag v0.6.8; git push origin v0.6.8
```

### Message formats

Live link (both directions, one JSON object per line):
```json
{"type":"hello","token":"…","proto":1,"peer":"kngm","script":"0.4.0","live":"12.1.0"}
{"type":"welcome","proto":1,"companion":"0.4.0"}
{"type":"ops","ops":[{"op":"mixer.set","track":"kngm.x7q2mz","param":"volume","value":0.8,"lseq":13}]}
{"type":"ops","ops":[…edits by others…],"acked":13}
{"type":"issues","issues":[{"op":{…},"error":"…"}]}
{"type":"ping","t":…}  {"type":"pong","t":…}
```

Between companions (iroh, ALPN `ableshare/1`):
```json
{"type":"join","proto":1,"peer":"kngm","name":"Bob"}
{"type":"welcome","seq":100,"host":{"peer":"a7cd","name":"Alice"},"peers":[…]}   or   {"type":"refused","reason":"…"}
{"type":"submit","ops":[{…,"lseq":13}]}
{"type":"ops","ops":[{…,"lseq":13,"by":"kngm","seq":101}]}
{"type":"roster","peers":[…]}
{"type":"rejected","issues":[{"op":{"op":"device.insert","class":"Serum","by":"36t6","seq":14,…},"error":"…"}]}
{"type":"rejected","from":{"peer":"kngm","name":"Alice"},"issues":[…]}   (host → the op's author)
{"type":"have","files":[{"hash":"<sha-256>","name":"Kick 808.wav","size":123456}]}   (guest → host; the host fetches each)
{"type":"get","hash":"<sha-256>"}   (either way) → the file on a one-way stream of its own, or {"type":"nofile","hash":…}
```
A file travels on its own one-way QUIC stream: one JSON header line `{"hash","name","size"}`, then the bytes, in
256 KB pieces so sync messages keep flowing. The receiver writes to a `.part` file and keeps it only if the size and
SHA-256 match (and leaves 300 MB of disk free); names are reduced to a plain file name. A guest's file reaches other
guests through the host, which keeps a copy (its own Live needs it). If someone asks before anyone has shared a file,
the host sends it as soon as someone does.
```json
{"type":"bye","reason":"…"}
```

Ops:
- edits: `song.set` (tempo), `track.set` (mute, name), `mixer.set` (volume, pan), `param.set` (device parameter by
  index), `notes.edit` (add / modify / remove notes by note ID), `device.set` (name), `clip.set` (name, loop on/off,
  loop start/end, start/end marker, mute, colour; for audio also warp on/off, warp mode, gain, pitch),
  `device.move` (a track's whole device order), `track.move` (the whole track order; Live's API can't move tracks, so
  receivers are told the order to drag them into)
- creates: `track.create` (kind, name, after which track), `device.insert` (Live device name, name, all parameter
  values, after which device), `clip.create` (Session slot or Arrangement start, length, name, all notes; an audio
  clip has `"kind":"audio"`, its file as `{hash, name, size}` and its settings instead of notes)
- deletes: `track.delete`, `device.delete`, `clip.delete`

```json
{"op":"track.create","id":"kngm.ab12cd","kind":"midi","after":"kngm.7t95i4","name":"Bass"}
{"op":"device.insert","id":"kngm.d4e5f6","track":"kngm.ab12cd","after":null,"name":"Lead","class":"Operator","source":"native","params":[1.0,0.5]}
{"op":"clip.create","id":"kngm.c7h8j9","track":"kngm.ab12cd","place":["slot",2],"length":4.0,"name":"Riff","notes":[…]}
{"op":"clip.create","id":"kngm.a1b2c3","track":"kngm.ef45gh","place":["arr",16.0],"length":4.0,"name":"Drum Loop","kind":"audio","file":{"hash":"<sha-256>","name":"Drum Loop.wav","size":2621440},"props":{"warping":true,"warp_mode":0,"start_marker":0.0,"end_marker":4.0,"loop_start":0.0,"loop_end":4.0,"looping":false,"gain":0.4,"pitch_coarse":0,"pitch_fine":0.0}}
{"op":"track.delete","id":"kngm.ab12cd"}
{"op":"device.move","track":"kngm.ab12cd","order":["kngm.d4e5f6","kngm.x1y2z3"]}
```

### Security notes
- The Live link only listens on `127.0.0.1`, on a random port, and requires the per-launch token as its first
  message; browsers and other programs without the token are refused. There is no code-execution command.
- Peers are identified by their iroh node key (authenticated by QUIC). Only joiners the host approved can send edits.
- The host validates every op, never trusts sequence numbers or authorship sent by peers, and limits each peer to
  200 ops per second.

---

## Progress

| Phase | What | Status |
|---|---|---|
| 1 | Skeleton: Remote Script ↔ companion over authenticated TCP, fake-Live test harness | ✅ built, tested in Live |
| 2 | Watching + echo guard: tempo, volume/pan/mute, device parameters, MIDI notes | ✅ built, tested in Live |
| 3 | Stable IDs surviving reordering, save and reload; peer-prefixed IDs | ✅ built, tested in Live |
| 4 | Two PCs syncing: host sequencer, conflict rules, iroh, join approval | ✅ built, tested in Live, including with a friend on another network (2026-12-09) |
| 5 | Structural ops: create/delete/rename tracks, devices and clips | ✅ built, tested in Live with the test guest |
| 6 | Samples and files: file transfer (done), audio clips (built), joining with the set and samples, plug-in presets | 🔶 file transfer tested in use (a 2.5 MB sample went friend → host → friend, 0.8 s per leg on one PC); audio clips, clip settings, recording and edge drags tested in Live with the test guest; joining and plug-in presets to do |
| 7 | Drift repair: per-track hashes, host resends a track on mismatch | ⏳ |
| 8 | Per-user undo with inverse ops | ⏳ |
| 9 | UI (host/join, approve, roster, direct/relay + ping, chat) and one-click installer | ⏳ |

### Phase notes

**Phase 1 — skeleton.** Companion listens on a random local port with a per-launch token in
`%APPDATA%\AbleShare\session.json`; the script connects without ever blocking Live, pings every 5 s and reconnects
after 15 s of silence. Fake Live harness for offline tests.

**Phase 2 — watching and echo guard.** Listeners mark keys dirty; each tick re-reads them (10 ms budget) and diffs
against the model. Applying a remote edit stores the value Live actually kept (Live rounds tempo, snaps
parameters), so the late listener finds nothing to send. Macro-driven and automation-playing parameters are ignored.
Confirmed in Live: local edits produce one op per tick; a typed tempo op changed Live with no echo.

**Phase 3 — stable IDs.** `<peer>.<random>` IDs stored in each track's saved data; matching by Live object identity
while running. Confirmed in Live: IDs survive moving and duplicating tracks and save/reopen; storing IDs adds nothing
to Undo and doesn't mark an unchanged set as modified. Not yet confirmed in Live: device and clip IDs across reload
(covered offline). IDs written to a set that is never saved are lost on reopen — save before sharing.

**Phase 4 — two PCs.** Host sequencer and conflict rules, iroh transport, join approval, rate limits. Two bugs found
by the tests and fixed: an acknowledgement applied before earlier queued ops let an older remote edit overwrite a
newer local one; a refused joiner's connection closed before the refusal arrived.
A test guest (`python -m companion.testguest`) can join without a second Ableton.
Confirmed in Live with the test guest on the same PC: approval; Live's edits reach the guest in sequence order;
the guest's volume jumps, a 3-second sweep (~30 edits, each acknowledged in 1 ms) and tempo changes land in Live
with no echo; in `fight` mode every clash settled on the higher sequence number (the guest's last answer) and went
quiet when the fader was released. Still to test: a connection across two networks (direct or relayed), notes over
the network, and a guest with its own Live.
Known gaps: both PCs must open the same saved set; edits from others that arrive while your Live is disconnected
are missed (Phase 7 repairs this); the session ends when the host leaves. Not yet covered: return tracks, master,
devices inside racks.

**Phase 5 — structural ops.** Rebuilds now report what changed: new or removed tracks, devices and MIDI clips
become create/delete ops (a new or duplicated track is sent with its devices and clips; devices carry all parameter
values, clips all their notes), and name changes become renames. Applying a peer's create or delete rebuilds the
model at once with the peer's IDs, so Live's later notifications echo nothing. Creates say "after this ID" rather
than an index. A `device.insert` says where the device comes from (`source`, from Live's class name: `Mx…` is Max for
Live, `…Plugin…` a plug-in, anything else Live's own). Live's `insert_device` (12.3+) is used only for Live's own
devices: it refuses plug-ins, and given a Max type such as "Max Audio Effect" it would make the empty template. So
plug-ins and Max for Live devices on any Live, and every device before 12.3, are loaded through Live's browser like a
double-click; the device must be installed on the receiving PC. Where and by what it is searched:
- Live's own: the top level of Audio Effects, Instruments, MIDI Effects and one level of Drums, by type, then name
  (a renamed Simpler keeps its type)
- plug-in: the Plug-Ins folder (up to 4 levels), by name, then type
- Max for Live: Live's sections first (Live's own LFO, Shaper, DS Kick… are Max devices), then the Max for Live
  folder, by name only (`Wobble.amxd` matches a device named Wobble) — never by type, which is the empty template
The browser is read one folder per tick, each logged before it is read (reading the whole browser in one tick crashed
Live 12.1.0), at most 400 folders; results are cached until Live restarts. These rules follow lessons in SameSet's
Remote Script (its empty-template bug, where Live keeps its Max devices); the code here is our own. The target track is selected for an
instant (your selection is put back at once), the op waits up to ~5 s for the device to appear while other edits keep
flowing, edits to that device wait for it, and the model claims it so it isn't echoed. It lands at the end of the
chain unless Live has `move_device`. Without `create_midi_clip`, an Arrangement MIDI clip is created as an empty
Session clip in a free slot, copied into the Arrangement and removed (needs one free slot on that track).
The startup line `probe: …` says which way this Live will do each (`devices via insert_device|browser`,
`arrangement clips via create_midi_clip|session copy`). Browser loading follows the approach used by SameSet,
learned from reading its Remote Script; the code here is our own.
Confirmed in Live 12.1 with the test guest: a peer's track create/rename/delete, Auto Filter loaded through the browser
without a crash, Session clip create/rename/delete, an Arrangement clip through the temporary Session clip (slot
cleaned up), and (before 0.5.6) a peer's plug-in reported instead of added; local clip create, rename, notes and
delete reach the guest. Confirmed in Live 12.1 with the test guest (0.5.7): a peer's Serum (VST, found in Plug-Ins),
LFO (Live's own Max device, found in Audio Effects, not the empty template) and Auto Filter all loaded in order with
no crash, and the selection was restored each time. Live opens a loaded plug-in's window if "Auto-Open Plug-In
Windows" is on in its settings.
Found while testing: when one Live couldn't apply a peer's op (a plug-in, a MIDI clip on an audio track) only that PC
saw the error. Now (companion 0.5.5) every Live's refusals go to the op's author through the host, who sees e.g.
`Alice's Live could not apply your device.insert 'Serum' (edit #14), so your sets now differ: …` (confirmed in Live
with the test guest: the host's Live refusing the guest's Serum reached the guest within ms). The sets still
differ until Phase 7 repairs drift. Still open: the test guest's `ids` lists IDs it sent, even ones that never existed.
Moves (0.5.9): reordering devices on a track sends `device.move` with the track's whole device order (only when
devices that were already there change order; adding or removing isn't a move), applied with `move_device`; the
later reorder wins, and an unacknowledged local reorder holds off incoming ones. Live's API has no way to move a
track (Live's own scripts have none; SameSet doesn't apply its `track.move` either), so a `track.move` is sent and
each receiver is told the order to drag the tracks into, and the author gets the usual "your sets now differ".
A device dragged to another track is seen as deleted on one track and new on the other. If Live refuses part of a
move (an audio effect can't go before a MIDI track's instrument), the rest is still applied, the author is told why, and
the order Live really has is sent to everyone so all sets match. Confirmed in Live 12.1 with the test guest: a local
reorder reached the guest, and a guest's order was applied (Live kept Serum first, as it must).
Moving an Arrangement MIDI clip needs no op of its own: Live replaces the clip with a new one at the new position, so
it syncs as `clip.delete` + `clip.create` (with all notes; the clip gets a new ID). Confirmed in Live 12.1.
Known gaps: plugin *settings* only travel as the parameters Live exposes (presets come with Phase 6); group
tracks can't be created through Live's API; track order can't be synced (see above); contents of racks (chains)
aren't synced yet.

**Phase 6 — samples and audio clips.** Audio clips (Session and Arrangement) are watched like MIDI clips. A new one
is sent as `clip.create` with `"kind":"audio"`, its settings (markers, loop, warp, gain, pitch) and its file: the
companion replaces the local path with the file's `{hash, name, size}` and shares the file first (later ops wait, so
the order holds; the path never leaves the PC). A receiving companion gives Live the path where the file is, or will
be once fetched, and starts fetching it; a path sent by a peer is never passed to Live. The Remote Script parks the
clip until the file exists (up to ~10 minutes; other edits keep flowing, edits to that clip wait), then creates it
with `ClipSlot.create_audio_clip` or `Track.create_audio_clip` (both in Live 12.1; the startup probe reports them).
An Arrangement clip's `length` in `clip.create` is its length **on the timeline** (end − start; it may play its loop
several times), not Live's `length`, which is the loop. Live makes an Arrangement audio clip from a file as long as
the file, and neither loop nor markers change that afterwards; when that's wrong, a temporary Session clip in a free
slot is set to loop over exactly the wanted length, copied into the Arrangement (the copy is as long as the loop),
removed, and the peer's real loop and markers are set on the copy. Moving an Arrangement audio clip syncs like a MIDI
one (delete + create).

Clip settings (0.6.3), for MIDI and audio clips: loop on/off, loop start/end, start/end markers, mute and colour, and
for audio also warp on/off, warp mode, gain and pitch, are sent with a new clip and as `clip.set` when changed later
(applied in a fixed order, twice, because Live refuses a marker that would pass the other one). An **unwarped** audio
clip's loop and markers are in seconds and Live rewrites them itself on every tempo change, so those changes are not
sent (switching Warp on is). A clip **being recorded** is left out until recording stops (Live reports a meaningless
length meanwhile; the track is re-checked every tick while it records), then sent with its real length and notes; a
known clip being overdubbed is kept, not reported deleted. Dragging an Arrangement clip's **edge** keeps the same Live
clip with a new start or end, so it is sent as delete + create — once, after the edges have been still for ~0.5 s
(0.6.4: Live reports an edge drag ~10 times a second; one test drag sent 27 re-creates, all with the loop length
instead of the timeline length). These follow lessons in SameSet's Remote Script
(its recording guard, its tempo-rescaling flood with unwarped clips); the code here is our own. A clip setting a Live
version offers no listener for is logged once and not watched. Not yet: samples inside devices (Simpler, Drum Rack),
warp markers, launch settings.
