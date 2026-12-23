"""Source-only, one-action parked rise candidate for the owned dry lane.

READY, a terrain reply and completed neutral writes do not prove rest. No
navigation caller may submit this rise without a current independent
same-life stationary-grounded witness after that exact neutral cut.
"""

from dataclasses import dataclass
from math import floor, hypot, isfinite

from ._navigation_motion import (
    DryFrame, NoDryMotion, XYZ, _AIR_DRAG, _GOAL_RADIUS, _GROUND_ACCELERATION, _GROUND_DRAG,
    _MAX_PROGRAM_FRAMES, _OPENING_NEUTRALS, _YAW, _fall_velocity, _packed_y, _wire_center,
    opening_reverse,
)
from ._navigation_plan import NoDryRoute
from ._navigation_sections import SectionQuery
from ._navigation_terrain import (
    Cell, TerrainFit, TerrainRoles, _stock_primary_water, fit_roles, standing_box,
)
from .navigation import FootGoal
from .protocol import Protocol, RawPacket

# The stationary half+jump/release, seven forward frames and neutral tail
# were observed once on stock BDS 1.26.65.1. This is not the run-up model.
_AIR_ACCELERATION = .02
_TAKEOFF = .42
_CREST = 1.32
_SWEEP_MARGIN = .36
_STOP_SPEED = .003


def _air_roles(a: Cell, b: Cell, cap: int) -> TerrainRoles:
    """Clear literal air below cap and retain its owner halo."""
    roles = standing_box(a, b)
    y = a[1]
    return TerrainRoles(
        roles.owners | frozenset((x, h, z) for x, row, z in roles.owners if row == y
                                 for h in range(y + 3, cap + 1)),
        frozenset(),
        roles.body | frozenset((x, h, z) for x, row, z in roles.body if row == y
                               for h in range(y + 2, cap)),
    )


def _phases(start: Cell, target: Cell) -> tuple[TerrainRoles, ...]:
    x, y, z = start
    # Both air phases top out at low + 1.32 + 1.825 (< low + 4).
    return (standing_box(start, start), _air_roles(start, start, y + 4),
            _air_roles((x, y + 1, z), target, y + 4), standing_box(target, target))


@dataclass(frozen=True, slots=True)
class ParkedRiseCandidate:
    """Split nominal frames at the admission cut, not a schedulable route."""

    opening_neutrals: tuple[DryFrame, ...]
    witness_required_rise: tuple[DryFrame, ...]


