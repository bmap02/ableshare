<p align="center"><img src="assets/logo-wordmark.svg" alt="AbleShare" width="420"></p>

<p align="center">
  <a href="https://github.com/bmap02/ableshare/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/bmap02/ableshare?label=release&color=6d5dfc"></a>
  <img alt="Status: early development" src="https://img.shields.io/badge/status-early%20development-orange">
  <a href="https://github.com/bmap02/ableshare/actions/workflows/build.yml"><img alt="Build" src="https://github.com/bmap02/ableshare/actions/workflows/build.yml/badge.svg"></a>
  <img alt="Windows 10/11" src="https://img.shields.io/badge/platform-Windows%2010%2F11-0078d4">
  <img alt="Ableton Live 12" src="https://img.shields.io/badge/Ableton%20Live-12-1a1a1a">
  <a href="LICENSE"><img alt="License: Apache 2.0" src="https://img.shields.io/badge/license-Apache%202.0-blue"></a>
  <a href="https://github.com/bmap02/ableshare/releases"><img alt="Downloads" src="https://img.shields.io/github/downloads/bmap02/ableshare/total?color=3ecf8e"></a>
</p>

Edit one Ableton Live 12 set together with friends, each in your own Live, in real time. Free and peer to peer: the
host's own PC is the server, no account needed. No audio is streamed; everyone hears their own Live (talk on Discord).

