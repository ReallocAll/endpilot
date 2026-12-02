"""Per-run subscription scope used by native MCP script execution.

This module is internal. It lets one script run mark the subscriptions it
creates, gate their callbacks to the run's lifetime, and release them together
when the run ends. Nothing here is part of the public EndPilot API.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any


RUN_SCOPE: ContextVar["RunSubscriptionScope | None"] = ContextVar("endpilot_run_scope", default=None)


def current_run_scope() -> "RunSubscriptionScope | None":
    """Return the scope active in this context, if any."""
    return RUN_SCOPE.get()


def _noop() -> None:
    return None


class _OwnedUnsubscribe:
    """One subscription's unsubscribe handle, callable at most once."""

    __slots__ = ("_scope", "_unsubscribe", "_done")

    def __init__(self, scope: "RunSubscriptionScope", unsubscribe: Callable[[], None]) -> None:
        self._scope = scope
        self._unsubscribe = unsubscribe
        self._done = False

    def __call__(self) -> None:
        if self._done:
            return
        self._done = True
        self._scope._release(self)
        self._unsubscribe()


class RunSubscriptionScope:
    """Collects one run's callbacks and unsubscribe handles.

    ``run`` is the caller's opaque run record; the scope only exposes it.
    """

    def __init__(self, run: Any) -> None:
        self.run = run
        self._closed = False
        self._owned: list[_OwnedUnsubscribe] = []

    @contextmanager
    def active(self) -> Iterator["RunSubscriptionScope"]:
        """Make this the current scope for the duration of the block."""
        token = RUN_SCOPE.set(self)
        try:
            yield self
        finally:
            RUN_SCOPE.reset(token)

    def wrap(self, callback: Callable[..., Any]) -> Callable[..., Any]:
        """Return a synchronous callback that runs only while the scope is open."""
        if inspect.iscoroutinefunction(callback):
            name = getattr(callback, "__qualname__", None) or getattr(callback, "__name__", None) or repr(callback)
            raise TypeError(f"subscription callback must be synchronous, got {name}")

        @wraps(callback)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            if self._closed:
                return None
            with self.active():
                return callback(*args, **kwargs)

        return wrapped

    def own(self, unsubscribe: Callable[[], None]) -> Callable[[], None]:
        """Track ``unsubscribe`` so closing the scope releases it once."""
        if self._closed:
            unsubscribe()
            return _noop
        owned = _OwnedUnsubscribe(self, unsubscribe)
        self._owned.append(owned)
        return owned

    def _release(self, owned: _OwnedUnsubscribe) -> None:
        try:
            self._owned.remove(owned)
        except ValueError:
            pass

    def close(self) -> None:
        """Stop accepting callbacks and release every remaining subscription."""
        if self._closed:
            return
        self._closed = True
        pending = self._owned
        self._owned = []
        first_error: BaseException | None = None
        for owned in pending:
            try:
                owned()
            except BaseException as error:  # noqa: BLE001 - every unsubscribe must be attempted
                if first_error is None:
                    first_error = error
        if first_error is not None:
            raise first_error


__all__ = ["RUN_SCOPE", "RunSubscriptionScope", "current_run_scope"]
