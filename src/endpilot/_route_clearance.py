"""Check passage sweeps, actor occupancy and plate contact at submission."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass

from .navigation_terrain_facts import footprint_cells
from ._route_state import RouteWorld
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from .movement import Movement
    from ._movement_state import LocalMotion, ServerReports
from ._route_footing import SurfaceChecks
from ._route_motion import (
    _DOOR_PANEL_INSET,
    _PassagePlayerBlocked,
    _PassageRunoutBlocked,
    _StraightWalkUnsafe,
    _walking_footprint,
)
from .blocks import _ORDINARY_MINING_REACH
from .entity_view import _PLAYER, _upright_box
from ._navigation_goals import _placement_blocked
from .passages import _read_passage
from .simulation import _GROUND_FRICTION, _PLAYER_HALF_WIDTH, _REST_SPEED


@dataclass(frozen=True, slots=True, kw_only=True)
class PassageChecks:
    actor: Movement
    world: RouteWorld
    reports: ServerReports
    motion: LocalMotion
    has_passage_permissions: bool
    surfaces: SurfaceChecks
    walk_leg: Callable

    def door_contacts(self, origin, proposal, source, destination, *, neutral_sprint=False):
        ordinary = (
            self.surfaces.neutral_sprint_motion()
            if neutral_sprint
            else self.actor._standard_ground_motion(self.world.blocks)
        )
        if self.reports.observed_ground is False or not ordinary or self.walk_leg(source, destination) is not True:
            raise _StraightWalkUnsafe
        if self.surfaces.carpet_leg(source, destination):
            cells = (source, destination)
            if (
                abs(origin[1] - self.surfaces.carpet_height(cells, origin[0], origin[2])) > 0.001
                or abs(proposal[1] - self.surfaces.carpet_height(cells, proposal[0], proposal[2])) > 0.001
            ):
                raise _StraightWalkUnsafe
        elif proposal[1] != origin[1] or not self.actor._at_standing_height(source[1]):
            raise _StraightWalkUnsafe
        # A neutral input keeps coasting along this vector after the proposed step.
        end = tuple(a + (b - a) / (1 - _GROUND_FRICTION) for a, b in zip(origin, proposal))
        if any(
            min(origin[i], end[i]) - _PLAYER_HALF_WIDTH < min(source[i], destination[i])
            or max(origin[i], end[i]) + _PLAYER_HALF_WIDTH > max(source[i], destination[i]) + 1
            for i in (0, 2)
        ):
            raise _StraightWalkUnsafe
        for cell in (source, destination):
            if self.world.graph.is_door(cell):
                self.check_door_panel(cell, origin, end)
                if self.world.graph.passage_click_allowed(cell):
                    state = _read_passage(self.world.blocks, cell)
                    if state is not None and state.opened:
                        yield cell, state
                self.check_passage_actors((cell,), origin, end)

    def check_door_panel(self, cell, origin, end):
        panel = self.world.blocks._open_door_panel(cell)
        if not isinstance(panel, tuple):
            raise _StraightWalkUnsafe
        axis, low_side = panel
        along = 2 - axis
        low = cell[along] - _PLAYER_HALF_WIDTH
        high = cell[along] + 1 + _PLAYER_HALF_WIDTH
        a, b = origin[along], end[along]
        if max(a, b) <= low or min(a, b) >= high:
            return
        enter, leave = (0, 1) if a == b else sorted(((low - a) / (b - a), (high - a) / (b - a)))
        x0 = origin[axis] + (end[axis] - origin[axis]) * max(0, enter)
        x1 = origin[axis] + (end[axis] - origin[axis]) * min(1, leave)
        clear = (
            min(x0, x1) >= cell[axis] + _DOOR_PANEL_INSET
            if low_side
            else max(x0, x1) <= cell[axis] + 1 - _DOOR_PANEL_INSET
        )
        if not clear:
            raise _StraightWalkUnsafe

    def passage_stance(self, cell, eye):
        return (
            eye is not None
            and self.actor._foot_cell(eye) == cell
            and self.surfaces.reached_cell(cell, eye[0], eye[2])
            and self.reports.observed_ground is not False
            and self.reports.teleport_pending is None
            and self.motion.fall_velocity is None
            and self.surfaces.horizontal_speed() < _REST_SPEED
            and self.actor._stationary_mining_pose() is not None
            and self.world.graph.walk_stance(cell) is True
            and self.actor._navigation_start_status(self.world.graph, cell) is None
        )

    def passage_clear(self, position, eye):
        own_box = _upright_box((eye[0], eye[1] - 1.62, eye[2]), 2 * _PLAYER_HALF_WIDTH, 1.8)
        x, y, z = position
        return not any(_placement_blocked((x, level, z), (own_box,)) for level in (y, y + 1))

    def passage_actor(self, cells, sweep=None):
        for players in (False, True):
            for cell in cells:
                boxes = tuple(
                    self.actor._navigation_placement_boxes(
                        self.world.blocks, unresolved_near=cell, players=players, passage_sweep=sweep
                    )
                )
                if sweep is None:
                    x, y, z = cell
                    occupied = any(_placement_blocked((x, level, z), boxes) for level in (y, y + 1))
                else:
                    lo, hi = sweep
                    occupied = any(
                        all(a < d and c < b for a, b, c, d in zip(lo, hi, low, high, strict=True))
                        for low, high in boxes
                    )
                if occupied:
                    return "player" if players else "actor"
        return None

    def passage_competitor(self, position):
        if self.actor._entities is None:
            return False
        spectator = self.actor.packets.protocol.binding.GameType.SPECTATOR
        x, y, z = position
        for entity in self.actor._entities.snapshot():
            if entity.runtime_id == self.actor.player_id or entity.actor_type != _PLAYER or entity.position is None:
                continue
            view = self.actor._entities.actors.player_view(entity.runtime_id)
            if view is not None and view.game_mode == spectator:
                continue
            px, py, pz = entity.position
            if (
                abs(py - y) <= _ORDINARY_MINING_REACH + 2
                and math.hypot(px - (x + 0.5), pz - (z + 0.5)) <= _ORDINARY_MINING_REACH + 1
            ):
                return True
        return False

    def passage_sweep(self, origin, end):
        a, b = (_upright_box((x, y - 1.62, z), 2 * _PLAYER_HALF_WIDTH, 1.8) for x, y, z in (origin, end))
        return tuple(map(min, zip(a[0], b[0], strict=True))), tuple(map(max, zip(a[1], b[1], strict=True)))

    def check_passage_actors(self, cells, origin, end):
        obstruction = self.passage_actor(cells, self.passage_sweep(origin, end))
        if obstruction == "player":
            raise _PassagePlayerBlocked
        if obstruction is not None:
            raise _StraightWalkUnsafe

    def entity_in_passage_sweep(self, origin, end, *, include_nonplayers=False):
        lo, hi = self.passage_sweep(origin, end)
        categories = (True, False) if include_nonplayers else (True,)
        return any(
            all(a < d and c < b for a, b, c, d in zip(lo, hi, low, high, strict=True))
            for players in categories
            for low, high in self.actor._navigation_placement_boxes(self.world.blocks, players=players)
        )

    def is_passage_runout(self, footprint):
        for plate, door in self.world.rules.pressure_passages:
            sides = (
                tuple(2 * a - b for a, b in zip(plate, door, strict=True)),
                tuple(2 * b - a for a, b in zip(plate, door, strict=True)),
            )
            if footprint.intersection(sides) and self.world.graph.pressure_passage(plate, door) is not None:
                return True
        doors = self.world.rules.open_passages
        if self.world.rules.allow_open_doors:
            doors = {
                door
                for x, y, z in footprint
                for door in (
                    (x - 1, y, z),
                    (x + 1, y, z),
                    (x, y, z - 1),
                    (x, y, z + 1),
                )
                if self.world.graph.possible_passage_click(door)
            }
        for door in doors:
            if door in self.world.rules.excluded_passages:
                continue
            nearby = tuple(
                cell
                for cell in footprint
                if cell[1] == door[1] and abs(cell[0] - door[0]) + abs(cell[2] - door[2]) == 1
            )
            if nearby and (state := _read_passage(self.world.blocks, door)) is not None:
                if any(cell[state.travel_axis] != door[state.travel_axis] for cell in nearby):
                    return True
        return False

    def check_passage_runout(self, origin, proposal, *, bypass=False):
        if self.actor._entities is None or not (bypass or self.has_passage_permissions):
            return False
        x, _, z = origin
        dx = (proposal[0] - x) / (1 - _GROUND_FRICTION)
        dz = (proposal[2] - z) / (1 - _GROUND_FRICTION)
        if not bypass and not self.is_passage_runout(
            set(footprint_cells(x, self.actor._foot_cell(origin)[1], z, dx, dz))
        ):
            return False
        if self.entity_in_passage_sweep(origin, (x + dx, proposal[1], z + dz), include_nonplayers=bypass):
            raise _PassageRunoutBlocked((dx, dz))
        return True

    def pressure_footprint(self, plate, eye):
        return (
            eye is not None
            and abs(eye[1] - (plate[1] + 1.62)) <= 0.063
            and plate in _walking_footprint(plate[1], eye[0], eye[2])
        )

    def pressure_contacts(self, origin, proposal, *, retention=_GROUND_FRICTION):
        if origin is None or proposal is None:
            return
        level = self.actor._foot_cell(origin)[1]
        end = tuple(a + (b - a) / (1 - retention) for a, b in zip(origin, proposal))
        touching = set(footprint_cells(origin[0], level, origin[2], proposal[0] - origin[0], proposal[2] - origin[2]))
        coast = tuple(footprint_cells(origin[0], level, origin[2], end[0] - origin[0], end[2] - origin[2]))
        for plate in coast:
            block = self.world.blocks.observed_block_state(plate)
            if plate in self.world.graph.excluded_pressure_plates and (
                block is None or block.name.endswith("_pressure_plate")
            ):
                raise _StraightWalkUnsafe
            if block is None or not block.name.endswith("_pressure_plate"):
                continue
            pairs = tuple(
                (door, state)
                for pad, door in self.world.rules.pressure_passages
                if pad == plate and (state := self.world.graph.pressure_passage(pad, door)) is not None
            )
            if (
                not pairs
                or self.world.graph.pressure_stance(plate) is not True
                or self.reports.observed_ground is False
                or any(
                    self.world.graph.walk_stance(cell) is not True
                    or self.world.blocks._door_walk_support(cell) is not True
                    for cell in coast
                )
            ):
                raise _StraightWalkUnsafe
            for door, state in pairs:
                if self.world.graph.pressure_space(plate, door) is not True:
                    raise _StraightWalkUnsafe
                self.check_passage_actors((plate, door), origin, end)
                if door in coast:
                    self.check_door_panel(door, origin, end)
                yield plate, door, state, plate in touching

    def pressure_contact_at_update(self, watch):
        position = self.actor.input_position
        plate = watch.plate.position
        if (
            self.reports.pose_generation != watch.generation
            or self.reports.observed_ground is False
            or self.reports.teleport_pending is not None
        ):
            return False
        if self.pressure_footprint(plate, position):
            return True
        if watch.proposal is not None:
            before, after, tick = watch.proposal
            # A receipt can be dispatched while the corresponding write
            # still owns the reserved input tick and pose publication is pending.
            return position is before and self.actor._tick == tick + 1 and self.pressure_footprint(plate, after)
        return False

    def pressure_actor_present(self, plate, door):
        return self.passage_actor((plate, door))
