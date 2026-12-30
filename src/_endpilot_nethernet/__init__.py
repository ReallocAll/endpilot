"""A Python implementation of the NetherNet transport, built on asyncio and aiortc."""

from _endpilot_nethernet.api import (
    Connection,
    DiscoveredHost,
    IncomingOffer,
    Server,
    connect,
    discover,
    serve,
)
from _endpilot_nethernet.discovery.lan import Address
from _endpilot_nethernet.errors import (
    ConnectionClosed,
    ConnectionFailed,
    ConnectionFlags,
    NetherNetError,
    SendType,
    SessionError,
)
from _endpilot_nethernet.identity import (
    IdentityEnvelope,
    IdentitySigner,
    InvalidIdentity,
    PlayerSigner,
    ServerIdentity,
    generate_operator_key,
)
from _endpilot_nethernet.network_id import NetworkID, NetworkIDType, new_connection_id
from _endpilot_nethernet.session import SessionState

__version__ = "0.1.0"

__all__ = [
    "Address",
    "Connection",
    "ConnectionClosed",
    "ConnectionFailed",
    "ConnectionFlags",
    "DiscoveredHost",
    "IdentityEnvelope",
    "IdentitySigner",
    "IncomingOffer",
    "InvalidIdentity",
    "NetherNetError",
    "NetworkID",
    "NetworkIDType",
    "PlayerSigner",
    "SendType",
    "Server",
    "ServerIdentity",
    "SessionError",
    "SessionState",
    "__version__",
    "connect",
    "discover",
    "generate_operator_key",
    "new_connection_id",
    "serve",
]
