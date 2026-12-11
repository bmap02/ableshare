"""AbleShare companion.

    python -m companion                    solo: Live link only (type a JSON op to send it to Live as a test)
    python -m companion host               host a session: prints an invite ticket, asks you to approve joiners
    python -m companion join <ticket>      join a host's session
    python -m companion install            put the Remote Script in Live's User Library (the exe does this itself)
    python -m companion uninstall          remove the Remote Script and AbleShare's settings (the samples are kept)
    python -m companion gui                the Host/Join window (what AbleShare.exe opens when double-clicked)
Options: --name NAME (shown to others), --relay default|disabled|https://your-relay
"""

import argparse
import asyncio
import json
import logging
import os
import sys
import threading

from . import config, liveset, net
from . import install
from .bridge import Bridge
from .files import Files
from .live_link import LiveLink, app_dir, live_set_name, log_file
from .session import Guest, Host

OPEN_SET_SECONDS = 600.0  # how long to wait for Live to open a downloaded set (Live may ask to save the old one)

log = logging.getLogger("ableshare")
ops_log = logging.getLogger("ableshare.ops")


class Console(object):
    """Reads stdin on a thread: answers approval prompts (y/n); in solo mode a JSON line is sent to Live."""

    def __init__(self, loop):
        self.loop = loop
        self.asks = []          # futures waiting for y/n, oldest first
        self.on_json = None
        threading.Thread(target=self._read, daemon=True).start()

    async def approve(self, info):
        future = self.loop.create_future()
        self.asks.append(future)
        print("\n>>> %s (peer %s, node %s) wants to join. Approve? [y/n]" % (info["name"], info["peer"], info["node"]),
              flush=True)
        return await future

    def _read(self):
        for line in sys.stdin:
            self.loop.call_soon_threadsafe(self._line, line.strip())

    def _line(self, line):
        while self.asks and self.asks[0].done():
            self.asks.pop(0)
        if self.asks and line.lower() in ("y", "yes", "n", "no"):
            self.asks.pop(0).set_result(line.lower().startswith("y"))
        elif line and self.on_json:
            try:
                data = json.loads(line)
            except ValueError as e:
                log.warning("not JSON: %s", e)
                return
            self.on_json(data if isinstance(data, list) else [data])
        elif line:
            log.info("(nothing is waiting for input)")


def log_live(msg):
    if msg.get("type") == "issues":
        for issue in msg.get("issues", []):
            error = str(issue.get("error"))
            if error.startswith("Unsupported: "):  # something this Live can't do: say so plainly, without the op
                log.warning("%s%s", error[13].upper(), error[14:])
            else:
                log.warning("Live could not apply %s: %s", json.dumps(issue.get("op")), error)


async def run(args, approve=None, on_invite=None, on_ops=None, ui=None):
    """approve/on_invite/on_ops: the window's join prompt, invite display and edit summary; without them, the
    terminal is used. ui: the window's prompts for sending the set (ask(kind, info) -> future, notify(kind, info))."""
    settings = config.load_config()
    if args.name:
        settings["name"] = args.name
    if args.relay:
        settings["relay"] = args.relay
    peer = config.peer_id()
    console = None if approve else Console(asyncio.get_running_loop())

    bridge = Bridge(None, peer)

    def from_live(msg):
        if msg.get("type") == "ops" and isinstance(msg.get("ops"), list):
            for op in msg["ops"]:
                ops_log.info("Live op: %s", json.dumps(op))  # the full edit, for companion.log (the window summarises)
            if on_ops:
                on_ops(msg["ops"])
            bridge.from_live(msg["ops"])
        else:
            log_live(msg)
            if msg.get("type") == "issues":
                bridge.from_live_issues(msg.get("issues"))

    live = LiveLink(on_message=from_live, on_connect=bridge.live_connected)
    bridge.live = live
    await live.start()
    try:
        if args.mode == "host":
            await host(settings, peer, approve or console.approve, bridge, on_invite, live, ui)
        elif args.mode == "join":
            await join(settings, peer, args.ticket, bridge, live, ui)
        else:
            console.on_json = lambda ops: live.send({"type": "ops", "ops": ops}) or log.warning("Live is not connected")
            await asyncio.Event().wait()
    finally:
        await live.stop()


