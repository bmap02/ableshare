<p align="center"><img src="assets/logo-wordmark.svg" alt="AbleShare" width="420"></p>

Edit one Ableton Live 12 set together with friends, each in your own Live, in real time. Free and peer to peer: the
host's own PC is the server, no account needed. No audio is streamed; everyone hears their own Live (talk on Discord).

> **Work in progress.** Tracks, devices, knobs, MIDI and audio clips and samples sync, tested with a friend across two
> networks. Sending the whole set when someone joins, and plug-in presets, are next. See [Progress](#progress).

## What syncs

| Syncs | Not yet |
|---|---|
| Tempo · track mute, volume, pan, name | Track order (Live can't move tracks from a script: you're told the order) |
| Device parameters · adding, removing, reordering devices (Live's own, plug-ins, Max for Live) | Plug-in presets (only the parameters Live shows) |
| MIDI clips and notes, Session and Arrangement | Racks' chains · group tracks |
| Audio clips with their samples (the file is sent automatically) | Samples inside Simpler / Drum Rack |
| Clip settings: loop, markers, warp, gain, pitch, colour | Undo per person (Ctrl+Z undoes friends' edits too) |

## Get started

You need Windows 10/11 and Ableton Live 12.

1. **Download [AbleShare.exe](https://github.com/bmap02/ableshare/releases/latest)** and double-click it. Windows may
   say "Windows protected your PC" because the app isn't signed: click **More info → Run anyway**. It installs its
   part into Live by itself.
2. **Set up Ableton once** (below).
3. **Everyone opens the same set** (below).
4. **Host:** in AbleShare pick **Host a session** → **Start hosting** → **Copy**, and send the invite to your friends.
5. **Friends:** pick **Join a session**, paste the invite → **Connect to host**. The host clicks **Yes** for each.

If the host closes AbleShare, the session ends for everyone.

## Set up Ableton (once)

1. Quit Live fully and open it again (Live only looks for new control surfaces when it starts).
2. **Settings** (`Ctrl+,`) → **Link, Tempo & MIDI**.
3. In a free **Control Surface** row pick **AbleShare**, with **Input** and **Output** on **None**.

That's it for every set from now on. When you start a session, AbleShare shows `Live connected`.

## Before every session

- **Everyone opens the same set.** AbleShare recognises tracks by IDs saved inside the set, so friends need a copy of
  the host's set, not their own version. Host: **File → Collect All and Save**, zip the project folder, send it.
  Friends: unzip it and open the `.als`. (A later version will send the set automatically.)
- **Only change the set while you're connected**, or the copies drift apart.
- **Save now and then** (`Ctrl+S`) on every PC.
- **After updating AbleShare**, restart Live.

## Troubleshooting

| Problem | Try |
|---|---|
| AbleShare isn't in Live's Control Surface list | Quit and reopen Live. Check **Settings → Library** for where your User Library is: AbleShare installs there. |
| AbleShare never says `Live connected` | Check AbleShare is picked as a Control Surface, and the set is open. |
| A friend can't connect | Send the invite from the current session (it changes each time you host). Allow AbleShare through the firewall if Windows asks. |
| An edit didn't arrive | The window's Activity shows why, e.g. a plug-in your friend doesn't have. Make sure you both opened the same set. |
| Something else | Live's log: `%APPDATA%\Ableton\Live 12.x\Preferences\Log.txt` (lines with `AbleShare:`) and `%APPDATA%\AbleShare\companion.log`. |

Received samples are saved in `Documents\AbleShare\Samples`; **Collect All and Save** copies them into your project.

## Progress

| Phase | What | Status |
|---|---|---|
| 1–3 | Live link, watching edits without echoes, IDs that survive saving | ✅ tested in Live |
| 4 | Two PCs: host, invites, approval, conflict rules | ✅ tested with a friend across networks |
| 5 | Adding, removing, renaming and moving tracks, devices and clips | ✅ tested in Live |
| 6 | Samples and audio clips ✅ · sending the set when someone joins, plug-in presets ⏳ | 🔶 in progress |
| 7 | Repairing sets that drift apart | ⏳ |
| 8 | Undo that only undoes your own edits | ⏳ |
| 9 | App window and installer ✅ · who's online, chat ⏳ | 🔶 in progress |

Details per phase: [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md#phase-notes).

## For developers

Running from source, the test guest, settings, message formats and how it all works: see
[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md).
