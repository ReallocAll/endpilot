"""Read-only block semantics shared by server observations and speculative edits."""

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from math import prod
from types import MappingProxyType
from typing import Literal

from .block_catalog import _check_protocol
from .navigation_terrain_facts import is_falling_block
from .protocol import _supports_feature
from .block_data import (
    BlockObservation, BlockCollisionBoxes, VanillaBlockState, _ORDINARY_FLUID_BLOCKS, _hashes_for_name,
    _HASHED_REGISTRIES, _known_offset_plant, _legacy_plant_box, _lookup_state_ids, _state_lookup, _vanilla_block_identity_2193,
    _vanilla_state_light, _vanilla_state_properties, vanilla_block_state,
)
from .block_raycast import OutlineObservation, _UNIT_BOX, _legacy_plant_outline, _plant_raycast_outline


# Stock full-block surfaces measured with the ordinary ground friction.
_DRY_CRUISE_FLOORS = frozenset({
    "minecraft:grass_block", "minecraft:stone", "minecraft:cobblestone",
    "minecraft:stone_bricks", "minecraft:oak_planks", "minecraft:deepslate", "minecraft:gold_block",
})

FACE_OFFSETS = {0: (0, -1, 0), 1: (0, 1, 0), 2: (0, 0, -1),
                3: (0, 0, 1), 4: (-1, 0, 0), 5: (1, 0, 0)}
_DIG_FLOW_OFFSETS = tuple(offset for offset in FACE_OFFSETS.values() if offset[1] >= 0)
_NAVIGATION_DIG_CONTAINERS = frozenset({
    "minecraft:barrel", "minecraft:brewing_stand", "minecraft:chiseled_bookshelf",
    "minecraft:crafter", "minecraft:decorated_pot", "minecraft:dispenser", "minecraft:dropper", "minecraft:hopper",
    "minecraft:furnace", "minecraft:lit_furnace", "minecraft:smoker", "minecraft:lit_smoker",
    "minecraft:blast_furnace", "minecraft:lit_blast_furnace",
})
_WOOD_DOOR_OUTLINE_NAMES = frozenset({
    "minecraft:acacia_door", "minecraft:bamboo_door", "minecraft:birch_door", "minecraft:cherry_door",
    "minecraft:crimson_door", "minecraft:dark_oak_door", "minecraft:jungle_door", "minecraft:mangrove_door",
    "minecraft:pale_oak_door", "minecraft:poplar_door", "minecraft:spruce_door", "minecraft:warped_door",
    "minecraft:wooden_door",
})
_WOOD_PRESSURE_PLATE_NAMES = frozenset(name.removesuffix('_door') + '_pressure_plate'
                                       for name in _WOOD_DOOR_OUTLINE_NAMES)
_WOOD_DOOR_PANEL_THICKNESS = 0.1825

@dataclass(frozen=True, slots=True)
class BlockStateObservation:
    """An independent snapshot of an observed vanilla block state."""

    position: tuple[int, int, int]
    runtime_id: int | None
    layer: int
    name: str
    properties: Mapping[str, int | str]
    light_emission: int | None = field(default=None, kw_only=True, compare=False)
    light_filter: int | None = field(default=None, kw_only=True, compare=False)

    def __post_init__(self):
        object.__setattr__(self, "position", tuple(self.position))
        object.__setattr__(self, "properties", MappingProxyType(dict(self.properties)))


@dataclass(frozen=True, slots=True)
class BlockState:
    """An independent vanilla block state with a runtime ID and exact properties."""

    runtime_id: int
    name: str
    properties: Mapping[str, int | str]
    light_emission: int | None = field(default=None, kw_only=True, compare=False)
    light_filter: int | None = field(default=None, kw_only=True, compare=False)

    def __post_init__(self):
        object.__setattr__(self, "properties", MappingProxyType(dict(self.properties)))


