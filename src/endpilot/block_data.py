"""Static vanilla block states shared by mining, navigation and block queries."""

import hashlib
import json
from bisect import bisect_left
from dataclasses import dataclass, field, replace
from functools import cache
from importlib.resources import files

from bedrock_protocol import _core, nbt

from .protocol import _registry_protocol

# Network hash of minecraft:air.
HASHED_AIR_RUNTIME_ID = 0xDBF44120
# Reserved network ID for the minecraft:unknown placeholder.
HASHED_UNKNOWN_RUNTIME_ID = 0xFFFFFFFE
_SOURCE_WATER_HASH = 0x483B8B2A


@dataclass(frozen=True, slots=True)
class BlockUpdate:
    position: tuple[int, int, int]
    runtime_id: int
    layer: int


@dataclass(frozen=True, slots=True)
class BlockObservation:
    """Observed runtime ID and air status when established by the server's data."""

    position: tuple[int, int, int]
    runtime_id: int | None
    layer: int
    is_air: bool | None


_ORDINARY_FLUID_BLOCKS = frozenset({
    "minecraft:water", "minecraft:flowing_water", "minecraft:lava", "minecraft:flowing_lava",
})


# Stock StartGame registry checksums. 1.26.44.3 and 1.26.45.1 share the same hashed registry.
_VANILLA_REGISTRY_CHECKSUMS = {
    776: 1310670510883424627, 786: 4094515733120133304, 800: 4094515733120133304,
    818: 8672368227885332396, 819: 8672368227885332396, 827: 8672368227885332396,
    844: 8540414686134888609, 859: 2897699860790752029, 860: 8540414686134888609, 898: 8540414686134888609,
    924: 8540414686134888609, 944: 12362825084937591915, 975: 12362825084937591915,
    1001: 17428865979533043624, 2168: 2895848103575852611, 2169: 2895848103575852611,
    2193: 0xE21C8F23F7AC6CD2, 2225: 0x449B4D8291A8C9A2,
    # Actual stock BDS 1.26.71.1 StartGame, protocol2259, hashed registry.
    2259: 637271386114107523,
}
_HASHED_REGISTRIES = frozenset(_VANILLA_REGISTRY_CHECKSUMS) - {2225}
_VANILLA_BLOCK_PROPERTIES_SHA256 = "2e888799d080b9a4048b99c90601ea5e0e03b19959639dda940777f5f6afa31a"
# Actual 125 stock block declarations sorted by name, protocol2259 DEFAULT encoding.
_VANILLA_BLOCK_PROPERTIES_SHA256_2259 = "a756188012f4b49b07501e8ac1449e1d08691990ea5869db977d1a1c5f56686b"
_LADDER_FACINGS = {0x547A1F1A: 2, 0x50D01713: 3, 0x4D260F0C: 4, 0x497C0705: 5}
# Base-state hashes and SDK faces observed for both vanilla pistons in BDS 1.26.66.1.
_PISTON_FACINGS = {
    0x713BF7A9: 0, 0x74E5FFB0: 1, 0x69E7E79B: 3, 0x6D91EFA2: 2, 0x6293D78D: 5, 0x663DDF94: 4,
    0x8CDA3C06: 0, 0x893033FF: 1, 0x942E4C14: 3, 0x9084440D: 2, 0x9B825C22: 5, 0x97D8541B: 4,
}
_STATE_TAGS = {"byte": nbt.ByteTag, "int": nbt.IntTag, "string": nbt.StringTag}
_STATE_PROPERTY_TYPES = {"byte": (bool, int), "int": (int,), "string": (str,)}

type BlockCollisionBoxes = tuple[tuple[float, float, float, float, float, float], ...]


def matches_vanilla_palette(registry_checksum: int, block_properties, *, protocol: int = 2225) -> bool:
    """Verify the stock registry checksum and built-in block declarations."""
    expected_checksum = _VANILLA_REGISTRY_CHECKSUMS.get(protocol)
    if expected_checksum is None or registry_checksum != expected_checksum:
        return False
    if protocol < 2193:
        return not block_properties
    declaration = hashlib.sha256()
    for entry in sorted(block_properties, key=lambda item: item.name):
        # StartGame block declarations use the structural codec.
        declaration.update(_core.encode(protocol, entry, mode=_core.SerializationMode.DEFAULT))
    expected = _VANILLA_BLOCK_PROPERTIES_SHA256_2259 if protocol==2259 else _VANILLA_BLOCK_PROPERTIES_SHA256
    return declaration.hexdigest() == expected