> **Work in progress.** Tracks, devices, plug-in knobs, MIDI and audio clips and samples sync, tested with a friend
> across two networks, and a friend who joins without the set gets it sent. Full plug-in presets are next. See
> [Progress](#progress).

## Features

✅ works · 🔜 planned · ❌ not possible from a Live script

**Sessions**
- ✅ Host or join from a simple window: copy the invite, friends paste it
- ✅ The host approves each person who wants to join
- ✅ Works across the internet, direct between PCs when possible (relayed otherwise), up to ~5 friends
- ✅ No account, no server to rent, free
- ✅ Joining without the set: the host's set and its samples are sent to you and opened in Live
- ✅ Updates itself: when a new version is out, AbleShare offers it when it opens
- ✅ Uninstall from the window
- ✅ Who's in the session, with each friend's ping beside their name (orange when slow or relayed)
- ✅ Chat: the window's Chat tab, beside Activity

**Mixer and song**
- ✅ Tempo
- ✅ Track volume, pan, mute and name
- ✅ Solo stays your own, so soloing to listen never mutes your friends
- ❌ Track order: Live doesn't let scripts move tracks, so AbleShare tells you which order to drag them into

**Tracks and devices**
- ✅ Adding, deleting and renaming tracks
- ✅ Adding, deleting and reordering devices: Live's own, plug-ins (VST) and Max for Live
- ✅ Device knobs and parameters: Live's own devices and plug-ins (tested with Serum, OTT and Kilohearts), matched
  by name, so each lands on the right knob even when your plug-ins list their knobs in a different order
- ✅ Knobs of big plug-ins like Serum 2 or Vital once you add them with **Configure** (Live hides the rest from
  scripts); a knob a friend's copy doesn't show is reported, never swapped for another
- ✅ A device a friend doesn't have is reported, not silently skipped
- 🔜 Full plug-in presets on save: LFO shapes, mod matrix routings, wavetables (e.g. a whole Serum patch); today
  only the knobs Live shows travel live
- 🔜 Racks (chains inside Instrument/Effect/Drum Racks)
- ❌ Creating group tracks

**Clips and samples**
- ✅ MIDI clips and notes, in Session and Arrangement
- ✅ Audio clips, with their samples sent to friends automatically
- ✅ Moving, trimming and recording clips
- ✅ Clip settings: loop, start/end, warp, gain, pitch, mute, colour
- ✅ Clip launch settings: mode, quantization, legato, velocity
- ✅ Warp markers
- ✅ Samples inside Simpler (loading a friend's sample needs a recent Live 12; Live 12.1 can't)
- 🔜 Samples inside Drum Rack (comes with Racks)
- 🔜 Clip automation

**Coming next**
- 🔜 Repairing sets that drift apart
- 🔜 Undo that only undoes your own edits (today Ctrl+Z can undo a friend's edit too)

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

1. **Open AbleShare.exe once first.** Opening it is what installs AbleShare's part into Live; you can close it again
   right away.
2. **Then quit Live fully and open it again.** Live only looks for new control surfaces when it starts, so a Live
   that was already open won't see AbleShare yet.
3. **Settings** (`Ctrl+,`) → **Link, Tempo & MIDI**.
4. In a free **Control Surface** row pick **AbleShare**, with **Input** and **Output** on **None**.

That's it for every set from now on. When you start a session, AbleShare shows `Live connected`.

## Before every session

- **Everyone opens the same set.** AbleShare recognises tracks by IDs saved inside the set, so friends need the host's
  set, not their own version. When a friend joins without it, AbleShare offers to download it: the friend picks a
  folder, the host is asked to save (`Ctrl+S`), and the set arrives with its samples and opens in Live.
- **Only change the set while you're connected**, or the copies drift apart.
- **Save now and then** (`Ctrl+S`) on every PC.
- **Everyone runs the same AbleShare version.** When a newer one is on GitHub, AbleShare offers to update itself when
  it opens. After updating, restart Live.

To remove AbleShare, click **Uninstall** at the bottom of its window (close Live first). It removes the Remote Script,
AbleShare's settings and logs, and the exe; received samples stay in `Documents\AbleShare\Samples`.

## Troubleshooting

| Problem | Try |
|---|---|
| AbleShare isn't in Live's Control Surface list | Quit and reopen Live. Check **Settings → Library** for where your User Library is: AbleShare installs there. |
| AbleShare never says `Live connected` | Check AbleShare is picked as a Control Surface, and the set is open. |
| A friend can't connect | Send the invite from the current session (it changes each time you host). Allow AbleShare through the firewall if Windows asks. |
| A downloaded set opens with missing samples | In Live, locate one of them in the set's `Samples` folder (Live's File Manager, or hot-swap the sample): Live then finds the rest. |
| "Your Live version is not supported for loading a friend's sample into Simpler" | Update to the newest Live 12: older versions can't load a sample into Simpler from a script. Your own Simpler samples still reach friends. |
| A knob didn't move on a friend's PC | Their plug-in doesn't show that knob to Live: they add it with the plug-in's **Configure** button in Live. The Activity of whoever turned it says so. |
| An edit didn't arrive | The window's Activity shows why, e.g. a plug-in your friend doesn't have. Make sure you both opened the same set. |
| Something else | Live's log: `%APPDATA%\Ableton\Live 12.x\Preferences\Log.txt` (lines with `AbleShare:`) and `%APPDATA%\AbleShare\companion.log`. |

Received samples are saved in `Documents\AbleShare\Samples`; **Collect All and Save** copies them into your project.

## Progress

| Phase | What | Status |
|---|---|---|
| 1–3 | Live link, watching edits without echoes, IDs that survive saving | ✅ tested in Live |
| 4 | Two PCs: host, invites, approval, conflict rules | ✅ tested with a friend across networks |
| 5 | Adding, removing, renaming and moving tracks, devices and clips | ✅ tested in Live |
| 6 | Samples and audio clips ✅ · sending the set when someone joins ✅ · plug-in knobs by name ✅ · Simpler samples, warp markers, launch settings ✅ · plug-in presets ⏳ | 🔶 in progress |
| 7 | Repairing sets that drift apart | ⏳ |
| 8 | Undo that only undoes your own edits | ⏳ |
| 9 | App window, updates and uninstall, who's in the session with pings, chat | ✅ built |

Details per phase: [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md#phase-notes).

## For developers

Running from source, the test guest, settings, message formats and how it all works: see
[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md).

## License

AbleShare is free and open source under the [Apache License 2.0](LICENSE): use it, change it and share it, keeping the
copyright and [NOTICE](NOTICE). Copyright 2026 Benjamin Maples (bmap02). The AbleShare name and logo are not part of
the license, so a modified version needs its own. Ableton and Ableton Live are trademarks of Ableton AG; AbleShare
is not affiliated with Ableton.