def vanilla_block_state_from_properties(
    name: str, properties: Mapping[str, bool | int | str], *, hashed: bool, protocol: int = 2225,
) -> BlockState | None:
    """Resolve an exact vanilla block state offline, or return None if it is unknown."""
    _check_protocol(protocol)
    if type(name) is not str or not isinstance(properties, Mapping) or type(hashed) is not bool:
        return None
    ids = _lookup_state_ids(name, properties, protocol=protocol)
    if ids is None:
        return None
    index, network_hash = ids
    runtime = network_hash if hashed else index
    if runtime is None:
        return None
    canonical = _vanilla_state_properties(name, runtime, hashed=hashed, protocol=protocol)
    emission, light_filter = _vanilla_state_light(runtime, hashed=hashed, protocol=protocol)
    return BlockState(runtime, name, canonical,
                      light_emission=emission, light_filter=light_filter)


def _terrain_verdict(checks) -> bool | None:
    """A witnessed obstruction wins over missing evidence, in either order."""
    if False in checks:
        return False
    return True if all(checks) else None



def _open_panel(lower, upper):
    facing = lower["minecraft:cardinal_direction"]
    axis = 0 if facing in ("east", "west") else 2
    return axis, (facing in ("east", "south")) != bool(upper["door_hinge_bit"])