@dataclass(frozen=True, slots=True)
class MiningRule:
    required: frozenset[str] | None
    speeds: dict[str, float]


@dataclass(frozen=True, slots=True)
class BedBlockState:
    name: str
    facing: str
    is_head: bool
    occupied: bool


@dataclass(frozen=True, slots=True)
class VanillaBlockState:
    mining_rule: MiningRule | None
    is_air: bool
    unit_cube: bool
    unsafe_support: bool
    name: str
    bed: BedBlockState | None = None
    outline: tuple[float, ...] | None = None
    unresolved_overhang: bool = False
    ladder_facing: int | None = None
    piston_face: int | None = None
    plain_masonry: bool = False
    collision_boxes: BlockCollisionBoxes | None = None
    dry_collision_boxes: BlockCollisionBoxes | None = None
    friction: float = 0.6
    # Grounded same-height feet evidence, not a general collision shape.
    dry_feet_collision_boxes: BlockCollisionBoxes | None = field(default=None, kw_only=True)
    # A noncontact exterior bound, not body clearance or footing.
    dry_owner_contained: bool = field(default=False, compare=False, repr=False, kw_only=True)

    @property
    def ordinary_friction(self):
        return self.friction == 0.6 and self.name != "minecraft:soul_soil"

    @property
    def ice_surface(self):
        return self.name in ("minecraft:ice", "minecraft:packed_ice") and self.unit_cube and self.friction == 0.98


_SMALL_FLOWERS = frozenset(
    "minecraft:" + name for name in (
        "allium azure_bluet blue_orchid cornflower dandelion lily_of_the_valley "
        "orange_tulip oxeye_daisy pink_tulip poppy red_tulip white_tulip"
    ).split()
)
_OFFSET_FLOWERS = _SMALL_FLOWERS | {"minecraft:torchflower"}


def _dry_exterior_indices(raw: object, names: list[str]) -> frozenset[int]:
    # Verify generated indices against the independently loaded vanilla palette.
    leaves = (
            "acacia_leaves azalea_leaves azalea_leaves_flowered birch_leaves cherry_leaves "
            "dark_oak_leaves jungle_leaves mangrove_leaves oak_leaves orange_poplar_leaves "
            "pale_oak_leaves red_poplar_leaves spruce_leaves yellow_poplar_leaves"
    ).split()
    expected = {"minecraft:bush": 1, "minecraft:fern": 1, "minecraft:vine": 16,
                "minecraft:brown_mushroom": 1, "minecraft:deadbush": 1, "minecraft:short_dry_grass": 1,
                "minecraft:tall_dry_grass": 1, "minecraft:wildflowers": 32, **{"minecraft:" + name: 4 for name in leaves},
                **{name: 1 for name in _SMALL_FLOWERS}}
    if (type(raw) is not list or len(raw) != sum(expected.values())
            or any(type(index) is not int or not 0 <= index < len(names) for index in raw)
            or any(names.count(name) != size for name, size in expected.items())):
        return frozenset()
    indices = frozenset(raw)
    complete = frozenset(index for index, name in enumerate(names) if name in expected)
    return indices if indices == complete else frozenset()


