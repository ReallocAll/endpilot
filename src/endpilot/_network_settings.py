"""Negotiate the wire format before sending any player login."""

from bedrock_protocol import ProtocolVersion

from ._join_failure import _set_join_stage
from .client_clock import ClientClock
from .protocol import Protocol, read_batch, write_batch
from .qa import PacketTimeline


class LoginRefused(ConnectionError):
    """The server explicitly rejected a player before spawn."""

    reason_name: str | None = None
    server_message: str | None = None

    @classmethod
    def _from_packet(cls, detail: str, packet) -> "LoginRefused":
        error = cls(detail)
        reason = getattr(packet, "reason", getattr(packet, "status", None))
        error.reason_name = getattr(reason, "name", None)
        error.server_message = getattr(getattr(packet, "messages", None), "message", None)
        return error


async def request_network_settings(connection, protocol: Protocol, *, timeline: PacketTimeline | None = None,
                                   clock: ClientClock | None = None):
    """Negotiate batches when supported. Earlier codecs start with compressed login."""
    request_type = getattr(protocol.binding, "RequestNetworkSettingsPacket", None)
    if request_type is None:
        return None
    request = request_type()
    request.client_network_version = protocol.number
    _set_join_stage("network_settings_send")
    await connection.send(write_batch([protocol.encode(request)]))
    if timeline is not None:
        timeline._record_sent(type(request).__name__)

    _set_join_stage("network_settings_wait")
    while True:
        batch = await connection.recv()
        tick = clock.tick if timeline is not None and clock is not None else None
        for raw in read_batch(batch):
            if timeline is not None:
                timeline._record(protocol, raw, tick=tick)
            if raw.packet_id == protocol.binding.NetworkSettingsPacket.ID:
                return protocol.decode(raw)
            if raw.packet_id in (protocol.binding.DisconnectPacket.ID, protocol.binding.PlayStatusPacket.ID):
                packet = protocol.decode(raw)
                raise LoginRefused._from_packet(f"server refused network settings request: {packet!r}", packet)


def _remaining_protocols(candidates, number, reason):
    """Narrow the ordered release list only on a directional version rejection."""
    if reason == "LOGIN_FAILED_SERVER_OLD":
        return tuple(n for n in candidates if n < number)
    if reason == "LOGIN_FAILED_CLIENT_OLD":
        return tuple(n for n in candidates if n > number)
    return ()


# RequestNetworkSettings first appeared in 554. Never probe a legacy Login.
_NEGOTIABLE = tuple(sorted(v.protocol for v in ProtocolVersion.SUPPORTED_VERSIONS if v.protocol >= 554))
