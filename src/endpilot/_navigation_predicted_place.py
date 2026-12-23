"""Geometry for the single-cut level predictor's narrow placement admission."""

from dataclasses import dataclass
from itertools import pairwise
from math import floor, hypot

from ._navigation_motion import (
    DryFrame, _heading, _inside, _lane, _packed_y, opening_reverse,
    _LANE_HALF_WIDTH, _LANE_MARGIN, _LEVEL_HANDOFF_ERROR,
)
from ._navigation_terrain import (
    Cell, Rows, TerrainFit, _dry_primary, _dry_states, fit_roles, standing_box,
)
from .block_data import vanilla_block_state


@dataclass(frozen=True, slots=True)
class LevelPlacementOrigin:
    frame: DryFrame
    feet_y: int
    rows: Rows

    def against(self, against: Cell):
        """Prove a top-face click and an off-body full placement cell."""
        y = self.feet_y
        if against[1] != y - 1:
            return None
        x, eye, z = self.frame.position
        target = against[0], y, against[2]
        # Enumerate all columns under the expanded body, rather than just
        # the nominal owner's floor (notably at a cell seam).
        width = _LANE_HALF_WIDTH + _LANE_MARGIN
        lo = floor(x - width), y, floor(z - width)
        hi = floor(x + width), y, floor(z + width)
        body = standing_box(lo, hi)
        if target in body.body or fit_roles(body, self.rows, dry_body=frozenset()) is not TerrainFit.CLEAR:
            return None
        states = _dry_states()
        support = _dry_primary(self.rows.get(against), states)
        if support is None or not plain_placement_state(support):
            return None

        # The convex hull of all possible rays is inside this entire
        # swept box, not just the rays from nominal/corner eyes. Require
        # air throughout it and contained dry outlines in its owner halo.
        ax, _, az = against
        u, v = ax + .5, az + .5
        error = _LEVEL_HANDOFF_ERROR
        distance_y = max(eye, y + 1.62) - y
        if hypot(abs(x - u) + error, distance_y, abs(z - v) + error) > 4.:
            return None
        ray = standing_box((floor(min(x - error, u)), y, floor(min(z - error, v))),
                           (floor(max(x + error, u)), y, floor(max(z + error, v))))
        if fit_roles(ray, self.rows, dry_body=frozenset()) is not TerrainFit.CLEAR:
            return None
        for pos in ray.owners - ray.support - ray.body:
            primary = _dry_primary(self.rows.get(pos), states)
            if primary == states.air:
                continue
            state = None if primary is None else vanilla_block_state(primary, hashed=True)
            if state is None or state.outline is None or not all(0 <= v <= 1 for v in state.outline):
                return None
        return support


def plain_placement_state(runtime_id: int) -> bool:
    # Use audited inert shapes, not a block-ID exception or a name heuristic.
    state = vanilla_block_state(runtime_id, hashed=True)
    unit = (0., 0., 0., 1., 1., 1.)
    return (state is not None and state.plain_masonry and state.unit_cube
            and not state.unsafe_support and not state.unresolved_overhang
            and state.outline == unit and state.collision_boxes == (unit,)
            and state.dry_collision_boxes in (None, (unit,)) and state.friction == .6)


def level_placement_origin(route, frames, rows: Rows) -> LevelPlacementOrigin | None:
    """Retain only the exact single-cut stock level model's conditional envelope."""
    y = route.cells[0][1]
    if (route.proved_drop_runouts or route.sand_dependencies
            or any(p[1] != y for p in route.cells)):
        return None
    spans = route.spans
    lanes = tuple(_lane(a, b) for a, b in spans)
    if (not lanes or not frames or _heading(*spans[0]) == opening_reverse(frames[0].look)[::2]
            or any(fit_roles(standing_box(a, b), rows, dry_body=frozenset()) is not TerrainFit.CLEAR
                   for a, b in spans)):
        return None
    # The level compiler checks both internal and packed centers per step.
    # Also check the packed segments with one common convex lane per step.
    # No pose delta or transition outside the existing dry ground model.
    if (any(frame.jump_edge or frame.delta[1] or abs(frame.position[1] - y - 1.62) > 2**-14
            for frame in frames)
            or any(not any(_inside(a.position[::2], lane) and _inside(b.position[::2], lane)
                           for lane in lanes) for a, b in pairwise(frames))):
        return None
    terminal = frames[-1]
    if terminal.effort or terminal.delta != (0., 0., 0.):
        return None
    x, eye, z = terminal.position
    neutral = DryFrame(terminal.look, (x, _packed_y(eye), z), terminal.delta, terminal.effort)
    return LevelPlacementOrigin(neutral, y, rows)
