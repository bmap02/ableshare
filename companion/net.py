"""Peer-to-peer transport on iroh: QUIC connections between companions, dialled by invite ticket.

One connection per guest, one bidirectional stream on it, carrying newline-delimited JSON (same framing as the Live
link). A Channel hides iroh behind send()/recv() so the session logic can be tested without a network.
"""

import asyncio
import json
import logging

import iroh

ALPN = b"ableshare/1"
MAX_LINE = 16 << 20  # one message; a duplicated track with big clips can be several MB
MAX_QUEUED = 10000  # messages waiting to go out to one peer; beyond this the peer is too slow and is dropped

log = logging.getLogger("ableshare.net")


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


async def dial(endpoint, ticket_text):
    try:
        addr = iroh.EndpointTicket.from_string(ticket_text.strip()).endpoint_addr()
    except Exception as e:
        raise ValueError("that doesn't look like an AbleShare invite ticket (%s)" % e)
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
