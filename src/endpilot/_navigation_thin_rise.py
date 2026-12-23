"""Pure draft for one dry grass-path rise; no session or packet authority."""

from dataclasses import dataclass
from math import isfinite

from ._navigation_motion import (
    DryFrame, NoDryMotion, XYZ, _at_goal, _effort, _forward_reentry_spans, _frame, _ground_step,
    _heading, _lane, _packed_y, _resume_goal, _State, _wire_center, opening_reverse,
    _BODY_HALF_WIDTH, _FORWARD_TAP_TICKS, _FULL_EFFORTS, _LEVEL_HANDOFF_ERROR, _MAX_PROGRAM_FRAMES,
    _SOFT_EFFORTS,
)
from ._navigation_plan import NoDryRoute
from ._navigation_terrain import (
    Cell, Rows, TerrainFit, TerrainRoles, _contained, _dry_primary, _dry_states,
    _full_dry_floor, fit_roles, section_group, standing_box,
)
from .block_data import _lookup_state_ids, vanilla_block_state
from .blocks import _is_falling_block


_PATH_BOX = ((0., 0., 0., 1., 15 / 16, 1.),)
_FLUIDS = frozenset(("minecraft:water", "minecraft:flowing_water", "minecraft:lava", "minecraft:flowing_lava"))
_MAX_TRAVEL = 8


@dataclass(frozen=True, slots=True)
class ThinRiseProof:
    """Diagnostic geometry, not a receipt or an input to the frame compiler."""

    start: Cell
    target: Cell
    first_upper: Cell
    lower_feet16: int
    dependencies: frozenset[Cell]


def thin_rise_owners(start: Cell, target: Cell) -> frozenset[Cell]:
    """Register the complete trial volume, including its one lower halo row."""
    if type(start) is not tuple or type(target) is not tuple:
        raise NoDryRoute("thin_rise_scope")
    try:
        roles = standing_box(start, target)
    except ValueError as exc:
        raise NoDryRoute("thin_rise_scope") from exc
    dx, dz = target[0] - start[0], target[2] - start[2]
    if bool(dx) == bool(dz) or not 2 <= abs(dx) + abs(dz) <= _MAX_TRAVEL:
        raise NoDryRoute("thin_rise_needs_short_cardinal_corridor")
    y = start[1]
    owners = roles.owners | {(x, y - 2, z) for x, row, z in roles.owners if row == y - 1}
    if section_group(owners) is None:
        raise NoDryRoute("thin_rise_scope")
    return owners


def prove_thin_rise(start: Cell, target: Cell, rows: Rows,
                    registered: frozenset[Cell]) -> ThinRiseProof:
    """Prove one +1/16 dry transition and an upper runout, not player contact."""
    owners = thin_rise_owners(start, target)
    if (type(registered) is not frozenset or len(registered) > 4096
            or not owners <= registered or not owners <= rows.keys() <= registered
            or section_group(registered) is None):
        raise NoDryRoute("thin_rise_missing_owner")

    roles = standing_box(start, target)
    states = _dry_states()
    path_ids = _lookup_state_ids("minecraft:grass_path", {})
    geometry = {}
    for pos in owners:
        primary = _dry_primary(rows[pos], states)
        state = None if primary is None else vanilla_block_state(primary, hashed=True)
        if state is None or state.name in _FLUIDS or _is_falling_block(state.name):
            raise NoDryRoute("thin_rise_geometry_unproven")
        boxes = state.dry_collision_boxes
        if boxes is None and not state.unresolved_overhang:
            boxes = state.collision_boxes
        # All shapes here must be known and contained. A halo shape cannot
        # reach a neighboring column or rise from below the lower floor.
        if not _contained(boxes):
            raise NoDryRoute("thin_rise_geometry_unproven")
        if pos in roles.support:
            geometry[pos] = primary, state, boxes

    # Use the unchanged AIR-only body and halo policy; the two support types
    # are proved separately, including the part of the lower owner's cell
    # above its top and the sole vertical face between the two planes.
    if fit_roles(TerrainRoles(owners - roles.support, frozenset(), roles.body), rows,
                 dry_body=frozenset()) is not TerrainFit.CLEAR:
        raise NoDryRoute("thin_rise_geometry_unproven")

    x, y, z = start
    sx, sz = _heading(start, target)
    first_upper = None
    for i in range(abs(target[0] - x) + abs(target[2] - z) + 1):
        floor = x + i * sx, y - 1, z + i * sz
        primary, state, boxes = geometry[floor]
        path = (path_ids is not None and primary == path_ids[1] and state.name == "minecraft:grass_path"
                and not state.unsafe_support and boxes == _PATH_BOX and state.friction == .6)
        if path and first_upper is None:
            continue
        if not i or not _full_dry_floor(state, boxes):
            raise NoDryRoute("thin_rise_needs_one_positive_step")
        if first_upper is None:
            first_upper = floor[0], y, floor[2]
    if first_upper is None or first_upper == target:
        raise NoDryRoute("thin_rise_needs_upper_runout")
    return ThinRiseProof(start, target, first_upper, 16 * y - 1, owners)


