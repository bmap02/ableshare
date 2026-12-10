"""Peer-to-peer transport on iroh: QUIC connections between companions, dialled by invite ticket.

One connection per guest, one bidirectional stream on it, carrying newline-delimited JSON (same framing as the Live
link). A Channel hides iroh behind send()/recv() so the session logic can be tested without a network.
"""

import asyncio
import ctypes
import json
import logging

import iroh

ALPN = b"ableshare/1"
MAX_LINE = 16 << 20  # one message; a duplicated track with big clips can be several MB
MAX_QUEUED = 10000  # messages waiting to go out to one peer; beyond this the peer is too slow and is dropped
FILE_CHUNK = 256 << 10  # files travel on their own one-way streams, in pieces of this size

log = logging.getLogger("ableshare.net")


def _copy_in_one_go(self, value):
    """iroh's generated Python binding copies bytes into Rust one byte at a time in a Python loop: ~3 MB/s at full
    CPU, stalling the event loop while it runs. This copies them with one memmove."""
    with self._reserve(len(value)):
        if value:
            ctypes.memmove(ctypes.cast(self.rbuf.data, ctypes.c_void_p).value + self.rbuf.len, bytes(value), len(value))


_Builder = getattr(getattr(iroh, "iroh_ffi", None), "_UniffiRustBufferBuilder", None)
if _Builder is not None and hasattr(_Builder, "_reserve"):  # shortcut: patches iroh 1.2.0's binding; recheck on upgrade
    _Builder.write = _copy_in_one_go


