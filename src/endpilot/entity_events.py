"""Subscriptions scoped to a live actor, a dimension or the entire connection."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from itertools import chain


@dataclass(frozen=True, slots=True, eq=False)
class _EntityObserver[Event]:
    runtime_id: int | None
    callback: Callable[[Event], None]
    waiter: asyncio.Future[Event] | None = None
    kind: str | int | None = None


class _ActorEvents[Event]:
    """One admission rule and listener set for both callbacks and one-shot waits."""

    def __init__(self, validate, activity, *, missing="entity is no longer observed"):
        self.missing = missing
        self._validate = validate
        self._observers: dict[_EntityObserver[Event], None] = {}
        self.dimension_error = ((LookupError, missing) if activity is None else
                                (RuntimeError, "dimension changed while " + activity))

    def _bind(self, runtime_id, kind):
        if kind is None:
            self._validate(runtime_id)
        else:
            self._validate(runtime_id, kind)

    def _register(self, observer):
        self._observers[observer] = None

        def unsubscribe():
            self._observers.pop(observer, None)

        return unsubscribe

    def subscribe(self, callback: Callable[[Event], None], *, runtime_id=None, kind=None):
        self._bind(runtime_id, kind)
        observer = _EntityObserver(runtime_id, callback, kind=kind)
        return self._register(observer)

    def next(self, runtime_id=None, *, kind=None, predicate=None) -> asyncio.Future[Event]:
        """Arm synchronously so submission can follow without a scheduling race."""
        self._bind(runtime_id, kind)
        future = asyncio.get_running_loop().create_future()

        def observe(event: Event) -> None:
            if future.done():
                return
            try:
                if predicate is not None and not predicate(event):
                    return
            except (Exception, asyncio.CancelledError) as error:
                if not future.done():
                    future.set_exception(error)
                return
            if not future.done():
                future.set_result(event)

        unsubscribe = self._register(_EntityObserver(runtime_id, observe, future, kind))
        future.add_done_callback(lambda _: unsubscribe())
        return future

    async def wait(self, runtime_id=None, *, timeout, kind=None, predicate=None, initial=None) -> Event:
        future = self.next(runtime_id, kind=kind, predicate=predicate)
        try:
            # A synchronous predicate may replace the actor or close the
            # connection inline. That invalidation must win over the result.
            if initial is not None and predicate(initial) and not future.done():
                return initial
            async with asyncio.timeout(timeout):
                return await future
        finally:
            future.cancel()

    def __bool__(self):
        return bool(self._observers)

    def end(self, error_type, message, cause=None, *, matches=None):
        for observer in tuple(self._observers):
            if matches is not None and not matches(observer):
                continue
            del self._observers[observer]
            waiter = observer.waiter
            if waiter is not None and not waiter.done():
                error = error_type(message)
                error.__cause__ = cause
                waiter.set_exception(error)
                waiter.exception()

    def retire(self, runtime_id):
        self.end(LookupError, self.missing, matches=lambda item: item.runtime_id == runtime_id)

    def change_dimension(self):
        self.end(*self.dimension_error, matches=lambda item: item.runtime_id is not None or item.waiter is not None)

    def audience(self):
        return tuple(self._observers)

    def publish(self, event: Event, runtime_id, message, *, kind=None, broadcast=True, audience=None):
        # Snapshot before predicates can synchronously change the subscriptions.
        # Bound waiters see the applied state before any user callback.
        listeners = self.audience() if audience is None else audience
        waiters = (item for item in listeners if item.waiter is not None)
        callbacks = (item for item in listeners if item.waiter is None and broadcast)
        for observer in chain(waiters, callbacks):
            if (observer.runtime_id not in (None, runtime_id) or observer.kind not in (None, kind)
                    or observer not in self._observers):
                continue
            try:
                observer.callback(event)
            except (Exception, asyncio.CancelledError) as error:
                asyncio.get_running_loop().call_exception_handler({
                    "message": message, "exception": error, "callback": observer.callback,
                })
