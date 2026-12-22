"""Pure proof and input model for a narrow fractional support transition.

The signed block grid identifies owners; the support face is a separate
physical height. This experimental module grants no session input authority.
"""

from dataclasses import dataclass
from itertools import pairwise
from struct import Struct

from ._navigation_motion import (
    DryFrame, NoDryMotion, _BODY_HALF_WIDTH, _FULL_EFFORTS, _OPENING_NEUTRALS,
    _State, _at_goal, _bounded_motion, _check_opening, _effort,
    _forward_reentry_spans, _frame, _ground_step, _heading, _lane,
    _wire_center, opening_reverse,
)
from ._navigation_plan import DryRoute, DryWorkBudget, NoDryRoute
from ._navigation_terrain import (
    Cell, Rows, TerrainFit, TerrainRoles, _dry_primary, _dry_states,
    _full_dry_floor, fit_roles, standing_box,
)
from .block_data import vanilla_block_state

_GRASS_PATH = 1942424059
_TOP_TORCH = 4090812401
_PACK_Y = Struct("<f")


@dataclass(frozen=True, slots=True)
class StandingFace:
    owner: Cell
    height: float
    dependencies: frozenset[Cell]


def fractional_owners(start: Cell, end: Cell) -> frozenset[Cell]:
    """Include the lower owner halo before requesting/retaining terrain."""
    roles = standing_box(start, end)
    lower = frozenset((x, y - 1, z) for x, y, z in roles.owners
                      if y == start[1] - 1)
    owners = roles.owners | lower
    if len(owners) > 4096:
        raise NoDryRoute("outside_terrain_window")
    return owners


def standing_face(owner: Cell, rows: Rows, *,
                  allow_upper_torch: bool = False) -> StandingFace | None:
    """Prove full-width support, separate from the nominal grid stance."""
    x, y, z = owner
    cell = (x, y + 1, z)
    roles = standing_box(cell, cell)
    owners = fractional_owners(cell, cell)
    states = _dry_states()
    primary = _dry_primary(rows.get(owner), states)
    state = vanilla_block_state(primary, hashed=True) if primary is not None else None
    if state is None or state.unsafe_support or state.friction != .6:
        return None
    boxes = state.dry_collision_boxes
    if boxes is None and not state.unresolved_overhang:
        boxes = state.collision_boxes
    if _full_dry_floor(state, boxes):
        top = 1.
    elif (primary == _GRASS_PATH and state.name == "minecraft:grass_path"
          and boxes == ((0., 0., 0., 1., 15 / 16, 1.),)):
        top = 15 / 16
    else:
        return None
    # The support ends at the physical feet, even if its own cell contains
    # some body air. Other owners still need ordinary dry halo/body proof.
    body = roles.body
    if allow_upper_torch and top == 1.:
        torch = _dry_primary(rows.get(cell), states)
        if torch == _TOP_TORCH:
            shape = vanilla_block_state(torch, hashed=True)
            if shape.name == "minecraft:torch" and shape.collision_boxes == ():
                body = body - {cell}
    if fit_roles(TerrainRoles(owners, frozenset(), body), rows) is not TerrainFit.CLEAR:
        return None
    return StandingFace(owner, y + top, owners)


@dataclass(frozen=True, slots=True)
class ShallowRoute:
    cells: tuple[Cell, ...]
    faces: tuple[StandingFace, ...]

    @property
    def dependencies(self) -> frozenset[Cell]:
        return frozenset(p for face in self.faces for p in face.dependencies)


