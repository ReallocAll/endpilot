"""RakNet revisions 9 and 10 for Bedrock releases before 1.19.30."""

import asyncio
import socket

from pyrak import ConnectionLost, DisconnectionNotification, RakError, RakPeer, RELIABLE_ORDERED, UserMessage

from .._join_failure import _cleanup_failed_candidate


class LegacyConnection:
    """Keep the peer's AnyIO task group on one owner task across SDK calls."""

    def __init__(self, timeout_ms, revision):
        options = {} if timeout_ms is None else {"timeout": timeout_ms}
        self._peer = RakPeer(protocol_versions=revision, max_local_addresses=20, **options)
        self._stop = asyncio.Event()
        self._connected = asyncio.get_running_loop().create_future()

    @classmethod
    async def connect(cls, host, port, timeout_ms, revision=10):
        loop = asyncio.get_running_loop()
        addresses = await loop.getaddrinfo(host, port, type=socket.SOCK_DGRAM)
        family, _, _, _, address = addresses[0]
        self = cls(timeout_ms, revision)
        self._owner = asyncio.create_task(self._run(address[:2], family))
        try:
            await asyncio.wait((self._connected, self._owner), return_when=asyncio.FIRST_COMPLETED)
            if self._owner.done():
                await self._owner
            return self
        except BaseException as error:
            if not self._owner.done():
                self._owner.cancel()
                await _cleanup_failed_candidate(self._finish_cancel(), error, "legacy RakNet dial cleanup")
            raise

    async def _finish_cancel(self):
        try:
            await self._owner
        except asyncio.CancelledError:
            pass

    async def _run(self, address, family):
        try:
            async with self._peer as peer:
                self._session = await peer.connect(address, family)
                self._connected.set_result(None)
                await self._stop.wait()
                await peer.shutdown(block_duration=500)
        except* RakError as group:
            raise ConnectionError("legacy RakNet connection failed") from group
        finally:
            # pyrak 0.1.0 closes the sending end only. Release buffered events on shutdown.
            if self._peer._receive_stream is not None:
                self._peer._receive_stream.close()

    async def send(self, frame):
        try:
            await self._peer.send(self._session, frame, RELIABLE_ORDERED, channel=0)
        except RakError as error:
            raise ConnectionError("legacy RakNet send failed") from error

    async def recv(self):
        while True:
            try:
                packet = await self._peer.receive()
            except RakError as error:
                raise ConnectionError("legacy RakNet closed") from error
            message = packet.message
            if isinstance(message, UserMessage):
                return bytes([message.id]) + message.payload
            if isinstance(message, (ConnectionLost, DisconnectionNotification)):
                raise ConnectionError(type(message).__name__)

    async def close(self):
        self._stop.set()
        await asyncio.shield(self._owner)