def compile_thin_rise(start: Cell, target: Cell, rows: Rows, registered: frozenset[Cell],
                      eye: XYZ, look: tuple[float, float], *, grounded_feet16: int,
                      non_sprinting: bool, forward_history: tuple[float, ...],
                      history_from_start: bool = False,
                      max_frames: int = _MAX_PROGRAM_FRAMES) -> tuple[DryFrame, ...]:
    """Re-prove geometry from the supplied rows; model one centered dry rise.

    A runtime caller would have to bind rows to a current same-life original
    reader receipt and watch every dependency through the single input owner.
    The caller also needs grounded rest and ordinary stock controls, including
    an independently known non-sprinting state. The forward_tail of that
    owner's contiguous definite input must cover the whole tap window plus its
    predecessor. A shorter tail is only meaningful when it is the entire
    prefix from PLAY genesis, with no prior forward input. Neither a READY
    pose nor elapsed wall time establishes these premises. No input or
    arrival is observed here.
    """
    if type(max_frames) is not int or not 1 <= max_frames <= _MAX_PROGRAM_FRAMES:
        raise NoDryMotion("thin_rise_input_budget")
    window = _FORWARD_TAP_TICKS + 1
    if (non_sprinting is not True or type(history_from_start) is not bool
            or type(forward_history) is not tuple or not 1 <= len(forward_history) <= window
            or (len(forward_history) < window and not history_from_start)
            or any(type(effort) not in (float, int) or effort not in _FULL_EFFORTS
                   for effort in forward_history)
            or forward_history[-1] != 0.):
        raise NoDryMotion("thin_rise_forward_history_unproved")
    # Never consume a caller-constructed proof/height/edge. These values are
    # derived here from the exact complete owner set and the actual row data.
    proof = prove_thin_rise(start, target, rows, registered)
    upper = proof.first_upper
    x, y, z = start
    origin = x + .5, z + .5
    if (type(grounded_feet16) is not int or grounded_feet16 != proof.lower_feet16
            or len(eye) != 3 or eye[::2] != origin or not all(map(isfinite, eye))
            or abs(eye[1] - (grounded_feet16 / 16 + 1.62)) > 2**-14
            or eye[1] != _packed_y(eye[1]) or origin != _wire_center(origin)):
        raise NoDryMotion("thin_rise_grounded_seed_unproved")

    heading = _heading(start, target)
    if heading != tuple(-d for d in opening_reverse(look)[::2]):
        raise NoDryMotion("thin_rise_needs_forward_opening")
    lane = _lane(start, target)
    axis = 0 if heading[0] else 1
    sign = heading[axis]
    face = sign * (upper[::2][axis] + (sign < 0))
    low = grounded_feet16 / 16
    eye_offset = eye[1] - low
    if _packed_y(y + eye_offset) != y + eye_offset:
        raise NoDryMotion("thin_rise_height_rounded")

    def leading(center, wire):
        a, b = (sign * p[axis] + _BODY_HALF_WIDTH for p in (center, wire))
        return min(a, b) - _LEVEL_HANDOFF_ERROR, max(a, b) + _LEVEL_HANDOFF_ERROR

    def build(choices):
        state = _State()
        feet = low
        frames = []
        previous_higher = leading(origin, origin)[1]
        for _ in range(max_frames):
            effort = _effort(state, origin, target, heading, choices=choices)
            state = _ground_step(state, heading, effort, origin, lane)
            center = state.center(origin)
            wire = _wire_center(center)
            # Quantization cannot be an unbounded shift of the model. Keep
            # both centers within the existing per-axis delta allowance and
            # require BOTH of their unchanged envelopes to prove contact
            # below (and the terminal). This tightens the admissible lane;
            # neither envelope is shrunk to compensate for rounding.
            if any(abs(a - b) > _LEVEL_HANDOFF_ERROR for a, b in zip(center, wire, strict=True)):
                raise NoDryMotion("thin_rise_wire_quantization_unproved")
            if feet == low:
                lower, higher = leading(center, wire)
                if higher > face:
                    # Lower motion clips on the face. The separately proved
                    # clear 1/16 lift buys strictly greater forward progress.
                    # Neither the position budget nor f32 may place contact
                    # on a different frame. 0.38 remains the clearance lane;
                    # 0.30 here is the actual body contact, not its margin.
                    if lower <= face or previous_higher > face:
                        raise NoDryMotion("thin_rise_contact_ambiguous")
                    feet = y
                previous_higher = higher
            frames.append(_frame(state, origin, heading, effort, feet, eye_offset=eye_offset))
            if not effort and state.carry == (0., 0.):
                if feet != y or not _at_goal(state, origin, target) or not all(
                    _resume_goal(pos, target, _LEVEL_HANDOFF_ERROR)
                    for pos in (center, wire)
                ):
                    raise NoDryMotion("thin_rise_terminal_unproved")
                return tuple(frames)
        raise NoDryMotion("thin_rise_input_budget")

    frames = build(_FULL_EFFORTS)
    if _forward_reentry_spans(frames, forward_history):
        frames = build(_SOFT_EFFORTS)
        if _forward_reentry_spans(frames, forward_history):
            raise NoDryMotion("thin_rise_forward_reentry_unproved")
    return frames
