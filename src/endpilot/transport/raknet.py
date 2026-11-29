"""A RakNet message transport with the Bedrock 0xFE envelope and post-login cipher."""

import asyncio
from dataclasses import dataclass
import hashlib
import struct

import raknet
import raknet.asyncio
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .._join_failure import (
    _cleanup_failed_candidate, _join_progress, _mark_candidate_cleanup_failed, _record_connection_failure,
    _record_join_failure, _symbol_code,
)


@dataclass(frozen=True, slots=True)
class RakNetServerStatus:
    """The fields advertised by a Bedrock server in one unconnected Pong."""

    motd: str
    protocol: int
    game_version: str
    online_players: int
    max_players: int
    ipv4_port: int | None = None
    ipv6_port: int | None = None


def _checksum(counter: int, payload: bytes, key: bytes) -> bytes:
    return hashlib.sha256(struct.pack("<Q", counter) + payload + key).digest()[:8]


async def _drain_task[T](task: asyncio.Task[T]) -> T:
    while not task.done():
        try:
            await asyncio.wait((task,))
        except asyncio.CancelledError:
            continue
    return task.result()


async def _create_peer() -> raknet.asyncio.Peer:
    # The RakNet 0.4.0 factory constructs the peer in a worker thread. Keep
    # the task alive until we can take ownership of the resulting bound peer.
    startup = asyncio.create_task(raknet.asyncio.Peer._create([("", 0)], max_connections=1))
    try:
        return await asyncio.shield(startup)
    except asyncio.CancelledError as cancellation:
        try:
            peer = await _drain_task(startup)
        except BaseException as error:
            cancellation.add_note(f"RakNet startup cleanup failed: {error!r}")
        else:
            await _cleanup_failed_candidate(_drain_task(asyncio.create_task(peer.close(0))), cancellation,
                                            "RakNet startup cleanup failed")
        raise


async def _close_peer(peer: raknet.asyncio.Peer, timeout: float) -> None:
    closing = asyncio.create_task(peer.close(timeout))
    try:
        await asyncio.shield(closing)
    except asyncio.CancelledError as cancellation:
        try:
            await _drain_task(closing)
        except BaseException as error:
            _mark_candidate_cleanup_failed()
            cancellation.add_note(f"RakNet peer close failed: {error!r}")
        raise
    except Exception:
        _mark_candidate_cleanup_failed()
        raise


class RakNetTransport:
    def __init__(self, connection, *, peer: raknet.asyncio.Peer | None = None):
        self._connection = connection
        self._peer = peer
        self._key = None
        self._encryptor = None
        self._decryptor = None
        self._sent = 0
        self._received = 0

    def enable_encryption(self, key: bytes) -> None:
        # BDS uses the AES-GCM keystream without GCM tags, followed by a SHA256 checksum.
        cipher = Cipher(algorithms.AES(key), modes.GCM(key[:12]))
        self._key = key
        self._encryptor = cipher.encryptor()
        self._decryptor = cipher.decryptor()

    async def send(self, data: bytes) -> None:
        if self._key is not None:
            data = self._encryptor.update(data + _checksum(self._sent, data, self._key))
            self._sent += 1
        try:
            await self._connection.send(
                b"\xfe" + data,
                reliability=raknet.PacketReliability.RELIABLE_ORDERED,
                priority=raknet.PacketPriority.MEDIUM_PRIORITY,
                channel=0,
            )
        except OSError as error:
            progress = _join_progress.get()
            if progress is not None and progress.transport is self:
                _record_connection_failure(error, "raknet", "transport_send")
            raise

    async def recv(self) -> bytes:
        while True:
            frame = await self._connection.recv()
            if not frame or frame[0] != 0xFE:
                continue
            data = frame[1:]
            if self._key is not None:
                decoded = self._decryptor.update(data)
                if len(decoded) <= 8:
                    raise ConnectionError("truncated encrypted RakNet batch")
                data, checksum = decoded[:-8], decoded[-8:]
                expected = _checksum(self._received, data, self._key)
                if checksum != expected:
                    raise ConnectionError("invalid encrypted RakNet batch checksum")
                self._received += 1
            return data

    async def close(self) -> None:
        try:
            await self._connection.close()
        finally:
            if self._peer is not None:
                await _close_peer(self._peer, 0.5)