@cache
def _catalog() -> tuple[tuple[VanillaBlockState | None, ...], dict[int, int]]:
    resource = files("endpilot").joinpath("data", "v2225", "harvest.json")
    data = json.loads(resource.read_text(encoding="utf-8"))
    resource = files("endpilot").joinpath("data", "v2225", "outline.json")
    outlines = json.loads(resource.read_text(encoding="utf-8"))
    boxes = tuple(None if box is None else tuple(box) for box in outlines["boxes"])
    unresolved_overhang_id = outlines["unresolved_overhang_id"]
    resource = files("endpilot").joinpath("data", "v2225", "collision.json")
    collision = json.loads(resource.read_text(encoding="utf-8"))
    collision_shapes = tuple(None if shape is None else tuple(map(tuple, shape)) for shape in collision["shapes"])
    dry_collision_shapes = {index: collision_shapes[shape_id] for index, shape_id in collision["dry_shape_ids"]}
    # p2225 paired native AIR/SHORT/TALL cohorts: 8 sections / 32768 cells differ
    # at only the treatment owner; identical 24 inputs, crossing and stop.
    # Do not broaden this into general dry collision or footing evidence.
    feet_shapes = dict.fromkeys((13226, 17496), ()) if (
        collision.get("dry_feet_shape_ids") == [[13226, 1], [17496, 1]] and collision_shapes[1] == ()
    ) else {}
    rules = [
        None if rule is None else MiningRule(
            None if rule[0] is None else frozenset(rule[0]), rule[1]
        )
        for rule in data["rules"]
    ]
    terrain = data["terrain"]
    cubes = set(terrain["unit_cubes"])
    unsafe = set(terrain["unsafe_support"])
    plain_masonry = set(terrain["plain_masonry"])
    friction_overrides = dict(terrain["friction_overrides"])
    beds = {row[0]: BedBlockState(*row[1:]) for row in data["bed_states"]}
    names = []
    for last, name in data["block_names"]:
        names.extend([name] * (last + 1 - len(names)))
    exterior = _dry_exterior_indices(collision.get("dry_owner_contained_ids"), names)
    palette = tuple(
        None if index == terrain["unknown"] else VanillaBlockState(
            rules[rule_id], index == terrain["air"], index in cubes, index in unsafe,
            names[index], beds.get(index), boxes[shape_id], shape_id == unresolved_overhang_id,
            _LADDER_FACINGS.get(hash_id), _PISTON_FACINGS.get(hash_id),
            plain_masonry=index in plain_masonry, collision_boxes=collision_shapes[collision_id],
            dry_collision_boxes=dry_collision_shapes.get(index),
            dry_feet_collision_boxes=feet_shapes.get(index),
            friction=friction_overrides.get(index, 0.6),
            dry_owner_contained=index in exterior,
        )
        for index, ((hash_id, rule_id), shape_id, collision_id) in enumerate(
            zip(data["palette"], outlines["shape_ids"], collision["shape_ids"], strict=True)
        )
    )
    by_hash = {hash_id: index for index, (hash_id, _) in enumerate(data["palette"])}
    return palette, by_hash


def _index_block(by_name, by_hash, name, layout, entries):
    first = {}
    for ordinal, row in enumerate(entries):
        offset = ordinal
        properties = {}
        for key, _, values in reversed(layout):
            offset, index = divmod(offset, len(values))
            properties[key] = values[index]
        if offset or row[0] in by_hash:
            raise ValueError("invalid hashed state table")
        first[ordinal] = row[0]
        by_hash[row[0]] = name, properties, row
    if name in by_name:
        raise ValueError("duplicate block")
    by_name[name] = layout, tuple(first.values())


@cache
def _block_delta(protocol):
    # Stock 818 shares the block checksum and declarations with 819, but differs in item IDs.
    family = 819 if protocol == 818 else _registry_protocol(protocol)
    path = files("endpilot").joinpath("data", f"v{family}", "hashed-blocks.json")
    delta = json.loads(path.read_bytes())
    base = json.loads(files("endpilot").joinpath("data", "v2259", "manifest.json").read_bytes())
    if delta["upstream"]["game"]["protocol"] != family or delta["base_tree"] != base["source_tree"]:
        raise ValueError("hashed registry source mismatch")
    return delta


@cache
def _hashed_registry(protocol):
    names, hashes = _registry_2259()
    if protocol == 2259:
        return names, hashes
    if protocol == 859:
        # No exact r21_u12 export for 1.21.120. Stock 859 has its own checksum.
        # Keep only complete matching blocks, excluding the eight statue variants.
        earlier, before = _hashed_registry(844)
        later, after = _hashed_registry(860)
        common = {name: layout for name, layout in later.items()
                  if earlier.get(name) == layout and all(before[h] == after[h] for h in layout[1])}
        return common, {h: row for h, row in after.items() if row[0] in common}
    delta = _block_delta(protocol)
    replaced = set(delta["removed"]) | {row[0] for row in delta["blocks"]}
    by_name = {k: v for k, v in names.items() if k not in replaced}
    by_hash = {k: v for k, v in hashes.items() if v[0] not in replaced}
    for name, layout, entries in delta["blocks"]:
        _index_block(by_name, by_hash, name, layout, entries)
    counts = delta["counts"]
    if len(by_name) != counts["blocks"] or len(by_hash) != counts["states"]:
        raise ValueError("incomplete hashed block registry")
    return by_name, by_hash


