"""Session-bound interaction deadlines and exact container openings."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .client import Client
    from .containers import ContainerWindow


class ClientSessionEnded(Exception):
    """An action cannot consume observations from another join."""


class ClientSession:
    """Bind action evidence to the public live packet connection."""

    def __init__(self, bot: Client):
        self.bot = bot
        try:
            self.connection = bot.packets
        except (AttributeError, ConnectionError, RuntimeError):
            self.connection = None

    def current(self) -> bool:
        try:
            return (getattr(self.bot, "session_end", None) is None and self.connection is not None
                    and self.bot.packets is self.connection)
        except (AttributeError, ConnectionError, RuntimeError):
            return False

    def same_owner(self, other: ClientSession | None) -> bool:
        return (other is not None and self.bot is other.bot and self.connection is other.connection
                and self.current() and other.current())

    def require(self) -> None:
        if not self.current():
            raise ClientSessionEnded()

    def with_guard(self, guard):
        def checked():
            self.require()
            if guard is not None:
                guard()
            self.require()
        return checked


@dataclass(frozen=True, slots=True)
class InteractionDeadline:
    """One monotonic deadline for a sequence of bounded client requests."""
    deadline: float
    error: type[RuntimeError]
    bot: Client
    continue_if: Callable[[], bool] | None = field(default=None, kw_only=True)
    session: ClientSession = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        object.__setattr__(self, "session", ClientSession(self.bot))

    def session_current(self):
        return self.session.current()

    def remaining(self, cap: float = 15.0) -> float:
        if not self.session_current():
            raise self.error("window_changed", "interaction session changed")
        if self.continue_if is not None:
            allowed = self.continue_if()
            if not self.session_current():
                raise self.error("window_changed", "session changed during interaction check")
            if allowed is not True:
                raise self.error("interaction_refused", "current conditions no longer permit interaction")
        left = self.deadline - time.monotonic()
        if not math.isfinite(left) or left <= 0:
            raise self.error("timeout", "interaction deadline exhausted")
        return min(cap, left)


class OwnedWindow:
    """Keep one exact opening until its close receipt or a terminal failure.

    The optional observer gets the mutable close observation at the start of
    each attempt, and gets the observation and exact window on confirmation.
    """

    def __init__(
        self, session: ClientSession, window: ContainerWindow, error: type[RuntimeError], *,
        on_close: Callable[[dict[str, str], ContainerWindow | None], None] | None = None,
    ):
        self.session = session
        self.bot = session.bot
        self.window = window
        self.error = error
        self.on_close = on_close
        self.interrupted = False
        self.finished = False

    def session_current(self) -> bool:
        return self.session.current()

    def require_current(self):
        if not self.session_current() or self.window is None or self.bot.open_window is not self.window:
            raise self.error("window_changed", "the owned window is no longer active")

    @classmethod
    async def open(cls, bot: Client, budget: InteractionDeadline, opener, *, on_close=None, **kwargs):
        """Retain the original connection and returned exact opening."""
        if budget.session.bot is not bot or not budget.session.current():
            raise budget.error("window_changed", "no current joined session")
        cls.require_idle(bot, budget.error)
        window = await opener(timeout=budget.remaining(), **kwargs)
        return cls(budget.session, window, budget.error, on_close=on_close)

    @classmethod
    @asynccontextmanager
    async def personal(cls, bot: Client, budget: InteractionDeadline, *, on_close=None):
        """Open a personal inventory screen and confirm its exact close."""
        owner = await cls.open(bot, budget, bot.open_inventory_screen, on_close=on_close)
        try:
            owner.require_current()
            yield owner
            await owner.close()
        finally:
            await owner.cleanup()
        budget.remaining()
        cls.require_idle(bot, budget.error)

    @staticmethod
    def require_idle(bot, error):
        """A replacement can also arrive while settling after a confirmed close."""
        if bot.open_window is not None:
            raise error("window_changed", "another window opened after the owned close")

    async def close(self, *, timeout=3.0):
        record = {"status": "unknown"}
        if self.on_close is not None:
            self.on_close(record, None)
        if not self.session_current() or self.window is None or self.bot.open_window is not self.window:
            self.finished = True
            record["status"] = "window_changed"
            raise self.error("window_changed", "the owned window is no longer active")
        try:
            # Include the packet handoff in the independent cleanup bound.
            async with asyncio.timeout(timeout):
                closed = await self.bot.close_container(expected_window=self.window, timeout=timeout)
        except asyncio.CancelledError:
            self.interrupted = True
            raise
        except Exception as exc:
            self.interrupted = True
            record["error"] = f"{type(exc).__name__}: {exc}"
            raise self.error("close_failed", f"owned close unconfirmed: {record['error']}") from exc
        # None means the SDK could not attest this exact close. Do not retry
        # a returned verdict or allow further actions on a replacement.
        self.finished = True
        if not self.session_current() or closed is not self.window or self.bot.open_window is not None:
            raise self.error("close_failed", "owned close or empty window state unconfirmed")
        record["status"] = "confirmed"
        if self.on_close is not None:
            self.on_close(record, self.window)

    async def cleanup(self):
        """One bounded final attempt. Preserve the primary failure and all effects."""
        if self.finished:
            return
        try:
            if not self.session_current():
                return
            if self.interrupted:
                requested = getattr(self.bot, "container_close_requested", None)
                if requested is None or requested(self.window) is not False:
                    return
            await self.close(timeout=2.0)
        except Exception:
            # The operation already failed. Never repeat an uncertain close.
            pass
