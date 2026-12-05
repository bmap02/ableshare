"""Non-blocking client for the companion app. tick() is called from Live's display tick and never waits.

The companion listens on a random 127.0.0.1 port and writes {port, token} to session.json in the user's
AppData. We connect, send a hello carrying the token, and exchange newline-delimited JSON after its welcome.
"""

import errno
import json
import os
import select
import socket
import time

from .ids import app_dir

PROTO = 1
MAX_LINE = 16 << 20  # must match the companion
IN_PROGRESS = {0, errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY, 10035, 10036}  # 1003x: Winsock codes


def session_path():
    return os.path.join(app_dir(), "session.json")


def encode(msg):
    return (json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8")


class Link(object):
    retry_seconds = 2.0    # between connection attempts
    ping_seconds = 5.0
    silence_seconds = 15.0  # nothing heard for this long: reconnect

    def __init__(self, log, on_message, hello=None, path=None, clock=time.time):
        self.log, self.on_message, self.clock = log, on_message, clock
        self.hello = dict(hello or {})
        self.path = path or session_path()
        self.sock, self.state = None, "idle"  # idle | connecting | handshake | ready
        self.inbuf = self.outbuf = b""
        self.next_try = self.last_heard = self.last_ping = 0.0
        self._said = None  # last connection problem logged, so a missing companion is reported once

    def ready(self):
        return self.state == "ready"

    def send(self, msg):
        if self.state != "ready":
            return False
        self.outbuf += encode(msg)
        return True

    def tick(self):
        now = self.clock()
        if self.sock is None:
            if now >= self.next_try:
                self.next_try = now + self.retry_seconds
                self._connect()
            return
        if now - self.last_heard > self.silence_seconds:
            return self.close("companion stopped answering")
        if self.state == "connecting" and not self._connected():
            return
        if self.state == "ready" and now - self.last_ping >= self.ping_seconds:
            self.last_ping = now
            self.outbuf += encode({"type": "ping", "t": now})
        self._flush()
        if self.sock is not None:
            self._read()

    def close(self, reason):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        if self.state == "ready":
            self._said = None  # a drop after a good connection is always worth a line
        self.sock, self.state = None, "idle"
        self.inbuf = self.outbuf = b""
        self.next_try = self.clock() + self.retry_seconds
        self._say(reason)

    # ------------------------------------------------------------------ internals

    def _say(self, text):
        if text != self._said:
            self._said = text
            self.log(text)

    def _connect(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                info = json.load(f)
            port, token = int(info["port"]), str(info["token"])
        except (OSError, ValueError, KeyError, TypeError):
            return self._say("companion not running (no session file)")
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setblocking(False)
        if sock.connect_ex(("127.0.0.1", port)) not in IN_PROGRESS:
            sock.close()
            return self._say("companion not reachable on port %d" % port)
        self.sock, self.state = sock, "connecting"
        self.inbuf, self.last_heard = b"", self.clock()
        self.outbuf = encode(dict(self.hello, type="hello", token=token, proto=PROTO))

    def _connected(self):
        _, writable, failed = select.select([], [self.sock], [self.sock], 0)
        if failed or (writable and self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)):
            self.close("companion not reachable")
            return False
        if writable:
            self.state = "handshake"
        return bool(writable)

    def _flush(self):
        while self.outbuf:
            try:
                sent = self.sock.send(self.outbuf)
            except (BlockingIOError, InterruptedError):
                return
            except OSError as e:
                return self.close("send failed: %s" % e)
            self.outbuf = self.outbuf[sent:]

    def _read(self):
        ended = None  # handle lines already received (e.g. the companion's error reply) before closing
        while True:
            try:
                chunk = self.sock.recv(65536)
            except (BlockingIOError, InterruptedError):
                break
            except OSError as e:
                ended = "connection lost: %s" % e
                break
            if not chunk:
                ended = "companion closed the connection"
                break
            self.inbuf += chunk
            self.last_heard = self.clock()
        while self.sock is not None and b"\n" in self.inbuf:
            line, self.inbuf = self.inbuf.split(b"\n", 1)
            if line.strip():
                try:
                    msg = json.loads(line)
                except ValueError:
                    return self.close("bad message from companion")
                self._handle(msg)
        if self.sock is not None and len(self.inbuf) > MAX_LINE:
            self.close("message from companion too long")
        elif self.sock is not None and ended:
            self.close(ended)

    def _handle(self, msg):
        kind = msg.get("type") if isinstance(msg, dict) else None
        if self.state == "handshake":
            if kind == "welcome":
                self.state = "ready"
                self._said = None
                self._say("connected to companion %s" % msg.get("companion", "?"))
            elif kind == "error":
                self.close("companion refused: %s %s" % (msg.get("code"), msg.get("msg", "")))
            else:
                self.close("unexpected handshake reply")
        elif kind == "ping":
            self.outbuf += encode({"type": "pong", "t": msg.get("t")})
        elif kind != "pong":
            self.on_message(msg)