async def connect(host: str, port: int) -> RakNetTransport:
    try:
        peer = await _create_peer()
    except raknet.StartupError as error:
        _record_join_failure(error, "raknet", "transport_connect", "transport_error", "raknet_result",
                             _symbol_code(getattr(error.result, "name", None)))
        raise
    try:
        connection = await peer.connect((host, port))
    except BaseException as error:
        if isinstance(error, raknet.ConnectError):
            _record_join_failure(error, "raknet", "transport_connect", "transport_error", "raknet_result",
                                 _symbol_code(getattr(error.reason, "name", None)))
        await _cleanup_failed_candidate(_close_peer(peer, 0), error, "RakNet cleanup after failed dial")
        raise
    return RakNetTransport(connection, peer=peer)


async def _ping_data(host: str, port: int, timeout: float) -> bytes:
    async with asyncio.timeout(timeout):
        peer = await _create_peer()
        try:
            pong = await peer.ping((host, port))
        except BaseException as error:
            await _cleanup_failed_candidate(_close_peer(peer, 0), error, "RakNet cleanup after failed discovery")
            raise
        await _close_peer(peer, 0)
    return pong.data


def _advertisement_body(data: bytes) -> bytes:
    # raknet 0.4.0 exposes everything after the Pong's magic, including the
    # network-order length when the server supplies one.
    if not data.startswith(b"MCPE;") and len(data) >= 2 and int.from_bytes(data[:2], "big") == len(data) - 2:
        return data[2:]
    return data


def _advertised_port(columns: list[str], index: int) -> int | None:
    if index >= len(columns) or not columns[index]:
        return None
    port = int(columns[index])
    if not 0 <= port <= 65535:
        raise ValueError("invalid port")
    return port or None


async def query_server_status(host: str, port: int, *, timeout: float = 5) -> RakNetServerStatus | None:
    """Query one endpoint without joining, returning None for an empty Pong.

    Raises TimeoutError for an elapsed query deadline or ValueError for an
    invalid advertisement. Peer cleanup can outlast the timeout.
    """
    try:
        data = await _ping_data(host, port, timeout)
    except TimeoutError as error:
        raise TimeoutError(f"RakNet status query timed out after {timeout:g}s for {host}:{port}") from error

    body = _advertisement_body(data)
    if not body:
        return None
    try:
        columns = body.decode("utf-8").split(";")
        edition, motd, protocol, game_version, online, maximum = columns[:6]
        number, online_players, max_players = int(protocol), int(online), int(maximum)
        if edition != "MCPE" or not game_version or number <= 0 or min(online_players, max_players) < 0:
            raise ValueError("invalid Bedrock status fields")
        return RakNetServerStatus(motd, number, game_version, online_players, max_players,
                                  _advertised_port(columns, 10), _advertised_port(columns, 11))
    except ValueError as error:
        raise ValueError(f"Invalid RakNet server status advertisement from {host}:{port}") from error


async def advertised_protocol(host: str, port: int, *, timeout: float = 5) -> int:
    """Read the protocol from an unconnected pong. Peer cleanup can outlast the timeout."""
    try:
        data = await _ping_data(host, port, timeout)
    except TimeoutError as error:
        raise TimeoutError(f"RakNet protocol discovery timed out after {timeout:g}s for {host}:{port}") from error

    try:
        # Protocol selection historically accepts prefixes outside a status frame.
        _, identifier, advertisement = data.partition(b"MCPE;")
        if not identifier:
            raise ValueError("missing MCPE identifier")
        protocol = int(advertisement.split(b";", 2)[1].decode("utf-8"))
        if protocol <= 0:
            raise ValueError("nonpositive protocol")
    except (IndexError, ValueError) as error:
        raise ValueError(f"RakNet advertisement from {host}:{port} has no valid protocol") from error
    return protocol
