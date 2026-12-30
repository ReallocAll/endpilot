"""Track terrain changes on an adopted, ordinary flat route."""

from collections.abc import Callable, Collection, Iterable
from contextlib import ExitStack, asynccontextmanager
from itertools import pairwise
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .blocks import Blocks
    from .navigation import Cell


class _FlatRouteWatch:
    """Scope terrain revalidation to remaining edges of a watched flat route.

    The movement owner supplies the active route, accepted level and live
    edge check. This observer never adopts or invalidates a route itself.
    """

    def __init__(self, dimension: int):
        self._dimension = dimension
        self._columns: set[tuple[int, int]] = set()
        self._sections: dict[tuple[int, int, int], set[tuple[int, int]]] = {}
        self._changed: set[tuple[int, int]] = set()

    @asynccontextmanager
    async def observe(self, blocks: "Blocks", *, active: Callable[[], bool],
                      accepted_level: Callable[[], int]):
        """Own the terrain subscriptions for one execution; sample its live pose level."""
        with ExitStack() as watches:
            def notice_block(change):
                self.block_changed(change.after.position, active=active(), accepted_level=accepted_level())
            def notice_section(dimension, section):
                self.section_replaced(dimension, section, active=active())
            watches.callback(blocks.subscribe_block_changes(notice_block, dimension_id=self._dimension))
            watches.callback(blocks._subscribe_section_replacements(notice_section))
            yield

    def update(self, nodes: Collection["Cell"]) -> None:
        self._changed.clear()
        self._columns.clear()
        self._sections.clear()
        # Other transitions can depend on more than their node columns;
        # they retain their existing per-action checks.
        if all(a[1] == b[1] and abs(a[0] - b[0]) + abs(a[2] - b[2]) == 1
               for a, b in pairwise(nodes)):
            for x, y, z in nodes:
                column = (x, z)
                self._columns.add(column)
                # Support or head clearance can be in a neighboring Y section.
                for sy in range((y - 1) >> 4, ((y + 1) >> 4) + 1):
                    self._sections.setdefault((x >> 4, sy, z >> 4), set()).add(column)

    def block_changed(self, position: "Cell", *, active: bool, accepted_level: int) -> None:
        x, y, z = position
        column = (x, z)
        if active and accepted_level - 1 <= y <= accepted_level + 1 and column in self._columns:
            self._changed.add(column)

    def section_replaced(self, dimension: int, section: "Cell", *, active: bool) -> None:
        if dimension == self._dimension and active:
            self._changed.update(self._sections.get(section, ()))

    def blocked_suffix(self, anchor: "Cell", route: Iterable["Cell"],
                       walk_leg: Callable[["Cell", "Cell"], bool | None]) -> bool:
        if not self._changed:
            return False
        source = anchor
        for destination in route:
            if ((source[0], source[2]) in self._changed
                    or (destination[0], destination[2]) in self._changed):
                if walk_leg(source, destination) is not True:
                    return True
            source = destination
        self._changed.clear()
        return False
