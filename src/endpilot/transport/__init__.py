"""Message transports for connecting to Bedrock servers."""

from typing import Protocol


class MessageTransport(Protocol):
    """One connected stream of ordered Bedrock messages, before game framing."""

    async def send(self, data: bytes) -> None: ...

    async def recv(self) -> bytes: ...

    async def close(self) -> None: ...