@dataclass(frozen=True, slots=True)
class ParkedRisePlan:
    start: Cell
    target: Cell
    ready: XYZ
    look: tuple[float, float]
    query: SectionQuery

    @classmethod
    def from_opening(cls, ready: XYZ, look: tuple[float, float], goal: FootGoal):
        if (type(goal) is not FootGoal or type(ready) is not tuple or len(ready) != 3
                or not all(type(v) in (int, float) and -2**30 < v < 2**30 and isfinite(v)
                           for v in ready)):
            raise NoDryRoute("parked_rise_opening_unavailable")
        x, eye, z = ready
        start = floor(x), round(eye - 1.62), floor(z)
        y = start[1]
        if (not -62 <= y <= 316 or (x, z) != (start[0] + .5, start[2] + .5)
                or _wire_center((x, z)) != (x, z) or _packed_y(eye) != eye
                or abs(eye - 1.62 - y) > 2**-14):
            raise NoDryRoute("parked_rise_opening_unavailable")
        target = goal.position
        dx, dz = target[0] - start[0], target[2] - start[2]
        if (type(look) is not tuple or len(look) != 2
                or any(type(v) not in (int, float) for v in look)):
            raise NoDryRoute("parked_rise_opening_unavailable")
        reverse = opening_reverse(look)
        if target[1] != y + 1 or abs(dx) + abs(dz) != 1 or (dx, 0, dz) == reverse:
            raise NoDryRoute("parked_rise_goal_unavailable")
        phases = _phases(start, target)
        query = SectionQuery(frozenset().union(*(phase.owners for phase in phases)))
        if len({key[1] for key in query.keys}) != 1:
            raise NoDryRoute("parked_rise_scope_unavailable")
        return cls(start, target, ready, look, query)

    def compile(self, protocol: Protocol, reply: RawPacket, *, max_frames: int = _MAX_PROGRAM_FRAMES,
                dirty: frozenset[Cell] = frozenset()) -> ParkedRiseCandidate:
        """Compile from exact rows; freshness and actor observation are external."""
        if type(max_frames) is not int or not _OPENING_NEUTRALS < max_frames <= _MAX_PROGRAM_FRAMES:
            raise NoDryMotion("input_budget")
        rows = self.query.decode(protocol, reply)
        phases = _phases(self.start, self.target)
        if (self.query.owners != frozenset().union(*(p.owners for p in phases))
                or self.query.owners != rows.keys() or self.query.owners & dirty):
            raise NoDryRoute("parked_rise_terrain_unproved")
        # Do not import the level lane's separated exterior water exception.
        water = _stock_primary_water()
        if (not water or any(a in water for a, _ in rows.values())
                or any(fit_roles(phase, rows, dry_body=frozenset()) is not TerrainFit.CLEAR
                       for phase in phases)):
            raise NoDryRoute("parked_rise_terrain_unproved")
        neutrals = (DryFrame(self.look, self.ready, (0., 0., 0.), 0.),) * _OPENING_NEUTRALS
        return ParkedRiseCandidate(neutrals, self._compile_rise(max_frames - len(neutrals)))

    def _compile_rise(self, budget: int) -> tuple[DryFrame, ...]:
        x, eye, z = self.ready
        low, high = self.start[1], self.target[1]
        heading = dx, dz = self.target[0] - self.start[0], self.target[2] - self.start[2]
        look = 0., _YAW[heading]
        canonical_high = _packed_y(high + 1.62)
        orthogonal = z if dx else x
        origin = x if dx else z
        along = dx or dz
        y, vy, carry = float(low), _TAKEOFF, 0.
        previous = packed_previous = (0., y)
        frames = []
        clipped = False
        for i in range(budget):
            effort = .5 if i == 0 else 1. if 2 <= i < 9 else 0.
            move = carry + (_GROUND_ACCELERATION * effort if i == 0
                            else _AIR_ACCELERATION * effort)
            height = y + vy
            if y > high and height <= high:
                # Vertical-first clip only with center already over full support.
                if clipped or min(previous[0], packed_previous[0]) < .5:
                    raise NoDryMotion("parked_rise_landing_unproved")
                clipped = True
                height, vy = float(high), 0.
            elif y != high or vy:
                vy = _fall_velocity(vy)
            carry = move * (_GROUND_DRAG if y in (low, high) else _AIR_DRAG)
            if carry < _STOP_SPEED:
                carry = 0.
            x, y, z = x + dx * move, height, z + dz * move
            wx, wz = _wire_center((x, z))
            wy = _packed_y(eye + (y - low))
            nominal = ((x if dx else z) - origin) * along, y
            packed_y = float(high) if clipped and y == high and wy == canonical_high else low + (wy - eye)
            packed = ((wx if dx else wz) - origin) * along, packed_y
            if (z if dx else x) != orthogonal or (wz if dx else wx) != orthogonal:
                raise NoDryMotion("parked_rise_sweep_unproved")
            for a, b in ((previous, nominal), (packed_previous, packed)):
                # Center is fixed across the lane. The padded along-lane
                # sweep must fit either the lower lift footprint or crest.
                lo, hi = sorted((a[1], b[1]))
                furthest = max(a[0], b[0]) + _SWEEP_MARGIN
                if (lo < low or hi > low + _CREST or min(a[0], b[0]) < -.14
                        or furthest >= 1.5 or lo < high and furthest >= .5):
                    raise NoDryMotion("parked_rise_sweep_unproved")
            vx, vz = (dx * carry, dz * carry) if carry else (0., 0.)
            frames.append(DryFrame(look, (wx, wy, wz), (vx, vy, vz), effort,
                                   1 if i == 0 else -1 if i == 1 else 0))
            if (clipped and not (effort or carry or vy) and nominal == previous
                    and packed == packed_previous):
                if max(hypot(px - self.target[0] - .5, pz - self.target[2] - .5)
                       for px, pz in ((x, z), (wx, wz))) > _GOAL_RADIUS:
                    raise NoDryMotion("parked_rise_terminal_unproved")
                return tuple(frames)
            previous, packed_previous = nominal, packed
        raise NoDryMotion("input_budget")
