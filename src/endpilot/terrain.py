"""Physical movement over a block view. Reads remain in the caller's evidence scope."""

from dataclasses import dataclass
from itertools import product
from math import ceil, floor, hypot
from typing import Literal

from .navigation_terrain_facts import footprint_cells
from .block_data import BlockCollisionBoxes, VanillaBlockState, _SOURCE_WATER_HASH, _ORDINARY_FLUID_BLOCKS, _vanilla_state_properties
from .block_data import _HASHED_REGISTRIES, _ordinary_dry_vegetation
from .block_view import BlockView, _is_falling_block, _terrain_verdict, _WOOD_DOOR_OUTLINE_NAMES
from .block_raycast import _UNIT_BOX
from .simulation import (
    _overlap_times, _world_boxes, _CONTACT_EPSILON, _PLAYER_HEIGHT, _SHAPE_BOTTOM, _SHAPE_TOP,
    _AIR_FRICTION, _EPSILON, _PLAYER_HALF_WIDTH, _POSE_TOLERANCE, _REST_SPEED,
    _horizontal_velocity, _jump_step, _manual_acceleration, _slide,
)

_ORDINARY_SUPPORT = frozenset({
    "minecraft:stone", "minecraft:grass_block", "minecraft:cobblestone", "minecraft:stone_bricks",
    "minecraft:oak_planks", "minecraft:deepslate", "minecraft:smooth_stone_slab", "minecraft:oak_stairs",
})

_UNSTABLE_WATER_FOOTING = ("minecraft:ice", "minecraft:packed_ice", "minecraft:blue_ice",
                          "minecraft:frosted_ice", "minecraft:slime")


@dataclass(frozen=True, slots=True)
class _WadingShore:
    depths: tuple[int, ...]
    deep: int
    shoal: int
    length: int = 2


@dataclass(frozen=True, slots=True)
class _RoofedWaterShore:
    depth: int
    headroom: int


_CONDITIONAL_TRAVERSAL_BLOCKS = frozenset({
    "minecraft:big_dripleaf", "minecraft:small_dripleaf_block", "minecraft:powder_snow",
    "minecraft:frosted_ice", "minecraft:scaffolding", "minecraft:ladder", "minecraft:vine",
    "minecraft:weeping_vines", "minecraft:twisting_vines", "minecraft:cave_vines",
    "minecraft:cave_vines_body_with_berries", "minecraft:cave_vines_head_with_berries",
    "minecraft:fire", "minecraft:soul_fire", "minecraft:cactus", "minecraft:sweet_berry_bush", "minecraft:farmland",
    "minecraft:pointed_dripstone", "minecraft:web", "minecraft:portal", "minecraft:end_portal",
    "minecraft:end_gateway", "minecraft:bubble_column", "minecraft:trip_wire",
    "minecraft:moving_block", "minecraft:piston_arm_collision", "minecraft:sticky_piston_arm_collision",
})
_CONDITIONAL_TRAVERSAL_SUFFIXES = ("_door", "trapdoor", "fence_gate", "_pressure_plate", "campfire", "_egg")