def talk(ui):
    """Chat messages and everyone's ping go to the window's Chat tab and session box (else chat is logged)."""
    if ui is None:
        return {}
    return {"on_chat": lambda name, text, mine: ui.notify("chat", (name, text, mine)),
            "on_status": lambda peers: ui.notify("pings", peers)}


def open_set(live):
    """{"name", "tracks"} of the set open in this Live, or None when Live isn't connected."""
    if live.hello is None:
        return None
    return {"name": live_set_name(), "tracks": live.hello.get("tracks") or []}


def file_time(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


async def provide_set(live, share, ui, guest_name, saved):
    """The host's side of sending its set: find the .als, have the host save it, then pack it."""
    name = live_set_name()
    path = liveset.find_set(name) or config.known_set(name)
    if path is None and ui is not None:
        path = await ui.ask("pick_set", {"guest": guest_name, "name": name})
    if not path or not os.path.isfile(path):
        return "the host couldn't find its set file"
    if name:
        config.remember_set(name, path)
    if ui is not None:  # only the saved file can be sent: ask the host to save, and send it when the file changes
        before = file_time(path)
        choice = ui.ask("save", {"guest": guest_name, "name": name or os.path.basename(path)})
        while not choice.done() and file_time(path) == before:
            await asyncio.sleep(0.5)
        saved()  # edits from here on are sent to the guest as edits, not in the file
        if not choice.done():
            choice.set_result("saved")
            await asyncio.sleep(1.0)  # let Live finish writing
        if choice.result() == "cancel":
            return "the host didn't send its set"
    else:
        saved()
    log.info("packing %s for %s...", os.path.basename(path), guest_name)
    return await liveset.pack(path, share)


async def host(settings, peer, approve, bridge, on_invite=None, live=None, ui=None):
    endpoint = await net.bind(settings, config.node_key())
    try:
        if settings["relay"] != "disabled":
            try:
                await asyncio.wait_for(endpoint.online(), 15)
            except asyncio.TimeoutError:
                log.warning("no relay reachable yet: guests on other networks may not get through")
        session = Host(peer, settings["name"], approve, bridge.from_session, Files(),
                       set_info=(lambda: open_set(live)) if live else None,
                       provide_set=lambda guest, saved: provide_set(live, session.share, ui, guest, saved),
                       **talk(ui))
        bridge.session = session
        if ui is not None:
            ui.notify("chat_ready", session.chat)
        invite = net.ticket(endpoint)
        with open(os.path.join(app_dir(), "invite.txt"), "w", encoding="utf-8") as f:
            f.write(invite)
        print("\nHosting as %s (peer %s, node %s). Send this invite to a friend (also saved in %s):\n\n%s\n"
              % (settings["name"], peer, endpoint.id().fmt_short(), os.path.join(app_dir(), "invite.txt"), invite),
              flush=True)
        if on_invite:
            on_invite(invite)
        tasks = set()
        try:
            while True:
                chan = await net.accept(endpoint)
                if chan is None:
                    break
                task = asyncio.ensure_future(session.serve(chan))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        finally:
            await session.close()
            bridge.session = None
    finally:
        await endpoint.close()


async def get_host_set(guest, live, bridge, ui):
    """When the host's set isn't open in this Live, offer to download it, open it in Live and then sync."""
    theirs = guest.host_set
    if not theirs or not theirs.get("tracks"):
        return
    for _ in range(10):  # Live connects within a few seconds of the companion starting
        if live.hello is not None:
            break
        await asyncio.sleep(0.5)
    mine = open_set(live)
    if mine is not None and liveset.same_set(theirs["tracks"], mine["tracks"]):
        return
    host_name = next((p.get("name") for p in guest.roster if p.get("host")), None) or "the host"
    set_name = str(theirs.get("name") or "%s's set" % host_name)[:80]
    warning = "You don't have %s's set open, so edits won't line up until you both have the same set open." % host_name
    if ui is None:
        return log.warning("%s The window can download it for you.", warning)
    bridge.hold()
    try:
        folder = None
        if await ui.ask("download", {"host": host_name, "name": set_name, "open": mine is not None}):
            folder = await ui.ask("folder", {"name": set_name,
                                             "default": os.path.join(os.path.expanduser("~"), "Documents", "AbleShare",
                                                                     "Sets")})
        if not folder:
            return log.warning("%s", warning)
        ui.notify("set", "Waiting for %s to save the set..." % host_name)
        manifest = await guest.request_set()
        if isinstance(manifest, str):
            return log.warning("could not get the set: %s", manifest)
        ui.notify("set", "Downloading %s..." % set_name)
        als = await liveset.unpack(manifest, folder, guest.get, lambda done, total: ui.notify("progress", (done, total)))
        if als is None:
            return log.warning("could not get the set: its file didn't arrive")
        log.info("received the set %s: %s", set_name, als)
        ui.notify("set", "Opening it in Live. If Live asks about the set that's open now, save it or don't.")
        os.startfile(als)
        for _ in range(int(OPEN_SET_SECONDS * 2)):
            mine = open_set(live)
            if mine is not None and liveset.same_set(theirs["tracks"], mine["tracks"]):
                log.info("Live opened %s: syncing", set_name)
                bridge.release(manifest.get("after"))
                return
            await asyncio.sleep(0.5)
        log.warning("Live didn't open %s: open %s yourself", set_name, als)
    finally:
        ui.notify("set", None)
        if bridge.held is not None:
            bridge.release()


async def join(settings, peer, ticket, bridge, live=None, ui=None):
    endpoint = await net.bind(settings, config.node_key())
    try:
        log.info("connecting to the host...")
        chan = await net.dial(endpoint, ticket)
        guest = Guest(peer, settings["name"], chan, bridge.from_session, Files(), **talk(ui))
        log.info("connected (%s); waiting for the host to approve you...", chan.route())
        refused = await guest.join()
        if refused:
            log.error("could not join: %s", refused)
            return
        log.info("joined. In session: %s", ", ".join("%s (%s)" % (p.get("name"), p.get("peer")) for p in guest.roster))
        bridge.session = guest
        if ui is not None:
            ui.notify("chat_ready", guest.chat)
        checker = asyncio.ensure_future(get_host_set(guest, live, bridge, ui)) if live else None
        try:
            reason = await guest.run()
        finally:
            bridge.session = None
            if checker is not None:
                checker.cancel()
        log.info("session ended: %s", reason)
    finally:
        await endpoint.close()


def main():
    frozen = getattr(sys, "frozen", False)
    parser = argparse.ArgumentParser(prog="AbleShare" if frozen else "python -m companion",
                                     description="AbleShare companion")
    parser.add_argument("mode", nargs="?", choices=("solo", "host", "join", "install", "uninstall", "gui"), default="solo")
    parser.add_argument("ticket", nargs="?", help="invite ticket (join)")
    parser.add_argument("--name")
    parser.add_argument("--relay", help="default, disabled, or https URL of your own relay")
    args = parser.parse_args()
    if args.mode == "gui" or (frozen and len(sys.argv) == 1):  # double-clicked exe: the window
        from . import gui
        return gui.main(run)
    if args.mode == "uninstall":
        for problem in install.uninstall(app_dir()):
            print(problem, flush=True)
        return
    if frozen or args.mode == "install":
        for message in install.install():
            print(message + "\n", flush=True)
    if args.mode == "install":
        return
    try:
        if args.mode == "join" and not args.ticket:
            parser.error("join needs the invite ticket")
        os.makedirs(app_dir(), exist_ok=True)
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s AbleShare: %(message)s",
            handlers=[logging.StreamHandler(),
                      log_file()])
        asyncio.run(run(args))
    except (KeyboardInterrupt, EOFError):
        pass
    except ValueError as e:
        log.error("%s", e)
    except Exception:  # shown and logged, not left for after the window closes
        log.exception("AbleShare stopped because of an error")


if __name__ == "__main__":
    main()
