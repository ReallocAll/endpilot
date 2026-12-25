"""Compile an ordered local waypoint sequence without asserting that either was observed."""

from dataclasses import dataclass
from math import floor

from ._navigation_dry_action import dry_opening_cell
from ._navigation_frontier import LocalFinish, finish_near_frontier
from ._navigation_motion import DryFrame, NoDryMotion, _MAX_PROGRAM_FRAMES, forward_tail
from ._navigation_plan import DryWorkBudget, NoDryRoute
from ._navigation_sections import SectionQuery
from ._navigation_terrain import Cell, Rows, standing_box
from .client_clock import TICK_PERIOD_NS
from .navigation import NearXZGoal


@dataclass(frozen=True, slots=True)
class DryWaypointPlan:
    """A small same-height route inside one registered stock terrain read."""

    start: Cell
    ready: tuple[float, float, float]
    look: tuple[float, float]
    goals: tuple[NearXZGoal, ...]
    query: SectionQuery

    @classmethod
    def from_opening(cls, ready, look, goals):
        if (type(goals) is not tuple or not 2 <= len(goals) <= _MAX_PROGRAM_FRAMES
                or any(type(goal) is not NearXZGoal for goal in goals)):
            raise NoDryRoute("waypoint_goals_unsupported")
        start = dry_opening_cell(ready, look)
        # The goal columns define the finite planning window. A radius may
        # admit a different endpoint within it, not an extra terrain request.
        columns = (start[::2], *(goal.position for goal in goals))
        x, z = zip(*columns, strict=True)
        y = start[1]
        try:
            query = SectionQuery(standing_box((min(x), y, min(z)), (max(x), y, max(z))).owners)
        except ValueError as error:
            raise NoDryRoute("waypoint_scope_unavailable") from error
        return cls(start, ready, look, goals, query)

    def compile(self, rows: Rows, *, max_frames: int) -> tuple[LocalFinish, ...]:
        """Prove all legs before movement, sharing a work and input budget."""
        if type(max_frames) is not int or not 0 < max_frames <= _MAX_PROGRAM_FRAMES:
            raise NoDryMotion("input_budget")
        if not rows.keys() <= self.query.owners:
            raise NoDryRoute("waypoint_scope_unavailable")
        budget = DryWorkBudget()
        start, terminal, history = self.start, None, ()
        remaining = max_frames
        legs = []
        for goal in self.goals:
            if remaining <= 0:
                raise NoDryMotion("input_budget")
            leg = self._compile_leg(rows, goal, start, budget, remaining,
                                    terminal=terminal, history=history)
            legs.append(leg)
            remaining -= len(leg.frames)
            start, terminal = leg.route.cells[-1], leg.frames[-1]
            history = forward_tail(history, leg.frames)
        return tuple(legs)

    def _compile_leg(self, rows, goal, start, budget, max_frames, *, terminal: DryFrame | None = None, history=()):
        finish = finish_near_frontier(
            rows, goal, start, self.ready, self.look, terminal=terminal,
            forward_history=history, budget=budget, max_frames=max_frames)
        if (finish is None or not finish.frames or not finish.dependencies <= self.query.owners
                or finish.route.cells[0] != start or any(cell[1] != start[1] for cell in finish.route.cells)):
            raise NoDryRoute("waypoint_geometry_unproven")
        endpoint = finish.frames[-1]
        x, eye, z = endpoint.position
        end = finish.route.cells[-1]
        if (endpoint.effort or endpoint.jump_edge or endpoint.delta != (0., 0., 0.)
                or (floor(x), floor(z)) != end[::2] or abs(eye - 1.62 - end[1]) > 2**-14
                or not goal._contains_column(end[::2])):
            raise NoDryMotion("waypoint_neutral_unavailable")
        # A locally compiled frame is not a submission. The executor must
        # verify the actual definite terminal and original lane before leg two.
        return finish



async def submit_dry_waypoint_legs(owner, legs, rows):
    """Submit an already-proved sequence on one existing owned movement lane.

    The outer action owns the deadline, lock, and original reader. The
    returned positions are definite frame models, not observations.
    """
    await owner._wait_boundary()
    owner._promote_owners(frozenset().union(*(leg.dependencies for leg in legs)), rows)
    last_tick = owner.session.clock.get_tick()
    earliest_ns = 0
    completed = []
    for leg in legs:
        if not owner._current():
            break
        await owner._wait_boundary()
        before = owner._definite_frames
        last_tick, earliest_ns = await owner._submit_frames(leg.frames, last_tick, earliest_ns)
        if not owner._current():
            break
        if (owner._definite_frames - before != len(leg.frames)
                or owner._last_definite_frame is not leg.frames[-1]):
            raise NoDryMotion("waypoint_handoff_unavailable")
        completed.append(leg.frames[-1].position)
        # As with a dynamic frontier, keep the same clock and defer the next
        # input for four ticks after the definite neutral completion.
        earliest_ns += 3 * TICK_PERIOD_NS
    return tuple(completed)
