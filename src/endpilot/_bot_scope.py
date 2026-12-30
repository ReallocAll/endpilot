"""Attach subscriptions to the caller’s run scope at definition time."""

from collections.abc import Callable
from functools import wraps
from inspect import (
    signature,
)


from ._run_scope import current_run_scope


def _scope_subscription(method: Callable[..., Callable[[], None]]) -> Callable[..., Callable[[], None]]:
    """Run one ``subscribe_*`` method inside the caller's active run scope."""
    parameters = signature(method)

    @wraps(method)
    def scoped(self, *args, **kwargs):
        scope = current_run_scope()
        if scope is None:
            return method(self, *args, **kwargs)
        bound = parameters.bind(self, *args, **kwargs)
        callback = bound.arguments.get("callback")
        if callable(callback):
            bound.arguments["callback"] = scope.wrap(callback)
        if "on_dimension_leave" in parameters.parameters:
            on_dimension_leave = bound.arguments.get("on_dimension_leave")
            if callable(on_dimension_leave):
                bound.arguments["on_dimension_leave"] = scope.wrap(on_dimension_leave)
        return scope.own(method(*bound.args, **bound.kwargs))

    scoped._endpilot_run_scoped = True
    return scoped