class BlockView(ABC):
    """Interpret only the layers supplied by this view. No input or session ownership."""

    @abstractmethod
    def observed_block(self, position, *, layer=0) -> BlockObservation | None:
        ...

    @abstractmethod
    def _can_read_block_state(self) -> bool:
        ...

    def _observation_light(self, observation):
        return None, None

    def ordinary_block_state(
        self, position: tuple[int, int, int], *, layer: int = 0,
    ) -> BlockStateObservation | None:
        """Read state for ordinary actions with a supported hashed registry."""
        return self.observed_block_state(position, layer=layer) if _supports_feature(self._protocol, "ordinary_survival_actions") else None

    def _observed_identity(self, position, layer):
        if layer < 0 or not self._can_read_block_state():
            return None
        observation=self.observed_block(position,layer=layer)
        if observation is None:
            return None
        if observation.is_air is True:
            details=("minecraft:air",{})
        else:
            details=None if observation.runtime_id is None else self._block_state_details(observation.runtime_id)
        return None if details is None else (observation,details)

    def observed_block_name(self, position: tuple[int,int,int], *, layer: int=0) -> str | None:
        identity=self._observed_identity(position,layer)
        return None if identity is None else identity[1][0]

    def observed_block_state(
        self, position: tuple[int,int,int], *, layer: int=0,
    ) -> BlockStateObservation | None:
        identity=self._observed_identity(position,layer)
        if identity is None:
            return None
        observation,details=identity
        position,runtime_id,layer=observation.position,observation.runtime_id,observation.layer
        emission, light_filter = self._observation_light(observation)
        return BlockStateObservation(position,runtime_id,layer,*details,
                                     light_emission=emission,light_filter=light_filter)

    def block_state_by_id(self, runtime_id: int) -> BlockState | None:
        if not isinstance(runtime_id, int) or isinstance(runtime_id, bool):
            return None
        if self.hashed_runtime_ids and -(1 << 31) <= runtime_id < 0:
            runtime_id &= 0xFFFFFFFF
        if not 0 <= runtime_id <= 0xFFFFFFFF:
            return None
        state = self._block_state_details(runtime_id)
        if state is None:
            return None
        emission, light_filter = self._state_light(runtime_id)
        return BlockState(runtime_id, *state, light_emission=emission, light_filter=light_filter)

    def _state_light(self, runtime_id: int) -> tuple[int | None, int | None]:
        if ((self._protocol != 2225 and self._protocol not in _HASHED_REGISTRIES) or self._custom_blocks
                or (self._protocol != 2225 and not self._can_read_block_state())):
            return None, None
        return _vanilla_state_light(runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)

    def _block_state_details(self, runtime_id: int) -> tuple[str, dict[str, int | str]] | None:
        if not self._can_read_block_state():
            return None
        if self._protocol == 2193 and not self.hashed_runtime_ids:
            return _vanilla_block_identity_2193(runtime_id)
        state = self._vanilla_state(runtime_id)
        if state is None:
            return None
        properties = _vanilla_state_properties(state.name, runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)
        return state.name, properties

    def observed_block_collision_boxes(
        self, position: tuple[int, int, int], *, layer: int = 0,
    ) -> BlockCollisionBoxes | None:
        if ((self._protocol != 2225 and self._protocol not in _HASHED_REGISTRIES) or layer < 0
                or (self._protocol != 2225 and not self._can_read_block_state())):
            return None
        observation = self.observed_block(position, layer=layer)
        if observation is None:
            return None
        if observation.is_air is True:
            return ()
        state = self._vanilla_state(observation.runtime_id)
        return self._collision_boxes(observation, state)

    def _collision_boxes(self, observation: BlockObservation, state: VanillaBlockState | None,
                         *, dry=False) -> BlockCollisionBoxes | None:
        """Resolve the captured layer. A dry witness covers only its own cell."""
        position, layer = observation.position, observation.layer
        if state is None:
            return None
        if ((self._protocol == 2225 and state.name == "minecraft:acacia_door")
                or (self._protocol == 2259 and state.name in _WOOD_DOOR_OUTLINE_NAMES)):
            if layer != 0 or self._custom_blocks:
                return None
            box = self._paired_wood_door_box(position, state.name, observation.runtime_id, require_dry=True)
            return None if box is None else (box,)
        if state.dry_collision_boxes is None:
            return state.collision_boxes
        if layer != 0 or self._custom_blocks:
            return None
        if dry:
            return state.dry_collision_boxes
        extra = self.observed_block(position, layer=1)
        return state.dry_collision_boxes if extra is not None and extra.is_air is True else None

    def _observed_vanilla(self, block: BlockObservation | None) -> VanillaBlockState | None:
        return None if block is None else self._vanilla_state(block.runtime_id)

    def _vanilla_state(self, runtime_id: int | None) -> VanillaBlockState | None:
        if (runtime_id is None or (self._protocol != 2225 and self._protocol not in _HASHED_REGISTRIES)
                or (self._custom_blocks and not self.hashed_runtime_ids)
                or (self._protocol != 2225 and not self._can_read_block_state())):
            return None
        return vanilla_block_state(runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)

    def _outline_at(self, position: tuple[int, int, int]) -> OutlineObservation:
        observation = self.observed_block(position)
        if observation is None:
            return None, True
        if observation.is_air:
            return (), False
        state = self._vanilla_state(observation.runtime_id)
        if (state is not None and state.outline is None and self.hashed_runtime_ids and not self._custom_blocks
                and (self._protocol == 2225 or state.dry_collision_boxes == ())):
            if self._protocol in (776, 786):
                box = _legacy_plant_box(self._protocol, observation.runtime_id)
                if box is not None:
                    extra = self.observed_block(position, layer=1)
                    if extra is not None and extra.is_air is True:
                        return _legacy_plant_outline(position, state.name, box)
            elif _known_offset_plant(observation.runtime_id, self._protocol):
                extra = self.observed_block(position, layer=1)
                return _plant_raycast_outline(position, state.name, {},
                                              empty_extra_layer=extra is not None and extra.is_air is True)
        return (None, True) if state is None else (state.outline, state.unresolved_overhang)

    def _public_raycast_outline_at(
        self, position: tuple[int, int, int], *, include_plant_outlines: bool = True,
    ) -> OutlineObservation:
        outline = self._outline_at(position)
        if outline[0] is not None or self._custom_blocks:
            return outline
        block = self.observed_block(position)
        state = self._observed_vanilla(block)
        if state is None:
            return outline
        if self._protocol == 2259:
            if state.name not in _WOOD_DOOR_OUTLINE_NAMES:
                return outline
            box = self._paired_wood_door_box(position, state.name, block.runtime_id, require_dry=True, selection=True)
            return outline if box is None else (box, False)
        if self._protocol == 2225 and include_plant_outlines and state.name in (
                "minecraft:bamboo", "minecraft:dandelion", "minecraft:poppy"):
            properties = _vanilla_state_properties(state.name, block.runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)
            extra = self.observed_block(position, layer=1)
            return _plant_raycast_outline(position, state.name, properties,
                                          empty_extra_layer=extra is not None and extra.is_air is True)
        if outline[1] or state.name not in _WOOD_DOOR_OUTLINE_NAMES:
            return outline
        box = self._paired_wood_door_box(position, state.name, block.runtime_id)
        return outline if box is None else (box, False)

    def _paired_wood_door_properties(
        self, position: tuple[int, int, int], name: str, runtime_id: int,
    ) -> tuple[tuple[int, int, int], Mapping[str, int | str], Mapping[str, int | str]] | None:
        half = _vanilla_state_properties(name, runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)
        if not half:
            return None
        x, y, z = position
        other_position = (x, y - 1 if half["upper_block_bit"] else y + 1, z)
        other = self.observed_block_state(other_position)
        if other is None or other.name != name:
            return None
        lower, upper = (other.properties, half) if half["upper_block_bit"] else (half, other.properties)
        if lower["upper_block_bit"] or not upper["upper_block_bit"]:
            return None
        # Protocol 2259 reports the open bit on both halves. An inconsistent
        # observation, including a partially received change, proves no panel.
        if self._protocol == 2259 and (
                name not in _WOOD_DOOR_OUTLINE_NAMES or lower["open_bit"] != upper["open_bit"]
                or lower["minecraft:cardinal_direction"] != upper["minecraft:cardinal_direction"]):
            return None
        # Stock 2225 oak selection uses the lower facing even when the upper facing differs.
        if (name != "minecraft:wooden_door"
                and lower["minecraft:cardinal_direction"] != upper["minecraft:cardinal_direction"]):
            return None
        return other_position, lower, upper

    def _paired_wood_door_box(
        self, position: tuple[int, int, int], name: str, runtime_id: int, *, require_dry: bool = False, selection: bool = False,
    ) -> tuple[float, float, float, float, float, float] | None:
        pair = self._paired_wood_door_properties(position, name, runtime_id)
        if pair is None:
            return None
        other_position, lower, upper = pair
        if self._protocol == 2259:
            # A verified closed oak selection does not authorize a collision or traversal.
            if not lower["open_bit"] and not (selection and name == "minecraft:wooden_door"):
                return None
            require_dry = True
        facing = lower["minecraft:cardinal_direction"]
        if require_dry or upper["minecraft:cardinal_direction"] != facing:
            for cell in (position, other_position):
                extra = self.observed_block(cell, layer=1)
                if extra is None or extra.is_air is not True:
                    return None

        if lower["open_bit"]:
            axis, low_side = _open_panel(lower, upper)
        else:
            axis = 2 if facing in ("east", "west") else 0
            low_side = facing in ("south", "west")
        box = list(_UNIT_BOX)
        if low_side:
            box[axis + 3] = _WOOD_DOOR_PANEL_THICKNESS
        else:
            box[axis] = 1 - _WOOD_DOOR_PANEL_THICKNESS
        return tuple(box)

    def air(self, position, *, layer=0):
        """Air, known material or unknown, including unsupported palette entries."""
        return self._stance_air(self.observed_block(position, layer=layer))

    def _stance_air(self, observation: BlockObservation | None) -> bool | None:
        if observation is None or observation.is_air is None:
            return None
        if observation.is_air:
            return True
        return False if self._vanilla_state(observation.runtime_id) is not None else None

    def _navigation_dig_target(
        self, position: tuple[int, int, int],
    ) -> tuple[VanillaBlockState, tuple[BlockObservation, ...]] | None:
        block = self.observed_block(position)
        state = None if block is None or block.is_air is not False else self._vanilla_state(block.runtime_id)
        if (state is None or state.mining_rule is None or state.name in _NAVIGATION_DIG_CONTAINERS
                or state.name.endswith((":chest", "_chest", "_shulker_box"))):
            return None
        if state.name in _WOOD_DOOR_OUTLINE_NAMES and not self._custom_blocks:
            # A known primary pair can still be a prospective dig while its liquid layers are missing.
            pair = self._paired_wood_door_properties(position, state.name, block.runtime_id)
            if pair is None:
                return None
            other_position, _, _ = pair
            other = self.observed_block(other_position)
            assert other is not None
            return state, (block, other) if position[1] < other_position[1] else (other, block)
        # The mining ray resolves these single-cell plants at their world
        # offset. A wet or missing extra layer cannot supply that ray.
        if (self._protocol in (2225, 2259) and self.hashed_runtime_ids and not self._custom_blocks
                and not state.unit_cube and _known_offset_plant(block.runtime_id, self._protocol)):
            return state, (block,)
        # These partial shapes have exact selection boxes and can be removed by a single block update.
        if state.unit_cube or (state.outline and not state.unresolved_overhang
                               and state.name.endswith(("_slab", ":fence_gate", "_fence_gate"))):
            return state, (block,)
        return None

    def _navigation_dig_part_dry(self, position: tuple[int, int, int]) -> bool:
        return (self.air(position, layer=1) is True
                and self._navigation_dig_clearance(position) is True)

    def _navigation_dig_rule(
        self, position: tuple[int, int, int], *, require_dry: bool = True,
    ) -> tuple[VanillaBlockState, tuple[BlockObservation, ...]] | None:
        """Canonical break target; only resource prediction may omit dry proof."""
        target = self._navigation_dig_target(position)
        if target is None or target[1][0].position != position:
            return None
        if require_dry and not all(self._navigation_dig_part_dry(part.position) for part in target[1]):
            return None
        return target

    def _navigation_dig_still_safe(
        self, target: tuple[VanillaBlockState, tuple[BlockObservation, ...]],
    ) -> bool:
        """Recheck the original break as its typed removal observations arrive."""
        _, parts = target
        if len(parts) == 1:
            return self._navigation_dig_rule(parts[0].position) == target
        # Either half may be removed first. Neither a replacement nor unknown
        # terrain can inherit the original target's evidence.
        for part in parts:
            current = self.observed_block(part.position)
            if ((current != part and self._stance_air(current) is not True)
                    or not self._navigation_dig_part_dry(part.position)):
                return False
        return True

    def _navigation_dig_complete(
        self, target: tuple[VanillaBlockState, tuple[BlockObservation, ...]],
    ) -> bool:
        _, parts = target
        air = all(self.air(part.position, layer=layer) is True
                  for part in parts for layer in (0, 1))
        return air and (len(parts) == 1 or self._navigation_dig_still_safe(target))

    def _navigation_door_outline_at(self, position: tuple[int, int, int]) -> OutlineObservation:
        return self._public_raycast_outline_at(position, include_plant_outlines=False)

    def _navigation_dig_clearance(self, position: tuple[int, int, int]) -> bool | None:
        """Check for flow into the break and for a falling block directly above."""
        x, y, z = position
        unknown = False
        for dx, dy, dz in _DIG_FLOW_OFFSETS:
            adjacent = (x + dx, y + dy, z + dz)
            for layer in (0, 1):
                block = self.observed_block(adjacent, layer=layer)
                if block is not None and block.is_air is True:
                    continue
                state = self._observed_vanilla(block)
                if state is None:
                    unknown = True
                elif state.name in _ORDINARY_FLUID_BLOCKS or (
                        dy == 1 and layer == 0 and is_falling_block(state.name)):
                    return False
        return None if unknown else True

    def _door(self, cell: tuple[int, int, int]) -> bool:
        block = self.observed_block(cell)
        state = self._observed_vanilla(block)
        return state is not None and state.name.endswith("_door")

    def _open_door_panel(self, cell: tuple[int, int, int]) -> tuple[int, bool] | Literal[False] | None:
        if self._protocol == 2259 and not self._can_read_block_state():
            return None
        x, y, z = cell
        parts = []
        lower_name = None
        for height in (0, 1):
            half = (x, y + height, z)
            block = self.observed_block(half)
            extra = self.air(half, layer=1)
            if extra is False or (block is not None and block.is_air is True):
                return False
            state = self._observed_vanilla(block)
            if state is None:
                return None
            if (not state.name.endswith("_door") or (height and state.name != lower_name)
                    or (self._protocol == 2259 and state.name not in _WOOD_DOOR_OUTLINE_NAMES)):
                return False
            if height == 0:
                lower_name = state.name
            props = _vanilla_state_properties(state.name, block.runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)
            if props["upper_block_bit"] != height or (height == 0 and not props["open_bit"]):
                return False
            if (self._protocol == 2259 and height
                    and (props["open_bit"] != parts[0]["open_bit"]
                         or props["minecraft:cardinal_direction"] != parts[0]["minecraft:cardinal_direction"])):
                return None
            if extra is None:
                return None
            parts.append(props)
        # The lower half supplies facing/open; only the upper half supplies the effective hinge.
        return _open_panel(*parts)

    def _door_walk_support(self, cell: tuple[int, int, int]) -> bool | None:
        x, y, z = cell
        return self._dry_full_support((x, y - 1, z), ordinary_friction=True)

    def _wood_pressure_plate(self, cell):
        if self._protocol != 2225 or self._custom_blocks:
            return None
        state = self.observed_block_state(cell)
        if (state is not None and state.name in _WOOD_PRESSURE_PLATE_NAMES
                and self.air(cell, layer=1) is True):
            return state
        return None

    def _has_full_collision(self, position: tuple[int, int, int]) -> bool:
        block = self.observed_block(position)
        state = self._observed_vanilla(block)
        return state is not None and state.unit_cube

    def _stance_support(self, position: tuple[int, int, int]) -> bool | None:
        floor = self.observed_block(position)
        if floor is not None and floor.is_air is True:
            return False
        support = self._observed_vanilla(floor)
        if support is None or (self._protocol in _HASHED_REGISTRIES and support.collision_boxes is None):
            return None
        if support.unit_cube:
            if self._protocol in _HASHED_REGISTRIES and support.dry_collision_boxes == (_UNIT_BOX,):
                return self.air(position, layer=1)
            return not support.unsafe_support
        # A dry upper slab has the same standing plane as a full cube.
        if support.name.endswith("_slab") and support.outline == (0, 0.5, 0, 1, 1, 1):
            return self.air(position, layer=1)
        return False

    def _snow_layer_support(self, position: tuple[int, int, int]) -> bool | None:
        # Snow can remain visible while an update removing its foundation arrives.
        x, y, z = position
        below = x, y - 1, z
        return _terrain_verdict((self._stance_support(below), self.air(below, layer=1)))

    def _placement_support(self, position: tuple[int, int, int]) -> bool | None:
        return self._full_cube_support(position, ordinary_click=True)

    def _full_cube_support(self, position: tuple[int, int, int], *, ordinary_click: bool = False) -> bool | None:
        main = self.observed_block(position)
        extra = self.observed_block(position, layer=1)
        if (main is not None and main.is_air is True) or (extra is not None and extra.is_air is False):
            return False
        state = self._observed_vanilla(main)
        # Standing use opens a window before the held block can be placed.
        if ordinary_click and state is not None and state.name in {
            "minecraft:crafting_table", "minecraft:barrel", "minecraft:furnace", "minecraft:lit_furnace",
        }:
            return False
        if self._protocol in _HASHED_REGISTRIES and state is not None and state.collision_boxes is None:
            return None
        if state is not None and (not state.unit_cube or state.outline not in (None, _UNIT_BOX)):
            return False
        if state is None or state.outline is None or extra is None or extra.is_air is None:
            return None
        return True

    def _navigation_support_state(self, name: str, *, ordinary_friction: bool = False) -> BlockState | None:
        if not _supports_feature(self._protocol, "ordinary_survival_actions") or is_falling_block(name):
            return None
        if self._protocol in _HASHED_REGISTRIES:
            if not self._can_read_block_state():
                return None
            ids = _hashes_for_name(name, protocol=self._protocol)
            if not ids:return None
        else:
            _, by_name, hashes, *_ = _state_lookup()
            entry = by_name.get(name)
            if entry is None:
                return None
            first, layout = entry
            stop = first + prod(len(values) for _, _, values in layout)
            ids = hashes[first:stop] if self.hashed_runtime_ids else range(first, stop)
        sample = self._vanilla_state(ids[0])
        if sample is None or ordinary_friction and not sample.ordinary_friction:
            return None
        # The inventory identifies the block family. The server may select a
        # different property state at the click, so every state must give the
        # standing graph the same full cube and friction as this sample.
        for state_id in ids:
            state = self._vanilla_state(state_id)
            if (state is None or state.name != name or not state.unit_cube
                    or state.unsafe_support or state.unresolved_overhang or state.outline != _UNIT_BOX
                    or state.collision_boxes != (_UNIT_BOX,) or state.dry_collision_boxes not in (None, (_UNIT_BOX,))
                    or state.friction != sample.friction):
                return None
        return self.block_state_by_id(ids[0])

    def _dry_full_support(
        self, position: tuple[int, int, int], surfaces: tuple[str, ...] | None = None, *,
        excluded: tuple[str, ...] = (), ordinary_friction: bool = False,
    ) -> bool | None:
        floor = self.observed_block(position)
        state = self._observed_vanilla(floor)
        if floor is not None and floor.is_air is True:
            return False
        extra = self.air(position, layer=1)
        if extra is False:
            return False
        if state is None:
            return None
        if (not state.unit_cube or state.unsafe_support or state.name in excluded
                or surfaces is not None and state.name not in surfaces):
            return False
        if ordinary_friction and (not state.ordinary_friction or state.unresolved_overhang):
            return False
        return extra

    def _dry_exits(self, source):
        x, y, z = source
        start = (x + .5, float(y), z + .5)
        with self._cache_navigation_blocks():
            if not self.terrain.cruise_stance(source):
                return None
            exits = []
            for a, b in ((x - 1, z), (x + 1, z), (x, z - 1), (x, z + 1)):
                level, upper = (a, y, b), (a, y + 1, b)
                if self.terrain.cruise_stance(level):
                    end = (a + .5, float(y), b + .5)
                    if self.terrain.level_walk_clearance(start, end) is True:
                        exits.append(level)
                elif self.terrain.cruise_stance(upper) and self.terrain.ascent_step(source, upper) is True:
                    exits.append(upper)
        return tuple(exits)

    def _parkour_support(self, position: tuple[int, int, int]) -> bool | None:
        floor = self.observed_block(position)
        if floor is not None and floor.is_air is True:
            return False
        state = self._observed_vanilla(floor)
        if state is None:
            return None
        if not (state.plain_masonry or state.name.startswith("minecraft:prismarine")
                or state.name in _DRY_CRUISE_FLOORS):
            return False
        return self._dry_full_support(position)