class Terrain:
    def __init__(self, world: BlockView):
        self.world = world

    def cruise_stance(self, cell):
        x, y, z = cell
        if self.world._dry_full_support((x, y - 1, z), ordinary_friction=True) is not True:
            return False
        cover = self.world._observed_vanilla(self.world.observed_block(cell))
        vegetation = (_ordinary_dry_vegetation(cover) if self.world._protocol in _HASHED_REGISTRIES else
                      cover is not None and cover.name in ("minecraft:fern", "minecraft:short_grass"))
        return self.flat_stance(cell, allow_vegetation=vegetation) is True

    def ice_stance(self, cell):
        x, y, z = cell
        floor = x, y - 1, z
        state = self.world._observed_vanilla(self.world.observed_block(floor))
        return (state is not None and state.ice_surface and self.world.air(floor, layer=1) is True
                and self.flat_stance(cell) is True)

    def ice_descent(self, landing, runout):
        return self.world._protocol == 2259 and self.ice_stance(landing) and self.ice_stance(runout)

    def simulation_cell(self, cell, *, ordinary, ladder, allow_ice):
        """Capture collision and ground material together for immutable tick simulation."""
        world = self.world
        primary = world.observed_block(cell)
        extra = world.observed_block(cell, layer=1)
        if primary is None or extra is None or extra.is_air is not True:
            return False if ordinary and extra is not None and extra.is_air is False else None
        if primary.is_air is True:
            return (), False
        state = world._vanilla_state(primary.runtime_id)
        if (state is None or state.unsafe_support
                or state.unresolved_overhang and state.dry_collision_boxes is None
                or state.name in _ORDINARY_FLUID_BLOCKS
                or ordinary and state.name == "minecraft:ladder"
                or not (ladder or ordinary or state.unit_cube or state.name in _ORDINARY_SUPPORT)):
            return None
        boxes = world._collision_boxes(primary, state, dry=True)
        if boxes is None:
            return None
        if boxes and state.name == "minecraft:snow_layer":
            backing = world._snow_layer_support(cell)
            if backing is not True:
                return backing
        if ordinary:
            # Tall barriers clip the body without supplying a landing.
            support = (state.ordinary_friction and state.name not in (
                "minecraft:cactus", "minecraft:campfire", "minecraft:soul_campfire",
            ) and all(0 < box[4] <= 1 for box in boxes))
            if allow_ice and world._protocol == 2259 and state.ice_surface and boxes == (_UNIT_BOX,):
                support = "ice"
        else:
            support = state.name in _ORDINARY_SUPPORT or (ladder and (
                state.name.endswith("_planks") or state.ladder_facing in (2, 3, 4, 5)))
        return _world_boxes(cell, boxes), support

    def static_traversal_shapes(
        self, position: tuple[int, int, int],
    ) -> tuple[BlockCollisionBoxes, BlockCollisionBoxes] | Literal[False] | None:
        """Return support and body shapes for ordinary dry movement through a cell."""
        if ((self.world._protocol != 2225 and self.world._protocol not in _HASHED_REGISTRIES) or self.world._custom_blocks
                or (self.world._protocol in _HASHED_REGISTRIES and not self.world._can_read_block_state())):
            return None
        support, body = [], []
        for layer in (0, 1):
            observed = self.world.observed_block(position, layer=layer)
            if observed is None:
                return None
            if observed.is_air is True:
                continue
            state = self.world._vanilla_state(observed.runtime_id)
            if state is None or (self.world._protocol in _HASHED_REGISTRIES and state.collision_boxes is None):
                return None
            if (state.unsafe_support or state.piston_face is not None or _is_falling_block(state.name)
                    or state.name in _CONDITIONAL_TRAVERSAL_BLOCKS
                    or state.name.endswith(_CONDITIONAL_TRAVERSAL_SUFFIXES)):
                return False
            if state.name in _ORDINARY_FLUID_BLOCKS:
                # Dry traversal may overhang a fluid below the feet, but cannot enter it or stand on it.
                body.append(_UNIT_BOX)
                continue
            boxes = self.world._collision_boxes(observed, state)
            if boxes is None:
                return None
            solids = tuple(box for box in boxes if all(box[i] < box[i + 3] for i in range(3)))
            body.extend(solids)
            if state.friction != 0.6:
                continue
            if solids and state.name == "minecraft:snow_layer":
                backing = self.world._snow_layer_support(position)
                if backing is not True:
                    return backing
            support.extend(solids)
        return tuple(support), tuple(body)

    def water_contact(self, eye: tuple[float, float, float]) -> bool | None:
        """Find observed water in the center column of the standing player span."""
        x, y, z = eye
        unknown = False
        for block_y in range(floor(y - 1.62 + 0.01), floor(y) + 1):
            for layer in (0, 1):
                block = self.world.observed_block((floor(x), block_y, floor(z)), layer=layer)
                if block is not None and block.is_air is True:
                    continue
                state = self.world._observed_vanilla(block)
                if state is None:
                    unknown = True
                elif state.name in ("minecraft:water", "minecraft:flowing_water"):
                    return True
        return None if unknown else False

    def stance_clearance(
        self, position: tuple[int, int, int], *, allow_vegetation: bool = False, headroom: bool = False,
    ) -> bool | None:
        block = self.world.observed_block(position)
        body = None if block is None else block.is_air
        if body is False:
            state = self.world._vanilla_state(block.runtime_id)
            if state is None or (self.world._protocol in _HASHED_REGISTRIES and state.collision_boxes is None):
                body = None
            elif state.name == "minecraft:snow_layer":
                body = state.collision_boxes == ()
            elif (headroom and not self.world._custom_blocks
                  and (state.collision_boxes == () or state.dry_collision_boxes == ())):
                shapes = self.static_traversal_shapes(position)
                body = shapes if shapes is None or shapes is False else not shapes[1]
            elif allow_vegetation and self.world._protocol in _HASHED_REGISTRIES:
                # Only a matching known general empty collision is usable;
                # historical thin-cover traversal calibration is version-local.
                body = state.collision_boxes == () and not state.unsafe_support
            elif allow_vegetation:
                body = state.name in (
                    "minecraft:dandelion", "minecraft:fern", "minecraft:short_grass", "minecraft:wildflowers",
                )
                # A button or open gate with empty collision shares its dry supporting surface.
                if state.collision_boxes == () and state.name.endswith(("_button", "fence_gate")):
                    x, y, z = position
                    body = self.world.air((x, y - 1, z), layer=1)
                # Stock walking crossed these ground covers without stepping up.
                if state.name in (
                    "minecraft:allium", "minecraft:azure_bluet", "minecraft:blue_orchid",
                    "minecraft:brown_mushroom", "minecraft:bush", "minecraft:cornflower",
                    "minecraft:crimson_fungus", "minecraft:crimson_roots", "minecraft:deadbush",
                    "minecraft:firefly_bush", "minecraft:leaf_litter", "minecraft:lily_of_the_valley",
                    "minecraft:nether_sprouts", "minecraft:oxeye_daisy", "minecraft:pink_petals",
                    "minecraft:poppy", "minecraft:red_mushroom", "minecraft:red_tulip",
                    "minecraft:short_dry_grass", "minecraft:torchflower", "minecraft:warped_fungus",
                    "minecraft:warped_roots",
                ):
                    x, y, z = position
                    body = self.world.air((x, y - 1, z), layer=1)
        extra = self.world.air(position, layer=1)
        return _terrain_verdict((body, extra))

    def flight_collision_boxes(
        self, state: VanillaBlockState, runtime_id: int,
    ) -> tuple[tuple[float, ...], ...] | None:
        name = state.name
        if self.world._protocol in _HASHED_REGISTRIES:
            return state.collision_boxes
        if state.unit_cube:
            return ((0, 0, 0, 1, 1, 1),)
        if name.endswith("_slab") and state.outline is not None:
            return (state.outline,)
        if name == "minecraft:border_block":
            return ((0, 0, 0, 1, 1.5, 1),)
        if name.endswith("_wall") and state.outline is not None:
            # Bedrock wall collision shares the exported X/Z outline bounds.
            min_x, _, min_z, max_x, _, max_z = state.outline
            return ((min_x, 0, min_z, max_x, 1.5, max_z),)
        if not (name == "minecraft:pitcher_crop" or name.endswith(("_fence", "fence_gate"))):
            return None

        properties = _vanilla_state_properties(name, runtime_id, hashed=self.world.hashed_runtime_ids, protocol=self.world._protocol)

        if name == "minecraft:pitcher_crop":
            if properties["upper_block_bit"]:
                return ()
            edge, height = (0.3125, 0.1875) if properties["growth"] == 0 else (0.1875, 0.3125)
            return ((edge, -0.0625, edge, 1 - edge, height, 1 - edge),)
        if name.endswith("_fence"):
            # The collision is the union of the two arms, which can leave corner gaps.
            west, east, north, south = (
                properties[f"minecraft:connection_{direction}"]
                for direction in ("west", "east", "north", "south")
            )
            return (
                (0 if west else 0.375, 0, 0.375, 1 if east else 0.625, 1.5, 0.625),
                (0.375, 0, 0 if north else 0.375, 0.625, 1.5, 1 if south else 0.625),
            )
        if properties["open_bit"]:
            return ()
        if properties["minecraft:cardinal_direction"] in ("north", "south"):
            return ((0, 0, 0.375, 1, 1.5, 0.625),)
        return ((0.375, 0, 0, 0.625, 1.5, 1),)

    def flight_clearance(
        self, start: tuple[float, float, float], end: tuple[float, float, float], *,
        swept_bounds: bool = False, body_height: float = _PLAYER_HEIGHT,
    ) -> bool | None:
        """Check a swept observed collision volume (default standing body)."""
        low = (-_PLAYER_HALF_WIDTH, 0.0, -_PLAYER_HALF_WIDTH)
        high = (_PLAYER_HALF_WIDTH, body_height, _PLAYER_HALF_WIDTH)
        delta = tuple(b - a for a, b in zip(start, end))
        if swept_bounds:
            # Include both possible orders of vertical and horizontal motion.
            low = tuple(bound + min(0., shift) for bound, shift in zip(low, delta))
            high = tuple(bound + max(0., shift) for bound, shift in zip(high, delta))
            end = start
            delta = (0., 0., 0.)
        # Ignore surface contact and float32 round-off at the feet.
        epsilon = _CONTACT_EPSILON

        def interval(axis, minimum, maximum):
            a, d = start[axis], delta[axis]
            enter = minimum - high[axis] + epsilon
            leave = maximum - low[axis] - epsilon
            return _overlap_times(a, d, enter, leave)

        def intersects(x, y, z, box):
            x0, x1 = interval(0, x + box[0], x + box[3])
            y0, y1 = interval(1, y + box[1], y + box[4])
            z0, z1 = interval(2, z + box[2], z + box[5])
            return max(0.0, x0, y0, z0) < min(1.0, x1, y1, z1)

        # The 2225 collision export reaches 0.5 above a block and 1/16 below it,
        # with no static shapes reaching outside X/Z. Use this to find candidate cells.
        axes = []
        for axis, (overhang_min, overhang_max) in enumerate(((0, 1), (_SHAPE_BOTTOM, _SHAPE_TOP), (0, 1))):
            intervals = []
            a, b = start[axis], end[axis]
            first = floor(min(a, b) + low[axis] + 1 - overhang_max)
            last = floor(max(a, b) + high[axis] - overhang_min)
            for cell in range(first, last + 1):
                t0, t1 = interval(axis, cell + overhang_min, cell + overhang_max)
                if max(0.0, t0) < min(1.0, t1):
                    intervals.append((cell, t0, t1))
            axes.append(intervals)

        known = True
        for x, x0, x1 in axes[0]:
            for y, y0, y1 in axes[1]:
                for z, z0, z1 in axes[2]:
                    if max(0.0, x0, y0, z0) >= min(1.0, x1, y1, z1):
                        continue
                    for layer in (0, 1):
                        block = self.world.observed_block((x, y, z), layer=layer)
                        if block is not None and block.is_air is True:
                            continue
                        runtime_id = None if block is None else block.runtime_id
                        if runtime_id is None:
                            known = False
                            continue
                        state = self.world._vanilla_state(runtime_id)
                        if state is None or state.piston_face is not None or state.name in (
                            "minecraft:moving_block", "minecraft:piston_arm_collision",
                            "minecraft:sticky_piston_arm_collision",
                        ) or state.name.endswith("_shulker_box"):
                            known = False
                            continue
                        boxes = self.flight_collision_boxes(state, runtime_id)
                        if boxes is None and layer == 0 and state.name == "minecraft:glass_pane":
                            boxes = self.world._collision_boxes(block, state)
                        if boxes is None:
                            # Unresolved effects and in-cell shapes (such as fluids or doors).
                            if intersects(x, y, z, _UNIT_BOX):
                                known = False
                        elif any(intersects(x, y, z, box) for box in boxes):
                            return False
        return True if known else None

    def overhangs_water(self, feet: tuple[float, float, float]) -> bool:
        x, y, z = feet
        level = round(y)
        if abs(y - level) > _POSE_TOLERANCE:
            return False
        w = _PLAYER_HALF_WIDTH
        for a, b in product(range(floor(x - w), ceil(x + w)), range(floor(z - w), ceil(z + w))):
            block = self.world.observed_block((a, level - 1, b))
            state = self.world._observed_vanilla(block)
            if state is not None and state.name in ("minecraft:water", "minecraft:flowing_water"):
                return True
        return False

    def level_walk_clearance(
        self, start: tuple[float, float, float], end: tuple[float, float, float], *, shore=False,
    ) -> bool | None:
        """Prove continuous dry support and clearance for both horizontal collision orders."""
        feet_y = start[1]
        head_y = feet_y + _PLAYER_HEIGHT
        dx, dz = end[0] - start[0], end[2] - start[2]
        diagonal = abs(dx) > _EPSILON and abs(dz) > _EPSILON
        if shore and diagonal:
            return False

        def horizontal_overlap(axis, low, high):
            a, b = start[axis], end[axis]
            low -= _PLAYER_HALF_WIDTH - _EPSILON
            high += _PLAYER_HALF_WIDTH - _EPSILON
            return _overlap_times(a, b - a, low, high)

        def footprint(x, min_x, max_x, z, min_z, max_z):
            x0, x1 = horizontal_overlap(0, x + min_x, x + max_x)
            z0, z1 = horizontal_overlap(2, z + min_z, z + max_z)
            return max(x0, z0), min(x1, z1)

        columns, rows = (range(floor(min(start[axis], end[axis]) - _PLAYER_HALF_WIDTH),
                               ceil(max(start[axis], end[axis]) + _PLAYER_HALF_WIDTH))
                         for axis in (0, 2))
        # Include shapes that extend above or below their owning cell.
        layers = range(floor(feet_y - (_SHAPE_TOP - 1) - _POSE_TOLERANCE), ceil(head_y - _SHAPE_BOTTOM))
        support = []
        shore_support = []
        water = []
        blockers = []
        unknown = False
        for x, z in product(columns, rows):
            enter, leave = footprint(x, 0, 1, z, 0, 1)
            # An axis leg can reach columns outside the straight-line sweep.
            if not diagonal and max(enter, 0) >= min(leave, 1):
                continue
            for y in layers:
                cell = x, y, z
                extra = self.world.air(cell, layer=1)
                if extra is False:
                    return False
                unknown |= extra is None
                block = self.world.observed_block(cell)
                if block is not None and block.is_air is True:
                    continue
                state = self.world._observed_vanilla(block)
                if state is None:
                    unknown = True
                    continue
                if state.name in _ORDINARY_FLUID_BLOCKS:
                    if (shore and state.name == "minecraft:water" and y + 1 <= feet_y + _POSE_TOLERANCE
                            and _vanilla_state_properties(state.name, block.runtime_id,
                                                          hashed=self.world.hashed_runtime_ids, protocol=self.world._protocol) == {"liquid_depth": 0}):
                        water.append((x, x + 1, z, z + 1))
                        continue
                    return False
                boxes = self.world._collision_boxes(block, state, dry=extra is True)
                if boxes is None and state.unit_cube and not state.unresolved_overhang:
                    boxes = (_UNIT_BOX,)
                # A verified dry collision can resolve body clearance independently of the selection outline.
                verified_door_panel = (
                    self.world._protocol == 2259 and state.name in _WOOD_DOOR_OUTLINE_NAMES and boxes is not None
                )
                if boxes is None or (state.unresolved_overhang and state.dry_collision_boxes is None
                                     and not verified_door_panel):
                    unknown = True
                    continue
                for x0, y0, z0, x1, y1, z1 in boxes:
                    enter, leave = footprint(x, x0, x1, z, z0, z1)
                    sweeps_box = max(enter, 0) < min(leave, 1)
                    top = y + y1
                    if top > feet_y + _POSE_TOLERANCE and y + y0 < head_y - _POSE_TOLERANCE:
                        if sweeps_box:
                            return False
                        if diagonal:
                            blockers.append(((x + x0, y + y0, z + z0, x + x1, top, z + z1), False))
                    if sweeps_box and abs(top - feet_y) <= _POSE_TOLERANCE:
                        if state.unsafe_support:
                            return False
                        if shore and not (state.ordinary_friction or state.ice_surface):
                            return False
                        if state.name == "minecraft:snow_layer":
                            backing = self.world._snow_layer_support(cell)
                            if backing is not True:
                                unknown |= backing is None
                                continue
                        support.append((enter, leave))
                        if shore:
                            shore_support.append((x + x0, x + x1, z + z0, z + z1))

        if blockers:
            x, _, z = start
            w = _PLAYER_HALF_WIDTH
            body = (x - w, feet_y, z - w, x + w, head_y, z + w)
            if _slide(body, tuple(blockers), dx, dz) != (dx, dz):
                return False

        # The overlap intervals are open. Touching edges alone cannot support a foot.
        covered = 0.0
        for enter, leave in sorted(support):
            if enter >= covered:
                break
            covered = max(covered, leave)
            if covered > 1:
                if unknown:
                    return None
                return not shore or self.shore_coverage_increases(start, end, shore_support, water)
        return None if unknown else False

    @staticmethod
    def shore_coverage_increases(start, end, support, water) -> bool:
        # On a cardinal sweep the clipped areas are piecewise linear. Split
        # where a foot edge crosses a box edge and compare the exact union areas.
        w = _PLAYER_HALF_WIDTH
        axis = 0 if abs(end[0] - start[0]) > _EPSILON else 2
        delta = end[axis] - start[axis]
        if abs(delta) <= _EPSILON:
            return True
        boundaries = {0., 1.}
        for rect in (*support, *water):
            for edge in rect[axis:axis + 2]:
                for center in (edge - w, edge + w):
                    t = (center - start[axis]) / delta
                    if 0 < t < 1:
                        boundaries.add(t)

        def coverage(rectangles, x, z):
            clipped = []
            for a, b, c, d in rectangles:
                left, right, near, far = max(a, x - w), min(b, x + w), max(c, z - w), min(d, z + w)
                if left < right and near < far:
                    clipped.append((left, right, near, far))
            edges = sorted({x for a, b, _, _ in clipped for x in (a, b)})
            area = 0.
            for a, b in zip(edges, edges[1:]):
                end_z = float("-inf")
                for near, far in sorted((c, d) for left, right, c, d in clipped if left <= a and right >= b):
                    if far > end_z:
                        area += (b - a) * (far - max(near, end_z))
                        end_z = far
            return area

        previous_support, previous_water = 0., float("inf")
        for t in sorted(boundaries):
            x = start[0] + t * (end[0] - start[0])
            z = start[2] + t * (end[2] - start[2])
            dry, wet = coverage(support, x, z), coverage(water, x, z)
            if dry < previous_support - _EPSILON or wet > previous_water + _EPSILON:
                return False
            previous_support, previous_water = dry, wet
        return True

    def level_walk_alignment_offsets(
        self, start: tuple[float, float, float], end: tuple[float, float, float],
    ) -> tuple[tuple[float, ...], tuple[float, ...]]:
        """Sample between collision and support boundaries within the starting column."""
        feet_y = start[1]
        source = floor(start[0]), floor(start[2])
        target = floor(end[0]), floor(end[2])
        bounds = tuple({float(cell), float(cell + 1)} for cell in source)
        columns, rows = (range(min(a, b) - 1, max(a, b) + 2) for a, b in zip(source, target))
        layers = range(floor(feet_y - (_SHAPE_TOP - 1) - _POSE_TOLERANCE), ceil(feet_y + _PLAYER_HEIGHT - _SHAPE_BOTTOM))
        for cell in product(columns, layers, rows):
            boxes = self.world.observed_block_collision_boxes(cell)
            if boxes is None and self.world._has_full_collision(cell):
                boxes = (_UNIT_BOX,)
            for box in boxes or ():
                if cell[1] + box[4] < feet_y - _POSE_TOLERANCE or cell[1] + box[1] >= feet_y + _PLAYER_HEIGHT:
                    continue
                for axis, lower, values in zip((0, 2), source, bounds):
                    left = cell[axis] + box[axis] - _PLAYER_HALF_WIDTH
                    right = cell[axis] + box[axis + 3] + _PLAYER_HALF_WIDTH
                    values.update(value for value in (left, right) if lower < value < lower + 1)

        def midpoints(axis, values):
            ordered = sorted(values)
            return tuple(sorted(((a + b) / 2 for a, b in zip(ordered, ordered[1:])),
                                key=lambda value: abs(value - start[axis])))

        return midpoints(0, bounds[0]), midpoints(2, bounds[1])

    def stationary_jump_terrain(
        self, launch: tuple[float, float, float], predicted: tuple[float, float, float],
    ) -> bool:
        x, eye_y, z = launch
        feet_y = eye_y - 1.62
        floor_y = round(feet_y) - 1
        if abs(feet_y - (floor_y + 1)) > .0001:
            return False
        for floor_cell in footprint_cells(x, floor_y, z):
            if (not self.world._has_full_collision(floor_cell) or self.world._stance_support(floor_cell) is not True
                    or self.world.air(floor_cell,layer=1) is not True):
                return False
        return self.flight_clearance((x, feet_y, z), (predicted[0], predicted[1] - 1.62, predicted[2])) is True

    def flat_stance(self, position: tuple[int, int, int], *, allow_vegetation: bool = False) -> bool | None:
        """Classify a standing column, with optional vegetation in the primary feet layer."""
        x, y, z = position
        support = self.world._stance_support((x, y - 1, z))
        if support is False:
            return False

        known = support is True
        for height in (0, 1):
            clear = self.stance_clearance((x, y + height, z), allow_vegetation=not height and allow_vegetation,
                                           headroom=height == 1)
            if clear is False:
                return False
            known = known and clear is True
        return True if known else None

    def descent_landing(self, position: tuple[int, int, int], *, runout: bool = False) -> bool | None:
        """Check the standing column and the head space while crossing above it."""
        x, y, z = position
        standing = self.flat_stance(position)
        if runout and standing is False:
            # A dry vanilla fern can be walked through after landing.
            feet = self.world.observed_block(position)
            state = self.world._observed_vanilla(feet)
            if state is not None and state.name == "minecraft:fern":
                standing = self.flat_stance(position, allow_vegetation=True)
        overhead = self.stance_clearance((x, y + 2, z))
        return _terrain_verdict((standing, overhead))

    def short_descent(self, source, landing, buffer, *, path_landing=False) -> bool | None:
        # Limit the low-speed approach to the ordinary dry grass surface on
        # which its acceleration and braking have been measured.
        if path_landing:
            lx, ly, lz = landing
            required = [self.dry_grass_path_stance(landing),
                        self.stance_clearance((lx, ly + 2, lz)),
                        self.descent_landing(buffer)]
        else:
            required = [self.descent_landing(landing)]
        required.append(self.flat_stance(source))
        # The bounded descent stops before this column. Admit dry masonry
        # only when its geometry stays inside the cell, outside that sweep.
        covered_floor = None
        masonry_below = True
        x, y, z = buffer
        for height in range(y, y + 3):
            cell = (x, height, z)
            block = self.world.observed_block(cell)
            primary = self.world._stance_air(block)
            masonry = None if primary is None else False
            if primary is False:
                state = self.world._vanilla_state(block.runtime_id)
                solid = (state.unit_cube and state.outline == _UNIT_BOX
                         and not state.unsafe_support and not state.unresolved_overhang)
                masonry = solid and state.plain_masonry
                # A floating obstruction is not a wall rooted at the runout foot.
                primary = (masonry_below if masonry else
                           (height == y and state.name == "minecraft:leaf_litter"
                            and not state.unsafe_support and not state.unresolved_overhang)
                           or (height == y + 2 and solid and state.name == "minecraft:birch_leaves"))
            required.extend((primary, self.world.air(cell, layer=1)))
            if height == y:
                covered_floor = masonry
            if masonry_below is not False and masonry is not True:
                masonry_below = masonry
        for x, y, z in (source, landing, buffer):
            floor = (x, y - 1, z)
            block = self.world.observed_block(floor)
            state = self.world._observed_vanilla(block)
            floor_ok = None
            if block is not None and block.is_air is True:
                floor_ok = False
            elif state is not None:
                floor_ok = state.unit_cube and state.outline == _UNIT_BOX and not state.unsafe_support
                if floor_ok and state.name != "minecraft:grass_block":
                    # The masonry wall keeps the player off the covered floor.
                    floor_ok = (covered_floor if (x, y, z) == buffer
                                and state.name in ("minecraft:dirt", "minecraft:stone") else False)
            if path_landing and (x, y, z) == landing:
                floor_ok = self.dry_grass_path_stance(landing)
            elif ((x, y, z) == buffer and state is not None
                    and state.name == "minecraft:grass_path"):
                # The bounded coast never puts the body over this lower surface.
                floor_ok = self.dry_grass_path_stance(buffer)
            required.extend((floor_ok, self.world.air(floor, layer=1)))
        return _terrain_verdict(required)

    def walking_carpet(self, cell: tuple[int, int, int]) -> bool:
        block = self.world.observed_block(cell)
        state = self.world._observed_vanilla(block)
        if state is None:
            return False
        if self.world._protocol in _HASHED_REGISTRIES:
            return (state.name.endswith("_carpet") and not state.unsafe_support
                    and state.collision_boxes == ((0, 0, 0, 1, 1 / 16, 1),))
        if state.name == "minecraft:moss_carpet":
            return True
        if state.name != "minecraft:pale_moss_carpet":
            return (state.name.endswith("_carpet")
                    and state.collision_boxes == ((0, 0, 0, 1, 1 / 16, 1),))
        properties = _vanilla_state_properties(state.name, block.runtime_id, hashed=self.world.hashed_runtime_ids, protocol=self.world._protocol)
        sides = tuple(properties[f"pale_moss_carpet_side_{side}"]
                      for side in ("north", "east", "south", "west"))
        return properties["upper_block_bit"] == 0 and "tall" not in sides and sides.count("short") <= 1

    def carpet_walk_stance(self, cell: tuple[int, int, int], *, allow_path: bool = False) -> bool | None:
        """Check a carpet stance or the dry floor next to it."""
        x, y, z = cell
        floor = (x, y - 1, z)
        block = self.world.observed_block(floor)
        state = self.world._observed_vanilla(block)
        if allow_path and state is not None and state.name == "minecraft:grass_path":
            return self.dry_grass_path_stance(cell)
        required = (self.world._dry_full_support(floor, ordinary_friction=True),
                    self.world.air(cell, layer=1),
                    self.stance_clearance((x, y + 1, z)))
        if not self.walking_carpet(cell):
            required += (self.stance_clearance(cell, allow_vegetation=True),)
        return _terrain_verdict(required)

    def dry_grass_path_stance(self, position: tuple[int, int, int]) -> bool | None:
        x, y, z = position
        floor = (x, y - 1, z)
        block = self.world.observed_block(floor)
        if block is None:
            return None
        state = self.world._vanilla_state(block.runtime_id)
        if (state is None or state.name != "minecraft:grass_path"
                or state.outline != (0, 0, 0, 1, 15 / 16, 1)
                or (self.world._protocol in _HASHED_REGISTRIES and state.collision_boxes != ((0,0,0,1,15/16,1),))):
            return False
        clearance = (self.world.air(floor, layer=1),
                     self.stance_clearance(position), self.stance_clearance((x, y + 1, z)))
        return _terrain_verdict(clearance)

    def ascent_low_roof(self, ceiling: tuple[int, int, int]) -> bool | None:
        block = self.world.observed_block(ceiling)
        roof = self.world._observed_vanilla(block)
        if (roof is not None and roof.unit_cube and roof.outline == _UNIT_BOX
                and not roof.unsafe_support and not roof.unresolved_overhang
                and (roof.name.endswith("_leaves") or roof.plain_masonry)):
            return self.world.air(ceiling, layer=1)
        return False

    def ascent_step(
        self, source: tuple[int, int, int], landing: tuple[int, int, int],
    ) -> bool | None:
        sx, sy, sz = source
        lx, ly, lz = landing
        ceiling = (lx, ly + 2, lz)
        overhead = self.stance_clearance(ceiling)
        if overhead is False:
            overhead = self.ascent_low_roof(ceiling)
        # A 1.25-block rise and 1.8-block player can enter the fourth block
        # above the lower floor while still overlapping the launch column.
        clearance = (
            self.flat_stance(source), self.flat_stance(landing),
            self.stance_clearance((sx, sy + 2, sz)),
            self.stance_clearance((sx, sy + 3, sz)),
            overhead,
        )
        return _terrain_verdict(clearance)

    def boosted_ascent_frames(
        self, source: tuple[int, int, int], landing: tuple[int, int, int], speed: float, *,
        start: tuple[tuple[float, float, float], tuple[float, float]] | None = None,
    ) -> tuple[bool, ...] | Literal[False] | None:
        """Find a clear grounded launch, approach, and coast to rest on the upper surface."""
        sx, sy, sz = source
        lx, ly, lz = landing
        dx, dz = lx - sx, lz - sz
        feet, velocity = ((sx + .5, float(sy), sz + .5), (0., 0.)) if start is None else start
        if (hypot(feet[0] - sx - .5, feet[2] - sz - .5) > .12 or abs(feet[1] - sy) > .005
                or max(map(abs, velocity)) >= _REST_SPEED):
            return False

        clearance = (
            self.flat_stance(source), self.flat_stance(landing),
            self.world.air((sx, sy - 1, sz), layer=1),
            self.world.air((lx, ly - 1, lz), layer=1),
        )
        if False in clearance:
            return False

        heights = []
        y, rise = feet[1], speed
        while True:
            height, next_rise = _jump_step(y, feet[1], rise)
            heights.append(max(ly, height) if rise < 0 else height)
            if rise < 0 and height <= ly:
                break
            y, rise = height, next_rise

        launch_clear = self.flight_clearance(feet, (feet[0], max(heights), feet[2]), swept_bounds=True)
        if launch_clear is False:
            return False
        if launch_clear is None or None in clearance:
            return None

        def progress(x, z):
            return (x - sx - .5) * dx + (z - sz - .5) * dz

        acceleration = _manual_acceleration(.1, False, False)
        # Reserve the width of the body in both columns, including the coast after contact.
        limit = 1.5 - _PLAYER_HALF_WIDTH
        uncertain = False
        for first in range(1, len(heights)):
            x, y, z = feet
            vx, vz = velocity
            braking = False
            safe = True
            frames = []
            for frame, height in enumerate(heights):
                forward = frame >= first and not braking
                if forward:
                    coast = (1 - _AIR_FRICTION ** (len(heights) - frame)) / (1 - _AIR_FRICTION)
                    if progress(x, z) + (vx * dx + vz * dz + acceleration) * coast > 1.:
                        forward, braking = False, True
                mx, mz = vx + acceleration * dx * forward, vz + acceleration * dz * forward
                new = (x + mx, height, z + mz)
                lateral = new[0] - sx - .5 if dz else new[2] - sz - .5
                if (abs(lateral) > .5 - _PLAYER_HALF_WIDTH
                        or not _PLAYER_HALF_WIDTH - .5 <= progress(new[0], new[2]) <= limit):
                    break
                clear = self.flight_clearance((x, y, z), new, swept_bounds=True)
                if clear is False:
                    break
                safe &= clear is True
                x, y, z = new
                vx, vz = _horizontal_velocity(mx, mz, frame == 0)
                frames.append(forward)
            else:
                if progress(x, z) <= .5:
                    continue
                while vx or vz:
                    new = (x + vx, y, z + vz)
                    clear = self.flight_clearance((x, y, z), new, swept_bounds=True)
                    if clear is False:
                        break
                    safe &= clear is True
                    x, y, z = new
                    vx, vz = _horizontal_velocity(vx, vz, True)
                    frames.append(False)
                else:
                    if min(x - lx, lx + 1 - x, z - lz, lz + 1 - z) > _PLAYER_HALF_WIDTH:
                        if safe:
                            return tuple(frames)
                        uncertain = True
        return None if uncertain else False

    def ordinary_stone_support(self, position: tuple[int, int, int]) -> bool | None:
        return self.world._dry_full_support(position, ("minecraft:stone",))

    def dry_footprint(self, feet) -> bool:
        """Require a full ordinary floor under every column the stationary body overlaps."""
        x, y, z = feet
        level = round(y)
        if abs(y - level) > _POSE_TOLERANCE:
            return False
        columns = range(floor(x - _PLAYER_HALF_WIDTH), ceil(x + _PLAYER_HALF_WIDTH))
        rows = range(floor(z - _PLAYER_HALF_WIDTH), ceil(z + _PLAYER_HALF_WIDTH))
        for i, j in product(columns, rows):
            cell = i, level - 1, j
            if (self.world._dry_full_support(cell, ordinary_friction=True) is not True
                    or self.world.observed_block_collision_boxes(cell) != (_UNIT_BOX,)):
                return False
        return True

    def centered_dry_stance(self, stand, feet, *, exact: bool) -> bool:
        """Keep a single launch or mining cell clear, including its supporting block."""
        x, y, z = stand
        floor = x, y - 1, z
        if (max(abs(feet[0] - x - .5), abs(feet[2] - z - .5)) > .12
                or abs(feet[1] - y) > .025
                or self.world._dry_full_support(floor, ordinary_friction=True) is not True
                or exact and self.world.observed_block_collision_boxes(floor) != (_UNIT_BOX,)):
            return False
        point = feet if exact else (feet[0], y, feet[2])
        return self.level_walk_clearance(point, point) is True

    def dry_lower_masonry_slab(self, position: tuple[int, int, int]) -> bool | None:
        floor = self.world.observed_block(position)
        extra = self.world.air(position, layer=1)
        if extra is False or (floor is not None and floor.is_air is True):
            return False
        state = self.world._observed_vanilla(floor)
        if state is None:
            return None
        if (state.name not in ("minecraft:smooth_stone_slab", "minecraft:stone_brick_slab",
                               "minecraft:deepslate_brick_slab")
                or state.collision_boxes != ((0, 0, 0, 1, 0.5, 1),)):
            return False
        properties = _vanilla_state_properties(state.name, floor.runtime_id, hashed=self.world.hashed_runtime_ids, protocol=self.world._protocol)
        return extra if properties.get("minecraft:vertical_half") == "bottom" else False

    def lower_slab_lane(self, source: tuple[int, int, int], dx: int, dz: int, stride: int) -> bool | None:
        """Check the dry, straight strip between two full-height banks."""
        sx, y, sz = source
        known = True
        for column in (*range(1, stride), 0, stride):
            x, z = sx + column * dx, sz + column * dz
            floor = (x, y - 1, z)
            support = (self.world._dry_full_support(floor, ("minecraft:stone", "minecraft:grass_block"))
                       if column in (0, stride) else self.dry_lower_masonry_slab(floor))
            if support is False:
                return False
            feet = self.stance_clearance((x, y, z))
            head = self.stance_clearance((x, y + 1, z))
            if feet is False or head is False:
                return False
            known = known and support is True and feet is True and head is True
        return True if known else None

    def still_water(self, position: tuple[int, int, int]) -> bool | None:
        block = self.world.observed_block(position)
        extra = self.world.air(position, layer=1)
        if extra is False or (block is not None and block.is_air is not None
                              and block.runtime_id != _SOURCE_WATER_HASH):
            return False
        return True if block is not None and block.runtime_id == _SOURCE_WATER_HASH and extra is True else None

    def water_surface_extent(self, source, dx, dz, limit):
        x, y, z = source
        first = 1
        surface = self.still_water((x + dx, y - 1, z + dz))
        if surface is False:
            first = 2
            surface = self.still_water((x + 2 * dx, y - 1, z + 2 * dz))
        if surface is not True:
            return None
        for n in range(first + 1, limit + 1):
            surface = self.still_water((x + n * dx, y - 1, z + n * dz))
            if surface is not True:
                return n if surface is False else -1
        return -1

    def wading_water_crossing(self, source, dx, dz, stride) -> _WadingShore | bool | None:
        # 2259's verified stock palette reports the same source-water
        # identity. Preserve every depth, dry support, headroom and auxiliary
        # layer check below; other water traversal families remain separate.
        if (not self.world.hashed_runtime_ids or self.world._protocol not in (2225, 2259)
                or self.world._protocol == 2259 and not self.world._can_read_block_state()):
            return False
        x, y, z = source

        def at(n, height):
            return x + n * dx, height, z + n * dz

        def dry(n):
            return (self.world._dry_full_support(at(n, y - 1), excluded=_UNSTABLE_WATER_FOOTING),
                    self.stance_clearance(at(n, y)), self.stance_clearance(at(n, y + 1)))

        first = self.still_water(at(1, y - 1))
        if first is False:
            first = self.still_water(at(2, y - 1))
            if first is False:
                return False
            entry = 2
        else:
            entry = 1
        checks = [first, *(ok for n in range(entry) for ok in dry(n))]
        depths = [0] * entry
        for n in range(entry, stride):
            surface = self.still_water(at(n, y - 1))
            if surface is False:
                return False
            checks.append(surface)
            depth = 1
            for level in (y - 2, y - 3):
                water = self.still_water(at(n, level))
                if water is True:
                    depth += 1
                else:
                    checks.append(self.world._dry_full_support(at(n, level), excluded=_UNSTABLE_WATER_FOOTING)
                                  if water is False else None)
                    break
            depths.append(depth)
            checks.extend(self.stance_clearance(at(n, level)) for level in range(y, y + 3))
        checks.extend(dry(stride))
        checks.extend(dry(stride + 1))
        checks.extend(self.stance_clearance(at(n, y + 2)) for n in (stride, stride + 1))
        if (verdict := _terrain_verdict(checks)) is not True:
            return verdict
        if depths[-1] != 1 or 3 not in depths:
            return False
        deep, last_deep = depths.index(3), len(depths) - 1 - depths[::-1].index(3)
        shoal = last_deep + 1
        if (any(d != 3 for d in depths[deep:shoal])
                or any(b < a for a, b in zip(depths[:deep], depths[1:deep]))
                or any(a - b not in (0, 1) for a, b in zip(depths[shoal - 1:], depths[shoal:]))):
            return False
        return _WadingShore(tuple(depths), deep, shoal)

    def roofed_water_crossing(self, source, dx, dz, stride) -> _RoofedWaterShore | bool | None:
        if self.world._protocol != 2225 or not self.world.hashed_runtime_ids or stride != 4:
            return False
        x, y, z = source
        depth, headroom = 4, 2

        def at(column, level):
            return x + column * dx, level, z + column * dz

        # The backed banks and roof enclose the centered sweep. Neighbouring
        # shapes outside its width need no inferred collision data.
        checks = [self.stance_clearance(at(n, level)) for n in range(stride + 1)
                  for level in range(y, y + headroom)]
        checks.extend(self.world._dry_full_support(at(n, y + headroom)) for n in range(stride + 1))
        checks.extend(self.still_water(at(n, level)) for n in range(1, stride)
                      for level in range(y - depth, y))
        checks.extend(self.world._dry_full_support(at(n, level), excluded=_UNSTABLE_WATER_FOOTING)
                      for n in (0, stride) for level in range(y - depth, y))
        checks.extend(self.world._dry_full_support(at(stride + 1, level))
                      for level in range(y, y + headroom))
        if False in checks:
            return False
        return _RoofedWaterShore(depth, headroom) if all(checks) else None

    def still_water_crossing(
        self, source: tuple[int, int, int], dx: int, dz: int, stride: int,
    ) -> tuple[int, bool, bool] | bool | None:
        """Return the dry length, a solid step at its end, and a shallow entry."""
        if self.world._protocol != 2225 or not self.world.hashed_runtime_ids:
            return False
        x, y, z = source

        def at(column, level):
            return x + column * dx, level, z + column * dz

        first = self.still_water(at(2, y - 1))
        if first is False:
            return False
        entry_floor = at(2, y - 3)
        entry_water = self.still_water(entry_floor)
        shallow_entry = entry_water is False
        required = [first, self.world._dry_full_support(entry_floor) if shallow_entry else entry_water]
        # A centered lane contains the full player width. The entry may be
        # shallower before the player submerges, and only the swept depth matters.
        for column in range(2, stride):
            if column == 2:
                required.append(self.still_water(at(column, y - 2)))
            else:
                required.extend(self.still_water(at(column, level)) for level in range(y - 3, y))
            required.extend(self.stance_clearance(at(column, level)) for level in range(y, y + 3))
        def dry_column(column):
            checks = (self.world._dry_full_support(at(column, y - 1), excluded=_UNSTABLE_WATER_FOOTING),
                      *(self.stance_clearance(at(column, level)) for level in range(y, y + 3)))
            return _terrain_verdict(checks)

        required.extend(dry_column(column) for column in (0, 1, stride))
        for column in (1, stride):
            required.extend(self.world._dry_full_support(at(column, level)) for level in range(y - 3, y - 1))
        if (verdict := _terrain_verdict(required)) is not True:
            return verdict

        # An observed full step contains the landing on a short bank. An
        # open bank needs enough supported ground for the airborne coast.
        for length in range(1, 5):
            column = stride + length
            dry = dry_column(column)
            if dry is True:
                continue
            if length >= 3:
                return length, False, shallow_entry
            step = (
                self.world._dry_full_support(at(column, y), excluded=_UNSTABLE_WATER_FOOTING),
                self.world._dry_full_support(at(column, y - 1)),
                self.stance_clearance(at(column, y + 1)),
                self.stance_clearance(at(column, y + 2)),
            )
            if all(step):
                return length, True, shallow_entry
            return False if dry is False and False in step else None
        return 5, False, shallow_entry

    def ladder_rung(self, position: tuple[int, int, int], facing: int) -> bool | None:
        rung = self.world.observed_block(position)
        if rung is not None and rung.is_air is True:
            return False
        state = self.world._observed_vanilla(rung)
        if state is not None and state.ladder_facing != facing:
            return False
        clear = self.world.air(position, layer=1)
        if clear is False:
            return False
        return True if state is not None and clear is True else None

    def gap_jump(
        self, source: tuple[int, int, int], landing: tuple[int, int, int],
    ) -> bool | None:
        sx, y, sz = source
        lx, _, lz = landing
        mx, mz = (sx + lx) // 2, (sz + lz) // 2
        required = [self.stance_clearance((mx, y - 1, mz)), self.ordinary_stone_support((sx, y - 1, sz)),
                    self.ordinary_stone_support((lx, y - 1, lz))]
        # The peak and the standing player's height reach into the fourth block.
        for x, z in ((sx, sz), (mx, mz), (lx, lz)):
            required.extend(self.stance_clearance((x, level, z)) for level in range(y, y + 4))
        return _terrain_verdict(required)

    def stone_ledge_drop(
        self, source: tuple[int, int, int], runout: tuple[tuple[int, int, int], ...],
    ) -> bool | None:
        sx, sy, sz = source
        required = [self.ordinary_stone_support((sx, sy - 1, sz)),
                    self.stance_clearance(source), self.stance_clearance((sx, sy + 1, sz))]
        for x, y, z in runout:
            required.append(self.ordinary_stone_support((x, y - 1, z)))
            required.extend(self.stance_clearance((x, level, z)) for level in range(y, sy + 2))
        return _terrain_verdict(required)
