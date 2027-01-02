"""Live support, contact and coast checks for predicted ground movement."""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import partial
from itertools import islice

from ._route_state import InputState, JumpState, RouteWorld, SurfaceHeight, TravelState
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from .movement import Movement
    from ._movement_state import LocalMotion, ServerReports
from ._parkour_motion import _parkour_ground_sweep
from ._route_motion import (
    _ICE_RETENTION,
    _StraightWalkUnsafe,
    _walking_footprint,
    _walking_segment_cells,
)
from ._water_terrain import _UNSTABLE_WATER_FOOTING
from ._navigation_goals import _placement_blocked
from .simulation import _GROUND_FRICTION, _PLAYER_HALF_WIDTH, _REST_SPEED, _horizontal_velocity


@dataclass(frozen=True, slots=True, kw_only=True)
class SurfaceChecks:
    actor: Movement
    reports: ServerReports
    motion: LocalMotion
    world: RouteWorld
    travel: TravelState
    controls: InputState
    launch: JumpState

    def continues_paced_walk(self, current, x, z, deck_walk, *, cursor, budget):
        if not cursor.route or not self.travel.use_ground_velocity or deck_walk or budget.remaining <= 0:
            return False
        head = cursor.route[0]
        # Allow recentering and ordinary adjacent legs. A candidate handoff
        # needs its full interval before the budgeted goal check.
        if (head[1] != cursor.anchor[1] or abs(head[0] - cursor.anchor[0]) + abs(head[2] - cursor.anchor[2]) > 1
                or self.reached_cell(head, x, z) or self.world.graph.is_door(cursor.anchor) or self.world.graph.is_door(head)
                or self.travel.sprint_start is not None
                or self.actor._observed_sprint_speed_at is not None and math.isclose(self.actor._movement_speed, .13, abs_tol=1e-6)):
            return False
        if current == head and len(cursor.route) > 1:
            following = cursor.route[1]
            # A long level edge requires a stop at the head, so approaching
            # and braking for that stop still belong to the walking segment.
            return following[1] == head[1] and not self.world.graph.is_door(following)
        return True

    def sprint_motion(self):
        if self.travel.sprint_start is None or self.reports.pose_generation != self.travel.sprint_start[1]:
            return False
        boost = self.actor._observed_sprint_speed_at
        owned_boost = (boost is not None
                       and boost[1] == self.travel.sprint_start[1] and boost[0] >= self.travel.sprint_start[0]
                       and self.actor._ground_speed_pose_matches(boost[3], self.actor._ground_speed_pose()))
        return (self.actor._standard_motion(self.world.blocks, owns_sprint=owned_boost)
                and not (self.actor._swimming or self.actor._incompatible_pose()))

    def cruise_target(self, anchor, route):
        if (not self.travel.use_ground_velocity
                or len(route) < 2):
            return None
        footing = self.cruise_has_footing(anchor[1])
        ice = (self.travel.sprint_start is None and self.world.blocks.terrain.ice_stance(anchor)
               and self.cruise_has_footing(anchor[1], ice=True))
        if (not footing and not ice and self.actor._idle_motion.contact_at(self.world.blocks, anchor[1]) is None
                or not (self.sprint_motion() if self.travel.sprint_start is not None else self.actor._flat_cruise_motion(self.world.blocks, anchor[1]))):
            return None
        x, eye_y, z = self.actor.input_position
        # Start lowered-path cruising from a settled stance, not while
        # correcting the nominal height reported during entry or teleport.
        if self.lowered_path_plane(anchor[1], eye_y) and not (self.travel.rolling or self.reached_cell(anchor, x, z)):
            return None
        first, second = route[0], route[1]
        dx, dz = first[0] - anchor[0], first[2] - anchor[2]
        if (abs(dx) + abs(dz) == 1 and anchor[1] == first[1] == second[1]
                and second == (first[0] + dx, first[1], first[2] + dz)
                and self.world.graph.edge(first, second) is True):
            corridor = anchor, first, second
            if ice and all(map(self.world.blocks.terrain.ice_stance, corridor)):
                return second
            if not footing:
                if all(map(self.world.blocks.terrain.cruise_stance, corridor)):
                    return second
            elif (all(map(self.cruise_stance(anchor[1], eye_y), corridor))
                  or (self.world.calibrated and self.mixed_cruise(corridor))):
                return second
        return None

    def sprint_runout(self, anchor, route, extra, *, deck_walk, descent_walk, idle_contact):
        # Reserve the last two cells of the straight leg for braking and walking.
        length = 4 if self.travel.sprint_start is None else 3
        if (deck_walk or descent_walk or self.travel.water_footing is not None or idle_contact is not None
                or not self.world.calibrated or not self.world.rules.allow_sprinting or extra is None or len(route) < length
                or self.actor._navigation_hunger is None
                or (self.travel.sprint_start is None and not self.actor._standard_ground_motion(self.world.blocks))
                or self.reports.teleport_pending is not None or not self.actor._at_standing_height(anchor[1], tolerance=.001)):
            return None
        first = route[0]
        if not all(map(self.world.blocks.terrain.cruise_stance, (anchor, first, extra))):
            return None
        runout = tuple(islice(route, length))
        for step, cell in enumerate(runout[2:], start=2):
            if cell != tuple(a + step * (b - a) for a, b in zip(first, extra)) or not self.world.blocks.terrain.cruise_stance(cell):
                return None
        # check_cruise_coast confines the full footprint to this straight
        # strip. Check every possible foot center in it before accelerating,
        # so an early neutral release can use the same strip unconditionally.
        for region in self.world.rules.step_regions:
            if not region.forbidden:
                continue
            nearest = tuple(max(min(a, b) + _PLAYER_HALF_WIDTH,
                                min(c, max(a, b) + 1 - _PLAYER_HALF_WIDTH))
                            for a, b, c in zip(anchor[::2], runout[-1][::2], region.center[::2]))
            feet_y = self.actor.input_position[1] - 1.62
            if math.dist((nearest[0], feet_y, nearest[1]), region.center) <= region.radius:
                return None
        hunger = self.actor._navigation_hunger()
        flags = self.actor.packets.protocol.binding.ActorFlags
        if (hunger is None or not math.isfinite(hunger) or hunger <= 6
                or self.actor._actor_flag(flags.SNEAKING) or self.actor._actor_flag(flags.USINGITEM)):
            return None
        return anchor, *runout

    def corner_clearance(self, anchor, route, *, allow_wide):
        if (self.world.rules.step_regions or not self.travel.use_ground_velocity or not self.world.calibrated
                or not self.cruise_has_footing(anchor[1]) or not self.actor._standard_ground_motion(self.world.blocks)
                or len(route) < 2):
            return None
        eye_y = self.actor.input_position[1]
        pivot, exit_cell = route[0], route[1]
        ax, ay, az = (b - a for a, b in zip(anchor, pivot))
        bx, by, bz = (b - a for a, b in zip(pivot, exit_cell))
        if (ay or by or abs(ax) + abs(az) != 1 or abs(bx) + abs(bz) != 1
                or ax * bx + az * bz or self.world.graph.edge(pivot, exit_cell) is not True):
            return None
        stance = self.cruise_stance(anchor[1], eye_y)
        flat_turn = ((self.actor._at_standing_height(anchor[1], tolerance=.001) or self.lowered_path_plane(anchor[1], eye_y))
                     and all(self.world.graph.in_bounds(cell) and stance(cell) for cell in (pivot, exit_cell)))
        # A preserved route can steer once the footprint fits inside the
        # pivot and exit. Do not borrow cells outside the selected steps.
        narrow = (pivot, exit_cell) if flat_turn else None
        if self.world.rules.preserve_ordinary_route or not allow_wide:
            return narrow
        # The outside of the turn can be touched by the body as momentum
        # changes direction. It is clearance, not a new planned waypoint.
        outer = (pivot[0] + ax, pivot[1], pivot[2] + az)
        outer_exit = (exit_cell[0] + ax, exit_cell[1], exit_cell[2] + az)
        wide = (pivot, anchor, exit_cell, outer, outer_exit)
        if (flat_turn and all(self.world.graph.in_bounds(cell) and stance(cell)
                              for cell in (anchor, outer, outer_exit)) or self.mixed_cruise(wide)):
            return wide
        return narrow

    def recoverable_sprint(self, corridor=None):
        marker = self.actor._observed_sprint_speed_at
        if (marker is None or not self.actor._ground_speed_pose_matches(marker[3], self.actor._ground_speed_pose())
                or not math.isclose(self.actor._movement_speed, .13, abs_tol=1e-6)):
            return False
        tick, generation, received_tick, _ = marker
        age = self.actor._tick - tick
        # The stock boost can arrive after two further inputs during a
        # checked turn or the dry runout of a confirmed water crossing.
        delayed = False
        if age == 3 and received_tick == self.actor._tick:
            delayed = self.travel.corner_corridor is not None
            if not delayed and self.travel.water_runout is not None and corridor is not None:
                landed_generation, landed_position, cells = self.travel.water_runout
                delayed = (landed_generation == generation and landed_position is self.actor.position
                           and self.reports.observed_ground is True and self.reports.teleport_pending is None
                           and all(cell in cells for cell in corridor))
        if not (0 < age <= 2 or delayed):
            return False
        if self.travel.recovered_sprint is None or self.travel.recovered_sprint[1] != generation:
            return True
        # A newer copy of the same boost is still part of the old sprint.
        reset = self.actor._observed_walk_speed_at
        return reset is not None and reset[1] == generation and self.travel.recovered_sprint[0] < reset[0] < tick

    def tread_contact(self, *, traversal=False):
        return self.actor._navigation_tread_footing(
            self.world.graph, predicted=self.unreported_contact(), traversal=traversal,
        )

    def at_center(self, cell, x, z):
        return math.hypot(cell[0] + 0.5 - x, cell[2] + 0.5 - z) <= 0.12

    def horizontal_speed(self):
        return max(abs(self.motion.velocity[0]), abs(self.motion.velocity[2]))

    def reached_cell(self, cell, x, z):
        return self.at_center(cell, x, z) and (
            not self.travel.use_ground_velocity or self.horizontal_speed() < _REST_SPEED
        )

    def lowered_path_plane(self, y, eye_y):
        return abs(eye_y - (y + 1.62 - 1 / 16)) <= 0.001

    def cruise_stance(self, y, eye_y):
        if self.lowered_path_plane(y, eye_y):
            return lambda cell: self.world.blocks.terrain.dry_grass_path_stance(cell) is True
        return self.world.blocks.terrain.cruise_stance

    def water_has_footing(self, level, *, ground_walk=False):
        if (
            self.travel.water_footing is None
            or self.reports.teleport_pending is not None
            or self.motion.jump.floor is not None
            or self.actor._swimming is not False
        ):
            return False
        generation, sequence, deck = self.travel.water_footing
        if (
            self.reports.pose_generation != generation
            or self.actor._positions.sequence != sequence
            or sequence == self.reports.external_motion_position_sequence
        ):
            return False
        x, y, z = self.actor.input_position
        # A reported ground walk uses ordinary steering and ice braking.
        # Keep the original bank stable even when new footprint cells are ice.
        return abs(y - (level + 1.62)) <= 0.001 and all(
            (ground_walk and cell not in deck and self.world.blocks.terrain.ice_stance(cell))
            or (self.world.blocks.terrain.flat_stance(cell, allow_vegetation=True) is True
                and self.world.blocks._dry_full_support(
                    (cell[0], cell[1] - 1, cell[2]), excluded=_UNSTABLE_WATER_FOOTING) is True)
            for cell in deck | _walking_footprint(level, x, z)
        )

    def bank_walk_contact(self, source):
        """Bind a stopped dry walk after a shelf exit to its last water correction."""
        actor, blocks = self.actor, self.world.blocks
        position, report = actor.input_position, self.reports.server_grounding
        if (self.travel.water_footing is None or report is None or report[1]
                or self.reports.observed_ground is not False or position is None
                or report[2][1] >= source[1] + 1.62 - .05
                or actor._foot_cell(position) != source or self.motion.velocity != (0., 0., 0.)
                or self.controls.release_input or self.controls.release_sneak
                or not self.water_has_footing(source[1])
                or not self.reached_cell(source, position[0], position[2])):
            return None
        # Carried footing proves the exit, not a server ground bit. Keep
        # the bank in the takeoff read set until the first input commits.
        contact = actor._idle_motion.remember_contact(
            blocks, position, actor._ordinary_prediction_pose(), full_footprint=True, navigation_only=True)
        if contact is not None:
            with blocks._track_navigation_terrain(contact.terrain):
                if self.water_has_footing(source[1]):
                    return contact
            actor._idle_motion.discard_contact(contact)
        return None

    def cruise_has_footing(self, level, *, ice=False):
        if (
            self.travel.ladder_deck is not None
            and level == self.travel.ladder_deck[0]
            and self.ladder_has_footing(self.actor.input_position)
        ):
            return True
        if self.actor._descent_has_footing(self.world.blocks, level):
            return True
        if self.water_has_footing(level):
            return True
        if self.reports.observed_ground is not None:
            return self.reports.observed_ground
        if self.path_has_footing(level):
            return True
        # A centered teleport can leave grounding unreported on stock BDS.
        # Ordinary flat cruise can prove its present support without
        # changing the server-derived grounding state.
        return (
            self.reports.teleport_pending is None
            and self.motion.pending_landing is None
            and self.motion.fall_velocity is None
            and self.actor._at_standing_height(level, tolerance=0.001)
            and all(
                map(
                    self.world.blocks.terrain.ice_stance if ice else self.world.blocks.terrain.cruise_stance,
                    _walking_footprint(level, self.actor.input_position[0], self.actor.input_position[2]),
                )
            )
        )

    def ground_directions(self, dx, dz, *, ice=False, sideways=False, brake=None):
        yaw = math.atan2(-dx, dz)
        if sideways:
            yaw += math.pi / 2
        self.actor._set_facing(self.actor._rotation[0], math.degrees(yaw))
        if ice:
            return self.actor._ground_target_directions(dx, dz, yaw, ice_cruise=True, brake=brake)
        return self.actor._ground_target_directions(dx, dz, yaw)

    def check_parkour_ground_step(self, origin, proposal):
        x, y, z = origin
        nx, ny, nz = proposal
        level = self.launch.parkour_ground_cells[0][1]
        stop_x = x + (nx - x) / (1 - _GROUND_FRICTION)
        stop_z = z + (nz - z) / (1 - _GROUND_FRICTION)
        if (
            abs(y - (level + 1.62)) > 0.001
            or ny != y
            or not _parkour_ground_sweep(
                self.world.blocks,
                self.launch.parkour_ground_cells,
                (x, float(level), z),
                (stop_x, float(level), stop_z),
            )
        ):
            raise _StraightWalkUnsafe

    def parkour_pose_stamp(self):
        return (
            self.reports.pose_generation,
            self.actor._positions.sequence,
            self.reports.correction_count,
            self.reports.prediction_pose_revision,
        )

    def carpet_leg(self, source, destination):
        return (
            self.world.graph.carpet_walking
            and source[1] == destination[1]
            and (self.world.blocks.terrain.walking_carpet(source) or self.world.blocks.terrain.walking_carpet(destination))
        )

    def visibility_standing(self):
        return (self.ladder_has_footing(self.actor.input_position)
                or self.actor._navigation_visibility_standing(supported_blocks=self.world.blocks))

    def ladder_has_footing(self, position):
        if (
            self.travel.ladder_deck is None
            or position is None
            or self.reports.teleport_pending is not None
            or self.motion.jump.floor is not None
        ):
            return False
        level, deck, descent, generation, validate = self.travel.ladder_deck
        x, y, z = position
        footprint = _walking_footprint(level, x, z)
        return (
            self.reports.server_grounding is descent
            and self.actor.position is descent[2]
            and self.reports.observed_ground is False
            and self.reports.pose_generation == generation
            and abs(y - (level + 1.62)) <= 0.001
            and self.actor._standard_ground_motion(self.world.blocks)
            and footprint.issubset(deck)
            and all(map(self.world.blocks.terrain.cruise_stance, footprint))
            and (validate is None or validate())
        )

    def carpet_height(self, cells, x, z):
        predicted = self.reports.observed_ground is None
        if (
            not self.actor._standard_ground_motion(self.world.blocks)
            or self.reports.observed_ground is False
            or self.motion.jump.floor is not None
            or predicted
            and not self.unreported_contact()
            or any(
                (
                    self.world.graph.walk_stance(cell)
                    if self.world.graph.is_door(cell)
                    else self.world.blocks.terrain.carpet_walk_stance(cell, allow_path=True)
                )
                is not True
                for cell in cells
            )
        ):
            raise _StraightWalkUnsafe
        passage_footprint = predicted and any(
            self.world.graph.is_door(cell)
            or (
                (state := self.world.blocks.observed_block_state(cell)) is not None
                and state.name.endswith("_pressure_plate")
            )
            for cell in cells
        )

        def height(px, pz):
            footprint = _walking_footprint(cells[0][1], px, pz)
            if not footprint.issubset(cells):
                raise _StraightWalkUnsafe
            # The feet stay raised while any of their footprint overlaps carpet.
            support = max(
                1
                if self.world.blocks.terrain.walking_carpet(cell)
                else -1
                if self.world.blocks.terrain.dry_grass_path_stance(cell) is True
                else 0
                for cell in footprint
            )
            feet = (px, cells[0][1] + support / 16, pz)
            # Plain carpet walking shares the ordinary dry-floor contact checks.
            if predicted and (
                self.world.blocks.terrain.level_walk_clearance(feet, feet) is not True
                or passage_footprint
                and any(not self.carpet_column_clear(cell) for cell in footprint)
            ):
                raise _StraightWalkUnsafe
            return feet[1] + 1.62

        if predicted:
            ox, oy, oz = self.actor.input_position
            if abs(oy - height(ox, oz)) > 0.001:
                raise _StraightWalkUnsafe
        return height(x, z)

    def carpet_column_clear(self, cell):
        x, y, z = cell
        boxes = tuple(self.actor._navigation_placement_boxes(self.world.blocks, unresolved_near=cell))
        return not any(_placement_blocked((x, level, z), boxes) for level in (y, y + 1))

    def carpet_has_footing(self, cell):
        if self.reports.observed_ground is not None or not self.world.graph.carpet_walking:
            return False
        x, y, z = self.actor.input_position
        footprint = _walking_footprint(cell[1], x, z)
        if not any(map(self.world.blocks.terrain.walking_carpet, footprint)):
            return False
        try:
            return abs(y - self.carpet_height(tuple(footprint), x, z)) <= 0.001
        except _StraightWalkUnsafe:
            return False

    def path_height(self, path, full, x, z, *, neutral_sprint=False):
        eligible = self.neutral_sprint_motion() if neutral_sprint else self.world.grass_path_walking()
        if (
            not eligible
            or self.reports.observed_ground is False
            or self.motion.jump.floor is not None
            or self.world.blocks.terrain.dry_grass_path_stance(path) is not True
            or self.world.blocks.terrain.flat_stance(full, allow_vegetation=True) is not True
        ):
            raise _StraightWalkUnsafe

        def height(px, pz):
            footprint = _walking_footprint(path[1], px, pz)
            if not footprint.issubset((path, full)):
                raise _StraightWalkUnsafe
            # Ordinary support wins until the whole footprint is on the lower path.
            return path[1] + 1.62 - (0 if full in footprint else 1 / 16)

        if self.reports.observed_ground is None:
            ox, oy, oz = self.actor.input_position
            if (
                not (self.unreported_contact() or self.stopped_path_entry())
                or not self.world.blocks.terrain.cruise_stance(full)
                or not self.world.graph.in_bounds(path)
                or not self.world.graph.in_bounds(full)
                or abs(oy - height(ox, oz)) > 0.001
            ):
                raise _StraightWalkUnsafe
        return height(x, z)

    def path_has_footing(self, level):
        if (
            not self.unreported_contact()
            or not self.world.grass_path_walking()
        ):
            return False
        x, y, z = self.actor.input_position
        footprint = _walking_footprint(level, x, z)
        paths = {cell for cell in footprint if self.world.blocks.terrain.dry_grass_path_stance(cell) is True}
        full = footprint - paths
        height = level + 1.62 - (0 if full else 1 / 16)
        return (
            bool(paths)
            and abs(y - height) <= 0.001
            and all(map(self.world.blocks.terrain.cruise_stance, full))
            and all(map(self.world.graph.in_bounds, footprint))
        )

    def dry_surface_level(self, cell):
        if self.world.graph.carpet_walking and self.world.blocks.terrain.walking_carpet(cell):
            return 1 if self.world.blocks.terrain.carpet_walk_stance(cell) is True else None
        if self.world.blocks.terrain.dry_grass_path_stance(cell) is True:
            return -1
        return 0 if self.world.blocks.terrain.cruise_stance(cell) else None

    def neutral_sprint_motion(self):
        return self.actor._standard_motion(self.world.blocks, owns_sprint=True) and not (
            self.actor._sprint_key or self.actor._sprinting or self.actor._swimming or self.actor._incompatible_pose()
        )

    def mixed_surface_height(self, corridor, x, z, *, neutral_sprint=False, predicted_contact=False):
        level = corridor[0][1]
        eligible = (
            self.neutral_sprint_motion() if neutral_sprint else self.actor._standard_ground_motion(self.world.blocks)
        )
        if (
            (self.reports.observed_ground is not True and not predicted_contact)
            or self.reports.teleport_pending is not None
            or self.motion.jump.floor is not None
            or not eligible
        ):
            raise _StraightWalkUnsafe

        def height(px, pz):
            footprint = _walking_footprint(level, px, pz)
            if not footprint.issubset(corridor):
                raise _StraightWalkUnsafe
            surfaces = tuple(map(self.dry_surface_level, footprint))
            if None in surfaces:
                raise _StraightWalkUnsafe
            return level + 1.62 + max(surfaces) / 16

        ox, oy, oz = self.actor.input_position
        origin_height = height(ox, oz)
        if abs(oy - origin_height) > 0.001:
            raise _StraightWalkUnsafe
        return origin_height if (x, z) == (ox, oz) else height(x, z)

    def mixed_cruise(self, corridor):
        if self.reports.observed_ground is not True or not all(map(self.world.graph.in_bounds, corridor)):
            return False
        levels = tuple(map(self.dry_surface_level, corridor))
        if None in levels or not any(levels):
            return False
        x, _, z = self.actor.input_position
        try:
            self.mixed_surface_height(corridor, x, z)
        except _StraightWalkUnsafe:
            return False
        return True

    def check_surface_coast(self, walk_height, origin, proposal):
        ice = isinstance(walk_height, SurfaceHeight) and walk_height.ice_at and walk_height.ice_at(origin)
        retention = _ICE_RETENTION if ice else _GROUND_FRICTION
        dx, dz = ((proposal[i] - origin[i]) / (1 - retention) for i in (0, 2))
        if max(abs(dx), abs(dz)) >= 1:
            raise _StraightWalkUnsafe
        # With less than one column of travel per axis, the corner footprints
        # cover every cell that can be touched before the neutral coast ends.
        for x in (origin[0], origin[0] + dx):
            for z in (origin[2], origin[2] + dz):
                walk_height(x, z)

    def check_cruise_step(self, origin, proposal, corridor, *, neutral_sprint=False, sprinting=False):
        # Bound one proposed frame plus all subsequent neutral coasting,
        # not just the frame endpoint (or the feet centre).
        if sprinting:
            eligible = self.sprint_motion() and self.actor._sprint_key
        elif neutral_sprint:
            eligible = self.neutral_sprint_motion()
        else:
            eligible = self.actor._flat_cruise_motion(self.world.blocks, corridor[0][1])
        if not eligible:
            raise _StraightWalkUnsafe
        self.check_cruise_coast(origin, proposal, corridor)

    def check_cruise_coast(self, origin, proposal, corridor=None, *, idle_contact=False):
        y = self.actor._foot_cell(origin)[1] if corridor is None else corridor[0][1]
        ice = (corridor is not None and not idle_contact
               and self.world.blocks.terrain.ice_stance(self.actor._foot_cell(origin)))
        if proposal[1] != origin[1] or not (idle_contact or self.cruise_has_footing(y, ice=ice)):
            raise _StraightWalkUnsafe
        retention = _ICE_RETENTION if ice else _GROUND_FRICTION
        bounds = []
        for axis in (0, 2):
            start = origin[axis]
            end = start + (proposal[axis] - start) / (1 - retention)
            bounds.append(
                range(
                    math.floor(min(start, end) - _PLAYER_HALF_WIDTH),
                    math.floor(max(start, end) + _PLAYER_HALF_WIDTH) + 1,
                )
            )
        allows_cell = self.world.graph.in_bounds if corridor is None else corridor.__contains__
        stance = self.world.blocks.terrain.cruise_stance if corridor is None or idle_contact else self.cruise_stance(y, origin[1])
        if ice:
            stance = self.world.blocks.terrain.ice_stance
        for x in bounds[0]:
            for z in bounds[1]:
                cell = (x, y, z)
                if not allows_cell(cell) or not stance(cell):
                    raise _StraightWalkUnsafe

    def check_contact_cruise(self, origin, proposal, corridor):
        if not all(self.world.graph.in_bounds(cell) and self.world.blocks.terrain.cruise_stance(cell) for cell in corridor):
            raise _StraightWalkUnsafe
        self.check_cruise_coast(origin, proposal, corridor, idle_contact=True)
        self.check_level_coast(origin, proposal)

    def check_dry_planning_coast(self, origin, proposal):
        if (
            self.reports.observed_ground is not True
            or not self.neutral_sprint_motion()
            or self.actor._positions.sequence == self.reports.external_motion_position_sequence
            or not self.actor._navigation_edge_pose(self.actor._foot_cell(origin)[1])
        ):
            raise _StraightWalkUnsafe
        self.check_cruise_coast(origin, proposal)

    def check_level_coast(self, origin, proposal, *, stay_in=None, check_regions=False):
        feet = (origin[0], origin[1] - 1.62, origin[2])
        if proposal[1] != origin[1]:
            raise _StraightWalkUnsafe
        dx, dz = proposal[0] - origin[0], proposal[2] - origin[2]
        while True:
            end = (feet[0] + dx, feet[1], feet[2] + dz)
            if stay_in is not None and any(math.floor(end[i]) != stay_in[i] for i in (0, 2)):
                raise _StraightWalkUnsafe
            if check_regions and self.world.rules._region_cost(feet, end) is None:
                raise _StraightWalkUnsafe
            if self.world.blocks.terrain.level_walk_clearance(feet, end) is not True:
                raise _StraightWalkUnsafe
            dx, dz = _horizontal_velocity(dx, dz, True)
            if not (dx or dz):
                break
            feet = end

    def dry_edge_center(self, cell):
        """Return a straight, same-cell entry for a stopped player over a dry ledge."""
        origin = self.actor.input_position
        if (origin is None or self.actor._foot_cell(origin) != cell
                or len(_walking_footprint(cell[1], origin[0], origin[2])) == 1):
            return None
        blocks = self.world.blocks
        pose = self.actor._stopped_input_pose(blocks, owner="navigation")
        if pose is None:
            return None
        # With no server ground bit, require a submitted, still-current
        # ground frame from this action. Height alone cannot prove contact.
        if self.reports.observed_ground is None:
            prior = self.travel.dry_paced_step
            if (prior is None or prior[-1] is not origin or prior[1] is None
                    or prior[1] != self.actor._unreported_ground_pose(blocks)):
                return None
        feet = pose[2]
        center = cell[0] + .5, feet[1], cell[2] + .5
        if (blocks.terrain.cruise_stance(cell) and not blocks.terrain.dry_footprint(feet)
                and self.world.rules._region_entry(feet, cell)
                and blocks.terrain.level_walk_clearance(feet, center) is True):
            return center
        return None

    def check_entry_coast(self, origin, proposal, *, stay_in=None, shore=None):
        level = self.actor._foot_cell(origin)[1]
        if shore is not None:
            if self.actor._navigation_shore_pose(self.world.blocks, level) != shore or proposal[1] != origin[1]:
                raise _StraightWalkUnsafe
            feet = (origin[0], origin[1] - 1.62, origin[2])
            # Friction can change while leaving the water column. Prove
            # the whole neutral runout at the slower observed ice decay.
            stop = tuple(origin[i] + (proposal[i] - origin[i]) / (1 - _ICE_RETENTION) for i in (0, 2))
            if (
                not self.world.graph.in_bounds((math.floor(stop[0]), level, math.floor(stop[1])))
                or self.world.blocks.terrain.level_walk_clearance(
                    feet, (stop[0], feet[1], stop[1]), shore=self.world.blocks.terrain.overhangs_water(feet)
                )
                is not True
            ):
                raise _StraightWalkUnsafe
            return
        if not self.actor._navigation_edge_pose(level, self.world.blocks):
            raise _StraightWalkUnsafe
        self.check_level_coast(origin, proposal, stay_in=stay_in, check_regions=bool(self.world.rules.step_regions))

    def stance_failure(self, clear: bool | None, target: bool | None = True):
        if target is False or clear is False:
            return "unreachable"
        if target is None or clear is None:
            return "unknown"
        return None

    def unreported_contact(self):
        return self.actor._idle_motion.unreported_standing(self.world.blocks,self.controls.contact)

    def stopped_path_entry(self):
        # A dry descent can stop on a full block without a ground report.
        # Recheck that exact stance before the first frame onto a lower path.
        return (self.reports.observed_ground is None
                and not any(self.motion.velocity)
                and self.actor._supported_stationary_input(self.world.blocks, owner="navigation") is not None)

    def direct_grounded(self, level, *, ice=False):
        if ice and (
            self.world.blocks._protocol != 2225
            or self.reports.observed_ground is not True
            or self.actor._positions.sequence == self.reports.external_motion_position_sequence
            or self.motion.unconfirmed_ground_release_tick is not None
            or self.motion.predicted_descent is not None
            or not all(map(math.isfinite, self.motion.velocity))
        ):
            return False
        return (
            self.reports.teleport_pending is None
            and self.motion.pending_landing is None
            and self.motion.jump.floor is None
            and self.motion.fall_velocity is None
            and self.reports.observed_ground is not False
            and self.actor._at_standing_height(level, tolerance=0.001)
            and self.cruise_has_footing(level)
            and self.actor._standard_ground_motion(self.world.blocks)
        )

    def direct_clear(self, level, x, z, dx, dz, checked, *, in_bounds=None, ice=False):
        in_bounds = self.world.graph.in_bounds if in_bounds is None else in_bounds
        stance = self.world.blocks.terrain.ice_stance if ice else self.world.blocks.terrain.cruise_stance
        for cell in _walking_segment_cells(level, x, z, dx, dz):
            if not in_bounds(cell):
                return False
            if cell not in checked:
                if not stance(cell):
                    return False
                checked.add(cell)
        return True

    def check_direct_step(self, origin, proposal, level, checked=None, *, in_bounds=None, ice=False):
        if proposal[1] != origin[1] or not self.direct_grounded(level, ice=ice):
            raise _StraightWalkUnsafe
        checked = set() if checked is None else checked
        x, _, z = origin
        dx, dz = proposal[0] - x, proposal[2] - z
        retention = _ICE_RETENTION if ice else _GROUND_FRICTION
        drag_loss = 1 - retention
        clear = partial(self.direct_clear, level, checked=checked, in_bounds=in_bounds, ice=ice)
        if not clear(x, z, dx / drag_loss, dz / drag_loss):
            raise _StraightWalkUnsafe
        # Bedrock can resolve either horizontal axis first, including while coasting.
        while dx or dz:
            tail = max(abs(dx), abs(dz)) < _REST_SPEED
            if tail:
                dx, dz = dx / drag_loss, dz / drag_loss
            if not (clear(x, z, dx, 0) and clear(x + dx, z, 0, dz) and clear(x, z, 0, dz) and clear(x, z + dz, dx, 0)):
                raise _StraightWalkUnsafe
            if tail:
                break
            x, z = x + dx, z + dz
            dx, dz = dx * retention, dz * retention

    def ice_straight_leg(self, anchor, cells):
        nodes = iter(cells)
        first = next(nodes, None)
        if first == anchor:
            first = next(nodes, None)
        if first is None:
            return None
        dx, dy, dz = (b - a for a, b in zip(anchor, first, strict=True))
        if dy or abs(dx) + abs(dz) != 1 or not self.world.blocks.terrain.ice_stance(first):
            return None
        last = first
        for cell in nodes:
            if cell != (last[0] + dx, last[1], last[2] + dz) or not self.world.blocks.terrain.ice_stance(cell):
                break
            last = cell
        return last if last != first else None

    def gap_arrival_stamp(self):
        if self.reports.observed_ground is None:
            # A completed simulated jump may settle without a ground report.
            # Bind only this handoff, never a future takeoff, to the stop.
            if self.actor._supported_stop_feet(self.world.blocks, owner="navigation") is not None:
                return self.actor._stop_pose_stamp()
            return None
        return self.gap_prediction_stamp()

    def gap_prediction_stamp(self):
        observation = self.actor.position_observation
        if (
            self.reports.observed_ground is not True
            or observation is None
            or observation.sequence == self.reports.external_motion_position_sequence
            or observation.source not in ("MovePlayer", "CorrectPlayerMovePrediction")
        ):
            return None
        pose = self.actor._ordinary_prediction_pose()
        if pose is None:
            return None
        return observation, self.reports.correction_count, self.reports.pose_generation, pose
