"""Navigation edit resources, release evidence and live goal contracts."""

from __future__ import annotations

from typing import Protocol
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from .navigation import Cell, NavigationEdit, NavigationResult, NavigationRules, Point
from ._navigation_goals import _GoalState


@dataclass(frozen=True, slots=True)
class _NavigationEditResources:
    can_dig: Callable[[Cell], bool] | None = None
    snapshot: object = None
    mine_denied: bool = False
    build_denied: bool = False
    placement_materials: tuple[tuple[str, int], ...] = ()
    dig_ticks: Callable[[Cell], int | None] | None = None

    @property
    def editable(self) -> bool:
        return self.can_dig is not None or bool(self.placement_materials)

    @property
    def stamp(self):
        # A fresh tool predicate is created for each read. Compare its
        # inputs and availability, never the identity of the closure.
        return (self.snapshot, self.can_dig is not None, self.placement_materials,
                self.mine_denied, self.build_denied)

    def permitted(self) -> _NavigationEditResources:
        dig = None if self.mine_denied else self.can_dig
        materials = () if self.build_denied else self.placement_materials
        if dig is self.can_dig and materials == self.placement_materials:
            return self
        return replace(self, can_dig=dig, placement_materials=materials)

    def rejection(self, edit: NavigationEdit) -> str | None:
        if edit.kind == "dig" and self.mine_denied:
            return "mine_permission"
        if edit.kind == "place" and self.build_denied:
            return "build_permission"
        return None


def _input_release_outcome(result: NavigationResult, *, unconfirmed: bool) -> NavigationResult:
    """Attach independent motion-release evidence without replacing the primary cause."""
    if not unconfirmed:
        return result
    return replace(
        result,
        input_release_unconfirmed=True,
        reason="input_release_unconfirmed" if result.reason is None else result.reason,
    )


_NO_EDIT_RESOURCES = _NavigationEditResources()
_EditResources = Callable[[NavigationRules, object | None], _NavigationEditResources]


@dataclass(frozen=True, slots=True)
class _StandingNearState(_GoalState):
    clearance: Callable[[Point, Point], bool | None] = field(kw_only=True)

    def check(self, cell, *, eye=None, feet=None, **options):
        near, matches = _GoalState.check(self, cell, eye=eye, feet=feet, **options)
        if near is not True:
            return near, matches
        x, feet_y, z = cell
        if feet is None:
            feet = (x + 0.5, feet_y, z + 0.5) if eye is None else (eye[0], feet_y, eye[2])
        return self.clearance(feet, self.point), matches


class _FollowNearState(_GoalState):
    __slots__ = ()

    def check(self, cell, *, eye=None, feet=None, **options):
        if eye is not None:
            feet = eye[0], eye[1] - 1.62, eye[2]
        return super().check(cell, eye=eye, feet=feet, **options)


class EditControl(Protocol):
    """Route-owned proof and frame authority borrowed by an inventory interaction."""

    @property
    def deadline(self) -> float: ...
    def valid_stance(self) -> bool: ...
    def validate_edit(self, owned_request) -> bool: ...
    def mark_submitted(self, owned_request) -> bool: ...
    async def refresh_edit(self) -> bool: ...
    async def advance(self, *, takeoff=None, check_mining: Callable[[], None] | None = None) -> int: ...
    async def send_actions(self, actions, *, before_send, build_item_use) -> int: ...
    def record_mining_release(self, receipt) -> None: ...
    def record_confirmed_effect(self) -> None: ...
