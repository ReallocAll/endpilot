"""Select one proved dry cut and derive the next window from its landing."""

from dataclasses import dataclass
from enum import Enum, auto

from ._navigation_terrain import (
    _SAND, has_registered_halo_candidate, RegisteredHalo, standing_box,
)
from ._navigation_frontier import FrontierProposal, LocalFinish, _goal_progress, _route_owners
from ._navigation_plan import NoDryRoute


class CutFooting(Enum):
    OTHER = auto()
    LEVEL = auto()
    BOUNDED_DROP = auto()


class CutPolicy(Enum):
    ORDINARY = auto()
    FRINGE_FINISH = auto()
    LOWER_WINDOW = auto()
    REPEATED_DROP_FINISH = auto()
    DOUBLE_DROP_FINISH = auto()
    BACKED = auto()


def _changes(route):
    return tuple((i, b[1] - a[1]) for i, (a, b) in enumerate(zip(route.cells, route.cells[1:]))
                 if a[1] != b[1])


@dataclass(frozen=True, slots=True)
class CutChoice:
    """The selected proof, not independent 'selected' or 'finished' flags."""

    proof: FrontierProposal | LocalFinish
    policy: CutPolicy = CutPolicy.ORDINARY

    @property
    def continuation(self):
        return self.proof if isinstance(self.proof, FrontierProposal) else None

    @property
    def uses_opening_fringe(self):
        return self.policy is CutPolicy.FRINGE_FINISH

    @property
    def can_finish_opening_rise(self):
        return (self.policy is CutPolicy.ORDINARY and not self.proof.route.sand_dependencies
                and tuple(dy for _, dy in _changes(self.proof.route)) == (1,))

    def check_finish(self, start, goal):
        cells = self.proof.route.cells
        if cells[0] != start or _goal_progress(goal, cells[-1]) != 0:
            raise NoDryRoute("frontier_geometry_unproven")

    def next_owners(self, start, goal, visited, remaining, allows):
        proof = self.continuation
        cells = proof.route.cells
        end = cells[-1]
        following = tuple(a + b for a, b in zip(end, proof.outward, strict=True))
        required = proof.next_required or standing_box(end, following).owners & proof.next_query.owners
        if (cells[0] != start or end in visited
                or not 0 < _goal_progress(goal, end) < _goal_progress(goal, start)
                or not required or not allows(proof.next_query) or len(proof.frames) >= remaining):
            raise NoDryRoute("frontier_scope_unavailable")
        return required

    def landing_from(self, footing, terminal, backing_extra):
        route = self.proof.route
        changes = _changes(route)
        if terminal is not None and changes:
            expected = 2 if self.policy is CutPolicy.DOUBLE_DROP_FINISH else 1
            may_descend = footing is CutFooting.LEVEL or (
                footing is CutFooting.BOUNDED_DROP and self.policy is CutPolicy.REPEATED_DROP_FINISH
            )
            if (not may_descend or len(changes) != expected or any(dy != -1 for _, dy in changes)
                    or tuple(i for i, _ in route.proved_drop_runouts) != tuple(i for i, _ in changes)
                    or not _route_owners(route) <= self.proof.dependencies):
                raise NoDryRoute("frontier_drop_unavailable")
            if (self.policy is CutPolicy.LOWER_WINDOW and self.continuation is not None
                    and not route.sand_dependencies and not backing_extra):
                return CutFooting.BOUNDED_DROP
        return CutFooting.OTHER if changes else CutFooting.LEVEL


def _phase(error):
    failure = getattr(error, "plan_failure", None)
    return None if failure is None else failure.phase


def _geometry_refused(error):
    return str(error) == "frontier_geometry_unproven"


def select_cut(finish, frontier, opening_fringe, *, footing, start, current, near, initial,
               has_terminal, clean, query, dirty, fringe, registered, backing_extra, final_cut, budget):
    """Keep the established search precedence over the same finite budget."""
    local = finish()
    if local is None and near and initial and current() and not (query.owners - fringe) & dirty:
        if any(pos[1] == start[1] - 1 and row[0] == _SAND for pos, row in clean.items()):
            local = finish(sand_registered=query.owners - fringe)
    if local is not None:
        return CutChoice(local)

    try:
        proposal = frontier()
    except NoDryRoute as refusal:
        error = refusal
        if _geometry_refused(refusal) and _phase(refusal) == "frontier_search":
            if (local := opening_fringe()) is not None:
                return CutChoice(local, CutPolicy.FRINGE_FINISH)
    else:
        local = opening_fringe()
        return CutChoice(proposal) if local is None else CutChoice(local, CutPolicy.FRINGE_FINISH)

    last_cut = final_cut and budget.remaining and str(error) == "frontier_budget"
    geometry = _phase(error) != "motion_compile"
    # The previous settled program alone can admit a lower-only search.
    from_level = (footing is CutFooting.LEVEL and has_terminal and current() and start[1] > -63
                  and (_geometry_refused(error) or last_cut))
    if from_level:
        try:
            if (local := finish(drop_count=1)) is not None:
                return CutChoice(local)
            if last_cut:
                raise error
            return CutChoice(frontier(resume_drop=True), CutPolicy.LOWER_WINDOW)
        except NoDryRoute as lower_error:
            error = lower_error

    if (footing is CutFooting.BOUNDED_DROP and near and has_terminal and current()
            and budget.remaining and start[1] > -63 and not query.owners & dirty
            and not backing_extra and geometry and (last_cut or _geometry_refused(error))):
        if (local := finish(drop_count=1)) is not None:
            return CutChoice(local, CutPolicy.REPEATED_DROP_FINISH)

    if not _geometry_refused(error) or not current():
        raise error
    double_drop = (from_level and near and start[1] > -62 and geometry
                   and _phase(error) != "motion_compile")
    if has_registered_halo_candidate(clean, start[1]):
        backing = RegisteredHalo.from_owners(frozenset(registered))
        try:
            local = finish(sand_registered=backing)
            return CutChoice(frontier(backing=backing) if local is None else local, CutPolicy.BACKED)
        except NoDryRoute as halo_error:
            error = halo_error

    sand_below = clean.get((start[0], start[1] - 1, start[2])) == (_SAND, None)
    # The second descent may finish locally, never open another read authorisation.
    if (double_drop and current() and budget.remaining and not sand_below
            and _geometry_refused(error) and _phase(error) != "motion_compile"):
        if (local := finish(drop_count=2)) is not None:
            return CutChoice(local, CutPolicy.DOUBLE_DROP_FINISH)
    if not near or not _geometry_refused(error) or not current() or not sand_below:
        raise error
    backing = RegisteredHalo.from_owners(frozenset(registered), ordinary_sand_support=True)
    local = finish(sand_registered=backing)
    return CutChoice(frontier(backing=backing) if local is None else local, CutPolicy.BACKED)