def encode(msg):
    return (json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8")


async def bind(config, secret_key=None):
    """An iroh endpoint for our protocol. relay: "default", "disabled" or an https URL of a self-hosted relay."""
    iroh.iroh_ffi.uniffi_set_event_loop(asyncio.get_running_loop())
    relay = config.get("relay") or "default"
    if relay == "disabled":
        options = iroh.EndpointOptions(preset=iroh.preset_n0_disable_relay(), alpns=[ALPN], secret_key=secret_key)
    elif relay == "default":
        options = iroh.EndpointOptions(preset=iroh.preset_n0(), alpns=[ALPN], secret_key=secret_key)
    else:
        options = iroh.EndpointOptions(preset=iroh.preset_n0(), alpns=[ALPN], secret_key=secret_key,
                                       relay_mode=iroh.RelayMode.custom_from_urls([relay]))
    return await iroh.Endpoint.bind(options)


def ticket(endpoint):
    return str(iroh.EndpointTicket.from_addr(endpoint.addr()))


async def accept(endpoint):
    """Wait for the next guest; returns a Channel, or None when the endpoint is closed."""
    incoming = await endpoint.accept_next()
    if incoming is None:
        return None
    conn = await (await incoming.accept()).connect()
    return IrohChannel(conn, await conn.accept_bi())


def looks_like_ticket(text):
    try:
        iroh.EndpointTicket.from_string(text.strip())
        return True
    except Exception:
        return False


async def dial(endpoint, ticket_text):
    try:
        addr = iroh.EndpointTicket.from_string(ticket_text.strip()).endpoint_addr()
    except Exception as e:
        raise ValueError("that doesn't look like an AbleShare invite ticket (%s)" % e)
    if str(addr.id()) == str(endpoint.id()):
        raise ValueError("that is this computer's own invite: a second AbleShare on the same Windows account can't join "
                         "it (use the test guest, or join from another PC)")
    conn = await endpoint.connect(addr, ALPN)
    return IrohChannel(conn, await conn.open_bi())


class Channel(object):
    """Ordered JSON messages to and from one peer. send() never blocks: messages queue for a writer task."""

    def __init__(self):
        self.out = asyncio.Queue()
        self.closed = False
        self.writer = asyncio.ensure_future(self._write_loop())

    def send(self, msg):
        if self.closed:
            return False
        if self.out.qsize() >= MAX_QUEUED:
            self.close("peer too slow")
            return False
        self.out.put_nowait(encode(msg))
        return True

    async def _write_loop(self):
        try:
            while True:
                data = await self.out.get()
                try:
                    if data is None:
                        break
                    await self._write(data)
                finally:
                    self.out.task_done()
        except Exception as e:
            log.info("send failed: %s", e)
        finally:
            self.close()

    async def flush(self, timeout=2.0):
        """Wait (briefly) until every queued message is written."""
        try:
            await asyncio.wait_for(self.out.join(), timeout)
        except asyncio.TimeoutError:
            pass

    async def finish(self, reason="", timeout=2.0):
        """Close after the queued messages (e.g. a refusal or goodbye) have gone out."""
        await self.flush(timeout)
        await self._drain(timeout)
        self.close(reason)

    def close(self, reason=""):
        if not self.closed:
            self.closed = True
            self.out.put_nowait(None)
            self._close(reason)

    async def _drain(self, timeout):
        pass  # transport-specific: wait until written data has actually left

    # transport-specific
    async def recv(self):
        raise NotImplementedError

    async def send_file(self, header, path):
        """Send one file on a stream of its own (messages keep flowing meanwhile)."""
        raise NotImplementedError

    async def next_file(self):
        """Wait for the next file the peer sends: (header, async iterator of byte chunks), or None when it's gone."""
        raise NotImplementedError

    async def _write(self, data):
        raise NotImplementedError

    def _close(self, reason):
        pass

    remote = "?"   # short node ID of the other side

    def route(self):
        return "?"   # "direct" or "relay"

    def rtt_ms(self):
        return None


class IrohChannel(Channel):

    def __init__(self, conn, stream):
        self.conn, self.recv_stream, self.send_stream = conn, stream.recv(), stream.send()
        self.remote = conn.remote_id().fmt_short()
        self.node = str(conn.remote_id())
        self.buf = b""
        Channel.__init__(self)

    async def _write(self, data):
        await self.send_stream.write_all(data)

    async def _drain(self, timeout):
        """Finish our side of the stream and give the peer a moment to read it before the connection closes."""
        try:
            await asyncio.wait_for(self.send_stream.finish(), timeout)
            await asyncio.wait_for(self.send_stream.stopped(), timeout)
        except Exception:
            pass

    async def recv(self):
        """Next message, or None when the peer has gone. Bad framing closes the channel."""
        while b"\n" not in self.buf:
            if self.closed:
                return None
            try:
                chunk = await self.recv_stream.read(65536)
            except Exception:
                chunk = b""
            if not chunk:
                self.close("peer closed")
                return None
            self.buf += chunk
            if len(self.buf) > MAX_LINE and b"\n" not in self.buf:
                self.close("message too long")
                return None
        line, self.buf = self.buf.split(b"\n", 1)
        try:
            msg = json.loads(line)
        except ValueError:
            self.close("bad message")
            return None
        if not isinstance(msg, dict):
            self.close("bad message")
            return None
        return msg

    async def send_file(self, header, path):
        stream = await self.conn.open_uni()
        await stream.write_all(encode(header))
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(FILE_CHUNK), b""):
                await stream.write_all(chunk)
                await asyncio.sleep(0)  # let sync messages and the Live link run between pieces
        await stream.finish()

    async def next_file(self):
        try:
            stream = await self.conn.accept_uni()
        except Exception:
            return None  # the connection is closed
        buf = b""
        while b"\n" not in buf:
            chunk = await stream.read(65536)
            if not chunk or len(buf) > 65536:
                return None
            buf += chunk
        line, rest = buf.split(b"\n", 1)
        try:
            header = json.loads(line)
        except ValueError:
            header = None

        async def chunks():
            if rest:
                yield rest
            while True:
                chunk = await stream.read(FILE_CHUNK)
                if not chunk:
                    return
                yield chunk
        return header, chunks()

    def _close(self, reason):
        try:
            self.conn.close(0, reason.encode("utf-8")[:100])
        except Exception:
            pass

    def route(self):
        try:
            for path in self.conn.paths():
                if path.is_selected:
                    return "relay" if path.is_relay else "direct"
        except Exception:
            pass
        return "?"

    def rtt_ms(self):
        try:
            return self.conn.rtt()
        except Exception:
            return None
