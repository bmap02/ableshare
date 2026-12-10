"""AbleShare companion.

    python -m companion                    solo: Live link only (type a JSON op to send it to Live as a test)
    python -m companion host               host a session: prints an invite ticket, asks you to approve joiners
    python -m companion join <ticket>      join a host's session
    python -m companion install            put the Remote Script in Live's User Library (the exe does this itself)
AbleShare.exe takes the same arguments; double-clicked, it asks whether to host or join.
Options: --name NAME (shown to others), --relay default|disabled|https://your-relay
"""

import argparse
import asyncio
import json
import logging
import os
import sys
import threading

from . import config, net
from . import install
from .bridge import Bridge
from .files import Files
from .live_link import LiveLink, app_dir
from .session import Guest, Host

log = logging.getLogger("ableshare")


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
            log.warning("Live could not apply %s: %s", json.dumps(issue.get("op")), issue.get("error"))


async def run(args):
    settings = config.load_config()
    if args.name:
        settings["name"] = args.name
    if args.relay:
        settings["relay"] = args.relay
    peer = config.peer_id()
    loop = asyncio.get_running_loop()
    console = Console(loop)

    bridge = Bridge(None, peer)

    def from_live(msg):
        if msg.get("type") == "ops" and isinstance(msg.get("ops"), list):
            for op in msg["ops"]:
                log.info("Live op: %s", json.dumps(op))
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
            await host(settings, peer, console, bridge)
        elif args.mode == "join":
            await join(settings, peer, args.ticket, bridge)
        else:
            console.on_json = lambda ops: live.send({"type": "ops", "ops": ops}) or log.warning("Live is not connected")
            await asyncio.Event().wait()
    finally:
        await live.stop()


async def host(settings, peer, console, bridge):
    endpoint = await net.bind(settings, config.node_key())
    try:
        if settings["relay"] != "disabled":
            try:
                await asyncio.wait_for(endpoint.online(), 15)
            except asyncio.TimeoutError:
                log.warning("no relay reachable yet: guests on other networks may not get through")
        session = Host(peer, settings["name"], console.approve, bridge.from_session, Files())
        bridge.session = session
        invite = net.ticket(endpoint)
        with open(os.path.join(app_dir(), "invite.txt"), "w", encoding="utf-8") as f:
            f.write(invite)
        print("\nHosting as %s (peer %s, node %s). Send this invite to a friend (also saved in %s):\n\n%s\n"
              % (settings["name"], peer, endpoint.id().fmt_short(), os.path.join(app_dir(), "invite.txt"), invite),
              flush=True)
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


async def join(settings, peer, ticket, bridge):
    endpoint = await net.bind(settings, config.node_key())
    try:
        log.info("connecting to the host...")
        chan = await net.dial(endpoint, ticket)
        guest = Guest(peer, settings["name"], chan, bridge.from_session, Files())
        log.info("connected (%s); waiting for the host to approve you...", chan.route())
        refused = await guest.join()
        if refused:
            log.error("could not join: %s", refused)
            return
        log.info("joined. In session: %s", ", ".join("%s (%s)" % (p.get("name"), p.get("peer")) for p in guest.roster))
        bridge.session = guest
        try:
            reason = await guest.run()
        finally:
            bridge.session = None
        log.info("session ended: %s", reason)
    finally:
        await endpoint.close()


def ask(args):
    """Double-clicked exe: no arguments, so ask what to do."""
    print("AbleShare - edit one Ableton Live set together.\n")
    while args.mode == "solo":
        choice = input("Host a session (h) or join one (j)? ").strip().lower()
        if choice.startswith("h"):
            args.mode = "host"
        elif choice.startswith("j"):
            args.mode = "join"
    if args.mode == "join":
        while not args.ticket:
            ticket = input("Paste the invite your friend sent you: ").strip()
            if net.looks_like_ticket(ticket):
                args.ticket = ticket
            elif ticket:
                print("That isn't an invite. It's the long line starting with \"endpoint\" that the host's window shows.")
    default = config.load_config()["name"]
    name = None
    while name is None:
        name = input("Type your name, as others will see it (Enter keeps %s): " % default).strip()
        if net.looks_like_ticket(name) or len(name) > 40:
            print("That looks like an invite, not a name. Names are up to 40 characters.")
            name = None
    if name and name != default:
        config.save_name(name)  # the default next time
    args.name = args.name or name or None


def main():
    frozen = getattr(sys, "frozen", False)
    parser = argparse.ArgumentParser(prog="AbleShare" if frozen else "python -m companion",
                                     description="AbleShare companion")
    parser.add_argument("mode", nargs="?", choices=("solo", "host", "join", "install"), default="solo")
    parser.add_argument("ticket", nargs="?", help="invite ticket (join)")
    parser.add_argument("--name")
    parser.add_argument("--relay", help="default, disabled, or https URL of your own relay")
    args = parser.parse_args()
    clicked = frozen and len(sys.argv) == 1
    if frozen or args.mode == "install":
        for message in install.install():
            print(message + "\n", flush=True)
    if args.mode == "install":
        return
    try:
        if clicked:
            ask(args)
        if args.mode == "join" and not args.ticket:
            parser.error("join needs the invite ticket")
        os.makedirs(app_dir(), exist_ok=True)
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s AbleShare: %(message)s",
            handlers=[logging.StreamHandler(),
                      logging.FileHandler(os.path.join(app_dir(), "companion.log"), encoding="utf-8")])
        asyncio.run(run(args))
    except (KeyboardInterrupt, EOFError):
        pass
    except ValueError as e:
        log.error("%s", e)
    except Exception:  # shown and logged, not left for after the window closes
        log.exception("AbleShare stopped because of an error")
    finally:
        if clicked:
            input("\nAbleShare has stopped. Press Enter to close this window.")


if __name__ == "__main__":
    main()
