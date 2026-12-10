"""Companion side of the Live link: a token-checked, newline-delimited JSON server on 127.0.0.1.

On start it picks a random port, makes a fresh random token and writes both to session.json in AppData;
the Remote Script reads that file. The first line from a client must be a hello with the token, otherwise
the connection gets an error line and is closed. Only one Live connection is accepted at a time.
"""

import asyncio
import hmac
import json
import logging
import logging.handlers
import os
import secrets

from . import VERSION

PROTO = 1
MAX_LINE = 16 << 20  # one message; a duplicated track with big clips can be several MB
HELLO_SECONDS = 5.0
SILENCE_SECONDS = 15.0  # the script pings every 5 s


def live_set_name():
    """The open set's name from Live's window title ("Esso VIP* - Ableton Live 12 Suite"); None if not found.
    Live 12.1's API doesn't give the set's name or path to a script."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    user32, found = ctypes.windll.user32, []

    def visit(hwnd, _):
        length = user32.GetWindowTextLengthW(hwnd)
        if length and user32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if " - Ableton Live " in buf.value:
                found.append(buf.value)
        return True
    user32.EnumWindows(ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(visit), 0)
    return found[0].rsplit(" - Ableton Live ", 1)[0].rstrip("*").strip() or None if found else None

log = logging.getLogger("ableshare.live")


def app_dir():
    base = os.environ.get("APPDATA") or os.path.expanduser("~/Library/Application Support")
    return os.path.join(base, "AbleShare")


class Rotating(logging.handlers.RotatingFileHandler):
    def doRollover(self):
        try:
            super().doRollover()
        except PermissionError:  # another companion has the file open (Windows can't rename it): keep writing
            self.maxBytes = 0    # and stop retrying until the next start
            if self.stream is None:
                self.stream = self._open()


def log_file():
    """companion.log in AppData, kept to about 5 MB (one older file is kept beside it)."""
    os.makedirs(app_dir(), exist_ok=True)
    return Rotating(os.path.join(app_dir(), "companion.log"), maxBytes=5_000_000, backupCount=1, encoding="utf-8")


def encode(msg):
    return (json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8")


class LiveLink:

    def __init__(self, on_message=None, session_path=None, on_connect=None):
        self.on_message = on_message or (lambda msg: None)
        self.on_connect = on_connect or (lambda hello: None)
        self.session_path = session_path or os.path.join(app_dir(), "session.json")
        self.token = secrets.token_hex(32)
        self.server = self.port = self.writer = None
        self.hello = None  # the connected Live's hello: its script version and the open set's track IDs
        self.rejected = 0

    async def start(self):
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0, limit=MAX_LINE)
        self.port = self.server.sockets[0].getsockname()[1]
        os.makedirs(os.path.dirname(self.session_path), exist_ok=True)
        tmp = self.session_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"port": self.port, "token": self.token, "pid": os.getpid()}, f)
        os.replace(tmp, self.session_path)
        log.info("waiting for Live on 127.0.0.1:%d", self.port)

    async def stop(self):
        if self.writer is not None:
            self.writer.close()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        try:  # remove the session file only if it is still ours (a newer companion may have replaced it)
            with open(self.session_path, "r", encoding="utf-8") as f:
                ours = json.load(f).get("token") == self.token
            if ours:
                os.remove(self.session_path)
        except (OSError, ValueError):
            pass

    def connected(self):
        return self.writer is not None

    def send(self, msg):
        """Call from the event loop thread."""
        if self.writer is None:
            return False
        self.writer.write(encode(msg))
        return True

    async def _client(self, reader, writer):
        try:
            hello = await self._hello(reader, writer)
            if hello is None:
                return
            self.writer, self.hello = writer, hello
            writer.write(encode({"type": "welcome", "proto": PROTO, "companion": VERSION}))
            log.info("Live connected (peer %s, script %s, Live %s)", hello.get("peer"), hello.get("script"), hello.get("live"))
            if hello.get("watching") is False:
                log.warning("AbleShare in Live could not start watching this set, so nothing will sync "
                            "(Live's log has the error: lines with 'AbleShare:' in Preferences\\Log.txt)")
            name = live_set_name()
            if name:
                log.info("Live set: %s", name)
            self.on_connect(hello)
            while True:
                line = await asyncio.wait_for(reader.readline(), SILENCE_SECONDS)
                if not line:
                    break
                msg = json.loads(line)
                if not isinstance(msg, dict):
                    raise ValueError("message is not an object")
                if msg.get("type") == "ping":
                    writer.write(encode({"type": "pong", "t": msg.get("t")}))
                elif msg.get("type") != "pong":
                    self.on_message(msg)
                await writer.drain()
        except asyncio.TimeoutError:
            log.info("Live went silent")
        except (ValueError, ConnectionError) as e:
            log.info("Live connection dropped: %s", e)
        finally:
            if self.writer is writer:
                self.writer = self.hello = None
                log.info("Live disconnected")
            writer.close()

    async def _hello(self, reader, writer):
        """Return the hello message, or None after rejecting the client."""
        try:
            line = await asyncio.wait_for(reader.readline(), HELLO_SECONDS)
            msg = json.loads(line)
        except (asyncio.TimeoutError, ValueError, ConnectionError):
            return await self._reject(writer, "bad_hello", "first line must be a JSON hello")
        if not isinstance(msg, dict) or msg.get("type") != "hello":
            return await self._reject(writer, "bad_hello", "first line must be a JSON hello")
        if not hmac.compare_digest(str(msg.get("token", "")).encode(), self.token.encode()):
            return await self._reject(writer, "bad_token", "token does not match this companion")
        if msg.get("proto") != PROTO:
            return await self._reject(writer, "bad_proto", "companion speaks protocol %d" % PROTO)
        if self.writer is not None:
            return await self._reject(writer, "busy", "another Live is already connected")
        return msg

    async def _reject(self, writer, code, text):
        self.rejected += 1
        log.warning("refused a local connection: %s", code)
        try:
            writer.write(encode({"type": "error", "code": code, "msg": text}))
            await writer.drain()
        except ConnectionError:
            pass
        return None