@cache
def _family_collisions(protocol):
    base = _collision_shapes_2259()
    if protocol == 2259:
        return base
    if protocol == 859:
        return _family_collisions(860)
    shapes = _block_delta(protocol)["shapes"]["collision"]
    return base + tuple(tuple(tuple(box) for box in shape) for shape in shapes)


@cache
def _registry_2259():
    """Hashed upstream identity registry; generated order is not a runtime index."""
    root = files("endpilot").joinpath("data", "v2259")
    manifest = json.loads(root.joinpath("manifest.json").read_bytes())
    by_name, by_hash = {}, {}
    for filename in sorted(name for name in manifest["sha256"] if name.startswith("blocks-")):
        raw = root.joinpath(filename).read_bytes()
        if hashlib.sha256(raw).hexdigest() != manifest["sha256"][filename]:
            raise ValueError(f"2259 registry digest mismatch: {filename}")
        for name, layout, entries in json.loads(raw):
            _index_block(by_name, by_hash, name, layout, entries)
    if (len(by_name), len(by_hash)) != (1507, 25047):
        raise ValueError("incomplete 2259 hashed state table")
    return by_name, by_hash


@cache
def _shape_tables_2259() -> tuple[tuple, tuple]:
    root = files("endpilot").joinpath("data", "v2259")
    manifest = json.loads(root.joinpath("manifest.json").read_bytes())
    raw = root.joinpath("shapes.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest["sha256"]["shapes.json"]:
        raise ValueError("2259 registry digest mismatch: shapes.json")
    data = json.loads(raw)
    return (tuple(tuple(tuple(box) for box in shape) for shape in data["collision"]),
            tuple(tuple(shape) for shape in data["outline"]))


def _collision_shapes_2259() -> tuple:
    return _shape_tables_2259()[0]


# r26_u7 exports the outline at the origin; these state-free
# plants also have current, position-dependent Script API ray evidence.
# The UI/base box and actual position translation must not be conflated.
_OFFSET_PLANT_ORIGIN_2259 = {
    "minecraft:short_grass": (-.083333336, -.040000007, -.016666658, .71666664, .76, .7833333),
    "minecraft:fern": (-.083333336, -.040000007, -.016666658, .71666664, .76, .7833333),
    **{name: (-.03333333, 0, .033333346, .51666665, .6, .5833333) for name in _OFFSET_FLOWERS},
}


@cache
def _legacy_plant_box(protocol: int, runtime_id: int):
    entry = _hashed_registry(protocol)[1].get(runtime_id)
    if entry is None:
        return None
    name, properties, row = entry
    box = _block_delta(protocol)["plant_boxes"].get(name)
    if box is None or properties or _family_collisions(protocol)[row[3]]:
        return None
    return tuple(box)


@cache
def _known_offset_plant(runtime_id: int, protocol: int = 2259) -> bool:
    entry = _registry_2259()[1].get(runtime_id)
    if entry is None:
        return False
    name, properties, row = entry
    if protocol == 2225:
        # The family generator verifies the state-free shapes against r26_u6.
        if _catalog()[1].get(runtime_id) != row[1]:
            return False
    elif protocol != 2259 and _hashed_registry(protocol)[1].get(runtime_id) != entry:
        return False
    if name in _OFFSET_FLOWERS and name != "minecraft:dandelion" and protocol not in (2193, 2225, 2259):
        return False
    sample = _OFFSET_PLANT_ORIGIN_2259.get(name)
    return (sample is not None and not properties and row[1] >= 0
            and _collision_shapes_2259()[row[3]] == ()
            and _shape_tables_2259()[1][row[4]] == sample)


# Exact r26_u7 state-free, non-liquid-containing plants already accepted
# by the 2225 ordinary stance classifier. The pinned source exports empty
# collision, is_solid=false, friction=0.6, connections_from=0 and no
# permutation shape overrides for these names. This excludes conditional
# collision, fluids, hazards and multi-state thin covers.
_DRY_GROUND_COVER = frozenset(
    "minecraft:" + name for name in (
        "allium", "azure_bluet", "blue_orchid", "brown_mushroom", "bush",
        "cornflower", "crimson_fungus", "crimson_roots",
        "firefly_bush", "lily_of_the_valley", "nether_sprouts", "oxeye_daisy",
        "orange_tulip", "pink_tulip", "poppy", "red_mushroom", "red_tulip", "short_dry_grass",
        "torchflower", "warped_fungus", "warped_roots", "white_tulip",
    )
)


_WALK_GROUND_COVER = _DRY_GROUND_COVER | {"minecraft:deadbush", "minecraft:leaf_litter", "minecraft:pink_petals"}
_TALL_COVER = frozenset(("minecraft:large_fern", "minecraft:tall_grass"))
_ORDINARY_STATE_FREE_DRY_VEGETATION = _DRY_GROUND_COVER | {
    "minecraft:dandelion", "minecraft:fern", "minecraft:short_grass",
}


def _ordinary_dry_vegetation(state: VanillaBlockState | None, protocol: int) -> bool:
    """Reuse only the validated dry-empty ordinary plant classes."""
    if protocol != 2225 and protocol not in _HASHED_REGISTRIES:
        return state is not None and state.name in ("minecraft:fern", "minecraft:short_grass")
    return (state is not None
            and (state.name in _ORDINARY_STATE_FREE_DRY_VEGETATION
                 or protocol == 2259 and state.name in _TALL_COVER
                 or state.name in ("minecraft:leaf_litter", "minecraft:wildflowers"))
            # The 2225 catalog can have an explicit dry shape without
            # general collision data. Never infer either shape from a name.
            and state.dry_collision_boxes == ()
            and (state.collision_boxes == () or protocol == 2225 and state.collision_boxes is None)
            and not state.unsafe_support and state.friction == 0.6)


_UNIT_COLLISION = ((0, 0, 0, 1, 1, 1),)


@cache
def _hashed_state(protocol: int, runtime_id: int) -> VanillaBlockState | None:
    entry = _hashed_registry(protocol)[1].get(runtime_id)
    if entry is None or entry[0] == "minecraft:unknown":
        return None
    name, properties, row = entry
    _, old_index, flags, collision_id, _, friction, _, _, _ = row
    old = _catalog()[0][old_index] if old_index >= 0 else None
    if old is None:
        # A new typed network identity is real registry data, not proof of
        # its ordinary collision, mining, or stepping behavior.
        return VanillaBlockState(None, name == "minecraft:air", False, True, name,
                                 unresolved_overhang=True, friction=friction)
    collision = bool(flags & 1)
    outline = bool(flags & 2)
    mining = bool(flags & 4)
    ordinary_friction = friction == old.friction == 0.6
    # Existing leaf families all export one complete cube in r26_u7,
    # regardless of persistent/update bits. The old stance and outline
    # already agreed; a missing older general collision is not an unknown
    # current shape. Verify exact typed identity (old_index), unchanged
    # outline, ordinary friction and the current raw shape. Leaf cells may
    # contain liquid: the normal traversal still verifies the extra layer.
    full_leaf = (
        (name.endswith("_leaves") or name == "minecraft:azalea_leaves_flowered")
        and properties.keys() == {"persistent_bit", "update_bit"}
        and old.unit_cube and not old.unsafe_support and ordinary_friction
        and outline and old.outline == _UNIT_COLLISION[0]
        and old.collision_boxes in (None, _UNIT_COLLISION)
        and old.dry_collision_boxes in (None, _UNIT_COLLISION)
        and _family_collisions(protocol)[collision_id] == _UNIT_COLLISION
    )
    # The old walk classifier accepted all 32 wildflower permutations.
    # Their containment and unchanged outline identify the known cover.
    # Only the current exact state's collision table proves an empty body.
    dry_empty = (
        not old.unsafe_support and not old.unit_cube and ordinary_friction
        and old.collision_boxes in (None, ())
        and old.dry_collision_boxes in (None, ())
        and old.dry_feet_collision_boxes in (None, ())
        and (not properties and name in _ORDINARY_STATE_FREE_DRY_VEGETATION
             or protocol == 2259 and name in _TALL_COVER and properties in ({"upper_block_bit": 0}, {"upper_block_bit": 1})
             or name == "minecraft:leaf_litter" and old.dry_collision_boxes == ()
             or protocol == 2259 and name == "minecraft:wildflowers" and old.dry_owner_contained and outline)
        and _family_collisions(protocol)[collision_id] == ()
    )
    # The static-outline compatibility bit excludes translated selection
    # boxes. For these state-free plants r26_u6 and r26_u7 agree on the
    # offset shape, empty collision, zero hardness and no tool requirement.
    # This admits a break attempt, never an assumed drop or completion.
    if (protocol == 2259 and dry_empty and row[8] == 0 and _known_offset_plant(runtime_id, protocol)
            and old.mining_rule is not None and old.mining_rule.required is None and not old.mining_rule.speeds):
        mining = True
    boxes = (_UNIT_COLLISION if full_leaf else () if dry_empty
             else old.collision_boxes if collision else None)
    return replace(old, mining_rule=old.mining_rule if mining else None,
                   unit_cube=old.unit_cube and (collision or full_leaf),
                   unsafe_support=old.unsafe_support or not (collision or dry_empty or full_leaf),
                   bed=old.bed if outline else None, outline=old.outline if outline else None,
                   unresolved_overhang=old.unresolved_overhang if outline else True,
                   plain_masonry=old.plain_masonry and collision and outline,
                   collision_boxes=boxes, friction=friction,
                   dry_collision_boxes=boxes if dry_empty or full_leaf else None,
                   dry_feet_collision_boxes=None, dry_owner_contained=False)


def _hashes_for_name(name: str, *, protocol: int = 2225) -> tuple[int,...]:
    if protocol in _HASHED_REGISTRIES:
        entry = _hashed_registry(protocol)[0].get(name)
        return () if entry is None else entry[1]
    entry = _state_lookup()[1].get(name)
    if entry is None:return ()
    from math import prod
    first, layout = entry
    return _state_lookup()[2][first:first+prod(len(v) for _,_,v in layout)]


def vanilla_block_state(runtime_id: int, *, hashed: bool, protocol: int = 2225) -> VanillaBlockState | None:
    """Look up a vanilla block identity in the selected static registry."""
    if protocol in _HASHED_REGISTRIES:
        return _hashed_state(protocol, runtime_id) if hashed else None
    if protocol != 2225:
        return None
    palette, by_hash = _catalog()
    index = by_hash.get(runtime_id, -1) if hashed else runtime_id
    return palette[index] if 0 <= index < len(palette) else None


@cache
def _state_lookup():
    resource = files("endpilot").joinpath("data", "v2225", "harvest.json")
    data = json.loads(resource.read_text(encoding="utf-8"))
    lookup = data["state_lookup"]
    by_name = {}
    first = 0
    for (last, name), layout_id in zip(data["block_names"], lookup["layout_ids"], strict=True):
        if name != "minecraft:unknown":
            by_name[name] = first, lookup["layouts"][layout_id]
        first = last + 1
    emissions = bytearray()
    for last, value in data["light_emission"]:
        emissions.extend(bytes((value,)) * (last + 1 - len(emissions)))
    filter_ends, filter_values = zip(*data["light_filter"], strict=True)
    return (lookup["version"], by_name, tuple(hash_id for hash_id, _ in data["palette"]), bytes(emissions),
            frozenset(data.get("observed_survival_breaks", ())), (filter_ends, bytes(filter_values)))


def _vanilla_state_properties(name: str, runtime_id: int, *, hashed: bool, protocol: int = 2225) -> dict[str, int | str]:
    """Decode the property values of an already resolved vanilla state."""
    if protocol in _HASHED_REGISTRIES:
        entry = _hashed_registry(protocol)[1].get(runtime_id) if hashed else None
        return dict(entry[1]) if entry is not None and entry[0] == name else {}
    by_name = _state_lookup()[1]
    first, layout = by_name[name]
    index = _catalog()[1][runtime_id] if hashed else runtime_id
    offset = index - first
    properties = {}
    for key, _, values in reversed(layout):
        offset, ordinal = divmod(offset, len(values))
        properties[key] = values[ordinal]
    return properties


@cache
def _block_identities_2193():
    order = _block_delta(2193)["sequential"]
    base = _state_lookup()[2]
    entries = _hashed_registry(2193)[1]
    hashes = [None] * len(entries)
    for dest, src, count in order["ranges"]:
        hashes[dest:dest + count] = base[src:src + count]
    for index, value in order["exceptions"]:
        hashes[index] = value
    if len(hashes) != len(entries) or set(hashes) != entries.keys():
        raise ValueError("incomplete sequential block registry")
    return tuple(hashes)


def _vanilla_block_identity_2193(index: int) -> tuple[str, dict[str, int | str]] | None:
    hashes = _block_identities_2193()
    if not 0 <= index < len(hashes):
        return None
    name, properties, _ = _hashed_registry(2193)[1][hashes[index]]
    return name, dict(properties)


def _vanilla_state_light(runtime_id: int, *, hashed: bool, protocol: int = 2225) -> tuple[int | None, int | None]:
    if protocol in _HASHED_REGISTRIES:
        entry = _hashed_registry(protocol)[1].get(runtime_id) if hashed else None
        return (entry[2][6],entry[2][7]) if entry is not None and entry[0] != "minecraft:unknown" else (None,None)
    index = _catalog()[1].get(runtime_id, -1) if hashed else runtime_id
    _, _, _, emissions, _, (filter_ends, filter_values) = _state_lookup()
    if not 0 <= index < len(emissions):
        return None, None
    run = bisect_left(filter_ends, index)
    return emissions[index], filter_values[run]


def _vanilla_state_survival_break_observed(runtime_id: int, *, hashed: bool, protocol: int = 2225) -> bool:
    if protocol in _HASHED_REGISTRIES:
        # Reuse only compatible older measured evidence; this does not claim
        # a fresh live observation on 2259.
        entry = _hashed_registry(protocol)[1].get(runtime_id) if hashed else None
        return bool(entry is not None and entry[2][2]&4 and entry[2][1] in _state_lookup()[4])
    index = _catalog()[1].get(runtime_id, -1) if hashed else runtime_id
    return index in _state_lookup()[4]


def _lookup_state_ids(name: str, properties, *, tagged: bool = False,
                      protocol: int = 2225) -> tuple[int | None, int] | None:
    if protocol in _HASHED_REGISTRIES:
        block = _hashed_registry(protocol)[0].get(name)
        if block is None or name == "minecraft:unknown":
            return None
        layout, hashes = block
        first = 0
    elif protocol == 2225:
        _, by_name, hashes, *_ = _state_lookup()
        block = by_name.get(name)
        if block is None:
            return None
        first, layout = block
    else:
        return None
    if len(properties) != len(layout):
        return None
    offset = 0
    for key, kind, values in layout:
        if key not in properties:
            return None
        prop = properties[key]
        if tagged:
            if type(prop) is not _STATE_TAGS[kind]:
                return None
            prop = prop.value
        elif type(prop) not in _STATE_PROPERTY_TYPES[kind]:
            return None
        try:
            ordinal = values.index(prop)
        except ValueError:
            return None
        offset = offset * len(values) + ordinal
    index = first + offset
    return (None if protocol in _HASHED_REGISTRIES else index), hashes[index]


def lookup_vanilla_block_state(state: nbt.CompoundTag, *, protocol: int = 2225) -> tuple[int | None, int] | None:
    """Resolve a typed vanilla state; a hashed-only registry has no native palette index."""
    if type(state) is not nbt.CompoundTag or set(state.keys()) != {"name", "states", "version"}:
        return None
    name, properties, version = state["name"], state["states"], state["version"]
    if type(name) is not nbt.StringTag or type(properties) is not nbt.CompoundTag or type(version) is not nbt.IntTag:
        return None
    expected = 18168865 if protocol in _HASHED_REGISTRIES else _state_lookup()[0] if protocol == 2225 else None
    if version.value != expected:
        return None
    return _lookup_state_ids(name.value, properties, tagged=True, protocol=protocol)