def prove_shallow_route(rows: Rows, start: Cell, end: Cell, look, *,
                        reported_server_version: str,
                        work_budget: DryWorkBudget) -> ShallowRoute:
    """One forward dry strip starting 1/16 low, with one rise.

    Only the observed stock 1.26.65 family is considered; a version string
    alone does not prove an actual actor pose or downward opening contact.
    """
    if reported_server_version != "1.26.65":
        raise NoDryRoute("fractional_version_unproved")
    reverse = opening_reverse(look)
    dx, dz = -reverse[0], -reverse[2]
    x, y, z = start
    length = abs(end[0] - x) + abs(end[2] - z)
    if (not length or end != (x + dx * length, y, z + dz * length)
            or length + 1 > work_budget.remaining):
        raise NoDryRoute("fractional_forward_strip_unproved")
    if not fractional_owners(start, end) <= rows.keys():
        raise NoDryRoute("fractional_owners_missing")
    cells = tuple((x + i * dx, y, z + i * dz) for i in range(length + 1))
    faces = []
    upper = False
    for i, (a, b, c) in enumerate(cells):
        work_budget.spend()
        face = standing_face((a, b - 1, c), rows, allow_upper_torch=bool(i))
        if face is None:
            raise NoDryRoute("fractional_standing_unproved")
        if i and face.height == y:
            upper = True
        elif upper or face.height != y - 1 / 16:
            raise NoDryRoute("fractional_standing_unproved")
        faces.append(face)
    if not upper or faces[-2].height != y:
        raise NoDryRoute("fractional_contact_needs_runout")
    return ShallowRoute(cells, tuple(faces))


def _shallow_contact(previous, desired, heading, upper: Cell) -> bool:
    """Resolve positive body overlap on the first higher support face."""
    axis = 0 if heading[0] else 1
    sign = heading[axis]
    face = sign * (upper[::2][axis] + (1 if sign < 0 else 0))

    def leading(point):
        return sign * point[axis] + _BODY_HALF_WIDTH

    ideal, packed = leading(desired), leading(_wire_center(desired))
    if min(ideal, packed) <= face < max(ideal, packed):
        raise NoDryMotion("packed movement disagrees with shallow contact")
    if ideal <= face:
        return False
    if max(leading(previous), leading(_wire_center(previous))) > face:
        raise NoDryMotion("shallow contact has no greater supported advance")
    return True


def compile_shallow_motion(route: ShallowRoute, ready, look, *,
                           max_frames: int = 160) -> tuple[DryFrame, ...]:
    """Predict a tape; its initial neutral frames do not observe settling."""
    grid = DryRoute(route.cells)
    origin = _check_opening(grid, ready, look, max_frames)
    start, end = route.cells[0], route.cells[-1]
    y = start[1]
    heading = _heading(start, end)
    if (len(grid.spans) != 1 or end[1] != y
            or heading != tuple(-d for d in opening_reverse(look)[::2])
            or len(route.faces) != len(route.cells)
            or any(face.owner != (a, b - 1, c)
                   for face, (a, b, c) in zip(route.faces, route.cells, strict=True))):
        raise NoDryMotion("fractional route outside the supported opening")
    planes = tuple(face.height for face in route.faces)
    if (planes[0] != y - 1 / 16 or any(p not in (y - 1 / 16, y) for p in planes)
            or any(a > b for a, b in pairwise(planes))
            or planes[-2:] != (y, y)):
        raise NoDryMotion("fractional route outside the supported opening")
    eye_offset = ready[1] - y
    if any(_PACK_Y.unpack(_PACK_Y.pack(p + eye_offset))[0] != p + eye_offset
           for p in set(planes)):
        raise NoDryMotion("fractional eye plane cannot be packed exactly")
    upper = next((cell for cell, p in zip(route.cells, planes) if p == y), None)

    def program():
        state = _State()
        feet = planes[0]
        lane = _lane(start, end)
        while True:
            effort = _effort(state, origin, end, heading, choices=_FULL_EFFORTS)
            previous = state
            state = _ground_step(state, heading, effort, origin, lane)
            if (upper is not None and feet != y and
                    _shallow_contact(previous.center(origin), state.center(origin), heading, upper)):
                feet = y
            yield _frame(state, origin, heading, effort, feet, eye_offset=eye_offset)
            if not effort and state.carry == (0., 0.):
                if feet != planes[-1] or not _at_goal(state, origin, end):
                    raise NoDryMotion("outside fractional goal after braking")
                return

    frames = _bounded_motion(program(), ready, look, max_frames)
    if _forward_reentry_spans(frames[_OPENING_NEUTRALS:]):
        raise NoDryMotion("forward_reentry_unproved")
    return frames
