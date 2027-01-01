"""A RakNet message transport with the Bedrock 0xFE envelope and post-login cipher."""

import asyncio
from dataclasses import dataclass
from functools import partial
import hashlib
from ipaddress import IPv4Address
from math import isfinite
from secrets import randbits, token_bytes
import socket
import struct

import raknet
import raknet.asyncio
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from ._raknet10 import LegacyConnection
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


@dataclass(frozen=True, slots=True)
class DiscoveredRakNetServer:
    """One LAN Pong's UDP source, RakNet GUID, and Bedrock advertisement."""

    reply_address: tuple[str, int]
    server_guid: int
    status: RakNetServerStatus


_OFFLINE_MAGIC = bytes.fromhex("00ffff00fefefefefdfdfdfd12345678")
_PONG_HEADER = struct.Struct(">B8sQ16sH")
_WSAECONNRESET = 10054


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
    def __init__(self, connection, *, peer: raknet.asyncio.Peer | None = None, protocol: int | None = None):
        self._protocol = protocol
        self._connection = connection
        self._send_frame = (connection.send if isinstance(connection, LegacyConnection) else partial(
            connection.send, reliability=raknet.PacketReliability.RELIABLE_ORDERED,
            priority=raknet.PacketPriority.MEDIUM_PRIORITY, channel=0,
        ))
        self._peer = peer
        self._key = None
        self._encryptor = None
        self._decryptor = None
        self._sent = 0
        self._received = 0

    def enable_encryption(self, key: bytes) -> None:
        # The server selects the cipher by protocol. Never change mode on a bad checksum.
        if self._protocol is not None and self._protocol < 431:
            try:
                from cryptography.hazmat.decrepit.ciphers.modes import CFB8
            except ImportError:  # cryptography before the modes migration
                from cryptography.hazmat.primitives.ciphers.modes import CFB8
            mode = CFB8(key[:16])
        else:
            mode = modes.GCM(key[:12])
        cipher = Cipher(algorithms.AES(key), mode)
        self._key = key
        self._encryptor = cipher.encryptor()
        self._decryptor = cipher.decryptor()

    async def send(self, data: bytes) -> None:
        if self._key is not None:
            data = self._encryptor.update(data + _checksum(self._sent, data, self._key))
            self._sent += 1
        try:
            await self._send_frame(b"\xfe" + data)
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


async def connect(host: str, port: int, *, _connection_timeout_ms: int | None = None,
                  _protocol: int | None = None) -> RakNetTransport:
    if _protocol is not None and _protocol < 554:
        revision = 9 if _protocol < 407 else 10
        connection = await LegacyConnection.connect(host, port, _connection_timeout_ms, revision)
        return RakNetTransport(connection, protocol=_protocol)
    try:
        peer = await _create_peer()
    except raknet.StartupError as error:
        _record_join_failure(error, "raknet", "transport_connect", "transport_error", "raknet_result",
                             _symbol_code(getattr(error.result, "name", None)))
        raise
    try:
        connection = await peer.connect((host, port))
        if _connection_timeout_ms is not None:
            native = peer.raw
            address = native.get_system_address_from_guid(raknet.raw.RakNetGUID(connection.guid))
            if address == raknet.raw.UNASSIGNED_SYSTEM_ADDRESS:
                raise ConnectionError("RakNet connected peer address is unavailable")
            native.set_timeout_time(_connection_timeout_ms, address)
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


def _parse_server_status(body: bytes) -> RakNetServerStatus:
    columns = body.decode("utf-8").split(";")
    edition, motd, protocol, game_version, online, maximum = columns[:6]
    number, online_players, max_players = int(protocol), int(online), int(maximum)
    if edition != "MCPE" or not game_version or number <= 0 or min(online_players, max_players) < 0:
        raise ValueError("invalid Bedrock status fields")
    return RakNetServerStatus(motd, number, game_version, online_players, max_players,
                              _advertised_port(columns, 10), _advertised_port(columns, 11))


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
        return _parse_server_status(body)
    except ValueError as error:
        raise ValueError(f"Invalid RakNet server status advertisement from {host}:{port}") from error


def _read_lan_pong(data: bytes, echo: bytes) -> tuple[int, RakNetServerStatus] | None:
    if len(data) <= _PONG_HEADER.size:
        return None
    packet_id, reply_echo, guid, magic, size = _PONG_HEADER.unpack_from(data)
    if packet_id != 0x1C or reply_echo != echo or magic != _OFFLINE_MAGIC or size != len(data) - _PONG_HEADER.size:
        return None
    try:
        return guid, _parse_server_status(data[_PONG_HEADER.size:])
    except ValueError:
        return None


async def discover_lan_servers(*, local_ip: str = "0.0.0.0", broadcast_ip: str = "255.255.255.255",
                               port: int = 19132, timeout: float = 2.0) -> tuple[DiscoveredRakNetServer, ...]:
    """Send one IPv4 LAN Ping and collect matching Bedrock Pongs in arrival order."""
    if not isinstance(local_ip, str) or not isinstance(broadcast_ip, str):
        raise TypeError("local_ip and broadcast_ip must be IPv4 literals")
    local, destination = str(IPv4Address(local_ip)), str(IPv4Address(broadcast_ip))
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("port must be an integer in 1..65535")
    if not isfinite(timeout) or timeout < 0:
        raise ValueError("timeout must be finite and nonnegative")

    # Servers echo the timestamp field verbatim. Distinguish scans even when a port is reused.
    echo = struct.pack(">Q", randbits(63))
    ping = b"\x01" + echo + _OFFLINE_MAGIC + token_bytes(8)
    loop = asyncio.get_running_loop()
    servers: dict[tuple[tuple[str, int], int], DiscoveredRakNetServer] = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setblocking(False)
        sock.bind((local, 0))
        await loop.sock_sendto(sock, ping, (destination, port))
        deadline = loop.time() + timeout
        window = asyncio.timeout_at(deadline)
        try:
            async with window:
                # Ready datagrams can be received without yielding to the timer.
                while loop.time() < deadline:
                    try:
                        data, address = await loop.sock_recvfrom(sock, 65535)
                    except ConnectionResetError as error:
                        # On this unconnected UDP socket, Winsock reports ICMP port unreachable as a reset.
                        if getattr(error, "winerror", None) != _WSAECONNRESET:
                            raise
                        continue
                    if loop.time() >= deadline:
                        break
                    pong = _read_lan_pong(data, echo)
                    if pong is not None:
                        guid, status = pong
                        servers.setdefault((address, guid), DiscoveredRakNetServer(address, guid, status))
        except TimeoutError:
            if not window.expired():
                raise
    return tuple(servers.values())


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
